"""Unit & integration tests for field bug fixes (1-3) and Per-Page Profile Cache (`PageProfileStore`)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from PIL import Image

from skygravity.cli import main as cli_main
from skygravity.config import SkyGravityConfig, load_config
from skygravity.core.contracts import (
    ActionEnvelope,
    ActionMode,
    BBoxPx,
    Command,
    DecisionAnswer,
    Frame,
    RawAXNode,
    SceneNode,
)
from skygravity.drivers.cdp_bridge import _DOM_EXTRACT_JS, CDPBrowserBridge
from skygravity.drivers.mock import MockOSDriver
from skygravity.drivers.windows import _PS_PERSISTENT_UIA_WORKER, WindowsDriver
from skygravity.perception import (
    PageProfileStore,
    SceneGraph,
    TargetResolver,
    normalize_page_key,
    sanitize_page_url,
)
from skygravity.providers.decider import OfflineHeuristicDecider
from skygravity.runtime import SkyGravityMCPServer, SkyGravityOrchestrator


def _make_jpeg(w: int = 400, h: int = 300) -> bytes:
    img = Image.new("RGB", (w, h), (30, 60, 90))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class Bug1TargetResolverTests(unittest.IsolatedAsyncioTestCase):
    async def test_unlabeled_logo_never_offered_to_tier2_and_falls_through_to_grounder(self) -> None:
        sg = SceneGraph()
        logo = RawAXNode(
            window_id="w1",
            role="link",
            raw_role="HyperlinkControl",
            bbox_px=BBoxPx(10, 10, 120, 40),
            label="",
            value="",
            help_text="",
            automation_id="logo",
        )
        home_btn = RawAXNode(
            window_id="w1",
            role="button",
            raw_role="ButtonControl",
            bbox_px=BBoxPx(150, 10, 80, 40),
            label="ホーム",
            automation_id="home_btn",
        )
        sg.ingest_ax([logo, home_btn], (1280, 720), app_name="chrome.exe", window_title="Oh-o! Meiji", now=1.0)

        seen_options: list[list[str]] = []

        class InspectingOfflineDecider(OfflineHeuristicDecider):
            def decide(self, questions, context_text="", *, frames=(), timeout_s=None):
                for q in questions:
                    seen_options.append(list(q.options))
                return super().decide(questions, context_text=context_text, frames=frames, timeout_s=timeout_s)

        class MockGrounder:
            def __init__(self) -> None:
                self.calls: list[str] = []

            async def locate(self, query: str, frame: Frame):
                self.calls.append(query)
                return (640, 360)

        frame = Frame(jpeg_bytes=_make_jpeg(1280, 720), width=1280, height=720, timestamp=1.0, seq=1)

        # Without grounder: unlabeled logo is NOT picked, weak heuristic is rejected -> returns None
        resolver_no_grounder = TargetResolver(sg, decider=InspectingOfflineDecider(), grounder=None)
        res_none = await resolver_no_grounder.resolve(query="第12回授業資料", frame=frame)
        self.assertIsNone(res_none)
        self.assertEqual(len(seen_options), 1)
        opts = seen_options[0]
        self.assertEqual(opts[0], "0: NONE (no visible element matches)")
        self.assertTrue(all("<unlabeled>" not in o and "logo" not in o for o in opts))
        self.assertEqual(len(opts), 2)  # NONE + home_btn only

        # With grounder: cleanly falls through to Tier 3 VisionGrounder
        grounder = MockGrounder()
        resolver_with_grounder = TargetResolver(sg, decider=InspectingOfflineDecider(), grounder=grounder)
        res_grounded = await resolver_with_grounder.resolve(query="第12回授業資料", frame=frame)
        self.assertIsNotNone(res_grounded)
        assert res_grounded is not None
        self.assertEqual(res_grounded.via, "vision_grounder")
        self.assertEqual((res_grounded.x, res_grounded.y), (640, 360))
        self.assertEqual(grounder.calls, ["第12回授業資料"])

    async def test_tier2_none_option_low_confidence_rejection_and_high_confidence_pass(self) -> None:
        sg = SceneGraph()
        n1 = RawAXNode("w1", "link", "HyperlinkControl", BBoxPx(20, 80, 200, 30), label="お知らせ", automation_id="news")
        n2 = RawAXNode("w1", "link", "HyperlinkControl", BBoxPx(20, 120, 200, 30), label="課題提出", automation_id="hw")
        sg.ingest_ax([n1, n2], (1280, 720), app_name="chrome.exe", now=1.0)
        frame = Frame(jpeg_bytes=_make_jpeg(1280, 720), width=1280, height=720, timestamp=1.0, seq=1)

        class GrounderSpy:
            def __init__(self) -> None:
                self.calls = 0

            async def locate(self, query: str, frame: Frame):
                self.calls += 1
                return (300, 300)

        # 1. Explicit "0: NONE" causes fallthrough to Tier 3
        class NoneDecider:
            async def decide(self, questions):
                self.prompt = questions[0].prompt
                return [DecisionAnswer(name="pick", choice="0: NONE (no visible element matches)", probability=0.95)]

        dec_none = NoneDecider()
        g1 = GrounderSpy()
        r1 = await TargetResolver(sg, decider=dec_none, grounder=g1).resolve(query="成績照会", frame=frame)
        self.assertIn("0: NONE (no visible element matches)", dec_none.prompt)
        self.assertIsNotNone(r1)
        assert r1 is not None
        self.assertEqual(r1.via, "vision_grounder")
        self.assertEqual(g1.calls, 1)

        # 2. Low-confidence decider (prob < 0.55) rejected -> falls through to Tier 3
        class LowProbDecider:
            async def decide(self, questions):
                return [DecisionAnswer(name="pick", choice="1", probability=0.50, via="gemini-decision-2")]

        g2 = GrounderSpy()
        r2 = await TargetResolver(sg, decider=LowProbDecider(), grounder=g2).resolve(query="履修要覧", frame=frame)
        self.assertIsNotNone(r2)
        assert r2 is not None
        self.assertEqual(r2.via, "vision_grounder")
        self.assertEqual(g2.calls, 1)

        # 3. Low-confidence offline_heuristic (< 0.65, e.g. 0.60) rejected -> falls through to Tier 3
        class WeakHeuristicDecider:
            async def decide(self, questions):
                return [DecisionAnswer(name="pick", choice="1", probability=0.60, via="offline_heuristic")]

        g3 = GrounderSpy()
        r3 = await TargetResolver(sg, decider=WeakHeuristicDecider(), grounder=g3).resolve(query="シラバス検索", frame=frame)
        self.assertIsNotNone(r3)
        assert r3 is not None
        self.assertEqual(r3.via, "vision_grounder")
        self.assertEqual(g3.calls, 1)

        # 4. High-confidence decider (>= 0.55) on labeled node succeeds as decider_choice
        class HighProbDecider:
            async def decide(self, questions):
                return [DecisionAnswer(name="pick", choice="2", probability=0.82, via="gemini-decision-2")]

        g4 = GrounderSpy()
        r4 = await TargetResolver(sg, decider=HighProbDecider(), grounder=g4).resolve(query="homework upload", frame=frame)
        self.assertIsNotNone(r4)
        assert r4 is not None
        self.assertEqual(r4.via, "decider_choice")
        self.assertEqual(r4.label, "課題提出")
        self.assertEqual(g4.calls, 0)

        # 5. High-confidence decider returning [node.id] format also succeeds
        n2_id = next(nid for nid, nd in sg.nodes.items() if nd.label == "課題提出")

        class IdFormatDecider:
            async def decide(self, questions):
                return [DecisionAnswer(name="pick", choice=f"2: [{n2_id}] (link) 課題提出", probability=0.91)]

        r5 = await TargetResolver(sg, decider=IdFormatDecider(), grounder=g4).resolve(query="submit assignment", frame=frame)
        self.assertIsNotNone(r5)
        assert r5 is not None
        self.assertEqual(r5.via, "decider_choice")
        self.assertEqual(r5.label, "課題提出")
        self.assertEqual(g4.calls, 0)


class Bug2And3WindowsUIATests(unittest.TestCase):
    def test_ps_worker_script_has_time_budget_offscreen_skip_arraylist_and_act_bg_fixes(self) -> None:
        # Bug 2 invariants in PowerShell persistent worker script
        for marker in ("Stopwatch", "timeBudgetMs", "ArrayList", "IsOffscreen", "truncated"):
            self.assertIn(marker, _PS_PERSISTENT_UIA_WORKER)

        # Bug 3 invariants in PowerShell Invoke-ActBg
        for marker in (
            "FromPoint",
            "Test-BelongsToWindow",
            "NativeWindowHandle",
            "InvokePattern",
            "TogglePattern",
            "SelectionItemPattern",
            "ExpandCollapsePattern",
            "ValuePattern",
            r"-replace '\s+', ' '",
        ):
            self.assertIn(marker, _PS_PERSISTENT_UIA_WORKER)

    def test_windows_driver_truncated_read_and_cx_cy_act_background(self) -> None:
        reqs: list[dict[str, Any]] = []

        class FakeWorker:
            alive = True
            ready = True
            restart_count = 1
            timeout_count = 0

            def request(self, payload: dict[str, Any], timeout_s: float = 3.0) -> dict[str, Any]:
                reqs.append(dict(payload))
                if payload["op"] == "read_tree":
                    return {
                        "ok": True,
                        "truncated": True,
                        "elapsed_ms": 1950,
                        "visited": 1200,
                        "elements": [
                            {
                                "ControlType": "ControlType.Hyperlink",
                                "Name": "第12回授業資料",
                                "AutomationId": "link_12",
                                "BoundingRectangle": {"X": 120, "Y": 240, "Width": 180, "Height": 28},
                                "IsEnabled": True,
                                "HasKeyboardFocus": False,
                                "Value": "",
                            }
                        ],
                    }
                return {"ok": True, "detail": "invoked"}

            def close(self) -> None:
                pass

        drv = WindowsDriver(use_persistent_uia=False)
        self.assertEqual(drv._ps_timeout_s, 3.0)
        drv._uia_worker = FakeWorker()  # type: ignore[assignment]
        drv._cdp = None

        nodes = drv.read_ax_tree()
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].label, "第12回授業資料")
        self.assertEqual(reqs[0]["op"], "read_tree")
        self.assertEqual(reqs[0]["time_budget_ms"], max(400, int(3.0 * 650)))

        diag = drv.uia_diagnostics()
        self.assertTrue(diag["last_truncated"])
        self.assertEqual(diag["last_node_count"], 1)

        scene_node = SceneNode(
            id="e_12",
            role="link",
            label="第12回授業資料",
            norm_box=(100, 200, 150, 30),
            bbox_px=BBoxPx(120, 240, 180, 28),
            window_id="54321",
            automation_id="link_12",
        )
        ok, detail = drv.act_background(scene_node, Command(verb="click", target_id="e_12"))
        self.assertTrue(ok, detail)
        act_req = reqs[-1]
        self.assertEqual(act_req["op"], "act_bg")
        self.assertEqual(act_req["cx"], 210)  # 120 + 180 // 2
        self.assertEqual(act_req["cy"], 254)  # 240 + 28 // 2


class PageProfileCacheTests(unittest.IsolatedAsyncioTestCase):
    def test_privacy_key_normalization_and_url_sanitization(self) -> None:
        raw_url = "https://user:secret@oh-o2.meiji.ac.jp/portal/course/123456/top?JSESSIONID=SECRET&token=abc#sec2"
        key = normalize_page_key(raw_url, app_name="chrome.exe", window_title="Oh-o! Meiji")
        self.assertEqual(key, "web:oh-o2.meiji.ac.jp/portal/course/*/top")
        self.assertNotIn("JSESSIONID", key)
        self.assertNotIn("SECRET", key)
        self.assertNotIn("user", key)

        sanitized = sanitize_page_url(raw_url)
        self.assertEqual(sanitized, "https://oh-o2.meiji.ac.jp/portal/course/123456/top")
        self.assertNotIn("SECRET", sanitized)

        uuid_key = normalize_page_key("https://app.example.com/docs/550e8400-e29b-41d4-a716-446655440000/edit?x=1")
        self.assertEqual(uuid_key, "web:app.example.com/docs/*/edit")

        hex_key = normalize_page_key("https://app.example.com/items/64f1a2b3c4d5e6f7a8b9c0d1/view")
        self.assertEqual(hex_key, "web:app.example.com/items/*/view")

        app_key = normalize_page_key(
            page_url="",
            app_name="chrome.exe",
            window_title="Course 20260401 Portal - Google Chrome",
        )
        self.assertEqual(app_key, "app:chrome.exe|course * portal")

    async def test_anchor_learning_zero_ms_hit_and_self_healing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "page_profiles.json"
            store = PageProfileStore(path=cache_path)

            sg = SceneGraph()
            url = "https://oh-o2.meiji.ac.jp/portal/course/998877/top?JSESSIONID=TOPSECRET"
            target_raw = RawAXNode(
                window_id="w1",
                role="link",
                raw_role="cdp:a",
                bbox_px=BBoxPx(100, 300, 220, 32),
                label="第12回授業資料",
                automation_id="lec_12",
                page_url=url,
            )
            sg.ingest_ax([target_raw], (1280, 720), app_name="chrome.exe", window_title="Oh-o! Meiji", now=1.0)

            class CountingDecider:
                def __init__(self) -> None:
                    self.calls = 0

                async def decide(self, questions):
                    self.calls += 1
                    return [DecisionAnswer(name="pick", choice="1", probability=0.95)]

            class CountingGrounder:
                def __init__(self) -> None:
                    self.calls = 0

                async def locate(self, query: str, frame: Frame):
                    self.calls += 1
                    return (500, 500)

            decider = CountingDecider()
            grounder = CountingGrounder()
            resolver = TargetResolver(sg, decider=decider, grounder=grounder, page_profiles=store)

            # First resolution learns anchor via Tier 2 decider (since query differs from label)
            r1 = await resolver.resolve(query="12th lecture handout")
            self.assertIsNotNone(r1)
            assert r1 is not None
            self.assertEqual(r1.via, "decider_choice")
            self.assertEqual(decider.calls, 1)

            # Verify ZERO query string / token persisted on disk
            disk_text = cache_path.read_text(encoding="utf-8")
            self.assertNotIn("JSESSIONID", disk_text)
            self.assertNotIn("TOPSECRET", disk_text)
            self.assertIn("web:oh-o2.meiji.ac.jp/portal/course/*/top", disk_text)

            # Reload from disk to verify persistence round-trip
            reloaded_store = PageProfileStore(path=cache_path)
            resolver2 = TargetResolver(sg, decider=decider, grounder=grounder, page_profiles=reloaded_store)

            # Second resolution hits page_profile_cache with ZERO decider/grounder calls!
            r2 = await resolver2.resolve(query="12th lecture handout")
            self.assertIsNotNone(r2)
            assert r2 is not None
            self.assertEqual(r2.via, "page_profile_cache")
            self.assertEqual(decider.calls, 1)
            self.assertEqual(grounder.calls, 0)

            # Self-healing: site redesign replaces lec_12 / 第12回授業資料 with lec_12_new / 第12回講義資料
            redesigned_raw = RawAXNode(
                window_id="w1",
                role="link",
                raw_role="cdp:a",
                bbox_px=BBoxPx(140, 340, 220, 32),
                label="第12回講義資料",
                automation_id="lec_12_v2",
                page_url=url,
            )
            sg.ingest_ax([redesigned_raw], (1280, 720), app_name="chrome.exe", window_title="Oh-o! Meiji", now=2.0)

            # Miss 1: cached anchor misses -> increments miss_count -> falls back to decider & overwrites anchor!
            r3 = await resolver2.resolve(query="12th lecture handout")
            self.assertIsNotNone(r3)
            assert r3 is not None
            self.assertEqual(r3.via, "decider_choice")
            self.assertEqual(r3.label, "第12回講義資料")
            self.assertEqual(decider.calls, 2)

            # Subsequent call hits the healed anchor directly!
            r4 = await resolver2.resolve(query="12th lecture handout")
            self.assertIsNotNone(r4)
            assert r4 is not None
            self.assertEqual(r4.via, "page_profile_cache")
            self.assertEqual(r4.label, "第12回講義資料")
            self.assertEqual(decider.calls, 2)

            # Direct lookup_anchor eviction after >= 2 consecutive misses when no live node matches
            page_key = "web:oh-o2.meiji.ac.jp/portal/course/*/top"
            self.assertIsNone(reloaded_store.lookup_anchor(page_key, "12th lecture handout", {}))
            prof = reloaded_store.get(page_key)
            self.assertIsNotNone(prof)
            assert prof is not None
            self.assertEqual(prof.anchors["12th lecture handout"].miss_count, 1)
            self.assertIsNone(reloaded_store.lookup_anchor(page_key, "12th lecture handout", {}))
            self.assertNotIn("12th lecture handout", prof.anchors)

    async def test_strategy_learning_cdp_scoping_confirm_labels_and_mcp_page_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "profiles.json"
            store = PageProfileStore(path=cache_path)

            # Seed profile with cdp_root_selector, exclude_selectors, and confirm_labels
            page_key = "web:oh-o2.meiji.ac.jp/portal/course/*/top"
            prof = store.get_or_create(page_key)
            prof.cdp_root_selector = "#main-content"
            prof.exclude_selectors = [".global-nav", "#footer"]
            prof.confirm_labels = ["履修登録確定"]
            store.save()

            # Verify _DOM_EXTRACT_JS contains scoping logic
            self.assertIn("rootSelector", _DOM_EXTRACT_JS)
            self.assertIn("excludeSelectors", _DOM_EXTRACT_JS)
            self.assertIn("el.closest", _DOM_EXTRACT_JS)

            captured_exprs: list[str] = []

            def fake_http(_url: str, _t: float) -> list[dict[str, Any]]:
                return [
                    {
                        "id": "p1",
                        "type": "page",
                        "title": "Oh-o! Meiji",
                        "url": "https://oh-o2.meiji.ac.jp/portal/course/12345/top?token=SECRET",
                        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/p1",
                    }
                ]

            def fake_ws(_ws_url: str, expr: str, _t: float) -> dict[str, Any]:
                captured_exprs.append(expr)
                return {
                    "title": "Oh-o! Meiji",
                    "url": "https://oh-o2.meiji.ac.jp/portal/course/12345/top?token=SECRET",
                    "viewport": [1280, 720],
                    "screen_origin": [0, 80],
                    "nodes": [
                        {
                            "ref": "sky_1_button",
                            "raw_role": "button",
                            "label": "履修登録確定",
                            "value": "",
                            "editable": False,
                            "enabled": True,
                            "focused": False,
                            "dialog_context": "",
                            "automation_id": "btn_reg",
                            "rect": [100, 120, 160, 36],
                            "path": "cdp/button[0]",
                        },
                        {
                            "ref": "sky_2_a",
                            "raw_role": "link",
                            "label": "第12回授業資料",
                            "value": "",
                            "editable": False,
                            "enabled": True,
                            "focused": False,
                            "dialog_context": "",
                            "automation_id": "lec12",
                            "rect": [100, 200, 180, 32],
                            "path": "cdp/a[1]",
                        },
                    ],
                }

            cdp = CDPBrowserBridge(
                endpoint_url="http://127.0.0.1:9222",
                http_get_json=fake_http,
                ws_eval=fake_ws,
            )

            # Also verify explicit kwargs on CDPBrowserBridge.read_dom_nodes
            direct_nodes = cdp.read_dom_nodes(
                active_window={"app_name": "chrome.exe", "window_title": "Oh-o! Meiji", "window_id": "100", "pid": 42},
                root_selector="#custom-root",
                exclude_selectors=[".ad-banner"],
            )
            self.assertEqual(len(direct_nodes), 2)
            self.assertEqual(
                direct_nodes[0].page_url,
                "https://oh-o2.meiji.ac.jp/portal/course/12345/top?token=SECRET",
            )
            self.assertIn('"#custom-root"', captured_exprs[-1])
            self.assertIn('[".ad-banner"]', captured_exprs[-1])

            class TestWinDriver:
                platform_name = "windows"

                def __init__(self, cdp_bridge: CDPBrowserBridge) -> None:
                    self._cdp = cdp_bridge
                    self._uia_last_truncated = False
                    self.bg_should_fail = True

                def get_screen_size(self) -> tuple[int, int]:
                    return (1280, 720)

                def get_active_window(self) -> dict[str, Any]:
                    return {
                        "app_name": "chrome.exe",
                        "window_title": "Oh-o! Meiji - Google Chrome",
                        "window_id": "100",
                        "pid": 42,
                    }

                def read_ax_tree(self, exclude_apps=(), max_nodes=250):
                    return self._cdp.read_dom_nodes(active_window=self.get_active_window(), max_nodes=max_nodes)

                def capture_frame(self, region=None, exclude_apps=()):
                    return Frame(jpeg_bytes=_make_jpeg(1280, 720), width=1280, height=720, timestamp=1.0, seq=1)

                def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]:
                    if self.bg_should_fail:
                        return (False, "element_not_found_in_foreground_window")
                    return (True, "invoked")

                def act_drive(self, command: Command) -> tuple[bool, str]:
                    return (True, "clicked")

                def release_all_inputs(self) -> None:
                    pass

                def poll_physical_takeover(self) -> bool:
                    return False

                def poll_kill_switch(self) -> bool:
                    return False

            drv = TestWinDriver(cdp)
            orch = SkyGravityOrchestrator(driver=drv, page_profiles=store, confirm_responder=None)
            mcp = SkyGravityMCPServer(orch)

            obs_res = await mcp._handle_tool_call({"name": "sky_observe", "arguments": {"include_image": False}})
            sc = obs_res["structuredContent"]
            self.assertEqual(sc["page_key"], page_key)
            self.assertEqual(sc["page_url"], "https://oh-o2.meiji.ac.jp/portal/course/12345/top")
            self.assertNotIn("SECRET", json.dumps(sc))
            # Profile scope was automatically applied during observe!
            self.assertIn('"#main-content"', captured_exprs[-1])
            self.assertIn('[".global-nav", "#footer"]', captured_exprs[-1])

            # confirm_labels escalates otherwise-safe button to "confirm" (fail-closed -> denied headless)
            confirm_out = await orch.execute_lines(['click @"履修登録確定"'], scene_revision=sc["scene_revision"])
            self.assertFalse(confirm_out[0].ok)
            self.assertEqual(confirm_out[0].status, "denied")
            self.assertIn("confirm", confirm_out[0].detail.lower())

            # Hard DENY is NEVER weakened even when safe_labels includes the command/label or require_confirmations=False
            prof.safe_labels.append("Dangerous")
            store.save()
            deny_out = await orch.execute_lines(
                ['type "sudo rm -rf /"'],
                scene_revision=sc["scene_revision"],
                mode=ActionMode.DRIVE,
            )
            self.assertFalse(deny_out[0].ok)
            self.assertEqual(deny_out[0].status, "denied")

            # Strategy learning: 2 consecutive tier1_ax_bg failures -> preferred_mode="drive"
            await orch.execute_lines(['click @"第12回授業資料"'], scene_revision=sc["scene_revision"], mode=ActionMode.BACKGROUND)
            await orch.execute_lines(['click @"第12回授業資料"'], scene_revision=sc["scene_revision"], mode=ActionMode.BACKGROUND)
            self.assertEqual(store.get(page_key).preferred_mode, "drive")
            self.assertEqual(store.get(page_key).bg_fail_count, 2)

            # Subsequent tier1_ax_bg success updates preferred_mode="background"
            drv.bg_should_fail = False
            ok_bg = await orch.execute_lines(['click @"第12回授業資料"'], scene_revision=sc["scene_revision"], mode=ActionMode.BACKGROUND)
            self.assertTrue(ok_bg[0].ok)
            self.assertEqual(store.get(page_key).preferred_mode, "background")
            self.assertEqual(store.get(page_key).bg_success_count, 1)

            # status_summary includes page_key and sanitized page_profile
            status = orch.status_summary()
            self.assertEqual(status["page_key"], page_key)
            self.assertEqual(status["page_profile"]["preferred_mode"], "background")
            self.assertNotIn("SECRET", json.dumps(status))

    def test_cli_profiles_list_inspect_clear_and_config_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "cli_profiles.json"
            store = PageProfileStore(path=cache_path)
            p = store.get_or_create("web:example.com/portal/course/*/top")
            p.preferred_mode = "background"
            store.save()

            prev_env = os.environ.get("SKYGRAVITY_PAGE_CACHE_PATH")
            os.environ["SKYGRAVITY_PAGE_CACHE_PATH"] = str(cache_path)
            try:
                cfg = load_config()
                self.assertEqual(cfg.page_cache_path, str(cache_path))
                self.assertTrue(cfg.enable_page_cache)

                cfg_off = load_config(env={"SKYGRAVITY_PAGE_CACHE": "0"})
                self.assertFalse(cfg_off.enable_page_cache)

                # list --json
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["profiles", "list", "--json"])
                self.assertEqual(rc, 0)
                list_data = json.loads(buf.getvalue())
                self.assertTrue(list_data["ok"])
                self.assertEqual(list_data["count"], 1)
                self.assertEqual(list_data["profiles"][0]["page_key"], "web:example.com/portal/course/*/top")

                # inspect --json
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["profiles", "inspect", "web:example.com/portal/course/*/top", "--json"])
                self.assertEqual(rc, 0)
                insp_data = json.loads(buf.getvalue())
                self.assertTrue(insp_data["ok"])
                self.assertEqual(insp_data["profile"]["preferred_mode"], "background")

                # clear --key ... --json
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["profiles", "clear", "--key", "web:example.com/portal/course/*/top", "--json"])
                self.assertEqual(rc, 0)
                clr_data = json.loads(buf.getvalue())
                self.assertTrue(clr_data["ok"])
                self.assertTrue(clr_data["deleted"])

                # list again -> 0
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main(["profiles", "list", "--json"])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf.getvalue())["count"], 0)
            finally:
                if prev_env is None:
                    os.environ.pop("SKYGRAVITY_PAGE_CACHE_PATH", None)
                else:
                    os.environ["SKYGRAVITY_PAGE_CACHE_PATH"] = prev_env


if __name__ == "__main__":
    unittest.main()

"""Regression tests for all 7 real-world field-test improvements."""

from __future__ import annotations

import io
import json
import unittest
from typing import Any

from PIL import Image

from skygravity.config import load_config
from skygravity.core.commands import parse_command_line
from skygravity.core.contracts import (
    ActionEnvelope,
    ActionMode,
    BBoxPx,
    Command,
    DecisionAnswer,
    Frame,
    RawAXNode,
    SceneNode,
    is_browser_address_bar,
)
from skygravity.drivers.cdp_bridge import CDPBrowserBridge
from skygravity.drivers.linux_omarchy import LinuxOmarchyDriver
from skygravity.drivers.macos import MacOSDriver
from skygravity.drivers.mock import MockOSDriver
from skygravity.drivers.windows import _PS_PERSISTENT_UIA_WORKER, WindowsDriver, has_non_ascii
from skygravity.perception import SceneGraph, TargetResolver
from skygravity.providers.decider import OfflineHeuristicDecider
from skygravity.runtime import SkyGravityMCPServer, SkyGravityOrchestrator
from skygravity.safety.gate import SafetyGate


def _make_jpeg(w: int = 800, h: int = 600, color: tuple[int, int, int] = (20, 40, 80)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class Improvement1VisualPurgeAndFuzzyHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_visual_node_purged_on_title_url_dhash_and_verbs(self) -> None:
        sg = SceneGraph()
        ax_btn = RawAXNode("w1", "button", "ButtonControl", BBoxPx(100, 100, 100, 32), label="編集", automation_id="edit")
        dhash_a = 0x0F0F0F0F0F0F0F0F
        sg.ingest_ax(
            [ax_btn],
            (1280, 720),
            app_name="chrome.exe",
            window_title="Course A - Google Chrome",
            now=1.0,
            dhash=dhash_a,
        )
        # Seed page_url via an AX node with page_url
        ax_btn_url = RawAXNode(
            "w1",
            "button",
            "ButtonControl",
            BBoxPx(100, 100, 100, 32),
            label="編集",
            automation_id="edit",
            page_url="https://example.edu/course/1",
        )
        sg.ingest_ax(
            [ax_btn_url],
            (1280, 720),
            app_name="chrome.exe",
            window_title="Course A - Google Chrome",
            now=1.1,
            dhash=dhash_a,
        )
        vnode = SceneNode(
            id="v_old123",
            role="button",
            label="閲覧 button next to 編集",
            norm_box=(200, 100, 24, 24),
            bbox_px=BBoxPx(250, 100, 24, 24),
            source="visual",
        )
        sg.merge_visual_nodes([vnode], now=1.2, dhash=dhash_a)
        self.assertIn("v_old123", sg.nodes)

        # Same app, title, url, small dhash delta (<= 6 bits) -> preserved
        dhash_close = dhash_a ^ 0b111  # 3 bits
        sg.ingest_ax(
            [ax_btn_url],
            (1280, 720),
            app_name="chrome.exe",
            window_title="Course A - Google Chrome",
            now=1.3,
            dhash=dhash_close,
        )
        self.assertIn("v_old123", sg.nodes)

        # 1. Window title changed -> purged
        sg.ingest_ax(
            [ax_btn_url],
            (1280, 720),
            app_name="chrome.exe",
            window_title="Course B - Google Chrome",
            now=1.4,
            dhash=dhash_a,
        )
        self.assertNotIn("v_old123", sg.nodes)

        # Re-add and test URL change -> purged
        sg.merge_visual_nodes([vnode], now=1.5, dhash=dhash_a)
        ax_btn_url2 = RawAXNode(
            "w1",
            "button",
            "ButtonControl",
            BBoxPx(100, 100, 100, 32),
            label="編集",
            automation_id="edit",
            page_url="https://example.edu/course/2",
        )
        sg.ingest_ax(
            [ax_btn_url2],
            (1280, 720),
            app_name="chrome.exe",
            window_title="Course B - Google Chrome",
            now=1.6,
            dhash=dhash_a,
        )
        self.assertNotIn("v_old123", sg.nodes)

        # Re-add and test dHash shift > 6 bits -> purged
        sg.merge_visual_nodes([vnode], now=1.7, dhash=dhash_a)
        dhash_far = dhash_a ^ 0xFF  # 8 bits flipped (> 6)
        sg.ingest_ax(
            [ax_btn_url2],
            (1280, 720),
            app_name="chrome.exe",
            window_title="Course B - Google Chrome",
            now=1.8,
            dhash=dhash_far,
        )
        self.assertNotIn("v_old123", sg.nodes)

        # Re-add and test clear_visual_nodes() directly and via scroll / navigate / open_app in orchestrator
        sg.merge_visual_nodes([vnode], now=1.9, dhash=dhash_far)
        self.assertEqual(sg.clear_visual_nodes(), 1)
        self.assertNotIn("v_old123", sg.nodes)
        self.assertEqual(sg._last_visual_dhash, 0)

        drv = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=drv)
        obs, _ = await orch.observe()
        orch.scene_graph.merge_visual_nodes([vnode], dhash=obs.dhash)
        self.assertIn("v_old123", orch.scene_graph.nodes)
        await orch.execute_lines(["scroll 0 -3"], scene_revision=orch.scene_graph.rev, mode=ActionMode.DRIVE)
        self.assertNotIn("v_old123", orch.scene_graph.nodes)

        orch.scene_graph.merge_visual_nodes([vnode], dhash=obs.dhash)
        await orch.execute_lines(
            ['navigate "https://oh-o2.meiji.ac.jp/portal/"'],
            scene_revision=orch.scene_graph.rev,
            mode=ActionMode.DRIVE,
        )
        self.assertNotIn("v_old123", orch.scene_graph.nodes)

    async def test_spatial_stopword_and_visual_exact_guard_falls_through_to_grounder(self) -> None:
        sg = SceneGraph()
        unlabeled_logo = RawAXNode("w1", "link", "HyperlinkControl", BBoxPx(10, 10, 80, 30), label="")
        unlabeled_tb = RawAXNode("w1", "textbox", "EditControl", BBoxPx(10, 50, 200, 30), label="")
        edit_btn = RawAXNode("w1", "button", "ButtonControl", BBoxPx(300, 120, 80, 32), label="編集", automation_id="edit")
        sg.ingest_ax([unlabeled_logo, unlabeled_tb, edit_btn], (1280, 720), app_name="chrome.exe", window_title="Oh-o! Meiji", now=1.0)

        stale_visual = SceneNode(
            id="v_stale1",
            role="button",
            label="閲覧 button next to 編集",
            norm_box=(150, 120, 24, 24),
            bbox_px=BBoxPx(220, 120, 24, 24),
            source="visual",
        )
        sg.merge_visual_nodes([stale_visual], now=1.1)

        class SpyGrounder:
            def __init__(self) -> None:
                self.queries: list[str] = []

            async def locate(self, query: str, frame: Frame):
                self.queries.append(query)
                return (395, 136)

        frame = Frame(jpeg_bytes=_make_jpeg(1280, 720), width=1280, height=720, timestamp=1.0, seq=1)
        grounder = SpyGrounder()
        resolver = TargetResolver(sg, decider=OfflineHeuristicDecider(), grounder=grounder)

        # Must NOT match stale visual ("閲覧 button next to 編集") or "編集" or unlabeled nodes
        res = await resolver.resolve(query="plus button next to 編集", frame=frame)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.via, "vision_grounder")
        self.assertEqual((res.x, res.y), (395, 136))
        self.assertEqual(grounder.queries, ["plus button next to 編集"])

        # Exact visual label match IS still allowed
        res_exact = await resolver.resolve(query="閲覧 button next to 編集", frame=frame)
        self.assertIsNotNone(res_exact)
        assert res_exact is not None
        self.assertEqual(res_exact.via, "scene_fuzzy")
        self.assertEqual(res_exact.node.id, "v_stale1")

        # Ordinal-only role query ("1st textbox") IS allowed on unlabeled textbox
        res_ord = await resolver.resolve(query="1st textbox", frame=frame)
        self.assertIsNotNone(res_ord)
        assert res_ord is not None
        self.assertEqual(res_ord.via, "scene_fuzzy")
        self.assertEqual(res_ord.node.role, "textbox")


class Improvement2WindowsUIADocOffsetAndActiveTabTests(unittest.TestCase):
    def test_ps_worker_skips_offscreen_doc_and_disambiguates_active_tab(self) -> None:
        self.assertIn('$ctName -eq "ControlType.Document"', _PS_PERSISTENT_UIA_WORKER)
        self.assertNotIn('$ctName -ne "ControlType.Document"', _PS_PERSISTENT_UIA_WORKER)
        self.assertIn("GetRuntimeId", _PS_PERSISTENT_UIA_WORKER)
        self.assertIn("Automation]::Compare", _PS_PERSISTENT_UIA_WORKER)
        self.assertIn("InsideDocument", _PS_PERSISTENT_UIA_WORKER)
        self.assertIn("window_rect", _PS_PERSISTENT_UIA_WORKER)
        self.assertIn("$nextInActiveDoc", _PS_PERSISTENT_UIA_WORKER)

    def test_client_relative_document_y_offset_shifted_once_never_doubled(self) -> None:
        chrome_and_client_doc = [
            {
                "ControlType": "ControlType.ToolBar",
                "Name": "Bookmarks",
                "AutomationId": "tb_1",
                "BoundingRectangle": {"X": 0, "Y": 0, "Width": 1920, "Height": 130},
                "IsEnabled": True,
                "HasKeyboardFocus": False,
                "Value": "",
                "InsideDocument": False,
            },
            {
                "ControlType": "ControlType.Document",
                "Name": "授業トップ",
                "AutomationId": "doc_1",
                "BoundingRectangle": {"X": 0, "Y": 0, "Width": 1920, "Height": 900},
                "IsEnabled": True,
                "HasKeyboardFocus": False,
                "Value": "",
                "InsideDocument": False,
            },
            {
                "ControlType": "ControlType.Hyperlink",
                "Name": "第12回授業資料",
                "AutomationId": "link_12",
                "BoundingRectangle": {"X": 120, "Y": 200, "Width": 180, "Height": 30},
                "IsEnabled": True,
                "HasKeyboardFocus": False,
                "Value": "",
                "InsideDocument": True,
            },
        ]

        diag: dict[str, int] = {}
        nodes = WindowsDriver.parse_uia_json(
            json.dumps({"window_rect": {"X": 0, "Y": 0, "Width": 1920, "Height": 1030}, "elements": chrome_and_client_doc}),
            app_name="chrome.exe",
            window_title="授業トップ - Google Chrome",
            diagnostics_out=diag,
        )
        self.assertEqual(diag["doc_y_offset_px"], 130)
        self.assertEqual(nodes[0].bbox_px, BBoxPx(0, 0, 1920, 130))  # toolbar untouched
        self.assertEqual(nodes[1].bbox_px, BBoxPx(0, 130, 1920, 900))  # Document shifted +130
        self.assertEqual(nodes[2].bbox_px, BBoxPx(120, 330, 180, 30))  # Hyperlink shifted +130

        # Already screen-offset Document (Y=130) must NOT be double-shifted!
        already_screen_offset = [
            chrome_and_client_doc[0],
            {**chrome_and_client_doc[1], "BoundingRectangle": {"X": 0, "Y": 130, "Width": 1920, "Height": 900}},
            {**chrome_and_client_doc[2], "BoundingRectangle": {"X": 120, "Y": 330, "Width": 180, "Height": 30}},
        ]
        diag2: dict[str, int] = {}
        nodes2 = WindowsDriver.parse_uia_json(
            json.dumps(already_screen_offset),
            app_name="chrome.exe",
            diagnostics_out=diag2,
        )
        self.assertEqual(diag2["doc_y_offset_px"], 0)
        self.assertEqual(nodes2[2].bbox_px, BBoxPx(120, 330, 180, 30))

        # Verify read_ax_tree exposes doc_y_offset_px in uia_diagnostics()
        class FakeWorker:
            alive = True
            ready = True
            restart_count = 1
            timeout_count = 0

            def request(self, payload: dict[str, Any], timeout_s: float = 3.0) -> dict[str, Any]:
                return {
                    "ok": True,
                    "truncated": False,
                    "window_rect": {"X": 0, "Y": 0, "Width": 1920, "Height": 1030},
                    "elements": chrome_and_client_doc,
                }

            def close(self) -> None:
                pass

        drv = WindowsDriver(use_persistent_uia=False)
        drv._uia_worker = FakeWorker()  # type: ignore[assignment]
        drv._cdp = None
        read_nodes = drv.read_ax_tree()
        self.assertEqual(read_nodes[2].bbox_px.y, 330)
        self.assertEqual(drv.uia_diagnostics()["doc_y_offset_px"], 130)


class Improvement3HumanTakeoverGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_expected_app_window_mismatch_and_human_active_cooldown(self) -> None:
        drv = MockOSDriver(app_name="Notepad", window_title="Untitled - Notepad")
        orch = SkyGravityOrchestrator(driver=drv)
        mcp = SkyGravityMCPServer(orch)
        obs, _ = await orch.observe()

        # expected_app mismatch aborts immediately with focus_mismatch
        res = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "lines": ['click @"タイトル"'],
                    "scene_revision": obs.scene_revision,
                    "mode": "drive",
                    "expected_app": "chrome",
                },
            }
        )
        self.assertTrue(res["isError"])
        self.assertEqual(res["structuredContent"]["outcomes"][0]["status"], "focus_mismatch")

        # expected_window mismatch also aborts
        res_win = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "lines": ['click @"タイトル"'],
                    "scene_revision": obs.scene_revision,
                    "mode": "drive",
                    "expected_window": "Oh-o! Meiji",
                },
            }
        )
        self.assertTrue(res_win["isError"])
        self.assertEqual(res_win["structuredContent"]["outcomes"][0]["status"], "focus_mismatch")

        # Human active within cooldown pauses mode="drive", while mode="background" still works
        drv.app_name = "chrome"
        drv.window_title = "Oh-o! Meiji - Google Chrome"
        obs2, _ = await orch.observe()
        drv.simulated_human_idle_s = 0.35

        drive_out = await orch.execute_lines(
            ['click @"下書き保存"'],
            scene_revision=obs2.scene_revision,
            mode=ActionMode.DRIVE,
            expected_app="chrome",
        )
        self.assertFalse(drive_out[0].ok)
        self.assertEqual(drive_out[0].status, "human_active")

        bg_out = await orch.execute_lines(
            ['click @"下書き保存"'],
            scene_revision=obs2.scene_revision,
            mode=ActionMode.BACKGROUND,
            expected_app="chrome",
        )
        self.assertTrue(bg_out[0].ok)

        # Config env overrides
        cfg = load_config(
            env={
                "SKYGRAVITY_PAUSE_ON_HUMAN_INPUT": "0",
                "SKYGRAVITY_HUMAN_INPUT_COOLDOWN_S": "2.5",
                "SKYGRAVITY_CJK_CLIPBOARD_PASTE": "0",
            }
        )
        self.assertFalse(cfg.pause_on_human_input)
        self.assertEqual(cfg.human_input_cooldown_s, 2.5)
        self.assertFalse(cfg.cjk_clipboard_paste)


class Improvement4AddressBarAndNavigateTests(unittest.IsolatedAsyncioTestCase):
    async def test_address_bar_recognition_and_safety_gate(self) -> None:
        self.assertTrue(is_browser_address_bar("アドレス検索バー"))
        self.assertTrue(is_browser_address_bar("Address and search bar"))
        self.assertTrue(is_browser_address_bar("", automation_id="view_1012"))
        self.assertFalse(is_browser_address_bar("コメント入力欄"))

        sg = SceneGraph()
        addr = RawAXNode("w1", "textbox", "EditControl", BBoxPx(150, 48, 700, 32), label="アドレス検索バー", editable=True, focused=True, automation_id="view_1012")
        sg.ingest_ax([addr], (1280, 720), app_name="chrome.exe", now=1.0)
        addr_node = sg.get_node(sg.focused_id or "")
        self.assertIsNotNone(addr_node)
        assert addr_node is not None
        self.assertEqual(addr_node.role, "searchbox")

        gate = SafetyGate(require_confirmations=True)
        v_enter = await gate.evaluate(parse_command_line("press enter"), focused_node=addr_node)
        self.assertTrue(v_enter.allowed)

        # Batch ctrl+l -> type -> press enter sets address_bar_focused
        drv = MockOSDriver(app_name="chrome", window_title="New Tab - Google Chrome")
        orch = SkyGravityOrchestrator(driver=drv)
        await orch.observe()
        batch_out = await orch.execute_lines(
            ['press ctrl+l', 'type "https://oh-o2.meiji.ac.jp/"', 'press enter'],
            scene_revision=orch.scene_graph.rev,
            mode=ActionMode.DRIVE,
        )
        self.assertTrue(all(o.ok for o in batch_out), [o.detail for o in batch_out])

    async def test_navigate_dsl_cdp_drive_and_hard_deny_schemes(self) -> None:
        cmd_q = parse_command_line('navigate "https://oh-o2.meiji.ac.jp/portal/"')
        cmd_u = parse_command_line("navigate https://oh-o2.meiji.ac.jp/portal/")
        self.assertEqual(cmd_q.verb, "navigate")
        self.assertEqual(cmd_q.text, "https://oh-o2.meiji.ac.jp/portal/")
        self.assertEqual(cmd_u.text, "https://oh-o2.meiji.ac.jp/portal/")

        gate_no_confirm = SafetyGate(require_confirmations=False)
        for bad_url in ("javascript:alert(1)", "file:///etc/passwd", "data:text/html,<script>", "vbscript:msgbox(1)"):
            v_bad = await gate_no_confirm.evaluate(Command(verb="navigate", text=bad_url))
            self.assertEqual(v_bad.decision, "deny", bad_url)
            self.assertEqual(v_bad.matched_rule, "hard_deny_uri_scheme")

        v_ok = await gate_no_confirm.evaluate(cmd_q)
        self.assertTrue(v_ok.allowed)

        # Tier 0.5 CDP navigate
        eval_calls: list[str] = []

        def fake_http(_url: str, _t: float) -> list[dict[str, Any]]:
            return [{"id": "p1", "type": "page", "title": "Home", "url": "https://example.com", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/p1"}]

        def fake_ws(_ws: str, expr: str, _t: float) -> dict[str, Any]:
            eval_calls.append(expr)
            return {"ok": True, "detail": "cdp_navigate"}

        cdp = CDPBrowserBridge(endpoint_url="http://127.0.0.1:9222", http_get_json=fake_http, ws_eval=fake_ws)
        drv = MockOSDriver(app_name="chrome", window_title="Home - Google Chrome")
        drv._cdp = cdp  # type: ignore[attr-defined]
        orch = SkyGravityOrchestrator(driver=drv)
        await orch.observe()
        out_cdp = await orch.execute_lines(
            ['navigate "https://oh-o2.meiji.ac.jp/portal/"'],
            scene_revision=orch.scene_graph.rev,
            mode=ActionMode.BACKGROUND,
        )
        self.assertTrue(out_cdp[0].ok)
        self.assertEqual(out_cdp[0].tier_used, "tier0_5_cdp")
        self.assertTrue(any("window.location.assign" in e and "oh-o2.meiji.ac.jp" in e for e in eval_calls))

        # Drive fallback navigate on MockOSDriver & OS drivers
        drv_drive = MockOSDriver(app_name="chrome", window_title="Home - Google Chrome")
        orch_drive = SkyGravityOrchestrator(driver=drv_drive)
        await orch_drive.observe()
        out_drive = await orch_drive.execute_lines(
            ['navigate "https://oh-o2.meiji.ac.jp/portal/"'],
            scene_revision=orch_drive.scene_graph.rev,
            mode=ActionMode.DRIVE,
        )
        self.assertTrue(out_drive[0].ok)
        self.assertEqual(out_drive[0].tier_used, "tier3_drive")
        self.assertEqual(drv_drive.current_url, "https://oh-o2.meiji.ac.jp/portal/")

        # Windows / macOS / Linux drivers also handle navigate in act_drive
        win_drv = WindowsDriver(use_persistent_uia=False)
        ok_w, msg_w = win_drv.act_drive(Command(verb="navigate", text="https://oh-o2.meiji.ac.jp/portal/"))
        self.assertTrue(ok_w, msg_w)

        mac_drv = MacOSDriver(subprocess_runner=lambda *a, **kw: None)  # type: ignore[arg-type]
        ok_m, msg_m = mac_drv.act_drive(Command(verb="navigate", text="https://oh-o2.meiji.ac.jp/portal/"))
        self.assertTrue(ok_m, msg_m)

        lin_cmds: list[list[str]] = []

        class _FakeRes:
            returncode = 0
            stdout = ""
            stderr = ""

        lin_drv = LinuxOmarchyDriver(
            env={"WAYLAND_DISPLAY": "wayland-1"},
            subprocess_runner=lambda args, **kw: (lin_cmds.append(list(args)), _FakeRes())[1],
            which_fn=lambda tool: f"/usr/bin/{tool}" if tool == "wtype" else None,
        )
        ok_l, msg_l = lin_drv.act_drive(Command(verb="navigate", text="https://oh-o2.meiji.ac.jp/portal/"))
        self.assertTrue(ok_l, msg_l)
        self.assertTrue(any("https://oh-o2.meiji.ac.jp/portal/" in c for c in lin_cmds))


class Improvement5CJKClipboardPasteTests(unittest.TestCase):
    def test_windows_driver_routes_japanese_via_clipboard_paster_and_ascii_via_key_events(self) -> None:
        self.assertTrue(has_non_ascii("技術・情報倫理"))
        self.assertFalse(has_non_ascii("hello world 123"))

        pasted: list[str] = []

        def fake_paster(text: str) -> tuple[bool, str]:
            pasted.append(text)
            return (True, f"Pasted {len(text)} chars via clipboard")

        drv = WindowsDriver(use_persistent_uia=False, clipboard_paster=fake_paster)

        ok_ja, msg_ja = drv.act_drive(Command(verb="type", text="技術・情報倫理"))
        self.assertTrue(ok_ja)
        self.assertEqual(pasted, ["技術・情報倫理"])
        self.assertIn("clipboard", msg_ja)

        ok_fill_ja, _ = drv.act_drive(Command(verb="fill", text="日本語テスト"))
        self.assertTrue(ok_fill_ja)
        self.assertEqual(pasted, ["技術・情報倫理", "日本語テスト"])

        # Pure ASCII uses direct key events, NOT clipboard_paster
        ok_en, msg_en = drv.act_drive(Command(verb="type", text="hello"))
        self.assertTrue(ok_en)
        self.assertEqual(len(pasted), 2)
        self.assertIn("Typed 5 chars", msg_en)


class Improvement6MCPObserveFilteringTests(unittest.IsolatedAsyncioTestCase):
    async def test_sky_observe_interactive_only_filter_text_and_max_nodes(self) -> None:
        class StaticRichDriver(MockOSDriver):
            def read_ax_tree(self, exclude_apps=(), max_nodes=250):
                nodes = super().read_ax_tree(exclude_apps=exclude_apps, max_nodes=max_nodes)
                nodes.extend(
                    [
                        RawAXNode(self.window_id, "static", "AXStaticText", BBoxPx(10, 900, 300, 20), label="Footer Copyright", app_name=self.app_name, window_title=self.window_title),
                        RawAXNode(self.window_id, "heading", "AXHeading", BBoxPx(10, 20, 300, 30), label="Course Overview", app_name=self.app_name, window_title=self.window_title),
                    ]
                )
                return nodes

        drv = StaticRichDriver()
        orch = SkyGravityOrchestrator(driver=drv)
        mcp = SkyGravityMCPServer(orch)

        full_res = await mcp._handle_tool_call({"name": "sky_observe", "arguments": {}})
        full_sc = full_res["structuredContent"]
        self.assertEqual(full_sc["total_node_count"], len(full_sc["nodes"]))
        self.assertEqual(full_sc["returned_node_count"], len(full_sc["nodes"]))

        inter_res = await mcp._handle_tool_call({"name": "sky_observe", "arguments": {"interactive_only": True}})
        inter_sc = inter_res["structuredContent"]
        self.assertEqual(inter_sc["total_node_count"], full_sc["total_node_count"])
        self.assertLess(inter_sc["returned_node_count"], inter_sc["total_node_count"])
        self.assertTrue(all(n["role"] not in {"static", "heading"} for n in inter_sc["nodes"]))

        filt_res = await mcp._handle_tool_call({"name": "sky_observe", "arguments": {"filter_text": "下書き"}})
        filt_sc = filt_res["structuredContent"]
        self.assertEqual(filt_sc["returned_node_count"], 1)
        self.assertEqual(filt_sc["nodes"][0]["label"], "下書き保存")

        cap_res = await mcp._handle_tool_call({"name": "sky_observe", "arguments": {"max_nodes": 3}})
        cap_sc = cap_res["structuredContent"]
        self.assertEqual(cap_sc["returned_node_count"], 3)
        self.assertEqual(cap_sc["total_node_count"], full_sc["total_node_count"])
        # Focused node is prioritized in the top 3
        self.assertTrue(any(n.get("focused") is True for n in cap_sc["nodes"]))

        # Unfiltered SceneGraph still holds static/all node IDs
        self.assertEqual(len(orch.scene_graph.nodes), full_sc["total_node_count"])


class Improvement7SkillAndRulesTests(unittest.TestCase):
    def test_skill_and_rules_document_field_best_practices(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parents[1] / ".agents" / "plugins" / "skygravity"
        skill_text = (root / "skills" / "skygravity" / "SKILL.md").read_text(encoding="utf-8")
        rules_text = (root / "rules" / "AGENTS.md").read_text(encoding="utf-8")

        for doc in (skill_text, rules_text):
            self.assertIn("interactive_only", doc)
            self.assertIn("navigate", doc)
            self.assertIn("expected_app", doc)
            self.assertIn("--remote-debugging-port=9222", doc)


if __name__ == "__main__":
    unittest.main()

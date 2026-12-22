"""Tests for v0.3 Japanese 0ms instant grammar, tiled overlay geometry, HTTP/MCP/CLI endpoints, and NSWindowSharingNone."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from skygravity.config import SkyGravityConfig
from skygravity.core.contracts import SessionState
from skygravity.core.ja_instant import normalize_ja_utterance, parse_ja_instant
from skygravity.drivers.mock import MockOSDriver
from skygravity.drivers.overlay import AppKitOverlayBackend
from skygravity.runtime.live_board import (
    BoardHub,
    BrowseCapture,
    LiveBoardServer,
    board_http_request,
    run_board_ctl,
    run_overlay_demo,
)
from skygravity.runtime.mcp_server import SkyGravityMCPServer
from skygravity.runtime.orchestrator import SkyGravityOrchestrator
from skygravity.runtime.tiled_overlay import (
    ScreenRect,
    SlotWindowBinding,
    compute_tile_rects,
    resolve_region_rect,
)


class _DummyBoardBackend:
    """Minimal in-memory BoardBrowserBackend for fast HTTP/SSE tests."""

    def __init__(self) -> None:
        self.closed = False
        self.close_all_calls = 0

    def browse(self, slot_id: int, url: str, *, focus_text: str | None = None, scroll_y: int | None = None, wait_s: float = 0.0) -> BrowseCapture:
        return BrowseCapture(
            title=f"Dummy {slot_id}",
            jpeg_bytes=b"\xff\xd8\xff\xd9",
            cursor_x=0.5,
            cursor_y=0.5,
            highlight={"x": 0.2, "y": 0.2, "w": 0.4, "h": 0.1},
            matched_text=focus_text or "",
        )

    def focus(self, slot_id: int, *, focus_text: str | None = None, scroll_y: int | None = None) -> BrowseCapture:
        return BrowseCapture(
            title=f"Focused {slot_id}",
            jpeg_bytes=b"\xff\xd8\xff\xd9",
            cursor_x=0.4,
            cursor_y=0.6,
            highlight={"x": 0.1, "y": 0.4, "w": 0.5, "h": 0.2},
            matched_text=focus_text or "",
        )

    def close_slot(self, _slot_id: int) -> None:
        pass

    def close_all(self) -> None:
        self.close_all_calls += 1

    def shutdown(self) -> None:
        self.closed = True


class TestJaInstantGrammar(unittest.TestCase):
    def test_normalize_preserves_quoted_text(self) -> None:
        s = normalize_ja_utterance("えっと、「こんにちは！」と入力してください。")
        self.assertEqual(s, "「こんにちは！」と入力")

    def test_stop_and_standby(self) -> None:
        for text in ("停止", "ちょっと止まって！", "ストップ", "stop"):
            m = parse_ja_instant(text)
            self.assertIsNotNone(m, text)
            self.assertEqual(m.kind, "stop")

        m_sb = parse_ja_instant("青画面に戻して")
        self.assertIsNotNone(m_sb)
        self.assertEqual(m_sb.kind, "standby_all")

    def test_tile_layout_commands(self) -> None:
        m = parse_ja_instant("右半分に6画面並べて")
        self.assertIsNotNone(m)
        self.assertEqual(m.kind, "tile")
        self.assertEqual(m.meta["region"], "right_half")
        self.assertEqual(m.meta["count"], 6)

        m_left = parse_ja_instant("左半分に4枚整列して")
        self.assertIsNotNone(m_left)
        self.assertEqual(m_left.meta["region"], "left_half")
        self.assertEqual(m_left.meta["count"], 4)

        m_full = parse_ja_instant("全画面にタイル表示")
        self.assertIsNotNone(m_full)
        self.assertEqual(m_full.meta["region"], "full")

    def test_scroll_and_repeat(self) -> None:
        self.assertEqual(parse_ja_instant("少し下に").commands, ("scroll 0 -3",))
        self.assertEqual(parse_ja_instant("もう少し下に").commands, ("scroll 0 -3",))
        self.assertEqual(parse_ja_instant("下にスクロール").commands, ("scroll 0 -5",))
        self.assertEqual(parse_ja_instant("大きく下に").commands, ("scroll 0 -10",))
        self.assertEqual(parse_ja_instant("もう少し上に").commands, ("scroll 0 3",))
        self.assertEqual(parse_ja_instant("上にスクロール").commands, ("scroll 0 5",))
        self.assertEqual(parse_ja_instant("一番上", platform="macos").commands, ("press cmd+up",))
        self.assertEqual(parse_ja_instant("一番下", platform="linux").commands, ("press end",))
        self.assertEqual(parse_ja_instant("左にスクロール").commands, ("scroll -5 0",))
        self.assertEqual(parse_ja_instant("右にスクロール").commands, ("scroll 5 0",))

        m_rep = parse_ja_instant("もう一回", last_scroll=(0, -6))
        self.assertIsNotNone(m_rep)
        self.assertEqual(m_rep.intent, "scroll_repeat")
        self.assertEqual(m_rep.commands, ("scroll 0 -6",))

        m_half = parse_ja_instant("もうちょい", last_scroll=(0, -6))
        self.assertIsNotNone(m_half)
        self.assertEqual(m_half.commands, ("scroll 0 -3",))

    def test_tabs_browser_and_edit_shortcuts(self) -> None:
        self.assertEqual(parse_ja_instant("次のタブ").commands, ("press ctrl+tab",))
        self.assertEqual(parse_ja_instant("前のタブ").commands, ("press ctrl+shift+tab",))
        self.assertEqual(parse_ja_instant("新しいタブ").commands, ("new_tab",))

        m_close = parse_ja_instant("タブを閉じて")
        self.assertIsNotNone(m_close)
        self.assertEqual(m_close.commands, ("close_tab",))
        self.assertTrue(m_close.needs_confirmation)

        self.assertEqual(parse_ja_instant("コピー", platform="macos").commands, ("press cmd+c",))
        self.assertEqual(parse_ja_instant("コピー", platform="linux").commands, ("press ctrl+c",))
        self.assertEqual(parse_ja_instant("やり直し", platform="macos").commands, ("press cmd+shift+z",))
        self.assertEqual(parse_ja_instant("やり直し", platform="linux").commands, ("press ctrl+y",))
        self.assertEqual(parse_ja_instant("リロード", platform="macos").commands, ("press cmd+r",))

    def test_quoted_type_and_navigate_validation(self) -> None:
        m_type = parse_ja_instant("「Hello World」と入力して")
        self.assertIsNotNone(m_type)
        self.assertEqual(m_type.commands, ('type "Hello World"',))

        m_url = parse_ja_instant("https://example.com/docs を開いて")
        self.assertIsNotNone(m_url)
        self.assertEqual(m_url.commands, ('navigate "https://example.com/docs"',))

        m_dom = parse_ja_instant("example.jp を開いて")
        self.assertIsNotNone(m_dom)
        self.assertEqual(m_dom.commands, ('navigate "https://example.jp"',))

        for bad in ("file:///etc/passwd を開いて", "javascript:alert(1) を表示", "chrome://settings を開いて"):
            self.assertIsNone(parse_ja_instant(bad), bad)

    def test_click_and_confirmation_keywords(self) -> None:
        m_safe = parse_ja_instant("「次へ」ボタンをクリック")
        self.assertIsNotNone(m_safe)
        self.assertEqual(m_safe.commands, ('click @"次へ"',))
        self.assertFalse(m_safe.needs_confirmation)

        for risky in ("削除ボタンをクリック", "「送信」押して", "「購入」をタップ"):
            m_risky = parse_ja_instant(risky)
            self.assertIsNotNone(m_risky, risky)
            self.assertTrue(m_risky.needs_confirmation, risky)

    def test_open_app_and_research_query_guard(self) -> None:
        m_notes = parse_ja_instant("メモ開いて")
        self.assertIsNotNone(m_notes)
        self.assertEqual(m_notes.commands, ('open_app "Notes"',))

        m_chrome = parse_ja_instant("クローム起動して")
        self.assertIsNotNone(m_chrome)
        self.assertEqual(m_chrome.commands, ('open_app "Google Chrome"',))

        self.assertIsNone(parse_ja_instant("Apple Watch Ultraについて調べて"))
        self.assertIsNone(parse_ja_instant("最新のMacBookとAirを比較して教えて"))

    def test_quoted_payload_not_captured_by_tile_matcher(self) -> None:
        m_type = parse_ja_instant("「右半分に6画面並べて」と入力")
        self.assertIsNotNone(m_type)
        self.assertEqual(m_type.kind, "dsl")
        self.assertEqual(m_type.intent, "type")
        self.assertEqual(m_type.commands, ('type "右半分に6画面並べて"',))

        m_click = parse_ja_instant("「右半分に6画面並べて」ボタンをクリック")
        self.assertIsNotNone(m_click)
        self.assertEqual(m_click.kind, "dsl")
        self.assertEqual(m_click.intent, "click")
        self.assertEqual(m_click.commands, ('click @"右半分に6画面並べて"',))

        m_quoted_sep = parse_ja_instant("「保存してから閉じて」と入力")
        self.assertIsNotNone(m_quoted_sep)
        self.assertEqual(m_quoted_sep.intent, "type")
        self.assertEqual(m_quoted_sep.commands, ('type "保存してから閉じて"',))

    def test_compound_fail_closed(self) -> None:
        m_ok = parse_ja_instant("下にスクロールしてからコピー")
        self.assertIsNotNone(m_ok)
        self.assertEqual(m_ok.intent, "compound")
        self.assertEqual(m_ok.commands, ("scroll 0 -5", "press cmd+c"))

        m_url_copy = parse_ja_instant("https://example.com を表示してからコピー")
        self.assertIsNotNone(m_url_copy)
        self.assertEqual(m_url_copy.intent, "compound")
        self.assertEqual(m_url_copy.commands, ('navigate "https://example.com"', "press cmd+c"))

        m_quoted_then_copy = parse_ja_instant("「保存してから閉じて」と入力してからコピー")
        self.assertIsNotNone(m_quoted_then_copy)
        self.assertEqual(m_quoted_then_copy.intent, "compound")
        self.assertEqual(m_quoted_then_copy.commands, ('type "保存してから閉じて"', "press cmd+c"))

        self.assertIsNone(parse_ja_instant("下にスクロールしてから要約を調べて"))
        self.assertIsNone(parse_ja_instant("https://example.com を表示してから要約を調べて"))
        self.assertIsNone(parse_ja_instant("コピーしてから"))

    def test_latency_100_parses(self) -> None:
        samples = [
            "停止",
            "もう少し下に",
            "右半分に6画面並べて",
            "メモ開いて",
            "「こんにちは」と入力",
            "Apple Watch Ultraを調べて",
        ]
        # Warm up regex compilation
        for s in samples:
            parse_ja_instant(s)
        t0 = time.perf_counter()
        for i in range(100):
            parse_ja_instant(samples[i % len(samples)])
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 5.0, f"100 parses took {elapsed_ms:.3f}ms (expected < 5ms)")


class TestTiledOverlayGeometry(unittest.TestCase):
    def test_regions_and_auto_layouts(self) -> None:
        display = ScreenRect(0, 0, 1440, 900)
        self.assertEqual(resolve_region_rect(display, "right_half"), ScreenRect(720, 0, 720, 900))
        self.assertEqual(resolve_region_rect(display, "left_half"), ScreenRect(0, 0, 720, 900))
        self.assertEqual(resolve_region_rect(display, "full"), display)
        r23 = resolve_region_rect(display, "right_two_thirds")
        self.assertAlmostEqual(r23.x, 480.0, places=2)
        self.assertAlmostEqual(r23.w, 960.0, places=2)

        right = compute_tile_rects(display, count=6, region="right_half", layout="auto", gap=8, padding=8)
        self.assertEqual(len(right), 6)
        # Aspect 720/900 = 0.8 <= 1.2 -> 2x3
        self.assertEqual(right[1].y, right[2].y)
        self.assertGreater(right[3].y, right[1].y + right[1].h)

        full = compute_tile_rects(display, count=6, region="full", layout="auto", gap=8, padding=8)
        # Aspect 1440/900 = 1.6 > 1.2 -> 3x2
        self.assertEqual(full[1].y, full[2].y)
        self.assertEqual(full[2].y, full[3].y)
        self.assertGreater(full[4].y, full[1].y + full[1].h)

        grid22 = compute_tile_rects(display, count=4, region="full", layout="2x2")
        self.assertEqual(len(grid22), 4)
        self.assertEqual(grid22[1].y, grid22[2].y)
        self.assertGreater(grid22[3].y, grid22[1].y)

    def test_binding_mapping_with_content_inset(self) -> None:
        binding = SlotWindowBinding(
            slot_id=1,
            rect=ScreenRect(720, 100, 400, 500),
            content_inset_top=78.0,
            pid=1234,
            app_name="Google Chrome",
        )
        pt = binding.map_cursor(0.5, 0.5)
        self.assertAlmostEqual(pt["x"], 920.0, places=2)
        self.assertAlmostEqual(pt["y"], 389.0, places=2)

        hl = binding.map_highlight({"x": 0.1, "y": 0.2, "w": 0.5, "h": 0.25})
        assert hl is not None
        self.assertAlmostEqual(hl["x"], 760.0, places=2)
        self.assertAlmostEqual(hl["y"], 178.0 + 422.0 * 0.2, places=2)
        self.assertAlmostEqual(hl["w"], 200.0, places=2)
        self.assertAlmostEqual(hl["h"], 422.0 * 0.25, places=2)


class TestLiveBoardOverlayEndpointsAndTools(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.stop_calls = 0
        self.stop_reasons: list[str] = []

        def _on_stop(reason: str) -> None:
            self.stop_calls += 1
            self.stop_reasons.append(reason)

        self.backend = _DummyBoardBackend()
        self.hub = BoardHub(backend=self.backend, on_stop=_on_stop)
        self.server = LiveBoardServer(hub=self.hub, host="127.0.0.1", port=0)
        self.base_url = self.server.start_background()

    async def asyncTearDown(self) -> None:
        self.server.shutdown()

    async def test_http_tiles_prompt_stop_demo_and_sse(self) -> None:
        events: list[str] = []
        stop_sse = threading.Event()

        def _listen_sse() -> None:
            req = urllib.request.Request(self.base_url + "api/events", method="GET")
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    for raw in resp:
                        line = raw.decode("utf-8").strip()
                        if line.startswith("data: "):
                            events.append(line[6:])
                            if len(events) >= 2:
                                break
                        if stop_sse.is_set():
                            break
            except Exception:
                pass

        t = threading.Thread(target=_listen_sse, daemon=True)
        t.start()
        time.sleep(0.1)

        # Configure tiles via display
        tiles_res = board_http_request(
            self.base_url,
            "/api/tiles",
            {"display": {"x": 0, "y": 0, "w": 1440, "h": 900}, "region": "right_half", "count": 6, "content_inset_top": 78},
        )
        self.assertTrue(tiles_res["ok"])
        self.assertEqual(tiles_res["state"]["session"]["overlay_mode"], "tiled_windows")
        slot1 = tiles_res["state"]["slots"][0]
        self.assertIn("window_rect", slot1)
        self.assertEqual(slot1["window_rect"]["content_inset_top"], 78.0)
        self.assertIn("screen_cursor", slot1)

        t.join(timeout=2.0)
        stop_sse.set()
        self.assertGreaterEqual(len(events), 2)
        last_sse = json.loads(events[-1])
        self.assertEqual(last_sse["session"]["overlay_mode"], "tiled_windows")

        # Prompt from Shigaraki (instant match)
        p1 = board_http_request(
            self.base_url,
            "/api/prompt",
            {"text": "下にスクロール", "source": "shigaraki", "platform": "macos"},
        )
        self.assertTrue(p1["ok"])
        self.assertTrue(p1["matched_instant"])
        self.assertEqual(p1["commands"], ["scroll 0 -5"])

        # Prompt from popup (non-instant -> handoff to agent)
        p2 = board_http_request(
            self.base_url,
            "/api/prompt",
            {"text": "Apple Watch Ultraについて調べて", "source": "popup", "platform": "macos"},
        )
        self.assertTrue(p2["ok"])
        self.assertFalse(p2["matched_instant"])
        self.assertEqual(p2["seq"], p1["seq"] + 1)

        # since_seq filtering
        hist = board_http_request(self.base_url, f"/api/prompts?since_seq={p1['seq']}")
        self.assertEqual(len(hist["prompts"]), 1)
        self.assertEqual(hist["prompts"][0]["seq"], p2["seq"])

        # Empty prompt -> 400
        req = urllib.request.Request(
            self.base_url + "api/prompt",
            data=json.dumps({"text": "   "}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

        # Clear tiles
        cleared = board_http_request(self.base_url, "/api/tiles", {"clear": True})
        self.assertEqual(cleared["state"]["session"]["overlay_mode"], "board")

        # Demo (0 delay)
        demo_res = board_http_request(self.base_url, "/api/demo", {"step_delay_s": 0.0})
        self.assertTrue(demo_res["ok"])
        self.assertEqual(demo_res["state"]["session"]["phase"], "done")
        self.assertEqual(demo_res["slots_updated"], [1, 2, 3, 4, 5, 6])

        # Stop endpoint invokes callback
        stop_res = board_http_request(self.base_url, "/api/stop", {"reason": "esc_double"})
        self.assertTrue(stop_res["stopped"])
        self.assertEqual(self.stop_calls, 1)

    async def test_cli_ctl_overlay_commands(self) -> None:
        r_tiles = run_board_ctl(
            self.base_url,
            "tiles",
            display_json='{"x":0,"y":0,"w":1440,"h":900}',
            region="right_half",
            count=6,
            content_inset_top=78.0,
        )
        self.assertTrue(r_tiles["ok"])
        self.assertEqual(r_tiles["state"]["session"]["overlay_mode"], "tiled_windows")

        r_prompt = run_board_ctl(self.base_url, "prompt", text="右半分に並べて", source="cli", platform="macos")
        self.assertTrue(r_prompt["matched_instant"])
        self.assertEqual(r_prompt["kind"], "tile")

        r_prompts = run_board_ctl(self.base_url, "prompts", since_seq=0)
        self.assertEqual(len(r_prompts["prompts"]), 1)

        r_demo = run_board_ctl(self.base_url, "demo", step_delay_s=0.0)
        self.assertTrue(r_demo["ok"])

        r_stop = run_board_ctl(self.base_url, "stop", reason="cli_test")
        self.assertTrue(r_stop["stopped"])
        self.assertEqual(r_stop["backend_cleanup"], "completed")
        self.assertEqual(self.stop_calls, 1)
        self.assertEqual(self.stop_reasons, ["cli_test"])
        self.assertGreaterEqual(self.backend.close_all_calls, 1)

    async def test_mcp_sky_board_overlay_actions(self) -> None:
        orch = SkyGravityOrchestrator(config=SkyGravityConfig(), driver=MockOSDriver())
        mcp = SkyGravityMCPServer(orchestrator=orch)
        mcp._board_server = self.server
        try:
            res_tiles = await mcp._handle_tool_call(
                {
                    "name": "sky_board",
                    "arguments": {
                        "action": "tiles",
                        "display": {"x": 0, "y": 0, "w": 1440, "h": 900},
                        "region": "right_half",
                        "content_inset_top": 78,
                    },
                }
            )
            payload_tiles = json.loads(res_tiles["content"][0]["text"])
            self.assertTrue(payload_tiles["ok"])

            res_prompt = await mcp._handle_tool_call(
                {
                    "name": "sky_board",
                    "arguments": {"action": "prompt", "text": "メモ開いて", "source": "shigaraki", "platform": "macos"},
                }
            )
            payload_prompt = json.loads(res_prompt["content"][0]["text"])
            self.assertTrue(payload_prompt["matched_instant"])
            self.assertEqual(payload_prompt["commands"], ['open_app "Notes"'])

            res_prompts = await mcp._handle_tool_call(
                {
                    "name": "sky_board",
                    "arguments": {"action": "prompts", "since_seq": 0},
                }
            )
            payload_prompts = json.loads(res_prompts["content"][0]["text"])
            self.assertEqual(payload_prompts["count"], 1)
        finally:
            mcp._board_server = None

    async def test_mcp_ensure_board_server_stop_cancels_running_action(self) -> None:
        dummy_backend = _DummyBoardBackend()
        orch = SkyGravityOrchestrator(config=SkyGravityConfig(), driver=MockOSDriver())
        mcp = SkyGravityMCPServer(orchestrator=orch, board_backend_factory=lambda: dummy_backend)
        srv = mcp._ensure_board_server(port=0)
        try:
            # 1) POST /api/stop cancels a pending cancellable MCP task and halts orchestrator.
            pending_task = asyncio.create_task(asyncio.sleep(30))
            mcp._cancellable_action_tasks.add(pending_task)
            await asyncio.sleep(0)

            stop_res = await asyncio.to_thread(board_http_request, srv.url, "/api/stop", {"reason": "esc_double"})
            self.assertTrue(stop_res["stopped"])
            self.assertEqual(stop_res["orchestrator_state"], SessionState.TERMINATED)
            self.assertEqual(stop_res["cleanup_status"], "pending")
            self.assertEqual(stop_res["pending_actions"], 1)
            self.assertEqual(stop_res["backend_cleanup"], "completed")
            self.assertEqual(orch.state, SessionState.TERMINATED)
            self.assertGreaterEqual(dummy_backend.close_all_calls, 1)
            with self.assertRaises(asyncio.CancelledError):
                await pending_task
            mcp._cancellable_action_tasks.discard(pending_task)

            # 2) Japanese stop prompt ("停止") also invokes emergency cancellation path.
            orch.state = SessionState.ACTING
            pending_task_2 = asyncio.create_task(asyncio.sleep(30))
            mcp._cancellable_action_tasks.add(pending_task_2)
            await asyncio.sleep(0)

            prompt_res = await asyncio.to_thread(
                board_http_request,
                srv.url,
                "/api/prompt",
                {"text": "停止", "source": "shigaraki", "platform": "macos"},
            )
            self.assertTrue(prompt_res["matched_instant"])
            self.assertEqual(prompt_res["kind"], "stop")
            self.assertEqual(orch.state, SessionState.TERMINATED)
            with self.assertRaises(asyncio.CancelledError):
                await pending_task_2
            mcp._cancellable_action_tasks.discard(pending_task_2)
        finally:
            mcp._shutdown_board_server()


class TestAppKitOverlaySharingType(unittest.TestCase):
    def test_sets_nswindow_sharing_none(self) -> None:
        recorded: dict[str, object] = {}

        class _FakePanel:
            @classmethod
            def alloc(cls) -> _FakePanel:
                return cls()

            def initWithContentRect_styleMask_backing_defer_(self, *_args: object) -> _FakePanel:
                return self

            def setTitle_(self, _v: object) -> None:
                pass

            def setOpaque_(self, _v: object) -> None:
                pass

            def setBackgroundColor_(self, _v: object) -> None:
                pass

            def setHasShadow_(self, _v: object) -> None:
                pass

            def setIgnoresMouseEvents_(self, _v: object) -> None:
                pass

            def setLevel_(self, _v: object) -> None:
                pass

            def setSharingType_(self, value: int) -> None:
                recorded["sharing_type"] = value

            def setCollectionBehavior_(self, _v: object) -> None:
                pass

            def setContentView_(self, _v: object) -> None:
                pass

        class _FakeView:
            @classmethod
            def alloc(cls) -> _FakeView:
                return cls()

            def initWithFrame_(self, _frame: object) -> _FakeView:
                return self

        class _FakeScreen:
            @staticmethod
            def mainScreen() -> _FakeScreen:
                return _FakeScreen()

            @staticmethod
            def frame() -> tuple[tuple[float, float], tuple[float, float]]:
                return ((0.0, 0.0), (1440.0, 900.0))

        fake_appkit = types.SimpleNamespace(
            NSScreen=_FakeScreen,
            NSPanel=_FakePanel,
            NSColor=types.SimpleNamespace(clearColor=lambda: "clear"),
            NSWindowStyleMaskBorderless=0,
            NSWindowStyleMaskNonactivatingPanel=1 << 7,
            NSBackingStoreBuffered=2,
            NSFloatingWindowLevel=3,
            NSWindowSharingNone=0,
            NSWindowCollectionBehaviorCanJoinAllSpaces=1,
            NSWindowCollectionBehaviorFullScreenAuxiliary=1 << 8,
        )

        with (
            patch.dict(sys.modules, {"AppKit": fake_appkit}),
            patch("skygravity.drivers.overlay._get_appkit_overlay_view_class", return_value=_FakeView),
        ):
            backend = AppKitOverlayBackend()
            self.assertEqual(recorded.get("sharing_type"), 0)
            self.assertTrue(backend.click_through)


class TestCLISmoke(unittest.TestCase):
    def test_board_ctl_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "skygravity.cli", "board", "ctl", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for token in ("tiles", "prompt", "prompts", "demo", "stop"):
            self.assertIn(token, proc.stdout)


if __name__ == "__main__":
    unittest.main()

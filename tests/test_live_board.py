"""Unit, HTTP/SSE, CLI, MCP, and real headless Chromium CDP E2E tests for the v0.3 6-Pane Live Board."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

from skygravity.cli import main as cli_main
from skygravity.drivers import find_chromium_executable
from skygravity.runtime.live_board import (
    MAX_BODY_BYTES,
    BoardHub,
    BrowseCapture,
    CDPBoardBackend,
    LiveBoardServer,
    run_board_ctl,
    validate_board_url,
    validate_slot_id,
)
from skygravity.runtime.mcp_server import SkyGravityMCPServer

_FAKE_JPEG = b"\xff\xd8\xff\xe0" + (b"\x00" * 128) + b"\xff\xd9"
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _MockBoardBackend:
    def __init__(self, *, fail_slots: set[int] | None = None, delay_s: float = 0.0) -> None:
        self.fail_slots = set(fail_slots or ())
        self.delay_s = delay_s
        self.calls: list[tuple[str, int, str]] = []
        self.closed_slots: list[int] = []
        self.close_all_count = 0
        self.shutdown_count = 0
        self._lock = threading.Lock()
        self.active_now = 0
        self.max_concurrency = 0
        self.open_urls: dict[int, str] = {}

    def browse(
        self,
        slot_id: int,
        url: str,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
        wait_s: float = 0.8,
    ) -> BrowseCapture:
        _ = scroll_y, wait_s
        with self._lock:
            self.active_now += 1
            self.max_concurrency = max(self.max_concurrency, self.active_now)
            self.calls.append(("browse", slot_id, url))
        try:
            if self.delay_s > 0:
                time.sleep(self.delay_s)
            if slot_id in self.fail_slots:
                raise RuntimeError(f"simulated failure on slot {slot_id}")
            with self._lock:
                self.open_urls[slot_id] = url
            matched = focus_text if isinstance(focus_text, str) else (focus_text[0] if focus_text else "")
            return BrowseCapture(
                jpeg_bytes=_FAKE_JPEG,
                title=f"Mock Title {slot_id}",
                highlight={"x": 0.1, "y": 0.2, "w": 0.6, "h": 0.15} if matched else None,
                cursor_x=0.45,
                cursor_y=0.32,
                matched_text=matched,
            )
        finally:
            with self._lock:
                self.active_now -= 1

    def focus(
        self,
        slot_id: int,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
    ) -> BrowseCapture:
        _ = scroll_y
        with self._lock:
            if slot_id not in self.open_urls:
                raise ValueError(f"Slot {slot_id} has no open page")
            self.calls.append(("focus", slot_id, str(focus_text or "")))
        matched = focus_text if isinstance(focus_text, str) else (focus_text[0] if focus_text else "")
        return BrowseCapture(
            jpeg_bytes=_FAKE_JPEG,
            title=f"Mock Title {slot_id}",
            highlight={"x": 0.15, "y": 0.4, "w": 0.5, "h": 0.2} if matched else None,
            cursor_x=0.4,
            cursor_y=0.5,
            matched_text=matched,
        )

    def close_slot(self, slot_id: int) -> None:
        with self._lock:
            self.closed_slots.append(slot_id)
            self.open_urls.pop(slot_id, None)

    def close_all(self) -> None:
        with self._lock:
            self.close_all_count += 1
            self.open_urls.clear()

    def shutdown(self) -> None:
        with self._lock:
            self.shutdown_count += 1


def _http_get(url: str, timeout: float = 10.0) -> tuple[int, bytes, Any]:
    req = urllib.request.Request(url, method="GET")
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return (resp.status, resp.read(), resp.headers)
    except urllib.error.HTTPError as exc:
        return (exc.code, exc.read(), exc.headers)


def _http_post(url: str, body: bytes, content_type: str = "application/json", timeout: float = 15.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": content_type}, method="POST")
    try:
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            return (resp.status, resp.read())
    except urllib.error.HTTPError as exc:
        return (exc.code, exc.read())


class BoardHubUnitTests(unittest.TestCase):
    def test_initial_state_and_monotonic_frame_seq_across_reset(self) -> None:
        backend = _MockBoardBackend()
        hub = BoardHub(backend=backend)

        snap = hub.snapshot()
        self.assertEqual(snap["active_count"], 0)
        self.assertEqual(snap["session"]["layout"], "auto")
        self.assertEqual(len(snap["slots"]), 6)
        self.assertTrue(all(s["mode"] == "standby" for s in snap["slots"]))

        s1 = hub.browse_slot(1, {"url": "https://example.com/a?token=secret123", "focus_text": "Hello"})
        self.assertEqual(s1["mode"], "web")
        self.assertNotIn("secret123", s1["url"])
        seq_before = s1["frame_seq"]
        self.assertGreaterEqual(seq_before, 1)

        hub.update_session({"query": "Second run", "reset": True})
        self.assertEqual(backend.close_all_count, 1)
        self.assertIsNone(hub.get_frame(1))
        self.assertEqual(hub.snapshot()["active_count"], 0)

        s1_after = hub.browse_slot(1, {"url": "https://example.com/b", "focus_text": "World"})
        self.assertGreater(s1_after["frame_seq"], seq_before)

    def test_url_and_slot_validation(self) -> None:
        for bad_url in (
            "",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "chrome://settings",
            "https://user:pass@example.com/page",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                validate_board_url(bad_url)

        self.assertEqual(validate_board_url("https://example.com/ok"), "https://example.com/ok")
        for bad_slot in (0, 7, -1, True, False, "abc"):
            with self.assertRaises(ValueError, msg=str(bad_slot)):
                validate_slot_id(bad_slot)

    def test_parallel_browse_partial_failure_say_report_and_standby(self) -> None:
        backend = _MockBoardBackend(fail_slots={2}, delay_s=0.05)
        hub = BoardHub(backend=backend)

        results = hub.run_slots_parallel(
            "browse",
            [
                {"slot": 1, "url": "https://example.com/1", "focus_text": "Alpha", "thought_line": "Alpha 発見\n改行"},
                {"slot": 2, "url": "https://example.com/2", "focus_text": "Beta"},
                {"slot": 3, "url": "https://example.com/3", "focus_text": "Gamma"},
            ],
        )
        self.assertEqual([r["slot"] for r in results], [1, 2, 3])
        self.assertTrue(results[0]["ok"])
        self.assertFalse(results[1]["ok"])
        self.assertIn("simulated failure", results[1]["error"])
        self.assertTrue(results[2]["ok"])
        self.assertGreaterEqual(backend.max_concurrency, 2)

        snap = hub.snapshot()
        self.assertEqual(snap["slots"][0]["thought_line"], "Alpha 発見 改行")
        self.assertEqual(snap["slots"][3]["mode"], "standby")
        self.assertEqual(snap["slots"][4]["mode"], "standby")

        focused = hub.focus_slot(1, {"focus_text": "Second phrase", "thought_line": "x" * 200})
        self.assertEqual(focused["matched_text"], "Second phrase")
        self.assertEqual(len(focused["thought_line"]), 120)

        hub.set_slot_say(3, {"thought_line": "確認中", "status": "確認", "x": 0.99, "y": 0.01, "click": True})
        self.assertEqual(hub.snapshot()["slots"][2]["cursor"]["x"], 0.95)
        self.assertEqual(hub.snapshot()["slots"][2]["cursor"]["y"], 0.08)

        rep = hub.update_slot_report(
            6,
            {
                "heading": "まとめ",
                "cards": [
                    {"tag": "W1", "color": "#38bdf8", "text": "要点1"},
                    {"tag": "W3", "color": "#a855f7", "text": "要点3"},
                ],
                "table_headers": ["項目", "A", "B"],
                "table_rows": [["値", "1", "2"]],
                "hint": "確認待ち",
                "confirm_label": "確定",
                "confirm_state": "awaiting_confirm",
                "thought_line": "確認お願いします",
            },
        )
        self.assertEqual(rep["mode"], "report")
        self.assertEqual(len(rep["report"]["cards"]), 2)
        self.assertEqual(hub.snapshot()["session"]["phase"], "confirm")

        rep_done = hub.update_slot_report(6, {"confirm_state": "done"})
        self.assertEqual(rep_done["report"]["confirm_state"], "done")
        self.assertEqual(hub.snapshot()["session"]["phase"], "done")

        hub.set_slot_standby(1)
        self.assertEqual(hub.snapshot()["slots"][0]["mode"], "standby")
        self.assertIn(1, backend.closed_slots)

        hub.set_all_standby()
        self.assertEqual(hub.snapshot()["active_count"], 0)
        self.assertEqual(hub.snapshot()["session"]["phase"], "standby")


class LiveBoardServerAndCLITests(unittest.TestCase):
    def test_non_loopback_rejected_without_opt_in(self) -> None:
        with self.assertRaises(ValueError):
            LiveBoardServer(hub=BoardHub(backend=_MockBoardBackend()), host="0.0.0.0", port=0)

    def test_http_sse_batch_limits_and_cli_ctl(self) -> None:
        backend = _MockBoardBackend()
        srv = LiveBoardServer(hub=BoardHub(backend=backend), port=0)
        url = srv.start_background()
        self.addCleanup(srv.shutdown)

        status, html_bytes, _ = _http_get(url)
        self.assertEqual(status, 200)
        html_text = html_bytes.decode("utf-8")
        self.assertIn("SkyGravity v0.3 · 6-Pane", html_text)
        self.assertIn("layout-auto", html_text)

        status, _, _ = _http_get(url + "api/slot/1/frame")
        self.assertEqual(status, 204)

        status, _ = _http_post(url + "api/slot/9/say", b'{"thought_line":"bad"}')
        self.assertEqual(status, 400)

        oversized = b'{"x":"' + (b"a" * (MAX_BODY_BYTES + 10)) + b'"}'
        status, _ = _http_post(url + "api/session", oversized)
        self.assertEqual(status, 413)

        # Subscribe to SSE stream and verify initial snapshot + live pushed update
        sse_events: list[dict[str, Any]] = []
        sse_ready = threading.Event()
        sse_got_update = threading.Event()

        def _read_sse() -> None:
            req = urllib.request.Request(url + "api/events", method="GET")
            with _NO_PROXY_OPENER.open(req, timeout=10.0) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8").strip()
                    if line.startswith("data: "):
                        data = json.loads(line[6:])
                        sse_events.append(data)
                        if len(sse_events) == 1:
                            sse_ready.set()
                        elif len(sse_events) >= 2:
                            sse_got_update.set()
                            break

        t = threading.Thread(target=_read_sse, daemon=True)
        t.start()
        self.assertTrue(sse_ready.wait(timeout=3.0))

        batch_status, batch_body = _http_post(
            url + "api/batch",
            json.dumps(
                {
                    "action": "browse",
                    "slots": [
                        {"slot": 1, "url": "https://example.com/1", "focus_text": "One"},
                        {"slot": 2, "url": "https://example.com/2", "focus_text": "Two"},
                    ],
                }
            ).encode("utf-8"),
        )
        self.assertEqual(batch_status, 200)
        self.assertTrue(json.loads(batch_body.decode("utf-8"))["ok"])
        self.assertTrue(sse_got_update.wait(timeout=3.0))
        self.assertGreaterEqual(len(sse_events), 2)

        status, jpeg_bytes, headers = _http_get(url + "api/slot/1/frame")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(jpeg_bytes, _FAKE_JPEG)

        # CLI ctl helper + main(["board", "ctl", ...])
        run_board_ctl(url, "start", query="CLI test", layout="auto")
        run_board_ctl(url, "browse", slot=1, url="https://example.com/cli", focus_text="CLI", thought_line="CLI OK")
        run_board_ctl(url, "focus", slot=1, focus_text="CLI 2", thought_line="Scrolled")
        run_board_ctl(url, "say", slot=1, thought_line="Hi", click=True)
        run_board_ctl(
            url,
            "report",
            slot=6,
            heading="CLI Summary",
            card_tag="W1",
            card_text="Summary card",
            table_json='{"headers":["K","V"],"rows":[["a","1"]]}',
            confirm_state="done",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["board", "ctl", "--base-url", url.rstrip("/"), "state"])
        self.assertEqual(rc, 0)
        state = json.loads(buf.getvalue())
        self.assertEqual(state["session"]["query"], "CLI test")
        self.assertEqual(state["slots"][5]["mode"], "report")
        run_board_ctl(url, "standby", slot=1)
        self.assertEqual(run_board_ctl(url, "state")["slots"][0]["mode"], "standby")


class MCPBoardToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_sky_board_lifecycle_and_stream_shutdown(self) -> None:
        backends: list[_MockBoardBackend] = []

        def _make_backend() -> _MockBoardBackend:
            b = _MockBoardBackend()
            backends.append(b)
            return b

        server = SkyGravityMCPServer(SimpleNamespace(), board_backend_factory=_make_backend)

        tools_resp = await server._dispatch_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert tools_resp is not None
        board_tool = next(t for t in tools_resp["result"]["tools"] if t["name"] == "sky_board")
        self.assertIs(board_tool["inputSchema"]["additionalProperties"], False)
        self.assertIn("start", board_tool["inputSchema"]["properties"]["action"]["enum"])

        # status does not auto-launch
        st_resp = await server._dispatch_message(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "sky_board", "arguments": {"action": "status"}}}
        )
        assert st_resp is not None
        st_payload = st_resp["result"]["structuredContent"]
        self.assertTrue(st_payload["ok"])
        self.assertFalse(st_payload["running"])
        self.assertEqual(st_payload["board_url"], "")
        self.assertEqual(len(backends), 0)

        # start with batched slots launches embedded server and populates Slots 1-2 in parallel
        start_resp = await server._dispatch_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "sky_board",
                    "arguments": {
                        "action": "start",
                        "port": 0,
                        "query": "MCP Board Test",
                        "slots": [
                            {"slot": 1, "url": "https://example.com/1", "focus_text": "One", "thought_line": "1発見"},
                            {"slot": 2, "url": "https://example.com/2", "focus_text": "Two", "thought_line": "2発見"},
                        ],
                    },
                },
            }
        )
        assert start_resp is not None
        self.assertFalse(start_resp["result"]["isError"])
        start_payload = start_resp["result"]["structuredContent"]
        self.assertTrue(start_payload["ok"])
        self.assertTrue(start_payload["running"])
        self.assertTrue(start_payload["board_url"].startswith("http://127.0.0.1:"))
        self.assertEqual(start_payload["active_count"], 2)
        self.assertEqual(start_payload["slots"][2]["mode"], "standby")
        self.assertEqual(start_payload["slots"][3]["mode"], "standby")
        self.assertEqual(start_payload["slots"][4]["mode"], "standby")

        # batched report updates Slot 6 in one call
        rep_resp = await server._dispatch_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "sky_board",
                    "arguments": {
                        "action": "report",
                        "heading": "統合レポート",
                        "cards": [
                            {"tag": "W1", "text": "要点1"},
                            {"tag": "W2", "text": "要点2"},
                        ],
                        "table_headers": ["項目", "値"],
                        "table_rows": [["数", "2"]],
                        "confirm_state": "done",
                        "thought_line": "完了だよ",
                    },
                },
            }
        )
        assert rep_resp is not None
        rep_payload = rep_resp["result"]["structuredContent"]
        self.assertTrue(rep_payload["ok"])
        self.assertEqual(rep_payload["slots"][5]["cards_count"], 2)
        self.assertEqual(rep_payload["session"]["phase"], "done")

        # standby single slot & stop
        sb_resp = await server._dispatch_message(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "sky_board", "arguments": {"action": "standby", "slot": 1}}}
        )
        assert sb_resp is not None
        self.assertEqual(sb_resp["result"]["structuredContent"]["slots"][0]["mode"], "standby")

        stop_resp = await server._dispatch_message(
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "sky_board", "arguments": {"action": "stop"}}}
        )
        assert stop_resp is not None
        self.assertFalse(stop_resp["result"]["structuredContent"]["running"])
        self.assertEqual(backends[0].shutdown_count, 1)

        # serve_streams(close_on_exit=True) also cleans up a started board server
        reader = asyncio.StreamReader()
        responses: list[dict[str, Any]] = []
        writer = SimpleNamespace(write=lambda data: responses.append(json.loads(data)))
        serve_task = asyncio.create_task(server.serve_streams(reader, writer, close_on_exit=True))
        reader.feed_data(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {"name": "sky_board", "arguments": {"action": "start", "port": 0, "query": "Shutdown test"}},
                    }
                )
                + "\n"
            ).encode("utf-8")
        )
        await asyncio.sleep(0.15)
        reader.feed_eof()
        await asyncio.wait_for(serve_task, timeout=5.0)
        self.assertEqual(len(backends), 2)
        self.assertEqual(backends[1].shutdown_count, 1)
        self.assertIsNone(server._board_server)


class RealChromiumCDPBoardE2ETests(unittest.TestCase):
    def test_real_headless_chromium_parallel_browse_focus_and_shutdown(self) -> None:
        if not find_chromium_executable():
            self.skipTest("No Chromium/Chrome executable installed")

        pages = {
            "/p1": (
                "<!doctype html><html><head><meta charset='utf-8'><title>Page One</title>"
                "<style>body{margin:0;font-family:sans-serif;height:1800px;background:#f8fafc}"
                ".reveal{opacity:0;transform:translateY(20px);margin-top:900px;padding:16px;font-size:20px;color:#0f172a}"
                "</style></head><body>"
                "<div role='dialog' class='cookie-banner'>Cookie Notice <button>Accept</button></div>"
                "<main><h1>Fixture Page One</h1>"
                "<p class='reveal'>First target phrase ALPHA-101 is visible now.</p>"
                "<p style='margin-top:240px;font-size:20px;color:#0f172a'>Second focus phrase BETA-202 verified.</p>"
                "</main></body></html>"
            ),
            "/p2": (
                "<!doctype html><html><head><meta charset='utf-8'><title>Page Two</title>"
                "<style>body{margin:0;font-family:sans-serif;padding:24px;background:#eef2ff;color:#111827}</style>"
                "</head><body><main><h1>Fixture Page Two</h1>"
                "<p>Parallel worker target TWO-READY loaded cleanly.</p></main></body></html>"
            ),
            "/p3": (
                "<!doctype html><html><head><meta charset='utf-8'><title>Page Three</title>"
                "<style>body{margin:0;font-family:sans-serif;padding:24px;background:#ecfdf5;color:#064e3b}</style>"
                "</head><body><main><h1>Fixture Page Three</h1>"
                "<p>Parallel worker target THREE-READY loaded cleanly.</p></main></body></html>"
            ),
        }

        class _FixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                html = pages.get(self.path, "<h1>Not Found</h1>").encode("utf-8")
                self.send_response(200 if self.path in pages else 404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)

        fixture = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        port = fixture.server_address[1]
        fixture_thread = threading.Thread(target=fixture.serve_forever, daemon=True)
        fixture_thread.start()
        self.addCleanup(fixture.server_close)
        self.addCleanup(fixture.shutdown)

        backend = CDPBoardBackend()
        hub = BoardHub(backend=backend)
        try:
            results = hub.run_slots_parallel(
                "browse",
                [
                    {"slot": 1, "url": f"http://127.0.0.1:{port}/p1", "focus_text": "ALPHA-101", "wait_s": 0.2},
                    {"slot": 2, "url": f"http://127.0.0.1:{port}/p2", "focus_text": "TWO-READY", "wait_s": 0.2},
                    {"slot": 3, "url": f"http://127.0.0.1:{port}/p3", "focus_text": "THREE-READY", "wait_s": 0.2},
                ],
            )
            self.assertEqual([r["ok"] for r in results], [True, True, True], results)
            self.assertIn("ALPHA-101", results[0]["matched_text"])
            self.assertIn("TWO-READY", results[1]["matched_text"])
            self.assertIn("THREE-READY", results[2]["matched_text"])

            snap = hub.snapshot()
            self.assertEqual(snap["slots"][3]["mode"], "standby")
            self.assertEqual(snap["slots"][4]["mode"], "standby")
            for sid in (1, 2, 3):
                frame = hub.get_frame(sid)
                self.assertIsNotNone(frame)
                assert frame is not None
                self.assertEqual(frame[:2], b"\xff\xd8")
                self.assertGreater(len(frame), 2000)
                hl = snap["slots"][sid - 1]["highlight"]
                self.assertIsNotNone(hl)
                for k in ("x", "y", "w", "h"):
                    self.assertGreaterEqual(hl[k], 0.0)
                    self.assertLessEqual(hl[k], 1.0)

            seq_before = snap["slots"][0]["frame_seq"]
            focused = hub.focus_slot(1, {"focus_text": "BETA-202", "thought_line": "BETA-202確認"})
            self.assertIn("BETA-202", focused["matched_text"])
            self.assertGreater(focused["frame_seq"], seq_before)
            self.assertIsNotNone(focused["highlight"])
        finally:
            proc = backend._driver._proc
            hub.shutdown()
            if proc is not None:
                self.assertIsNotNone(proc.poll(), "Chromium child process was not terminated on shutdown")

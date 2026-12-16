"""Tests for Multi-Tab Concurrent Background CDP Operation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import socket
import struct
import threading
import time
import unittest
from typing import Any

from PIL import Image

from skygravity.drivers.cdp_bridge import (
    _CDP_ROLE_MAP,
    _DOM_EXTRACT_JS,
    CDPBrowserBridge,
    _CDPWebSocketConnection,
)
from skygravity.drivers.mock import MockOSDriver
from skygravity.runtime import SkyGravityMCPServer, SkyGravityOrchestrator


def _ws_read_frame(conn: socket.socket, rx: bytearray) -> tuple[int, bytes]:
    def recv_exact(n: int) -> bytes:
        while len(rx) < n:
            chunk = conn.recv(4096)
            if not chunk:
                raise ConnectionError("EOF")
            rx.extend(chunk)
        out = bytes(rx[:n])
        del rx[:n]
        return out

    b0, b1 = recv_exact(2)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(8))[0]
    mask = recv_exact(4) if masked else b""
    payload = recv_exact(length) if length else b""
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _ws_send_server_frame(conn: socket.socket, opcode: int, payload: bytes) -> None:
    n = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    conn.sendall(bytes(header) + payload)


def _make_jpeg_b64(w: int = 320, h: int = 200, color: tuple[int, int, int] = (32, 64, 128)) -> str:
    from PIL import ImageDraw

    img = Image.new("RGB", (w, h), color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, w // 2, h - 20], fill=(240, 220, 180))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=75)
    return base64.b64encode(buf.getvalue()).decode("ascii")


class _MultiTabLoopbackWSServer:
    """Concurrent multi-connection RFC 6455 loopback server simulating multi-tab Chrome CDP."""

    def __init__(self, *, eval_delay_s: float = 0.0) -> None:
        self.eval_delay_s = float(eval_delay_s)
        self.accept_count = 0
        self.accepts_by_path: dict[str, int] = {}
        self.calls_by_path: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        self.tab_state: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(32)
        self._srv.settimeout(0.2)
        self.port = self._srv.getsockname()[1]
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._worker_threads: list[threading.Thread] = []
        self._conns: list[socket.socket] = []

    def start(self) -> None:
        self._accept_thread.start()

    def stop(self) -> None:
        self._stop.set()
        for c in list(self._conns):
            try:
                c.close()
            except Exception:
                pass
        try:
            self._srv.close()
        except Exception:
            pass
        self._accept_thread.join(timeout=2.0)
        for t in list(self._worker_threads):
            t.join(timeout=1.0)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self.accept_count += 1
                self._conns.append(conn)
            t = threading.Thread(target=self._handle_conn, args=(conn,), daemon=True)
            with self._lock:
                self._worker_threads.append(t)
            t.start()

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(2.0)
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            hdr_bytes, leftover = buf.split(b"\r\n\r\n", 1)
            lines = hdr_bytes.decode("latin1").splitlines()
            req_line = lines[0] if lines else ""
            path = req_line.split(" ")[1] if len(req_line.split(" ")) >= 2 else "/"
            with self._lock:
                self.accepts_by_path[path] = self.accepts_by_path.get(path, 0) + 1

            key = ""
            for line in lines:
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
            accept = base64.b64encode(
                hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )

            rx = bytearray(leftover)
            while not self._stop.is_set():
                try:
                    opcode, payload = _ws_read_frame(conn, rx)
                except (ConnectionError, OSError, TimeoutError):
                    break
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    _ws_send_server_frame(conn, 0xA, payload)
                    continue
                if opcode != 0x1:
                    continue

                req = json.loads(payload.decode("utf-8"))
                req_id = int(req["id"])
                method = str(req.get("method") or "")
                params = req.get("params") or {}
                with self._lock:
                    self.calls_by_path.setdefault(path, []).append((method, params))

                reply_obj: dict[str, Any]
                if method == "Target.createTarget":
                    new_id = f"bg_tab_{len(self.tab_state) + 1}"
                    url = str(params.get("url") or "about:blank")
                    with self._lock:
                        self.tab_state[new_id] = {
                            "id": new_id,
                            "title": f"Background {new_id}",
                            "url": url,
                            "input_value": "",
                            "saved": 0,
                        }
                    reply_obj = {"id": req_id, "result": {"targetId": new_id}}
                elif method == "Page.captureScreenshot":
                    reply_obj = {"id": req_id, "result": {"data": _make_jpeg_b64()}}
                elif method == "Page.navigate":
                    tab_id = path.rsplit("/", 1)[-1]
                    with self._lock:
                        st = self.tab_state.setdefault(tab_id, {"id": tab_id, "title": tab_id, "url": "", "input_value": "", "saved": 0})
                        st["url"] = str(params.get("url") or "")
                    reply_obj = {"id": req_id, "result": {"frameId": f"frame_{tab_id}"}}
                elif method == "Runtime.evaluate":
                    if self.eval_delay_s > 0.0:
                        time.sleep(self.eval_delay_s)
                    expr = str(params.get("expression") or "")
                    tab_id = path.rsplit("/", 1)[-1]
                    if expr == "__TRIGGER_ERROR__":
                        reply_obj = {"id": req_id, "error": {"code": -32000, "message": "boom"}}
                    else:
                        val = self._eval_for_tab(tab_id, expr)
                        reply_obj = {"id": req_id, "result": {"result": {"type": "object", "value": val}}}
                else:
                    reply_obj = {"id": req_id, "result": {}}

                _ws_send_server_frame(conn, 0x1, json.dumps(reply_obj).encode("utf-8"))
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _eval_for_tab(self, tab_id: str, expr: str) -> Any:
        with self._lock:
            st = self.tab_state.setdefault(
                tab_id,
                {
                    "id": tab_id,
                    "title": f"Tab {tab_id}",
                    "url": f"https://example.com/{tab_id}",
                    "input_value": "",
                    "saved": 0,
                },
            )
            if "window.__skyRefSeq" in expr:
                return {
                    "title": st["title"],
                    "url": st["url"],
                    "viewport": [1280, 720],
                    "screen_origin": [0, 0],
                    "nodes": [
                        {
                            "ref": f"sky_1_{tab_id}",
                            "raw_role": "textbox",
                            "label": f"Title {tab_id}",
                            "value": st["input_value"],
                            "editable": True,
                            "enabled": True,
                            "focused": True,
                            "dialog_context": "",
                            "automation_id": f"title_{tab_id}",
                            "rect": [40, 60, 320, 36],
                            "path": "cdp/input[0]",
                        },
                        {
                            "ref": f"sky_2_{tab_id}",
                            "raw_role": "button",
                            "label": "下書き保存",
                            "value": "",
                            "editable": False,
                            "enabled": True,
                            "focused": False,
                            "dialog_context": "",
                            "automation_id": f"save_{tab_id}",
                            "rect": [40, 120, 160, 36],
                            "path": "cdp/button[1]",
                        },
                        {
                            "ref": f"sky_3_{tab_id}",
                            "raw_role": "button",
                            "label": "公開 (Publish)",
                            "value": "",
                            "editable": False,
                            "enabled": True,
                            "focused": False,
                            "dialog_context": "",
                            "automation_id": f"pub_{tab_id}",
                            "rect": [220, 120, 180, 36],
                            "path": "cdp/button[2]",
                        },
                        {
                            "ref": f"sky_4_{tab_id}",
                            "raw_role": "heading",
                            "label": f"Heading {tab_id}",
                            "value": "",
                            "editable": False,
                            "enabled": True,
                            "focused": False,
                            "dialog_context": "",
                            "automation_id": "",
                            "rect": [40, 10, 300, 28],
                            "path": "cdp/h1[3]",
                        },
                    ],
                }
            if 'const verb = "fill";' in expr:
                marker = "const text = "
                if marker in expr:
                    line = next((ln for ln in expr.splitlines() if marker in ln), "")
                    raw_val = line.split(marker, 1)[1].rstrip(";")
                    st["input_value"] = json.loads(raw_val)
                    return {"ok": True, "detail": "cdp_fill"}
            if 'const verb = "click";' in expr:
                if f"save_{tab_id}" in expr or f"sky_2_{tab_id}" in expr:
                    st["saved"] += 1
                    return {"ok": True, "detail": "cdp_click"}
                if f"pub_{tab_id}" in expr or f"sky_3_{tab_id}" in expr:
                    return {"ok": True, "detail": "cdp_click"}
                return {"ok": True, "detail": "cdp_click"}
            if "window.location.assign" in expr:
                return {"ok": True, "detail": "cdp_navigate"}
            return {"ok": True, "tab_id": tab_id, "saved": st["saved"]}


class MultiTabCDPPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_websocket_pool_concurrency_and_socket_reuse(self) -> None:
        srv = _MultiTabLoopbackWSServer(eval_delay_s=0.08)
        srv.start()
        self.addCleanup(srv.stop)

        tab_ids = ["tab1", "tab2", "tab3", "tab4"]
        targets = [
            {
                "id": tid,
                "type": "page",
                "title": f"Tab {tid}",
                "url": f"https://example.com/{tid}",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{srv.port}/devtools/page/{tid}",
            }
            for tid in tab_ids
        ]

        cdp = CDPBrowserBridge(
            endpoint_url="http://127.0.0.1:9222",
            timeout_s=1.0,
            http_get_json=lambda _u, _t: list(targets),
        )
        self.addCleanup(cdp.close)

        # Round 1: 4 concurrent evals (each sleeps 80 ms on server) -> must run in parallel (< 220 ms)
        t0 = time.perf_counter()
        results1 = await asyncio.gather(
            *(
                asyncio.to_thread(
                    cdp._eval_js,
                    f"ws://127.0.0.1:{srv.port}/devtools/page/{tid}",
                    "1+1",
                    2.0,
                )
                for tid in tab_ids
            )
        )
        elapsed_s = time.perf_counter() - t0
        self.assertLess(elapsed_s, 0.22, f"Expected parallel execution (<0.22s), took {elapsed_s:.3f}s")
        self.assertEqual([r["tab_id"] for r in results1], tab_ids)
        self.assertEqual(srv.accept_count, 4)

        # Round 2: reuse persistent per-tab sockets without opening new connections
        results2 = await asyncio.gather(
            *(
                asyncio.to_thread(
                    cdp._eval_js,
                    f"ws://127.0.0.1:{srv.port}/devtools/page/{tid}",
                    "2+2",
                    2.0,
                )
                for tid in tab_ids
            )
        )
        self.assertEqual([r["tab_id"] for r in results2], tab_ids)
        self.assertEqual(srv.accept_count, 4)
        for tid in tab_ids:
            self.assertEqual(srv.accepts_by_path[f"/devtools/page/{tid}"], 1)

        # Generic .call() error unwrapping and Page.captureScreenshot frame decoding
        conn = cdp._get_pooled_conn(f"ws://127.0.0.1:{srv.port}/devtools/page/tab1", timeout=2.0)
        with self.assertRaises(RuntimeError):
            await asyncio.to_thread(conn.evaluate, "__TRIGGER_ERROR__", 2.0)

        frame = await asyncio.to_thread(cdp.capture_tab_frame, "tab1", quality=65)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual((frame.width, frame.height), (320, 200))
        self.assertTrue(frame.jpeg_bytes.startswith(b"\xff\xd8"))
        self.assertNotEqual(frame.dhash, 0)

        cdp.close()
        self.assertEqual(len(cdp._ws_pool), 0)

    def test_pool_eviction_at_max_16_connections(self) -> None:
        srv = _MultiTabLoopbackWSServer()
        srv.start()
        self.addCleanup(srv.stop)

        cdp = CDPBrowserBridge(endpoint_url="http://127.0.0.1:9222", timeout_s=1.0)
        self.addCleanup(cdp.close)

        for idx in range(18):
            ws_url = f"ws://127.0.0.1:{srv.port}/devtools/page/p{idx}"
            res = cdp._eval_js(ws_url, "1+1", 2.0)
            self.assertEqual(res["tab_id"], f"p{idx}")

        self.assertEqual(len(cdp._ws_pool), 16)
        self.assertNotIn(f"ws://127.0.0.1:{srv.port}/devtools/page/p0", cdp._ws_pool)
        self.assertNotIn(f"ws://127.0.0.1:{srv.port}/devtools/page/p1", cdp._ws_pool)
        self.assertIn(f"ws://127.0.0.1:{srv.port}/devtools/page/p17", cdp._ws_pool)


class OrchestratorTabIsolationAndMCPSafetyTests(unittest.IsolatedAsyncioTestCase):
    def _make_harness(
        self,
        *,
        eval_delay_s: float = 0.0,
    ) -> tuple[_MultiTabLoopbackWSServer, MockOSDriver, CDPBrowserBridge, SkyGravityOrchestrator, SkyGravityMCPServer, list[dict[str, Any]]]:
        srv = _MultiTabLoopbackWSServer(eval_delay_s=eval_delay_s)
        srv.start()
        self.addCleanup(srv.stop)

        tabs_store: list[dict[str, Any]] = [
            {
                "id": f"tab{i}",
                "type": "page",
                "title": f"Tab tab{i}",
                "url": f"https://example.com/tab{i}",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{srv.port}/devtools/page/tab{i}",
            }
            for i in range(1, 5)
        ]

        def fake_http_get(url: str, _timeout: float) -> Any:
            if url.endswith("/json/version"):
                return {"webSocketDebuggerUrl": f"ws://127.0.0.1:{srv.port}/devtools/browser"}
            if url.endswith("/json/list"):
                return list(tabs_store)
            if "/json/close/" in url:
                tid = url.rsplit("/", 1)[-1]
                tabs_store[:] = [t for t in tabs_store if t["id"] != tid]
                with srv._lock:
                    srv.tab_state.pop(tid, None)
                return {"text": "Target is closing"}
            return {}

        def fake_http_req(url: str, method: str, _timeout: float) -> Any:
            if "/json/new?" in url:
                target_url = url.split("/json/new?", 1)[1]
                new_id = f"tab{len(tabs_store) + 1}"
                entry = {
                    "id": new_id,
                    "type": "page",
                    "title": f"Tab {new_id}",
                    "url": target_url,
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{srv.port}/devtools/page/{new_id}",
                }
                tabs_store.append(entry)
                return entry
            return fake_http_get(url, _timeout)

        # Pre-seed server tab_state for tabs 1..4
        for i in range(1, 5):
            tid = f"tab{i}"
            srv.tab_state[tid] = {
                "id": tid,
                "title": f"Tab {tid}",
                "url": f"https://example.com/{tid}",
                "input_value": "",
                "saved": 0,
            }

        # Note: when Target.createTarget creates bg_tab_*, sync it into tabs_store via wrapper
        orig_http_get = fake_http_get

        def synced_http_get(url: str, timeout: float) -> Any:
            if url.endswith("/json/list"):
                known_ids = {t["id"] for t in tabs_store}
                for tid, st in list(srv.tab_state.items()):
                    if tid not in known_ids:
                        tabs_store.append(
                            {
                                "id": tid,
                                "type": "page",
                                "title": st["title"],
                                "url": st["url"],
                                "webSocketDebuggerUrl": f"ws://127.0.0.1:{srv.port}/devtools/page/{tid}",
                            }
                        )
                return list(tabs_store)
            return orig_http_get(url, timeout)

        cdp = CDPBrowserBridge(
            endpoint_url="http://127.0.0.1:9222",
            timeout_s=1.0,
            http_get_json=synced_http_get,
            http_request_json=fake_http_req,
        )
        self.addCleanup(cdp.close)

        class TrackingMockDriver(MockOSDriver):
            def __init__(self) -> None:
                super().__init__()
                self.capture_calls = 0
                self.active_window_calls = 0

            def capture_frame(self, region=None, exclude_apps=()):
                self.capture_calls += 1
                return super().capture_frame(region=region, exclude_apps=exclude_apps)

            def get_active_window(self):
                self.active_window_calls += 1
                return super().get_active_window()

        drv = TrackingMockDriver()
        drv._cdp = cdp  # type: ignore[attr-defined]
        orch = SkyGravityOrchestrator(driver=drv, confirm_responder=None)
        mcp = SkyGravityMCPServer(orch)
        return srv, drv, cdp, orch, mcp, tabs_store

    async def test_per_tab_scene_graph_isolation_and_no_foreground_touch(self) -> None:
        _, drv, _, orch, mcp, _ = self._make_harness()

        obs1, obs2 = await asyncio.gather(
            orch.observe_tab("tab1"),
            orch.observe_tab("tab2"),
        )
        o1, _ = obs1
        o2, _ = obs2

        # Foreground OS SceneGraph & OS capture/active_window remain completely untouched
        self.assertEqual(orch.scene_graph.rev, 0)
        self.assertEqual(len(orch.scene_graph.nodes), 0)
        self.assertEqual(drv.capture_calls, 0)
        self.assertEqual(drv.active_window_calls, 0)

        ids1 = {n["id"] for n in o1.nodes}
        ids2 = {n["id"] for n in o2.nodes}
        self.assertTrue(ids1)
        self.assertTrue(ids2)
        self.assertTrue(ids1.isdisjoint(ids2), "Per-tab #e_... node IDs must not collide")

        # MCP sky_observe(tab_id=..., interactive_only=True) & sky_act(tab_id=...) & sky_diff(tab_id=...)
        res_obs = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"tab_id": "tab1", "interactive_only": True},
            }
        )
        self.assertFalse(res_obs["isError"])
        sc_obs = res_obs["structuredContent"]
        self.assertEqual(sc_obs["tab_id"], "tab1")
        self.assertLess(sc_obs["returned_node_count"], sc_obs["total_node_count"])

        rev1 = sc_obs["scene_revision"]
        res_act = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "tab_id": "tab1",
                    "scene_revision": rev1,
                    "lines": ['fill @"Title tab1" "Tab1 Draft"', 'click @"下書き保存"'],
                },
            }
        )
        self.assertFalse(res_act["isError"], res_act)
        sc_act = res_act["structuredContent"]
        self.assertEqual(sc_act["tab_id"], "tab1")
        self.assertTrue(all(o["tier_used"] == "tier0_5_cdp" for o in sc_act["outcomes"]))
        self.assertEqual(orch.get_tab_session("tab2").scene_graph.rev, 1)
        self.assertEqual(orch.scene_graph.rev, 0)

        res_diff = await mcp._handle_tool_call(
            {
                "name": "sky_diff",
                "arguments": {"tab_id": "tab1", "since_rev": rev1},
            }
        )
        self.assertFalse(res_diff["isError"])
        self.assertEqual(res_diff["structuredContent"]["tab_id"], "tab1")
        self.assertGreaterEqual(res_diff["structuredContent"]["count"], 1)

        # Stale scene revision rejection on tab1
        stale_out = await orch.execute_tab_lines("tab1", ['click @"下書き保存"'], scene_revision=999)
        self.assertFalse(stale_out[0].ok)
        self.assertEqual(stale_out[0].status, "stale_scene")

    async def test_mcp_sky_tabs_lifecycle_and_parallel_safety_gate(self) -> None:
        srv, drv, _, orch, mcp, tabs_store = self._make_harness(eval_delay_s=0.05)

        # 1. list
        list_res = await mcp._handle_tool_call({"name": "sky_tabs", "arguments": {"action": "list"}})
        self.assertFalse(list_res["isError"])
        self.assertEqual(list_res["structuredContent"]["count"], 4)
        self.assertNotIn("ws_url", json.dumps(list_res["structuredContent"]))

        # 2. open background tab (Strategy 1: Target.createTarget with background=True)
        open_res = await mcp._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {"action": "open", "url": "https://example.com/bg", "background": True},
            }
        )
        self.assertFalse(open_res["isError"], open_res)
        opened_id = open_res["structuredContent"]["tab"]["tab_id"]
        self.assertTrue(opened_id.startswith("bg_tab_"))
        browser_calls = srv.calls_by_path.get("/devtools/browser", [])
        self.assertTrue(
            any(m == "Target.createTarget" and p.get("background") is True for m, p in browser_calls)
        )

        # 3. SafetyGate blocks javascript: URL on open
        bad_open = await mcp._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {"action": "open", "url": "javascript:alert(1)"},
            }
        )
        self.assertTrue(bad_open["isError"])
        self.assertEqual(bad_open["structuredContent"]["status"], "denied")

        # 4. auto_confirm is forbidden in sky_tabs
        auto_res = await mcp._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {
                    "action": "batch_parallel",
                    "auto_confirm": True,
                    "tasks": [{"tab_id": "tab1", "lines": ['click @"下書き保存"']}],
                },
            }
        )
        self.assertTrue(auto_res["isError"])
        self.assertEqual(auto_res["structuredContent"]["status"], "denied")

        # 5. batch_parallel: 3 safe tabs succeed concurrently while 1 dangerous tab is blocked by SafetyGate
        batch_res = await mcp._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {
                    "action": "batch_parallel",
                    "tasks": [
                        {"tab_id": "tab1", "lines": ['fill @"Title tab1" "Draft 1"', 'click @"下書き保存"']},
                        {"tab_id": "tab2", "lines": ['fill @"Title tab2" "Draft 2"', 'click @"下書き保存"']},
                        {"url": "https://example.com/auto", "lines": ['click @"下書き保存"'], "close_when_done": True},
                        {"tab_id": "tab4", "lines": ['click @"公開 (Publish)"']},
                    ],
                },
            }
        )
        self.assertTrue(batch_res["isError"])  # overall ok=False because tab4 was denied
        sc = batch_res["structuredContent"]
        self.assertEqual(sc["task_count"], 4)
        self.assertEqual(sc["succeeded_count"], 3)
        self.assertEqual(sc["failed_count"], 1)
        self.assertGreater(sc["concurrency_speedup_x"], 1.0)

        self.assertTrue(sc["results"][0]["ok"])
        self.assertTrue(sc["results"][1]["ok"])
        self.assertTrue(sc["results"][2]["ok"])
        self.assertFalse(sc["results"][3]["ok"])
        self.assertEqual(sc["results"][3]["status"], "denied")
        self.assertEqual(srv.tab_state["tab1"]["saved"], 1)
        self.assertEqual(srv.tab_state["tab2"]["saved"], 1)
        # Task 2 had close_when_done=True
        auto_tid = sc["results"][2]["tab_id"]
        self.assertNotIn(auto_tid, [t["id"] for t in tabs_store])

        # 6. javascript: navigate inside batch_parallel is also hard-denied
        js_batch = await mcp._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {
                    "action": "batch_parallel",
                    "tasks": [{"tab_id": "tab3", "lines": ['navigate "javascript:alert(1)"']}],
                },
            }
        )
        self.assertTrue(js_batch["isError"])
        self.assertEqual(js_batch["structuredContent"]["results"][0]["status"], "denied")

        # 7. close opened tab
        close_res = await mcp._handle_tool_call(
            {"name": "sky_tabs", "arguments": {"action": "close", "tab_id": opened_id}}
        )
        self.assertFalse(close_res["isError"])
        self.assertTrue(close_res["structuredContent"]["ok"])
        self.assertNotIn(opened_id, orch._tab_sessions)

        # Foreground OS driver remained untouched throughout
        self.assertEqual(drv.capture_calls, 0)
        self.assertEqual(drv.active_window_calls, 0)

    async def test_open_tab_fallback_put_to_get_resolve_prefix_and_navigate_tab(self) -> None:
        methods_seen: list[tuple[str, str]] = []
        pages = [
            {
                "id": "abcdef123456",
                "type": "page",
                "title": "Alpha",
                "url": "https://example.com/a",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/abcdef123456",
            }
        ]

        def fake_http_get(url: str, _t: float) -> Any:
            if url.endswith("/json/version"):
                return {}
            if url.endswith("/json/list"):
                return list(pages)
            return {}

        def fake_http_req(url: str, method: str, _t: float) -> Any:
            methods_seen.append((method, url))
            if method == "PUT":
                raise RuntimeError("HTTP 405 Method Not Allowed")
            new_entry = {
                "id": "998877665544",
                "type": "page",
                "title": "New Tab",
                "url": "https://example.com/new",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/998877665544",
            }
            pages.append(new_entry)
            return new_entry

        ws_eval_calls: list[tuple[str, str]] = []

        def fake_ws_eval(ws_url: str, expr: str, _t: float) -> Any:
            ws_eval_calls.append((ws_url, expr))
            return {"ok": True, "detail": "cdp_navigate"}

        cdp = CDPBrowserBridge(
            endpoint_url="http://127.0.0.1:9222",
            http_get_json=fake_http_get,
            http_request_json=fake_http_req,
            ws_eval=fake_ws_eval,
        )

        # Prefix resolution (>= 6 chars)
        hit = cdp.resolve_tab("abcdef")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit["id"], "abcdef123456")
        self.assertIsNone(cdp.resolve_tab("abc"))  # < 6 chars must not prefix-match

        # Strategy 2 PUT -> GET fallback
        opened = cdp.open_tab("https://example.com/new?x=1", background=True)
        self.assertEqual(opened["tab_id"], "998877665544")
        self.assertEqual(opened["url"], "https://example.com/new")
        self.assertEqual([m for m, _ in methods_seen], ["PUT", "GET"])

        # Direct non-HTTP(S) URL check on open_tab
        with self.assertRaises(ValueError):
            cdp.open_tab("file:///etc/passwd")

        # navigate_tab routes to the specific tab's ws_url
        ok_nav, msg_nav = cdp.navigate_tab("998877", "https://example.com/dest")
        self.assertTrue(ok_nav, msg_nav)
        self.assertEqual(ws_eval_calls[-1][0], "ws://127.0.0.1:9222/devtools/page/998877665544")
        self.assertIn("https://example.com/dest", ws_eval_calls[-1][1])

    def test_status_alert_region_and_live_region_dom_extraction(self) -> None:
        for role_name in ("status", "alert", "region"):
            self.assertEqual(_CDP_ROLE_MAP.get(role_name), "static")
            self.assertIn(f'[role="{role_name}"]', _DOM_EXTRACT_JS)
        self.assertIn("[aria-live]", _DOM_EXTRACT_JS)
        self.assertIn("['region', 'status', 'alert', 'dialog', 'article'].includes(rawRole)", _DOM_EXTRACT_JS)

        raw_items = [
            {
                "ref": "sky_1_div",
                "raw_role": "status",
                "label": "Save status",
                "value": "Draft saved at 16:40",
                "editable": False,
                "enabled": True,
                "focused": False,
                "dialog_context": "",
                "automation_id": "save_status",
                "rect": [20, 20, 240, 28],
                "path": "cdp/div[0]",
            },
            {
                "ref": "sky_2_div",
                "raw_role": "alert",
                "label": "Error banner",
                "value": "Network retry scheduled",
                "editable": False,
                "enabled": True,
                "focused": False,
                "dialog_context": "",
                "automation_id": "err_alert",
                "rect": [20, 60, 320, 32],
                "path": "cdp/div[1]",
            },
            {
                "ref": "sky_3_section",
                "raw_role": "region",
                "label": "Summary panel",
                "value": "4 tabs synced",
                "editable": False,
                "enabled": True,
                "focused": False,
                "dialog_context": "",
                "automation_id": "summary_region",
                "rect": [20, 110, 400, 80],
                "path": "cdp/section[2]",
            },
        ]
        nodes = CDPBrowserBridge._build_raw_ax_nodes(
            raw_items,
            max_nodes=50,
            origin_x=0,
            origin_y=0,
            win_id="cdp_tab:tab1",
            pid=0,
            page_title="Status Demo",
            win_title="Status Demo",
            app_name="chromium",
            ws_url="ws://127.0.0.1:9222/devtools/page/tab1",
            page_url="https://example.com/status",
        )
        self.assertEqual(len(nodes), 3)
        self.assertEqual([n.role for n in nodes], ["static", "static", "static"])
        self.assertEqual([n.raw_role for n in nodes], ["cdp:status", "cdp:alert", "cdp:region"])
        self.assertEqual(nodes[0].label, "Save status")
        self.assertEqual(nodes[0].value, "Draft saved at 16:40")
        self.assertEqual(nodes[1].value, "Network retry scheduled")
        self.assertEqual(nodes[2].value, "4 tabs synced")


if __name__ == "__main__":
    unittest.main()

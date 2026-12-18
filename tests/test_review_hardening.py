"""Regression tests for code-review hardening fixes (1-5)."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import http.client
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from skygravity.core.contracts import BBoxPx, Command, SceneNode
from skygravity.drivers import linux_omarchy as linux_mod
from skygravity.drivers import overlay as overlay_mod
from skygravity.drivers import macos as macos_mod
from skygravity.drivers.cdp_bridge import (
    _DOM_EXTRACT_JS,
    CDPBrowserBridge,
    CDPNodeHandle,
    _CDPWebSocketConnection,
    _sync_cdp_ws_eval,
)
from skygravity.drivers.linux_omarchy import LinuxOmarchyDriver
from skygravity.drivers.macos import MacOSDriver
from skygravity.drivers.mock import MockOSDriver
from skygravity.drivers.overlay import AppKitOverlayBackend, OverlayAnnotation, Win32OverlayBackend
from skygravity.drivers.windows import WindowsDriver
from skygravity.runtime import SkyGravityMCPServer, SkyGravityOrchestrator
from skygravity.runtime.mcp_server import validate_save_image_path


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


class _LoopbackWSServer:
    """Minimal RFC 6455 loopback server for testing Ping/Pong, persistent reuse, and reconnect."""

    def __init__(self, *, send_ping_before_reply: bool = False, drop_after_first_eval: bool = False) -> None:
        self.send_ping_before_reply = send_ping_before_reply
        self.drop_after_first_eval = drop_after_first_eval
        self.accept_count = 0
        self.received_pings_pongs: list[tuple[int, bytes]] = []
        self.received_req_ids: list[int] = []
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(8)
        self._srv.settimeout(0.2)
        self.port = self._srv.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._conns: list[socket.socket] = []

    def start(self) -> None:
        self._thread.start()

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
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self.accept_count += 1
            self._conns.append(conn)
            self._handle_conn(conn, conn_index=self.accept_count)

    def _handle_conn(self, conn: socket.socket, *, conn_index: int) -> None:
        conn.settimeout(1.5)
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            hdr_bytes, leftover = buf.split(b"\r\n\r\n", 1)
            key = ""
            for line in hdr_bytes.decode("latin1").splitlines():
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
            eval_on_conn = 0
            while not self._stop.is_set():
                try:
                    opcode, payload = _ws_read_frame(conn, rx)
                except (ConnectionError, OSError, TimeoutError):
                    break
                if opcode == 0x8:
                    break
                if opcode == 0xA:
                    self.received_pings_pongs.append((opcode, payload))
                    continue
                if opcode != 0x1:
                    continue
                req = json.loads(payload.decode("utf-8"))
                req_id = int(req["id"])
                self.received_req_ids.append(req_id)
                eval_on_conn += 1

                if self.send_ping_before_reply and eval_on_conn == 1:
                    _ws_send_server_frame(conn, 0x9, b"hb-1")
                    pong_op, pong_payload = _ws_read_frame(conn, rx)
                    self.received_pings_pongs.append((pong_op, pong_payload))

                reply = json.dumps(
                    {
                        "id": req_id,
                        "result": {
                            "result": {
                                "type": "object",
                                "value": {"ok": True, "conn": conn_index, "req_id": req_id},
                            }
                        },
                    }
                ).encode("utf-8")
                _ws_send_server_frame(conn, 0x1, reply)

                if self.drop_after_first_eval and conn_index == 1 and eval_on_conn == 1:
                    break
        finally:
            try:
                conn.close()
            except Exception:
                pass


class MCPObservePathHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_sensitive_traversal_and_extensions_without_touching_disk(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver)
        mcp = SkyGravityMCPServer(orch)

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bashrc_path = Path.home() / ".bashrc"
            bashrc_existed = bashrc_path.exists()
            bashrc_before = bashrc_path.read_bytes() if bashrc_existed else None

            bad_paths = [
                "~/.bashrc",
                "../../etc/passwd.jpg",
                "/tmp/evil.sh",
                "~/.config/hypr/hyprland.lua",
                "~/.config/hypr/sneaky.jpg",
                str(td_path),  # existing directory
                "",
            ]
            for raw in bad_paths:
                res = await mcp._handle_tool_call(
                    {
                        "name": "sky_observe",
                        "arguments": {"include_image": False, "save_image_path": raw},
                    }
                )
                self.assertTrue(res["isError"], f"Expected rejection for {raw!r}: {res}")
                self.assertEqual(res["structuredContent"]["status"], "denied")
                self.assertFalse(res["structuredContent"]["ok"])

            if bashrc_existed:
                self.assertEqual(bashrc_path.read_bytes(), bashrc_before)
            else:
                self.assertFalse(bashrc_path.exists())

            # Launching MCP with cwd == HOME must not allow writing directly into arbitrary $HOME paths
            with mock.patch("pathlib.Path.cwd", return_value=Path.home()):
                with self.assertRaises(ValueError):
                    validate_save_image_path(str(Path.home() / "arbitrary.jpg"), env={})

    async def test_rejects_symlink_without_touching_target(self) -> None:
        orch = SkyGravityOrchestrator(driver=MockOSDriver())
        self.addCleanup(orch.close)
        mcp = SkyGravityMCPServer(orch)
        with tempfile.TemporaryDirectory() as td:
            real_target = Path(td) / "real.txt"
            real_target.write_text("original", encoding="utf-8")
            symlink_target = Path(td) / "link.jpg"
            try:
                symlink_target.symlink_to(real_target)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("This Windows account cannot create symlinks (WinError 1314)")
                raise
            res = await mcp._handle_tool_call(
                {
                    "name": "sky_observe",
                    "arguments": {"include_image": False, "save_image_path": str(symlink_target)},
                }
            )
            self.assertTrue(res["isError"], res)
            self.assertEqual(res["structuredContent"]["status"], "denied")
            self.assertFalse(res["structuredContent"]["ok"])
            self.assertEqual(real_target.read_text(encoding="utf-8"), "original")

    async def test_allows_jpg_and_png_in_tempdir_and_capture_dir(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver)
        mcp = SkyGravityMCPServer(orch)

        with tempfile.TemporaryDirectory() as td:
            jpg_path = Path(td) / "shot.jpg"
            png_path = Path(td) / "shot.png"

            res_jpg = await mcp._handle_tool_call(
                {
                    "name": "sky_observe",
                    "arguments": {"save_image_path": str(jpg_path)},
                }
            )
            self.assertFalse(res_jpg["isError"], res_jpg)
            self.assertTrue(jpg_path.is_file())
            self.assertTrue(jpg_path.read_bytes().startswith(b"\xff\xd8"))

            res_png = await mcp._handle_tool_call(
                {
                    "name": "sky_observe",
                    "arguments": {"save_image_path": str(png_path)},
                }
            )
            self.assertFalse(res_png["isError"], res_png)
            self.assertTrue(png_path.is_file())
            self.assertTrue(png_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            with Image.open(png_path) as im:
                self.assertEqual(im.format, "PNG")

        with tempfile.TemporaryDirectory() as custom_dir:
            custom_out = Path(custom_dir) / "nested" / "capture.png"
            validated = validate_save_image_path(
                str(custom_out), env={"SKYGRAVITY_CAPTURE_DIR": custom_dir}
            )
            self.assertEqual(validated, custom_out)


class CDPBridgeHardeningTests(unittest.TestCase):
    def test_dom_extract_uses_monotonic_seq_and_act_node_uses_css_escape(self) -> None:
        self.assertIn("usedRefs", _DOM_EXTRACT_JS)
        self.assertIn("window.__skyRefSeq", _DOM_EXTRACT_JS)
        self.assertIn("!ref || usedRefs.has(ref)", _DOM_EXTRACT_JS)
        self.assertNotIn("'sky_' + nodes.length", _DOM_EXTRACT_JS)

        captured_exprs: list[str] = []

        def fake_ws(ws_url: str, expr: str, timeout: float) -> object:
            captured_exprs.append(expr)
            return {"ok": True, "detail": "cdp_click"}

        cdp = CDPBrowserBridge(ws_eval=fake_ws)
        node = SceneNode(
            id="e_1",
            role="button",
            label="Test",
            norm_box=(0, 0, 100, 100),
            bbox_px=BBoxPx(10, 10, 80, 30),
            native_handle=CDPNodeHandle(
                ws_url="ws://127.0.0.1:9222/devtools/page/1",
                ref='sky_1_button"bad\\ref',
                automation_id='a\\b"c',
                raw_role="button",
            ),
        )
        ok, detail = cdp.act_node(node, Command(verb="click", target_id="e_1"))
        self.assertTrue(ok, detail)
        expr = captured_exprs[-1]
        self.assertIn("CSS.escape", expr)
        self.assertIn("cssEsc(ref)", expr)
        self.assertIn("cssEsc(aid)", expr)
        self.assertIn(r'const aid = "a\\b\"c";', expr)

    def test_ws_ping_pong_persistent_reuse_and_reconnect(self) -> None:
        srv = _LoopbackWSServer(send_ping_before_reply=True, drop_after_first_eval=False)
        srv.start()
        self.addCleanup(srv.stop)
        ws_url = f"ws://127.0.0.1:{srv.port}/devtools/page/1"

        # 1. Standalone one-shot eval handles Ping -> masked Pong
        res_once = _sync_cdp_ws_eval(ws_url, "1+1", timeout=1.5)
        self.assertEqual(res_once["ok"], True)
        self.assertEqual(srv.received_pings_pongs, [(0xA, b"hb-1")])
        self.assertEqual(srv.accept_count, 1)

        # 2. Persistent CDPBrowserBridge reuses a single TCP connection across consecutive calls
        srv.received_pings_pongs.clear()
        srv.received_req_ids.clear()
        before_accepts = srv.accept_count
        cdp = CDPBrowserBridge(
            endpoint_url="http://127.0.0.1:9222",
            http_get_json=lambda _u, _t: [
                {"id": "1", "type": "page", "title": "Tab", "url": "https://example.com", "webSocketDebuggerUrl": ws_url}
            ],
        )
        self.addCleanup(cdp.close)
        node = SceneNode(
            id="e_1",
            role="button",
            label="OK",
            norm_box=(0, 0, 50, 50),
            bbox_px=BBoxPx(0, 0, 50, 50),
            native_handle=CDPNodeHandle(ws_url=ws_url, ref="sky_1_button"),
        )
        ok1, _ = cdp.act_node(node, Command(verb="click", target_id="e_1"))
        ok2, _ = cdp.act_node(node, Command(verb="scroll", dx=0, dy=-1))
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(srv.accept_count - before_accepts, 1)
        self.assertEqual(srv.received_req_ids, [1, 2])
        self.assertEqual(srv.received_pings_pongs, [(0xA, b"hb-1")])
        cdp.close()

        # 3. Automatic reconnect when server drops the persistent socket between calls
        srv_drop = _LoopbackWSServer(send_ping_before_reply=False, drop_after_first_eval=True)
        srv_drop.start()
        self.addCleanup(srv_drop.stop)
        ws_drop = f"ws://127.0.0.1:{srv_drop.port}/devtools/page/2"
        cdp2 = CDPBrowserBridge(endpoint_url="http://127.0.0.1:9222")
        self.addCleanup(cdp2.close)
        node2 = SceneNode(
            id="e_2",
            role="button",
            label="OK",
            norm_box=(0, 0, 50, 50),
            bbox_px=BBoxPx(0, 0, 50, 50),
            native_handle=CDPNodeHandle(ws_url=ws_drop, ref="sky_2_button"),
        )
        ok_a, _ = cdp2.act_node(node2, Command(verb="click", target_id="e_2"))
        ok_b, _ = cdp2.act_node(node2, Command(verb="click", target_id="e_2"))
        self.assertTrue(ok_a)
        self.assertTrue(ok_b)
        self.assertEqual(srv_drop.accept_count, 2)
        cdp2.close()

    def test_probe_target_cache_ttl_and_wss_tls_wrapping(self) -> None:
        http_calls = 0

        def fake_http(url: str, timeout: float) -> list[dict[str, object]]:
            nonlocal http_calls
            http_calls += 1
            return [
                {
                    "id": f"p{http_calls}",
                    "type": "page",
                    "title": "Demo",
                    "url": "https://example.com",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1",
                }
            ]

        now_val = [100.0]
        with mock.patch("skygravity.drivers.cdp_bridge.time.monotonic", side_effect=lambda: now_val[0]):
            cdp = CDPBrowserBridge(
                endpoint_url="http://127.0.0.1:9222",
                target_cache_ttl_s=1.0,
                http_get_json=fake_http,
            )
            ok1, _, pages1 = cdp.probe()
            self.assertTrue(ok1)
            self.assertEqual(len(pages1), 1)
            self.assertEqual(http_calls, 1)

            # Within TTL -> served from cache without hitting /json/list
            now_val[0] = 100.5
            ok2, _, pages2 = cdp.probe()
            self.assertTrue(ok2)
            self.assertEqual(http_calls, 1)
            self.assertEqual(pages2[0]["id"], "p1")

            # force=True bypasses TTL cache
            ok3, _, pages3 = cdp.probe(force=True)
            self.assertTrue(ok3)
            self.assertEqual(http_calls, 2)
            self.assertEqual(pages3[0]["id"], "p2")

            # Past TTL -> refreshes automatically
            now_val[0] = 102.0
            ok4, _, pages4 = cdp.probe()
            self.assertTrue(ok4)
            self.assertEqual(http_calls, 3)
            self.assertEqual(pages4[0]["id"], "p3")

        # Verify wss:// wraps socket with SSLContext and still blocks non-loopback
        with self.assertRaises(ValueError):
            _CDPWebSocketConnection("wss://evil.example.com:9222/devtools/page/1")

        ws_key_holder: dict[str, str] = {}

        class FakeTLSSock:
            def __init__(self) -> None:
                self._rx_buf = bytearray()
                self.closed = False

            def settimeout(self, _t: float) -> None:
                pass

            def sendall(self, data: bytes) -> None:
                text = data.decode("latin1", errors="ignore")
                if "Sec-WebSocket-Key:" in text:
                    for line in text.splitlines():
                        if line.lower().startswith("sec-websocket-key:"):
                            ws_key_holder["key"] = line.split(":", 1)[1].strip()
                    accept = base64.b64encode(
                        hashlib.sha1(
                            (ws_key_holder["key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
                        ).digest()
                    ).decode("ascii")
                    self._rx_buf.extend(
                        (
                            "HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                        ).encode("ascii")
                    )
                else:
                    reply = json.dumps({"id": 1, "result": {"result": {"value": "tls-ok"}}}).encode("utf-8")
                    self._rx_buf.extend(bytes([0x81, len(reply)]) + reply)

            def recv(self, n: int) -> bytes:
                out = bytes(self._rx_buf[:n])
                del self._rx_buf[:n]
                return out

            def close(self) -> None:
                self.closed = True

        fake_raw = mock.MagicMock()
        fake_tls = FakeTLSSock()
        fake_ctx = mock.MagicMock()
        fake_ctx.wrap_socket.return_value = fake_tls

        with mock.patch("socket.create_connection", return_value=fake_raw), mock.patch(
            "ssl.create_default_context", return_value=fake_ctx
        ):
            val = _sync_cdp_ws_eval("wss://localhost:9443/devtools/page/1", "1+1")
        self.assertEqual(val, "tls-ok")
        fake_ctx.wrap_socket.assert_called_once_with(fake_raw, server_hostname="localhost")


class OverlayNativeRenderingTests(unittest.TestCase):
    def test_appkit_overlay_backend_view_caching_flipped_and_draw_rect(self) -> None:
        drawn_ops: list[tuple[str, object]] = []

        class FakeColor:
            def __init__(self, rgba: tuple[float, float, float, float]) -> None:
                self.rgba = rgba

            def set(self) -> None:
                drawn_ops.append(("color_set", self.rgba))

            def setStroke(self) -> None:
                drawn_ops.append(("color_stroke", self.rgba))

            def setFill(self) -> None:
                drawn_ops.append(("color_fill", self.rgba))

        class FakeNSColor:
            @staticmethod
            def clearColor() -> FakeColor:
                return FakeColor((0.0, 0.0, 0.0, 0.0))

            @staticmethod
            def colorWithCalibratedRed_green_blue_alpha_(r: float, g: float, b: float, a: float) -> FakeColor:
                return FakeColor((r, g, b, a))

        class FakeBezierPath:
            def __init__(self, kind: str, rect: object = None) -> None:
                self.kind = kind
                self.rect = rect
                self.line_width = 1.0
                self.points: list[tuple[float, float]] = []

            @classmethod
            def bezierPath(cls) -> "FakeBezierPath":
                return cls("path")

            @classmethod
            def bezierPathWithOvalInRect_(cls, rect: object) -> "FakeBezierPath":
                return cls("oval", rect)

            @classmethod
            def bezierPathWithRect_(cls, rect: object) -> "FakeBezierPath":
                return cls("rect", rect)

            @classmethod
            def bezierPathWithRoundedRect_xRadius_yRadius_(cls, rect: object, _xr: float, _yr: float) -> "FakeBezierPath":
                return cls("rounded_rect", rect)

            def setLineWidth_(self, w: float) -> None:
                self.line_width = w

            def moveToPoint_(self, pt: tuple[float, float]) -> None:
                self.points.append(("move", pt))

            def lineToPoint_(self, pt: tuple[float, float]) -> None:
                self.points.append(("line", pt))

            def stroke(self) -> None:
                drawn_ops.append(("stroke", (self.kind, self.rect, self.points)))

            def fill(self) -> None:
                drawn_ops.append(("fill", (self.kind, self.rect)))

        class FakeNSString:
            def __init__(self, text: str) -> None:
                self.text = text

            @classmethod
            def stringWithString_(cls, text: str) -> "FakeNSString":
                return cls(text)

            def sizeWithAttributes_(self, _attrs: dict[object, object]) -> SimpleNamespace:
                return SimpleNamespace(width=len(self.text) * 8.0, height=16.0)

            def drawAtPoint_withAttributes_(self, pt: object, attrs: dict[object, object]) -> None:
                drawn_ops.append(("text", (self.text, pt, attrs)))

        class FakeNSView:
            @classmethod
            def alloc(cls) -> "FakeNSView":
                return cls()

            def initWithFrame_(self, frame: object) -> "FakeNSView":
                self.frame = frame
                self.needs_display = False
                return self

            def setNeedsDisplay_(self, flag: bool) -> None:
                self.needs_display = flag

        class FakeNSPanel:
            @classmethod
            def alloc(cls) -> "FakeNSPanel":
                return cls()

            def initWithContentRect_styleMask_backing_defer_(self, *_args: object) -> "FakeNSPanel":
                self._content_view = None
                self.ordered_front = 0
                self.ordered_out = 0
                return self

            def setTitle_(self, _t: str) -> None:
                pass

            def setOpaque_(self, _o: bool) -> None:
                pass

            def setBackgroundColor_(self, _c: object) -> None:
                pass

            def setHasShadow_(self, _s: bool) -> None:
                pass

            def setIgnoresMouseEvents_(self, _i: bool) -> None:
                pass

            def setLevel_(self, _l: int) -> None:
                pass

            def setCollectionBehavior_(self, _b: int) -> None:
                pass

            def setContentView_(self, v: object) -> None:
                self._content_view = v

            def contentView(self) -> object:
                return self._content_view

            def orderFrontRegardless(self) -> None:
                self.ordered_front += 1

            def orderOut_(self, _sender: object) -> None:
                self.ordered_out += 1

            def close(self) -> None:
                pass

        fake_appkit = SimpleNamespace(
            NSScreen=SimpleNamespace(mainScreen=lambda: SimpleNamespace(frame=lambda: ((0.0, 0.0), (1440.0, 900.0)))),
            NSPanel=FakeNSPanel,
            NSView=FakeNSView,
            NSColor=FakeNSColor,
            NSBezierPath=FakeBezierPath,
            NSString=FakeNSString,
            NSFont=SimpleNamespace(boldSystemFontOfSize_=lambda sz: f"bold-{sz}"),
            NSForegroundColorAttributeName="NSColor",
            NSFontAttributeName="NSFont",
            NSRectFill=lambda rect: drawn_ops.append(("ns_rect_fill", rect)),
        )

        with mock.patch.dict(sys.modules, {"AppKit": fake_appkit}):
            be1 = AppKitOverlayBackend()
            be2 = AppKitOverlayBackend()
            self.assertIs(type(be1._view), type(be2._view))
            self.assertTrue(be1._view.isFlipped())

            anns = [
                OverlayAnnotation(kind="circle", x=100, y=200, radius=24, text="Click"),
                OverlayAnnotation(kind="box", x=50, y=60, w=120, h=40),
                OverlayAnnotation(kind="arrow", x=300, y=400),
                OverlayAnnotation(kind="step", x=500, y=250, radius=18, step_num=3, text="Confirm"),
                OverlayAnnotation(kind="label", x=40, y=40, text="Step Label"),
            ]
            be1.render(anns)
            self.assertEqual(len(be1._view._sky_annotations), 5)
            self.assertTrue(be1._view.needs_display)

            be1._view.drawRect_(((0.0, 0.0), (1440.0, 900.0)))
            self.assertIn(("ns_rect_fill", ((0.0, 0.0), (1440.0, 900.0))), drawn_ops)
            texts = [op[1][0] for op in drawn_ops if op[0] == "text"]
            self.assertIn("3", texts)
            self.assertIn("Click", texts)
            self.assertIn("Confirm", texts)
            self.assertIn("Step Label", texts)

            be1.render([])
            self.assertEqual(be1._view._sky_annotations, [])
            self.assertEqual(be1._panel.ordered_out, 1)
            be1.close()
            be2.close()

    def test_win32_overlay_backend_clears_pumps_and_renders_arrow_step_and_labels(self) -> None:
        user32 = mock.MagicMock()
        user32.GetSystemMetrics.side_effect = lambda idx: 1920 if idx == 0 else 1080
        user32.CreateWindowExW.return_value = 12345
        user32.GetDC.return_value = 67890
        user32.PeekMessageW.return_value = 0

        gdi32 = mock.MagicMock()
        gdi32.GetStockObject.side_effect = lambda idx: f"stock_{idx}"
        gdi32.CreatePen.side_effect = lambda style, width, color: f"pen_{color}"

        fake_windll = SimpleNamespace(user32=user32, gdi32=gdi32)

        with mock.patch.object(overlay_mod.sys, "platform", "win32"), mock.patch.object(
            ctypes, "windll", fake_windll, create=True
        ):
            be = Win32OverlayBackend()
            be.render(
                [
                    OverlayAnnotation(kind="circle", x=100, y=200, radius=20),
                    OverlayAnnotation(kind="box", x=10, y=20, w=80, h=30),
                    OverlayAnnotation(kind="arrow", x=300, y=350),
                    OverlayAnnotation(kind="step", x=400, y=150, radius=16, step_num=2, text="Next"),
                    OverlayAnnotation(kind="label", x=60, y=80, text="Hello HUD"),
                ]
            )
            # Clear with BLACK_BRUSH (stock 4) via FillRect
            gdi32.GetStockObject.assert_any_call(4)
            self.assertEqual(user32.FillRect.call_count, 1)
            self.assertEqual(user32.FillRect.call_args.args[2], "stock_4")
            # Message pump called
            self.assertGreaterEqual(user32.PeekMessageW.call_count, 1)
            # Arrow line + step/label TextOutW
            gdi32.MoveToEx.assert_called_once_with(67890, 258, 308, None)
            gdi32.LineTo.assert_called_once_with(67890, 300, 350)
            text_outs = [c.args[3] for c in gdi32.TextOutW.call_args_list]
            self.assertIn("2", text_outs)
            self.assertIn("Next", text_outs)
            self.assertIn("Hello HUD", text_outs)
            be.close()


class BackgroundTypeVsFillTests(unittest.TestCase):
    def test_linux_atspi_type_appends_and_fill_replaces(self) -> None:
        drv = LinuxOmarchyDriver(env={"HYPRLAND_INSTANCE_SIGNATURE": "sig1"})

        class FakeText:
            def __init__(self, buf: list[str]) -> None:
                self._buf = buf

            def get_character_count(self) -> int:
                return len(self._buf[0])

            def get_text(self, start: int, end: int) -> str:
                return self._buf[0][start:end]

        class FakeEditable:
            def __init__(self, buf: list[str]) -> None:
                self._buf = buf
                self.calls: list[str] = []

            def set_text_contents(self, val: str) -> bool:
                self.calls.append(val)
                self._buf[0] = val
                return True

        buf = ["Hello"]
        ed = FakeEditable(buf)
        txt = FakeText(buf)
        acc = SimpleNamespace(
            get_editable_text_iface=lambda: ed,
            get_text_iface=lambda: txt,
        )
        node = SceneNode(
            id="e_tb",
            role="textbox",
            label="Input",
            norm_box=(0, 0, 100, 50),
            bbox_px=BBoxPx(10, 10, 200, 30),
            editable=True,
            native_handle=acc,
        )

        with mock.patch.object(linux_mod, "Atspi", object()):
            ok_type, _ = drv.act_background(node, Command(verb="type", target_id="e_tb", text=" World"))
            self.assertTrue(ok_type)
            self.assertEqual(ed.calls[-1], "Hello World")

            ok_fill, _ = drv.act_background(node, Command(verb="fill", target_id="e_tb", text="Reset"))
            self.assertTrue(ok_fill)
            self.assertEqual(ed.calls[-1], "Reset")

        # Fallback to insert_text when set_text_contents is unavailable
        ins_calls: list[tuple[int, str, int]] = []
        ed_insert_only = SimpleNamespace(
            insert_text=lambda pos, s, length: (ins_calls.append((pos, s, length)) or True),
        )
        acc_ins = SimpleNamespace(
            get_editable_text_iface=lambda: ed_insert_only,
            get_text_iface=lambda: SimpleNamespace(get_character_count=lambda: 5, get_text=lambda a, b: "Hello"),
        )
        node_ins = SceneNode(
            id="e_tb2",
            role="textbox",
            label="Input2",
            norm_box=(0, 0, 100, 50),
            bbox_px=BBoxPx(10, 10, 200, 30),
            editable=True,
            native_handle=acc_ins,
        )
        with mock.patch.object(linux_mod, "Atspi", object()):
            ok_ins, _ = drv.act_background(node_ins, Command(verb="type", target_id="e_tb2", text="!"))
            self.assertTrue(ok_ins)
            self.assertEqual(ins_calls, [(5, "!", 1)])

    def test_macos_jxa_and_pyobjc_type_appends_while_fill_replaces(self) -> None:
        jxa_scripts: list[str] = []

        def fake_runner(args: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
            jxa_scripts.append(args[-1])
            detail = "append_value" if 'var v = "type";' in args[-1] else "set_value"
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"ok": True, "detail": detail}), stderr="")

        drv = MacOSDriver(subprocess_runner=fake_runner)
        node = SceneNode(
            id="e_mac_tb",
            role="textbox",
            raw_role="AXTextField",
            label="Notes",
            norm_box=(0, 0, 200, 50),
            bbox_px=BBoxPx(100, 100, 300, 40),
            editable=True,
        )

        with mock.patch.object(macos_mod, "ApplicationServices", None):
            ok_t, det_t = drv.act_background(node, Command(verb="type", target_id="e_mac_tb", text=" World"))
            self.assertTrue(ok_t)
            self.assertEqual(det_t, "append_value")
            self.assertIn("el.value = cur +", jxa_scripts[-1])

            ok_f, det_f = drv.act_background(node, Command(verb="fill", target_id="e_mac_tb", text="Reset"))
            self.assertTrue(ok_f)
            self.assertEqual(det_f, "set_value")
            self.assertIn('el.value = "Reset"', jxa_scripts[-1])

        ax_state = {"AXValue": "Hello"}

        class FakeAppServices:
            @staticmethod
            def AXUIElementCopyAttributeValue(_el: object, attr: str, _out: object) -> tuple[int, object]:
                return (0, ax_state.get(attr))

            @staticmethod
            def AXUIElementSetAttributeValue(_el: object, attr: str, val: object) -> int:
                ax_state[attr] = val
                return 0

        node_pyobjc = SceneNode(
            id="e_mac_tb2",
            role="textbox",
            raw_role="AXTextField",
            label="Notes",
            norm_box=(0, 0, 200, 50),
            bbox_px=BBoxPx(100, 100, 300, 40),
            editable=True,
            native_handle=object(),
        )
        with mock.patch.object(macos_mod, "ApplicationServices", FakeAppServices):
            ok_pt, _ = drv.act_background(node_pyobjc, Command(verb="type", target_id="e_mac_tb2", text=" World"))
            self.assertTrue(ok_pt)
            self.assertEqual(ax_state["AXValue"], "Hello World")

            ok_pf, _ = drv.act_background(node_pyobjc, Command(verb="fill", target_id="e_mac_tb2", text="Reset"))
            self.assertTrue(ok_pf)
            self.assertEqual(ax_state["AXValue"], "Reset")

    def test_windows_act_background_type_append_vs_fill_replace(self) -> None:
        worker_reqs: list[dict[str, object]] = []

        class FakeWorker:
            def request(self, payload: dict[str, object], timeout_s: float = 2.0) -> dict[str, object]:
                worker_reqs.append(dict(payload))
                return {"ok": True, "detail": "value_appended" if payload["action"] == "append_value" else "value_set"}

            def close(self) -> None:
                pass

        drv = WindowsDriver(use_persistent_uia=False)
        drv._uia_worker = FakeWorker()  # type: ignore[assignment]
        node = SceneNode(
            id="e_win_tb",
            role="textbox",
            label="Box",
            norm_box=(0, 0, 200, 50),
            bbox_px=BBoxPx(50, 50, 200, 30),
            editable=True,
            window_id="1234",
            native_handle="boxId",
        )
        ok_t, det_t = drv.act_background(node, Command(verb="type", target_id="e_win_tb", text=" World"))
        self.assertTrue(ok_t)
        self.assertEqual(det_t, "value_appended")
        self.assertEqual(worker_reqs[-1]["action"], "append_value")

        ok_f, det_f = drv.act_background(node, Command(verb="fill", target_id="e_win_tb", text="Reset"))
        self.assertTrue(ok_f)
        self.assertEqual(det_f, "value_set")
        self.assertEqual(worker_reqs[-1]["action"], "set_value")

        # Also verify oneshot PowerShell script branch uses append_value for type
        ps_scripts: list[str] = []
        drv_oneshot = WindowsDriver(
            ps_runner=lambda script, timeout=2.0: (
                ps_scripts.append(script),
                subprocess.CompletedProcess(["powershell"], 0, stdout='{"ok":true,"detail":"value_appended"}', stderr=""),
            )[1],
            use_persistent_uia=False,
        )
        ok_os, det_os = drv_oneshot.act_background(node, Command(verb="type", target_id="e_win_tb", text=" World"))
        self.assertTrue(ok_os)
        self.assertEqual(det_os, "value_appended")
        self.assertIn("$act = 'append_value'", ps_scripts[-1])
        self.assertIn("$vp.Current.Value", ps_scripts[-1])

    def test_packaging_symlinks_and_omarchy_ptt_binding(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for rel in ("packaging/linux/install-linux.sh", "packaging/macos/install-macos.sh"):
            text = (root / rel).read_text(encoding="utf-8")
            self.assertIn('mkdir -p "${HOME}/.local/bin"', text)
            self.assertIn('ln -sf "${INSTALL_DIR}/venv/bin/skygravity" "${HOME}/.local/bin/skygravity"', text)

        lua = (root / "packaging" / "omarchy" / "skygravity.lua").read_text(encoding="utf-8")
        self.assertIn("skygravity run --ptt", lua)
        self.assertIn("~/.skygravity/venv/bin/skygravity run --ptt", lua)


if __name__ == "__main__":
    unittest.main()

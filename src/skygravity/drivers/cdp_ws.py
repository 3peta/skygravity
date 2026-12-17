"""Thread-safe synchronous RFC 6455 loopback WebSocket and HTTP helpers for CDP."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Mapping

from skygravity.perception.page_profiles import sanitize_page_url
from .cdp_js import _LOOPBACK_HOSTS


def _is_loopback_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS


_LOOPBACK_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _default_http_get_json(url: str, timeout: float = 0.25) -> Any:
    req = urllib.request.Request(url, method="GET")
    with _LOOPBACK_NO_PROXY_OPENER.open(req, timeout=max(0.05, float(timeout))) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _default_http_request(url: str, method: str = "GET", timeout: float = 0.5) -> tuple[int, str]:
    req = urllib.request.Request(url, method=method)
    with _LOOPBACK_NO_PROXY_OPENER.open(req, timeout=max(0.05, float(timeout))) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return (int(getattr(resp, "status", 200)), body)


class _CDPWebSocketConnection:
    """Thread-safe synchronous RFC 6455 loopback WebSocket client for CDP commands & dialog safety."""

    def __init__(
        self,
        ws_url: str,
        timeout: float = 1.0,
        *,
        auto_handle_dialogs: bool = True,
        enable_page_events: bool = False,
    ) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme not in {"ws", "wss"}:
            raise ValueError(f"Unsupported CDP WebSocket scheme: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        if host.lower() not in _LOOPBACK_HOSTS:
            raise ValueError(f"Refusing non-loopback CDP WebSocket host: {host!r}")
        self.ws_url = ws_url
        self._host = host
        self._port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        self._use_tls = parsed.scheme == "wss"
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        self._path = path
        self._timeout = max(0.1, float(timeout))
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._rx = bytearray()
        self._req_id = 0
        self._auto_handle_dialogs = bool(auto_handle_dialogs)
        self._enable_page_events = bool(enable_page_events)
        self._page_events_enabled = False
        self.dialog_events: list[dict[str, Any]] = []

    def __del__(self) -> None:
        sock = getattr(self, "_sock", None)
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
            self._sock = None

    def _close_locked(self) -> None:
        sock = self._sock
        self._sock = None
        self._rx.clear()
        self._page_events_enabled = False
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _connect_locked(self, timeout: float) -> None:
        self._close_locked()
        ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")

        raw_sock = socket.create_connection((self._host, self._port), timeout=timeout)
        sock: socket.socket = raw_sock
        try:
            if self._use_tls:
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(raw_sock, server_hostname=self._host)
            sock.settimeout(timeout)
            host_header = f"[{self._host}]:{self._port}" if ":" in self._host else f"{self._host}:{self._port}"
            handshake = (
                f"GET {self._path} HTTP/1.1\r\n"
                f"Host: {host_header}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(handshake.encode("ascii"))

            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("CDP WebSocket closed during handshake")
                buf += chunk
            header_bytes, leftover = buf.split(b"\r\n\r\n", 1)
            header_text = header_bytes.decode("latin1")
            if "101" not in header_text.splitlines()[0] or expected_accept not in header_text:
                raise ConnectionError("CDP WebSocket handshake rejected")
            self._sock = sock
            self._rx = bytearray(leftover)
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            if sock is not raw_sock:
                try:
                    raw_sock.close()
                except Exception:
                    pass
            raise

    def _send_frame_locked(self, opcode: int, payload: bytes) -> None:
        if self._sock is None:
            raise ConnectionError("CDP WebSocket is not connected")
        mask = secrets.token_bytes(4)
        n = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _send_text_locked(self, text: str) -> None:
        self._send_frame_locked(0x1, text.encode("utf-8"))

    def _send_pong_locked(self, data: bytes) -> None:
        self._send_frame_locked(0xA, data)

    def _recv_exact_locked(self, count: int) -> bytes:
        if self._sock is None:
            raise ConnectionError("CDP WebSocket is not connected")
        while len(self._rx) < count:
            chunk = self._sock.recv(max(4096, count - len(self._rx)))
            if not chunk:
                raise ConnectionError("CDP WebSocket closed prematurely")
            self._rx.extend(chunk)
        out = bytes(self._rx[:count])
        del self._rx[:count]
        return out

    def _recv_message_locked(self) -> str:
        chunks: list[bytes] = []
        while True:
            b0, b1 = self._recv_exact_locked(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact_locked(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact_locked(8))[0]
            mask_key = self._recv_exact_locked(4) if masked else b""
            data = self._recv_exact_locked(length) if length else b""
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:  # close
                raise ConnectionError("CDP WebSocket closed by remote")
            if opcode == 0x9:  # ping -> pong
                self._send_pong_locked(data)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x0):
                chunks.append(data)
                if fin:
                    return b"".join(chunks).decode("utf-8", errors="replace")

    def _maybe_handle_event_locked(self, parsed_msg: Mapping[str, Any]) -> None:
        if not self._auto_handle_dialogs:
            return
        if parsed_msg.get("method") != "Page.javascriptDialogOpening":
            return
        params = parsed_msg.get("params")
        if not isinstance(params, Mapping):
            params = {}
        dlg_type = str(params.get("type") or "alert").lower()
        dlg_msg = str(params.get("message") or "")
        dlg_url = str(params.get("url") or "")
        # Safe default: dismiss confirm/prompt/beforeunload (accept=False), accept informational alert (accept=True)
        accept = dlg_type == "alert"
        self._req_id += 1
        dismiss_id = self._req_id
        try:
            self._send_text_locked(
                json.dumps(
                    {
                        "id": dismiss_id,
                        "method": "Page.handleJavaScriptDialog",
                        "params": {"accept": accept},
                    },
                    ensure_ascii=False,
                )
            )
            handled = True
        except Exception:
            handled = False
        self.dialog_events.append(
            {
                "type": dlg_type,
                "message": dlg_msg[:240],
                "url": sanitize_page_url(dlg_url),
                "accept": accept,
                "handled": handled,
                "timestamp": time.time(),
            }
        )
        if len(self.dialog_events) > 32:
            del self.dialog_events[:-32]

    def _call_locked(
        self,
        method: str,
        params: dict[str, Any] | None,
        timeout: float,
    ) -> dict[str, Any]:
        self._req_id += 1
        req_id = self._req_id
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send_text_locked(json.dumps(payload, ensure_ascii=False))

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            raw_msg = self._recv_message_locked()
            parsed_msg = json.loads(raw_msg)
            if "method" in parsed_msg and "id" not in parsed_msg:
                self._maybe_handle_event_locked(parsed_msg)
                continue
            if parsed_msg.get("id") != req_id:
                continue
            if "error" in parsed_msg:
                raise RuntimeError(str(parsed_msg["error"]))
            result_obj = parsed_msg.get("result")
            return result_obj if isinstance(result_obj, dict) else {}
        raise TimeoutError(f"Timed out waiting for CDP {method} response")

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send an arbitrary CDP method call over this persistent WebSocket connection."""
        t = max(0.1, float(self._timeout if timeout is None else timeout))
        with self._lock:
            try:
                if self._sock is None:
                    self._connect_locked(t)
                else:
                    self._sock.settimeout(t)

                if (
                    self._enable_page_events
                    and not self._page_events_enabled
                    and "/devtools/page/" in self._path
                    and method != "Page.enable"
                ):
                    try:
                        self._call_locked("Page.enable", {}, min(t, 1.5))
                        self._page_events_enabled = True
                    except Exception:
                        pass

                return self._call_locked(method, params, t)
            except (ConnectionError, OSError, TimeoutError):
                self._close_locked()
                raise

    def evaluate(self, expression: str, timeout: float | None = None) -> Any:
        result_obj = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": False,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in result_obj:
            raise RuntimeError(str(result_obj["exceptionDetails"]))
        inner = result_obj.get("result") or {}
        return inner.get("value")


def _sync_cdp_ws_eval(ws_url: str, expression: str, timeout: float = 1.0) -> Any:
    """Minimal synchronous RFC 6455 loopback WebSocket client for one CDP Runtime.evaluate call."""
    conn = _CDPWebSocketConnection(ws_url, timeout=timeout)
    try:
        return conn.evaluate(expression, timeout=timeout)
    finally:
        conn.close()



__all__ = [
    "_CDPWebSocketConnection",
    "_LOOPBACK_NO_PROXY_OPENER",
    "_default_http_get_json",
    "_default_http_request",
    "_is_loopback_url",
    "_sync_cdp_ws_eval",
]

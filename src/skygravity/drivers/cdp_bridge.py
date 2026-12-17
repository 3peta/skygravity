"""Cross-platform Tier 0.5 Chrome DevTools Protocol (CDP) bridge for Chromium/Electron DOM perception and actuation."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import secrets
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from PIL import Image

from skygravity.core.contracts import BBoxPx, BrowserTab, Command, Frame, RawAXNode, SceneNode, clean_ui_text
from skygravity.perception.page_profiles import sanitize_page_url
from ._utils import compute_dhash

DEFAULT_CDP_URL = "http://127.0.0.1:9222"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_BROWSER_APP_MARKERS: tuple[str, ...] = (
    "chrome",
    "chromium",
    "msedge",
    "edge",
    "brave",
    "vivaldi",
    "arc",
    "opera",
    "electron",
)

_BROWSER_TITLE_SUFFIXES: tuple[str, ...] = (
    " - google chrome",
    " - chromium",
    " - microsoft edge",
    " - brave",
    " - vivaldi",
    " - arc",
    " - opera",
)

_CDP_ROLE_MAP: dict[str, str] = {
    "button": "button",
    "link": "link",
    "a": "link",
    "textbox": "textbox",
    "input": "textbox",
    "textarea": "textbox",
    "searchbox": "searchbox",
    "checkbox": "checkbox",
    "radio": "checkbox",
    "combobox": "combobox",
    "select": "combobox",
    "menuitem": "menuitem",
    "tab": "tab",
    "heading": "heading",
    "h1": "heading",
    "h2": "heading",
    "h3": "heading",
    "h4": "heading",
    "dialog": "static",
    "article": "static",
    "canvas": "canvas",
}

_DOM_EXTRACT_JS = r"""
(() => {
  const maxNodes = __MAX_NODES__;
  const rootSelector = __ROOT_SELECTOR__;
  const excludeSelectors = __EXCLUDE_SELECTORS__;
  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 720;
  const chromeTop = Math.max(0, (window.outerHeight || vh) - vh);
  const chromeLeft = Math.max(0, Math.floor(((window.outerWidth || vw) - vw) / 2));
  const winX = Number.isFinite(window.screenX) ? window.screenX : 0;
  const winY = Number.isFinite(window.screenY) ? window.screenY : 0;

  const selector = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'textarea',
    'select',
    '[role="button"]',
    '[role="link"]',
    '[role="textbox"]',
    '[role="searchbox"]',
    '[role="tab"]',
    '[role="menuitem"]',
    '[role="checkbox"]',
    '[role="combobox"]',
    '[role="dialog"]',
    '[contenteditable="true"]',
    'h1, h2, h3',
    'article',
    '[data-testid="tweetText"]',
    'canvas'
  ].join(',');

  let scopeRoot = document;
  if (rootSelector) {
    try {
      scopeRoot = document.querySelector(rootSelector) || document;
    } catch (_) {
      scopeRoot = document;
    }
  }

  const seen = new Set();
  const usedRefs = new Set();
  const nodes = [];

  const getDeepActive = (doc) => {
    let a = doc ? doc.activeElement : null;
    let guard = 0;
    while (a && guard++ < 12) {
      if (a.shadowRoot && a.shadowRoot.activeElement) {
        a = a.shadowRoot.activeElement;
        continue;
      }
      if ((a.tagName || '').toLowerCase() === 'iframe') {
        try {
          if (a.contentDocument && a.contentDocument.activeElement) {
            a = a.contentDocument.activeElement;
            continue;
          }
        } catch (_) {}
      }
      break;
    }
    return a;
  };
  const deepActive = getDeepActive(document);

  const collectRoot = (root, offsetX, offsetY, prefixPath, depth) => {
    if (!root || nodes.length >= maxNodes || depth > 6) return;
    let allEls;
    try {
      allEls = root.querySelectorAll('*');
    } catch (_) {
      return;
    }
    const ownerWin = (root.ownerDocument || root).defaultView || window;
    for (let i = 0; i < allEls.length && nodes.length < maxNodes; i++) {
      const el = allEls[i];
      if (!el || seen.has(el)) continue;
      seen.add(el);

      if (Array.isArray(excludeSelectors) && excludeSelectors.length > 0) {
        let excluded = false;
        for (let k = 0; k < excludeSelectors.length; k++) {
          const exSel = excludeSelectors[k];
          if (!exSel) continue;
          try {
            if (el.closest && el.closest(exSel)) { excluded = true; break; }
          } catch (_) {}
        }
        if (excluded) continue;
      }

      const tag = (el.tagName || '').toLowerCase();

      // Recurse into open Shadow DOM
      if (el.shadowRoot) {
        collectRoot(el.shadowRoot, offsetX, offsetY, prefixPath + '/' + tag + ':shadow', depth + 1);
      }

      // Recurse into same-origin iframes (cross-origin throws SecurityError and is safely skipped)
      if (tag === 'iframe') {
        try {
          const idoc = el.contentDocument;
          if (idoc) {
            const ir = el.getBoundingClientRect();
            if (ir && ir.width >= 2 && ir.height >= 2) {
              const bx = el.clientLeft || 0;
              const by = el.clientTop || 0;
              collectRoot(idoc, offsetX + ir.left + bx, offsetY + ir.top + by, prefixPath + '/iframe[' + i + ']', depth + 1);
            }
          }
        } catch (_) {}
        continue;
      }

      let matched = false;
      try {
        matched = Boolean(el.matches && el.matches(selector));
      } catch (_) {
        matched = false;
      }
      if (!matched) continue;

      const r = el.getBoundingClientRect();
      if (!r || r.width < 2 || r.height < 2) continue;
      const absLeft = r.left + offsetX;
      const absTop = r.top + offsetY;
      const absRight = absLeft + r.width;
      const absBottom = absTop + r.height;
      if (absBottom < 0 || absRight < 0 || absTop > vh || absLeft > vw) continue;
      const style = ownerWin.getComputedStyle(el);
      if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
        continue;
      }

      const ariaRole = (el.getAttribute('role') || '').toLowerCase();
      const inputType = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
      let rawRole = ariaRole || tag;
      if (tag === 'input') {
        if (inputType === 'search') rawRole = 'searchbox';
        else if (inputType === 'checkbox' || inputType === 'radio') rawRole = inputType;
        else if (inputType === 'submit' || inputType === 'button') rawRole = 'button';
        else rawRole = 'textbox';
      }

      const editable = (
        tag === 'textarea' ||
        tag === 'select' ||
        (tag === 'input' && !['button', 'submit', 'checkbox', 'radio'].includes(inputType)) ||
        el.isContentEditable === true ||
        ariaRole === 'textbox' ||
        ariaRole === 'searchbox'
      );

      const ariaLabel = el.getAttribute('aria-label') || '';
      const titleAttr = el.getAttribute('title') || '';
      const placeholder = el.getAttribute('placeholder') || '';
      const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      const label = (ariaLabel || placeholder || titleAttr || text).slice(0, 180);
      let val = '';
      if (tag === 'select') {
        const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
        val = (opt ? (opt.text || opt.value || '') : (el.value || '')).trim().slice(0, 180);
      } else {
        val = (typeof el.value === 'string' ? el.value : '').slice(0, 180);
      }

      if (!label && !val && !editable && rawRole !== 'canvas') continue;

      let ref = el.getAttribute('data-sky-ref');
      if (!ref || usedRefs.has(ref)) {
        window.__skyRefSeq = (window.__skyRefSeq || 0) + 1;
        ref = 'sky_' + window.__skyRefSeq + '_' + tag;
        try { el.setAttribute('data-sky-ref', ref); } catch (_) {}
      }
      usedRefs.add(ref);

      const dialogEl = el.closest ? el.closest('[role="dialog"], dialog') : null;
      const dialogCtx = dialogEl ? (dialogEl.getAttribute('aria-label') || 'dialog').slice(0, 80) : '';
      let region = '';
      if (el.closest) {
        if (el.closest('main, [role="main"], article, [role="article"]')) {
          region = 'main';
        } else if (el.closest('nav, [role="navigation"], header, [role="banner"], footer, [role="contentinfo"], aside, [role="complementary"]')) {
          region = 'chrome';
        }
      }

      nodes.push({
        ref,
        raw_role: rawRole,
        label,
        value: val,
        editable,
        enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
        focused: el === deepActive,
        dialog_context: dialogCtx,
        region,
        automation_id: el.id || el.getAttribute('data-testid') || el.getAttribute('name') || '',
        rect: [Math.round(absLeft), Math.round(absTop), Math.round(r.width), Math.round(r.height)],
        path: prefixPath + '/' + tag + '[' + i + ']'
      });
    }
  };

  collectRoot(scopeRoot, 0, 0, 'cdp', 0);

  return {
    title: document.title || '',
    url: location.href || '',
    viewport: [vw, vh],
    screen_origin: [winX + chromeLeft, winY + chromeTop],
    nodes
  };
})()
"""


@dataclass(slots=True)
class CDPNodeHandle:
    """Opaque handle stored in `SceneNode.native_handle` for Tier 0.5 DOM actuation."""

    ws_url: str
    ref: str
    automation_id: str = ""
    raw_role: str = ""
    tab_id: str = ""


def is_chromium_browser(app_name: str, window_title: str = "") -> bool:
    """Return True if the active window looks like a Chromium/Electron browser."""
    haystack = f"{app_name or ''} {window_title or ''}".lower()
    return any(marker in haystack for marker in _BROWSER_APP_MARKERS)


def strip_browser_title_suffix(title: str) -> str:
    """Remove trailing ' - Google Chrome' etc. from an OS window title for tab matching."""
    cleaned = clean_ui_text(title or "")
    low = cleaned.lower()
    for suffix in _BROWSER_TITLE_SUFFIXES:
        if low.endswith(suffix):
            return cleaned[: len(cleaned) - len(suffix)].strip()
    return cleaned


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


_CDP_KEY_DEFS: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "del": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "page_up": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
    "page_down": ("PageDown", "PageDown", 34, ""),
}

_CDP_MODIFIER_BITS: dict[str, int] = {
    "alt": 1,
    "option": 1,
    "ctrl": 2,
    "control": 2,
    "meta": 4,
    "cmd": 4,
    "command": 4,
    "super": 4,
    "win": 4,
    "shift": 8,
}

VALID_WAIT_UNTIL = frozenset({"none", "domcontentloaded", "load", "networkidle"})


class CDPBrowserBridge:
    """Tier 0.5 multi-tab bridge exposing live Chromium DOM nodes, screenshots, and cursorless actions via CDP."""

    def __init__(
        self,
        endpoint_url: str | None = None,
        *,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 0.35,
        backoff_s: float = 3.0,
        target_cache_ttl_s: float = 1.0,
        max_ws_connections: int = 32,
        max_tabs: int = 20,
        enable_page_events: bool = False,
        auto_handle_dialogs: bool = True,
        trusted_click: bool = False,
        http_get_json: Callable[[str, float], Any] | None = None,
        http_request: Callable[[str, str, float], tuple[int, str]] | None = None,
        ws_eval: Callable[[str, str, float], Any] | None = None,
        ws_call: Callable[[str, str, dict[str, Any] | None, float], dict[str, Any]] | None = None,
    ) -> None:
        environ = os.environ if env is None else env
        raw_url = endpoint_url if endpoint_url is not None else environ.get("SKYGRAVITY_CDP_URL", DEFAULT_CDP_URL)
        cleaned = (raw_url or "").strip()
        if cleaned.lower() in {"", "off", "false", "0", "none", "disabled"}:
            self.endpoint_url = ""
        else:
            self.endpoint_url = cleaned.rstrip("/")
        self.timeout_s = max(0.05, float(timeout_s))
        self.backoff_s = max(0.0, float(backoff_s))
        self.target_cache_ttl_s = max(0.0, float(target_cache_ttl_s))
        self.max_ws_connections = max(2, int(max_ws_connections))
        self.max_tabs = max(1, int(max_tabs))
        self.enable_page_events = bool(enable_page_events)
        self.auto_handle_dialogs = bool(auto_handle_dialogs)
        self.trusted_click = bool(trusted_click)
        self._http_get_json = http_get_json or _default_http_get_json
        self._http_request = http_request or _default_http_request
        self._custom_http_get = http_get_json is not None
        self._custom_http_request = http_request is not None
        self._custom_ws_eval = ws_eval is not None
        self._ws_eval = ws_eval or _sync_cdp_ws_eval
        self._custom_ws_call = ws_call is not None
        self._ws_call = ws_call
        self._ws_pool_lock = threading.Lock()
        self._ws_pool: dict[str, _CDPWebSocketConnection] = {}
        self._ws_pool_order: list[str] = []
        self._browser_ws_url: str = ""
        self._unavailable_until: float = 0.0
        self._cached_pages: list[dict[str, Any]] = []
        self._cached_detail: str = ""
        self._cached_at: float | None = None
        self._active_tab_id: str = ""
        self._frame_seq: int = 0
        self.last_ws_url: str = ""
        self.last_error: str = ""
        self._root_selector: str = ""
        self._exclude_selectors: tuple[str, ...] = ()
        self._scope_resolver: Callable[[str], tuple[str, Sequence[str]]] | None = None

    def set_page_scope(
        self,
        root_selector: str = "",
        exclude_selectors: Sequence[str] = (),
    ) -> None:
        self._root_selector = str(root_selector or "").strip()
        self._exclude_selectors = tuple(str(s).strip() for s in exclude_selectors if str(s).strip())

    def set_scope_resolver(
        self,
        resolver: Callable[[str], tuple[str, Sequence[str]]] | None,
    ) -> None:
        self._scope_resolver = resolver

    @property
    def enabled(self) -> bool:
        return bool(self.endpoint_url) and _is_loopback_url(self.endpoint_url)

    @property
    def active_tab_id(self) -> str:
        return self._active_tab_id

    @active_tab_id.setter
    def active_tab_id(self, value: str) -> None:
        self._active_tab_id = str(value or "").strip()

    @property
    def pooled_connection_count(self) -> int:
        with self._ws_pool_lock:
            return len(self._ws_pool)

    def recent_dialogs(self, ws_url: str | None = None) -> list[dict[str, Any]]:
        """Return auto-handled JavaScript dialog events recorded across pooled connections."""
        with self._ws_pool_lock:
            if ws_url:
                conn = self._ws_pool.get(ws_url)
                return list(conn.dialog_events) if conn is not None else []
            events: list[dict[str, Any]] = []
            for conn in self._ws_pool.values():
                events.extend(conn.dialog_events)
        events.sort(key=lambda e: float(e.get("timestamp") or 0.0))
        return events

    def invalidate_cache(self) -> None:
        self._cached_at = None

    def _get_or_create_conn(self, ws_url: str, timeout: float) -> _CDPWebSocketConnection:
        evicted: list[_CDPWebSocketConnection] = []
        with self._ws_pool_lock:
            conn = self._ws_pool.get(ws_url)
            if conn is not None:
                if ws_url in self._ws_pool_order:
                    self._ws_pool_order.remove(ws_url)
                self._ws_pool_order.append(ws_url)
                return conn
            conn = _CDPWebSocketConnection(
                ws_url,
                timeout=timeout,
                auto_handle_dialogs=self.auto_handle_dialogs,
                enable_page_events=self.enable_page_events,
            )
            self._ws_pool[ws_url] = conn
            self._ws_pool_order.append(ws_url)
            while len(self._ws_pool_order) > self.max_ws_connections:
                old_url = self._ws_pool_order.pop(0)
                if old_url == ws_url:
                    self._ws_pool_order.append(old_url)
                    break
                old_conn = self._ws_pool.pop(old_url, None)
                if old_conn is not None:
                    evicted.append(old_conn)
        for old_conn in evicted:
            try:
                old_conn.close()
            except Exception:
                pass
        return conn

    def _discard_conn(self, ws_url: str, conn: _CDPWebSocketConnection | None = None) -> None:
        removed: _CDPWebSocketConnection | None = None
        with self._ws_pool_lock:
            cur = self._ws_pool.get(ws_url)
            if cur is not None and (conn is None or cur is conn):
                removed = self._ws_pool.pop(ws_url, None)
                if ws_url in self._ws_pool_order:
                    self._ws_pool_order.remove(ws_url)
        if removed is not None:
            try:
                removed.close()
            except Exception:
                pass

    def close(self) -> None:
        """Close all open persistent loopback CDP WebSocket connections in the pool and clear caches."""
        with self._ws_pool_lock:
            conns = list(self._ws_pool.values())
            self._ws_pool.clear()
            self._ws_pool_order.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass
        self.invalidate_cache()

    def _call_cdp(
        self,
        ws_url: str,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        t = max(0.2, float(self.timeout_s * 3.0 if timeout is None else timeout))
        if self._custom_ws_call and self._ws_call is not None:
            return self._ws_call(ws_url, method, params, t)
        for attempt in range(2):
            conn = self._get_or_create_conn(ws_url, timeout=t)
            try:
                return conn.call(method, params=params, timeout=t)
            except (ConnectionError, OSError, TimeoutError):
                self._discard_conn(ws_url, conn)
                if attempt == 1:
                    raise
        raise ConnectionError(f"CDP WebSocket call failed: {method}")

    def _eval_js(self, ws_url: str, expression: str, timeout: float) -> Any:
        if self._custom_ws_eval or self._ws_eval is not _sync_cdp_ws_eval:
            return self._ws_eval(ws_url, expression, timeout)
        for attempt in range(2):
            conn = self._get_or_create_conn(ws_url, timeout=timeout)
            try:
                return conn.evaluate(expression, timeout=timeout)
            except (ConnectionError, OSError, TimeoutError):
                self._discard_conn(ws_url, conn)
                if attempt == 1:
                    raise
        raise ConnectionError("CDP WebSocket evaluation failed")

    def _get_browser_ws_url(self) -> str:
        if self._browser_ws_url:
            return self._browser_ws_url
        if not self.enabled:
            return ""
        try:
            info = self._http_get_json(f"{self.endpoint_url}/json/version", max(0.3, self.timeout_s))
            if isinstance(info, dict):
                ws = str(info.get("webSocketDebuggerUrl") or "")
                if ws.startswith(("ws://", "wss://")):
                    self._browser_ws_url = ws
                    return ws
        except Exception:
            pass
        return ""

    def probe(self, *, force: bool = False) -> tuple[bool, str, list[dict[str, Any]]]:
        """Check whether a local CDP endpoint is reachable and return available page targets."""
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL", [])
        now = time.monotonic()
        if not force and now < self._unavailable_until:
            return (False, self.last_error or "CDP endpoint in backoff", [])
        if (
            not force
            and self._cached_at is not None
            and self.target_cache_ttl_s > 0.0
            and (now - self._cached_at) < self.target_cache_ttl_s
        ):
            return (True, self._cached_detail, [dict(p) for p in self._cached_pages])
        try:
            targets = self._http_get_json(f"{self.endpoint_url}/json/list", self.timeout_s)
            if not isinstance(targets, list):
                self.last_error = "CDP /json/list returned non-list payload"
                self._unavailable_until = now + self.backoff_s
                self._cached_at = None
                self._cached_pages = []
                return (False, self.last_error, [])
            pages = [
                t
                for t in targets
                if isinstance(t, dict)
                and t.get("type") == "page"
                and str(t.get("webSocketDebuggerUrl") or "").startswith(("ws://", "wss://"))
            ]
            self.last_error = ""
            self._unavailable_until = 0.0
            detail = f"CDP reachable at {self.endpoint_url} ({len(pages)} page targets)"
            self._cached_pages = [dict(p) for p in pages]
            self._cached_detail = detail
            self._cached_at = now
            return (True, detail, pages)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._unavailable_until = now + self.backoff_s
            self._cached_at = None
            self._cached_pages = []
            return (False, f"CDP unreachable at {self.endpoint_url} ({self.last_error})", [])

    @staticmethod
    def _is_internal_page(page: Mapping[str, Any]) -> bool:
        url = str(page.get("url") or "").lower()
        return url.startswith(("devtools://", "chrome-extension://"))

    @staticmethod
    def match_target(pages: Sequence[dict[str, Any]], window_title: str = "") -> dict[str, Any] | None:
        """Select the CDP page target best matching the active OS browser window title."""
        if not pages:
            return None
        needle = strip_browser_title_suffix(window_title).lower()
        if needle:
            # 1. Exact title match
            for p in pages:
                t = clean_ui_text(str(p.get("title") or "")).lower()
                if t and t == needle:
                    return p
            # 2. Substring match (handles unread notification prefixes like "(2) ...")
            for p in pages:
                t = clean_ui_text(str(p.get("title") or "")).lower()
                if t and (t in needle or needle in t):
                    return p
        # 3. Fallback to first non-devtools page
        for p in pages:
            url = str(p.get("url") or "").lower()
            if not url.startswith(("devtools://", "chrome-extension://")):
                return p
        return pages[0]

    def _pages_to_tabs(
        self,
        pages: Sequence[dict[str, Any]],
        *,
        include_internal: bool = False,
        window_title: str = "",
    ) -> list[BrowserTab]:
        filtered = [p for p in pages if include_internal or not self._is_internal_page(p)]
        if not filtered:
            filtered = list(pages)

        ids = [str(p.get("id") or "") for p in filtered]
        eff_active = ""
        if self._active_tab_id and self._active_tab_id in ids:
            eff_active = self._active_tab_id
        else:
            matched = self.match_target(filtered, window_title)
            if matched is not None:
                eff_active = str(matched.get("id") or "")
                if eff_active and not self._active_tab_id:
                    self._active_tab_id = eff_active

        tabs: list[BrowserTab] = []
        for idx, p in enumerate(filtered):
            tid = str(p.get("id") or "")
            tabs.append(
                BrowserTab(
                    tab_id=tid,
                    title=clean_ui_text(str(p.get("title") or "")),
                    url=str(p.get("url") or ""),
                    ws_url=str(p.get("webSocketDebuggerUrl") or ""),
                    active=(bool(tid) and tid == eff_active),
                    index=idx,
                )
            )
        return tabs

    def list_tabs(
        self,
        *,
        force: bool = False,
        include_internal: bool = False,
        active_window: Mapping[str, Any] | None = None,
    ) -> list[BrowserTab]:
        """Return all open CDP page tabs with active status and deterministic indices."""
        ok, _, pages = self.probe(force=force)
        if not ok or not pages:
            return []
        win_title = str((active_window or {}).get("window_title") or "")
        return self._pages_to_tabs(pages, include_internal=include_internal, window_title=win_title)

    def resolve_tab(
        self,
        tab_ref: str | int | None = None,
        *,
        active_window: Mapping[str, Any] | None = None,
        force: bool = False,
    ) -> BrowserTab | None:
        """Resolve a tab by explicit ID, prefix, numeric index, title/URL substring, or active fallback."""
        tabs = self.list_tabs(force=force, active_window=active_window)
        if not tabs:
            return None

        if tab_ref is not None and str(tab_ref).strip() != "":
            if isinstance(tab_ref, int):
                if 0 <= tab_ref < len(tabs):
                    return tabs[tab_ref]
                return None
            ref = str(tab_ref).strip()
            if ref.startswith("#"):
                ref = ref[1:]
            ref_l = ref.lower()

            # 1. Exact tab_id match
            for tab in tabs:
                if tab.tab_id == ref or tab.tab_id.lower() == ref_l:
                    return tab
            # 2. Unique/first tab_id prefix match (for short IDs like first 8 chars)
            if len(ref_l) >= 4:
                prefix_hits = [t for t in tabs if t.tab_id.lower().startswith(ref_l)]
                if prefix_hits:
                    return prefix_hits[0]
            # 3. Numeric index match ("0", "1", ...)
            if ref.isdigit():
                idx = int(ref)
                if 0 <= idx < len(tabs):
                    return tabs[idx]
            # 4. Exact title match
            for tab in tabs:
                if tab.title and tab.title.lower() == ref_l:
                    return tab
            # 5. Substring match on title or URL
            for tab in tabs:
                if ref_l in tab.title.lower() or ref_l in tab.url.lower():
                    return tab
            return None

        # Default resolution when no explicit tab_ref is provided:
        win_title = str((active_window or {}).get("window_title") or "")
        if win_title and not self._active_tab_id:
            matched = self.match_target(
                [{"id": t.tab_id, "title": t.title, "url": t.url, "webSocketDebuggerUrl": t.ws_url} for t in tabs],
                win_title,
            )
            if matched is not None:
                mid = str(matched.get("id") or "")
                for t in tabs:
                    if t.tab_id == mid:
                        return t
        if win_title and self._active_tab_id:
            # If OS window title explicitly matches another tab, follow OS focus unless headless
            needle = strip_browser_title_suffix(win_title).lower()
            if needle:
                for t in tabs:
                    if t.title and (t.title.lower() == needle or t.title.lower() in needle or needle in t.title.lower()):
                        return t
        for t in tabs:
            if t.active:
                return t
        return tabs[0]

    def handle_dialog(
        self,
        tab_ref: str | int | None = None,
        *,
        accept: bool = False,
        prompt_text: str | None = None,
    ) -> tuple[bool, str]:
        """Explicitly accept or dismiss an open JavaScript dialog on a CDP tab."""
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        tab = self.resolve_tab(tab_ref)
        if tab is None or not tab.ws_url:
            return (False, f"Tab not found: {tab_ref!r}")
        params: dict[str, Any] = {"accept": bool(accept)}
        if prompt_text is not None:
            params["promptText"] = str(prompt_text)
        try:
            self._call_cdp(tab.ws_url, "Page.handleJavaScriptDialog", params, timeout=max(1.0, self.timeout_s * 3.0))
            return (True, f"cdp_dialog:{'accept' if accept else 'dismiss'}")
        except Exception as exc:
            return (False, f"cdp handle_dialog error: {exc}")

    def wait_for_load(
        self,
        tab_ref: str | int | None = None,
        *,
        wait_until: str = "domcontentloaded",
        timeout_s: float = 8.0,
        expected_url: str = "",
        idle_ms: int = 300,
    ) -> tuple[bool, str]:
        """Wait until a CDP tab reaches the requested load readiness (`none`, `domcontentloaded`, `load`, `networkidle`)."""
        mode = (wait_until or "none").strip().lower()
        if mode not in VALID_WAIT_UNTIL:
            mode = "domcontentloaded"
        if mode == "none":
            return (True, "wait_none")
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        tab = self.resolve_tab(tab_ref, force=False)
        if tab is None or not tab.ws_url:
            tab = self.resolve_tab(tab_ref, force=True)
        if tab is None or not tab.ws_url:
            return (False, f"Tab not found: {tab_ref!r}")

        exp_is_http = expected_url.strip().lower().startswith(("http://", "https://"))
        probe_js = (
            "(() => ({readyState: document.readyState || '', href: location.href || '', "
            "resources: (typeof performance !== 'undefined' && performance.getEntriesByType) "
            "? performance.getEntriesByType('resource').length : 0}))()"
        )
        deadline = time.monotonic() + max(0.2, float(timeout_s))
        last_res_count: int | None = None
        idle_since: float | None = None
        last_state = ""

        while time.monotonic() < deadline:
            try:
                info = self._eval_js(tab.ws_url, probe_js, min(1.5, max(0.4, deadline - time.monotonic())))
            except Exception:
                time.sleep(0.05)
                continue

            if isinstance(info, dict):
                ready_state = str(info.get("readyState") or "").lower()
                href = str(info.get("href") or "")
                res_count = int(info.get("resources") or 0)
                last_state = f"{ready_state}:{href}"

                # If navigating to an http(s) URL, wait until about:blank transitions away
                if exp_is_http and href.lower() in {"", "about:blank"}:
                    time.sleep(0.04)
                    continue

                if mode == "domcontentloaded" and ready_state in {"interactive", "complete"}:
                    self.invalidate_cache()
                    return (True, f"domcontentloaded:{ready_state}")
                if mode == "load" and ready_state == "complete":
                    self.invalidate_cache()
                    return (True, "load:complete")
                if mode == "networkidle" and ready_state == "complete":
                    now = time.monotonic()
                    if last_res_count is None or res_count != last_res_count:
                        last_res_count = res_count
                        idle_since = now
                    elif idle_since is not None and (now - idle_since) * 1000.0 >= max(50, int(idle_ms)):
                        self.invalidate_cache()
                        return (True, f"networkidle:resources={res_count}")
            elif self._custom_ws_eval:
                return (True, f"{mode}:mock")
            time.sleep(0.04)

        return (False, f"wait_for_load({mode}) timed out after {timeout_s:.1f}s (last={last_state})")

    def _create_target_raw(
        self,
        clean_url: str,
        *,
        background: bool,
        new_window: bool = False,
    ) -> tuple[str, dict[str, Any] | None, str]:
        created_id = ""
        created_dict: dict[str, Any] | None = None
        target_params: dict[str, Any] = {"url": clean_url, "background": bool(background)}
        if new_window:
            target_params["newWindow"] = True

        # Prefer browser-level Target.createTarget when available (native background/newWindow flags & fast batching)
        if not self._custom_http_request:
            browser_ws = self._get_browser_ws_url()
            if browser_ws:
                try:
                    res = self._call_cdp(
                        browser_ws,
                        "Target.createTarget",
                        target_params,
                        timeout=max(1.5, self.timeout_s * 5.0),
                    )
                    created_id = str(res.get("targetId") or "")
                    if created_id:
                        return (created_id, None, "")
                except Exception:
                    created_id = ""

        # Standard CDP HTTP endpoint (Chrome 111+ requires PUT for /json/new)
        encoded = urllib.parse.quote(clean_url, safe=":/?&=#%+~@!")
        new_url = f"{self.endpoint_url}/json/new?{encoded}"
        try:
            status, body = self._http_request(new_url, "PUT", max(1.5, self.timeout_s * 5.0))
            if 200 <= status < 300 and body.strip():
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("id"):
                    created_dict = parsed
                    created_id = str(parsed["id"])
                    return (created_id, created_dict, "")
        except Exception as exc:
            browser_ws = self._get_browser_ws_url()
            if browser_ws:
                try:
                    res = self._call_cdp(
                        browser_ws,
                        "Target.createTarget",
                        target_params,
                        timeout=max(1.5, self.timeout_s * 5.0),
                    )
                    created_id = str(res.get("targetId") or "")
                    if created_id:
                        return (created_id, None, "")
                except Exception as exc2:
                    return ("", None, f"cdp new_tab error: {exc}; fallback: {exc2}")
            return ("", None, f"cdp new_tab error: {exc}")
        return ("", None, "cdp new_tab did not return a target ID")

    def new_tab(
        self,
        url: str = "about:blank",
        *,
        background: bool = False,
        wait_until: str = "none",
        wait_timeout_s: float = 8.0,
        new_window: bool = False,
    ) -> tuple[bool, BrowserTab | None, str]:
        """Open a new browser tab via CDP (enforces `max_tabs`, supports background, `new_window`, & `wait_until`)."""
        if not self.enabled:
            return (False, None, "CDP bridge disabled or non-loopback URL")
        existing_tabs = self.list_tabs(force=False)
        if len(existing_tabs) >= self.max_tabs:
            return (False, None, f"max_tabs limit reached ({len(existing_tabs)}/{self.max_tabs}); close a tab first")

        clean_url = (url or "about:blank").strip() or "about:blank"
        prev_active = self._active_tab_id
        created_id, created_dict, err = self._create_target_raw(
            clean_url,
            background=background,
            new_window=new_window,
        )
        if not created_id:
            return (False, None, err or "cdp new_tab did not return a target ID")

        self.invalidate_cache()
        if background and prev_active:
            self._active_tab_id = prev_active
            if created_dict is not None:
                try:
                    self._http_request(
                        f"{self.endpoint_url}/json/activate/{urllib.parse.quote(prev_active, safe='')}",
                        "GET",
                        max(0.5, self.timeout_s * 2.0),
                    )
                except Exception:
                    pass
        else:
            self._active_tab_id = created_id

        tabs = self.list_tabs(force=True)
        chosen: BrowserTab | None = next((t for t in tabs if t.tab_id == created_id), None)
        if chosen is None and created_dict is not None:
            chosen = BrowserTab(
                tab_id=created_id,
                title=clean_ui_text(str(created_dict.get("title") or "")),
                url=str(created_dict.get("url") or clean_url),
                ws_url=str(created_dict.get("webSocketDebuggerUrl") or ""),
                active=(not background),
                index=len(tabs),
            )
        if chosen is None:
            return (False, None, f"cdp new_tab created {created_id} but target not found in /json/list")

        if chosen.ws_url:
            self.last_ws_url = chosen.ws_url

        if (wait_until or "none").strip().lower() != "none":
            self.wait_for_load(
                chosen.tab_id,
                wait_until=wait_until,
                timeout_s=wait_timeout_s,
                expected_url=clean_url,
            )
            refreshed = self.list_tabs(force=True)
            updated = next((t for t in refreshed if t.tab_id == chosen.tab_id), None)
            if updated is not None:
                chosen = updated

        return (True, chosen, f"cdp_new_tab:{chosen.tab_id}")

    def new_tabs(
        self,
        urls: Sequence[str],
        *,
        background: bool = True,
        wait_until: str = "none",
        wait_timeout_s: float = 8.0,
        new_window: bool = False,
    ) -> list[tuple[bool, BrowserTab | None, str]]:
        """Batch-open multiple tabs via CDP with one target refresh and deterministic active-tab selection."""
        url_list = [(str(u or "about:blank").strip() or "about:blank") for u in urls]
        if not url_list:
            return []
        if not self.enabled:
            return [(False, None, "CDP bridge disabled or non-loopback URL") for _ in url_list]

        existing_tabs = self.list_tabs(force=False)
        remaining_slots = max(0, self.max_tabs - len(existing_tabs))
        prev_active = self._active_tab_id

        created_specs: list[tuple[int, str, str, dict[str, Any] | None, str]] = []
        for idx, clean_url in enumerate(url_list):
            if idx >= remaining_slots:
                created_specs.append(
                    (idx, clean_url, "", None, f"max_tabs limit reached ({self.max_tabs}); close a tab first")
                )
                continue
            # Create all as background initially, then deterministically activate the last if background=False
            tid, cdict, err = self._create_target_raw(
                clean_url,
                background=True,
                new_window=(new_window and idx == 0),
            )
            created_specs.append((idx, clean_url, tid, cdict, err))

        self.invalidate_cache()
        created_ids = [tid for _, _, tid, _, _ in created_specs if tid]
        if created_ids:
            if background and prev_active:
                self._active_tab_id = prev_active
            elif not background:
                final_active = created_ids[-1]
                self._active_tab_id = final_active
                try:
                    self._http_request(
                        f"{self.endpoint_url}/json/activate/{urllib.parse.quote(final_active, safe='')}",
                        "GET",
                        max(0.5, self.timeout_s * 2.0),
                    )
                except Exception:
                    pass

        all_tabs = self.list_tabs(force=True)
        tab_by_id = {t.tab_id: t for t in all_tabs}

        if (wait_until or "none").strip().lower() != "none" and created_ids:
            for _, clean_url, tid, _, _ in created_specs:
                if tid:
                    self.wait_for_load(tid, wait_until=wait_until, timeout_s=wait_timeout_s, expected_url=clean_url)
            all_tabs = self.list_tabs(force=True)
            tab_by_id = {t.tab_id: t for t in all_tabs}

        results: list[tuple[bool, BrowserTab | None, str]] = []
        for _, clean_url, tid, cdict, err in created_specs:
            if not tid:
                results.append((False, None, err or "cdp new_tab failed"))
                continue
            tab = tab_by_id.get(tid)
            if tab is None and cdict is not None:
                tab = BrowserTab(
                    tab_id=tid,
                    title=clean_ui_text(str(cdict.get("title") or "")),
                    url=str(cdict.get("url") or clean_url),
                    ws_url=str(cdict.get("webSocketDebuggerUrl") or ""),
                    active=(tid == self._active_tab_id),
                    index=len(all_tabs),
                )
            if tab is None:
                results.append((False, None, f"cdp new_tab created {tid} but target not found"))
            else:
                results.append((True, tab, f"cdp_new_tab:{tab.tab_id}"))
        return results

    def activate_tab(self, tab_ref: str | int) -> tuple[bool, BrowserTab | None, str]:
        """Switch the active CDP tab to `tab_ref` (ID, prefix, index, or title/URL query)."""
        if not self.enabled:
            return (False, None, "CDP bridge disabled or non-loopback URL")
        tab = self.resolve_tab(tab_ref, force=True)
        if tab is None:
            return (False, None, f"Tab not found: {tab_ref!r}")
        try:
            self._http_request(
                f"{self.endpoint_url}/json/activate/{urllib.parse.quote(tab.tab_id, safe='')}",
                "GET",
                max(0.8, self.timeout_s * 3.0),
            )
        except Exception as exc:
            # Try Page.bringToFront as fallback
            if tab.ws_url:
                try:
                    self._call_cdp(tab.ws_url, "Page.bringToFront", {}, timeout=max(0.8, self.timeout_s * 3.0))
                except Exception:
                    return (False, None, f"cdp activate_tab error: {exc}")
            else:
                return (False, None, f"cdp activate_tab error: {exc}")
        self._active_tab_id = tab.tab_id
        self.last_ws_url = tab.ws_url
        self.invalidate_cache()
        tab.active = True
        return (True, tab, f"cdp_switch_tab:{tab.tab_id}")

    def close_tab(self, tab_ref: str | int | None = None) -> tuple[bool, str, str]:
        """Close the specified tab (or active tab if omitted) and drop its pooled WebSocket."""
        if not self.enabled:
            return (False, "", "CDP bridge disabled or non-loopback URL")
        tab = self.resolve_tab(tab_ref, force=True)
        if tab is None:
            return (False, "", f"Tab not found: {tab_ref!r}")

        if tab.ws_url:
            self._discard_conn(tab.ws_url)

        try:
            self._http_request(
                f"{self.endpoint_url}/json/close/{urllib.parse.quote(tab.tab_id, safe='')}",
                "GET",
                max(0.8, self.timeout_s * 3.0),
            )
        except Exception as exc:
            browser_ws = self._get_browser_ws_url()
            if browser_ws:
                try:
                    self._call_cdp(
                        browser_ws,
                        "Target.closeTarget",
                        {"targetId": tab.tab_id},
                        timeout=max(0.8, self.timeout_s * 3.0),
                    )
                except Exception as exc2:
                    return (False, tab.tab_id, f"cdp close_tab error: {exc}; fallback: {exc2}")
            else:
                return (False, tab.tab_id, f"cdp close_tab error: {exc}")

        self.invalidate_cache()
        if self._active_tab_id == tab.tab_id:
            remaining = self.list_tabs(force=True)
            next_tab = next((t for t in remaining if t.tab_id != tab.tab_id), None)
            self._active_tab_id = next_tab.tab_id if next_tab is not None else ""
        return (True, tab.tab_id, f"cdp_close_tab:{tab.tab_id}")

    def capture_tab_screenshot(
        self,
        tab_id: str | int | None = None,
        *,
        active_window: Mapping[str, Any] | None = None,
        region: BBoxPx | None = None,
        quality: int = 75,
    ) -> Frame | None:
        """Capture a JPEG screenshot directly from a CDP tab (works headless & for background tabs)."""
        if not self.enabled:
            return None
        tab = self.resolve_tab(tab_id, active_window=active_window)
        if tab is None or not tab.ws_url:
            return None
        params: dict[str, Any] = {
            "format": "jpeg",
            "quality": max(10, min(95, int(quality))),
            "fromSurface": True,
        }
        if region is not None and region.w > 0 and region.h > 0:
            params["clip"] = {
                "x": max(0, int(region.x)),
                "y": max(0, int(region.y)),
                "width": max(1, int(region.w)),
                "height": max(1, int(region.h)),
                "scale": 1,
            }
        try:
            res = self._call_cdp(tab.ws_url, "Page.captureScreenshot", params, timeout=max(2.0, self.timeout_s * 6.0))
            b64_data = str(res.get("data") or "")
            if not b64_data:
                return None
            jpeg_bytes = base64.b64decode(b64_data)
            with Image.open(io.BytesIO(jpeg_bytes)) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                dhash = compute_dhash(rgb)
            self._frame_seq += 1
            crop_box = BBoxPx(region.x, region.y, w, h) if region is not None else None
            return Frame(
                jpeg_bytes=jpeg_bytes,
                width=w,
                height=h,
                timestamp=time.monotonic(),
                seq=self._frame_seq,
                dhash=dhash,
                crop_box=crop_box,
            )
        except Exception as exc:
            self.last_error = f"capture_tab_screenshot: {type(exc).__name__}: {exc}"
            return None

    def dispatch_key_event(
        self,
        keys: Sequence[str],
        *,
        tab_id: str | int | None = None,
        active_window: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Dispatch a keyboard key/chord directly to a CDP tab via Input.dispatchKeyEvent."""
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        clean_keys = [str(k).strip().lower() for k in keys if str(k).strip()]
        if not clean_keys:
            return (False, "No keys provided")
        tab = self.resolve_tab(tab_id, active_window=active_window)
        if tab is None or not tab.ws_url:
            return (False, "No matching CDP tab for key event")

        modifiers = 0
        primary = ""
        for k in clean_keys:
            bit = _CDP_MODIFIER_BITS.get(k)
            if bit is not None:
                modifiers |= bit
            else:
                primary = k
        if not primary:
            primary = clean_keys[-1]

        if primary in _CDP_KEY_DEFS:
            key_name, code_name, vk, text_ch = _CDP_KEY_DEFS[primary]
        elif len(primary) == 1:
            key_name = primary.upper() if (modifiers & 8) else primary
            code_name = f"Key{primary.upper()}" if primary.isalpha() else f"Digit{primary}" if primary.isdigit() else primary
            vk = ord(primary.upper())
            text_ch = "" if (modifiers & (1 | 2 | 4)) else key_name
        else:
            key_name = primary.capitalize()
            code_name = key_name
            vk = 0
            text_ch = ""

        timeout = max(0.8, self.timeout_s * 3.0)
        try:
            down_params: dict[str, Any] = {
                "type": "rawKeyDown",
                "key": key_name,
                "code": code_name,
                "modifiers": modifiers,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            }
            if text_ch:
                down_params["text"] = text_ch
                down_params["unmodifiedText"] = text_ch
            self._call_cdp(tab.ws_url, "Input.dispatchKeyEvent", down_params, timeout=timeout)
            if text_ch and not (modifiers & (1 | 2 | 4)):
                self._call_cdp(
                    tab.ws_url,
                    "Input.dispatchKeyEvent",
                    {"type": "char", "text": text_ch, "key": key_name, "modifiers": modifiers},
                    timeout=timeout,
                )
            self._call_cdp(
                tab.ws_url,
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": key_name,
                    "code": code_name,
                    "modifiers": modifiers,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                },
                timeout=timeout,
            )
            return (True, f"cdp_press:{'+'.join(clean_keys)}")
        except Exception as exc:
            return (False, f"cdp press error: {exc}")

    def insert_text(
        self,
        text: str,
        *,
        tab_id: str | int | None = None,
        active_window: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Insert text (including CJK/Unicode) into the focused element of a CDP tab."""
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        tab = self.resolve_tab(tab_id, active_window=active_window)
        if tab is None or not tab.ws_url:
            return (False, "No matching CDP tab for insert_text")
        try:
            self._call_cdp(
                tab.ws_url,
                "Input.insertText",
                {"text": text},
                timeout=max(0.8, self.timeout_s * 3.0),
            )
            return (True, f"cdp_insert_text:{len(text)}")
        except Exception as exc:
            return (False, f"cdp insert_text error: {exc}")

    def scroll_tab(
        self,
        dx: int,
        dy: int,
        *,
        tab_id: str | int | None = None,
        active_window: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Scroll a specific CDP tab without requiring an element handle."""
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        tab = self.resolve_tab(tab_id, active_window=active_window)
        if tab is None or not tab.ws_url:
            return (False, "No matching CDP tab for scroll")
        dx_px = int(dx) * 80
        dy_px = -int(dy) * 120
        expr = f"(() => {{ window.scrollBy({{left: {dx_px}, top: {dy_px}, behavior: 'instant'}}); return {{ok: true, detail: 'cdp_scroll'}}; }})()"
        try:
            res = self._eval_js(tab.ws_url, expr, max(0.8, self.timeout_s * 3.0))
            if isinstance(res, dict) and res.get("ok"):
                return (True, f"cdp scroll ({dx_px}, {dy_px})")
            return (False, f"cdp scroll failed: {res}")
        except Exception as exc:
            return (False, f"cdp scroll error: {exc}")

    def read_dom_nodes(
        self,
        *,
        active_window: Mapping[str, Any] | None = None,
        max_nodes: int = 200,
        root_selector: str | None = None,
        exclude_selectors: Sequence[str] | None = None,
        tab_id: str | int | None = None,
    ) -> list[RawAXNode]:
        """Extract visible DOM nodes from a Chromium tab (active or background `tab_id`) as RawAXNodes."""
        if not self.enabled:
            return []
        active = dict(active_window or {})
        app_name = str(active.get("app_name") or "")
        win_title = str(active.get("window_title") or "")
        # When an explicit non-browser OS app is active and no explicit tab_id is requested, stay out of its way.
        if tab_id is None and (app_name or win_title) and not is_chromium_browser(app_name, win_title):
            return []

        ok, _, pages = self.probe()
        if not ok or not pages:
            return []
        if tab_id is not None:
            resolved_tab = self.resolve_tab(tab_id, active_window=active)
            if resolved_tab is None:
                return []
            target = {
                "id": resolved_tab.tab_id,
                "title": resolved_tab.title,
                "url": resolved_tab.url,
                "webSocketDebuggerUrl": resolved_tab.ws_url,
            }
        else:
            if not win_title and self._active_tab_id:
                target = next((p for p in pages if str(p.get("id") or "") == self._active_tab_id), None)
                if target is None:
                    target = self.match_target(pages, win_title)
            else:
                target = self.match_target(pages, win_title)
        if target is None:
            return []
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return []
        target_id = str(target.get("id") or "")
        self.last_ws_url = ws_url

        eff_root = self._root_selector if root_selector is None else str(root_selector or "").strip()
        eff_excludes = (
            list(self._exclude_selectors)
            if exclude_selectors is None
            else [str(s).strip() for s in exclude_selectors if str(s).strip()]
        )
        if not eff_root and not eff_excludes and self._scope_resolver is not None:
            target_url = str(target.get("url") or "")
            if target_url:
                try:
                    res_root, res_excludes = self._scope_resolver(target_url)
                    eff_root = str(res_root or "").strip()
                    eff_excludes = [str(s).strip() for s in res_excludes if str(s).strip()]
                except Exception:
                    pass

        expr = (
            _DOM_EXTRACT_JS.replace("__MAX_NODES__", str(max(1, int(max_nodes))))
            .replace("__ROOT_SELECTOR__", json.dumps(eff_root))
            .replace("__EXCLUDE_SELECTORS__", json.dumps(eff_excludes))
        )
        try:
            data = self._eval_js(ws_url, expr, max(0.8, self.timeout_s * 3.0))
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return []

        if not isinstance(data, dict):
            return []

        raw_items = data.get("nodes") or []
        if not isinstance(raw_items, list):
            return []

        win_bbox = active.get("bbox")
        vp = data.get("viewport") or [1280, 720]
        screen_origin = data.get("screen_origin") or [0, 0]
        if tab_id is None and isinstance(win_bbox, BBoxPx) and len(vp) == 2:
            vw, vh = max(1, int(vp[0])), max(1, int(vp[1]))
            origin_x = win_bbox.x + max(0, (win_bbox.w - vw) // 2)
            origin_y = win_bbox.y + max(0, win_bbox.h - vh)
        elif tab_id is not None:
            origin_x = 0
            origin_y = 0
        else:
            origin_x = int(screen_origin[0]) if len(screen_origin) >= 1 else 0
            origin_y = int(screen_origin[1]) if len(screen_origin) >= 2 else 0

        if tab_id is not None:
            win_id = target_id or "cdp_tab"
        else:
            win_id = str(active.get("window_id") or target_id or "cdp_tab")
        pid = int(active.get("pid") or 0)
        page_title = clean_ui_text(str(data.get("title") or target.get("title") or win_title))
        page_url = str(data.get("url") or target.get("url") or "")

        out: list[RawAXNode] = []
        for idx, item in enumerate(raw_items[:max_nodes]):
            if not isinstance(item, dict):
                continue
            rect = item.get("rect")
            if not isinstance(rect, list) or len(rect) != 4:
                continue
            try:
                rx, ry, rw, rh = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
            except (TypeError, ValueError):
                continue
            if rw <= 0 or rh <= 0:
                continue

            raw_role = str(item.get("raw_role") or "static").lower()
            role = _CDP_ROLE_MAP.get(raw_role, "static")
            ref = str(item.get("ref") or "")
            aid = clean_ui_text(str(item.get("automation_id") or ""))
            out.append(
                RawAXNode(
                    window_id=win_id,
                    role=role,
                    raw_role=f"cdp:{raw_role}",
                    bbox_px=BBoxPx(origin_x + rx, origin_y + ry, rw, rh),
                    label=clean_ui_text(str(item.get("label") or "")),
                    value=clean_ui_text(str(item.get("value") or "")),
                    automation_id=aid or ref,
                    path=str(item.get("path") or f"cdp/node[{idx}]"),
                    editable=bool(item.get("editable", False)),
                    enabled=bool(item.get("enabled", True)),
                    focused=bool(item.get("focused", False)),
                    dialog_context=clean_ui_text(str(item.get("dialog_context") or "")),
                    window_title=page_title or win_title,
                    app_name=app_name or "chromium",
                    pid=pid,
                    native_handle=CDPNodeHandle(
                        ws_url=ws_url,
                        ref=ref,
                        automation_id=aid,
                        raw_role=raw_role,
                        tab_id=target_id,
                    ),
                    page_url=page_url,
                    landmark=str(item.get("region") or "").strip().lower(),
                )
            )
        return out

    def _dispatch_trusted_mouse_click(self, ws_url: str, x: float, y: float, *, double: bool = False) -> tuple[bool, str]:
        clicks = 2 if double else 1
        timeout = max(0.8, self.timeout_s * 3.0)
        try:
            self._call_cdp(
                ws_url,
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": float(x), "y": float(y)},
                timeout=timeout,
            )
            for c in range(1, clicks + 1):
                self._call_cdp(
                    ws_url,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mousePressed",
                        "x": float(x),
                        "y": float(y),
                        "button": "left",
                        "clickCount": c,
                    },
                    timeout=timeout,
                )
                self._call_cdp(
                    ws_url,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": float(x),
                        "y": float(y),
                        "button": "left",
                        "clickCount": c,
                    },
                    timeout=timeout,
                )
            return (True, "cdp_double" if double else "cdp_click")
        except Exception as exc:
            return (False, f"cdp trusted click error: {exc}")

    def act_node(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        """Execute cursorless Tier 0.5 DOM action (`click`, `double`, `focus`, `fill`, `type`, `scroll`, `press`)."""
        handle = node.native_handle
        if not isinstance(handle, CDPNodeHandle):
            return (False, "Node does not carry a CDPNodeHandle")

        verb = command.verb
        if verb == "scroll":
            dx_px = int(command.dx) * 80
            dy_px = -int(command.dy) * 120
            expr = f"(() => {{ window.scrollBy({{left: {dx_px}, top: {dy_px}, behavior: 'instant'}}); return {{ok: true, detail: 'cdp_scroll'}}; }})()"
            try:
                res = self._eval_js(handle.ws_url, expr, max(0.8, self.timeout_s * 3.0))
                if isinstance(res, dict) and res.get("ok"):
                    return (True, f"cdp scroll ({dx_px}, {dy_px})")
                return (False, f"cdp scroll failed: {res}")
            except Exception as exc:
                return (False, f"cdp scroll error: {exc}")

        if verb == "press":
            return self.dispatch_key_event(command.keys, tab_id=handle.tab_id or None)

        if verb not in {"click", "double", "focus", "fill", "type"}:
            return (False, f"Unsupported CDP verb: {verb!r}")

        ref_js = json.dumps(handle.ref)
        aid_js = json.dumps(handle.automation_id)
        verb_js = json.dumps(verb)
        text_js = json.dumps(command.text or "")
        use_trusted = bool(
            self.trusted_click
            and verb in {"click", "double"}
            and not self._custom_ws_eval
            and self._ws_eval is _sync_cdp_ws_eval
        )
        trusted_js = "true" if use_trusted else "false"
        css_esc_js = r"""const cssEsc = (s) => (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(s) : String(s).replace(/([!"#$%&'()*+,./:;<=>?@[\\\]^`{|}~])/g, '\\$1');"""

        expr = f"""
(() => {{
  const ref = {ref_js};
  const aid = {aid_js};
  const wantTrusted = {trusted_js};
  {css_esc_js}
  const findDeep = (root, frames, depth) => {{
    if (!root || depth > 6) return null;
    try {{
      let el = ref ? root.querySelector('[data-sky-ref="' + cssEsc(ref) + '"]') : null;
      if (!el && aid) {{
        el = (root.getElementById ? root.getElementById(aid) : null)
          || root.querySelector('[id="' + cssEsc(aid) + '"]')
          || root.querySelector('[data-testid="' + cssEsc(aid) + '"]');
      }}
      if (el) return {{el, frames}};
      const stack = [];
      const kids = root.children || [];
      for (let i = kids.length - 1; i >= 0; i--) stack.push(kids[i]);
      while (stack.length > 0) {{
        const cur = stack.pop();
        if (!cur) continue;
        if (cur.shadowRoot) {{
          const hit = findDeep(cur.shadowRoot, frames, depth + 1);
          if (hit) return hit;
        }}
        if ((cur.tagName || '').toLowerCase() === 'iframe') {{
          try {{
            if (cur.contentDocument) {{
              const hit = findDeep(cur.contentDocument, frames.concat([cur]), depth + 1);
              if (hit) return hit;
            }}
          }} catch (_) {{}}
        }}
        const ck = cur.children || [];
        for (let i = ck.length - 1; i >= 0; i--) stack.push(ck[i]);
      }}
    }} catch (_) {{}}
    return null;
  }};
  const found = findDeep(document, [], 0);
  const el = found ? found.el : null;
  if (!el) return {{ok: false, detail: 'cdp_element_not_found'}};
  const verb = {verb_js};
  if (verb === 'focus') {{
    el.focus();
    return {{ok: true, detail: 'cdp_focused'}};
  }}
  if (verb === 'click' || verb === 'double') {{
    for (const fr of (found.frames || [])) {{
      try {{ fr.scrollIntoView({{block: 'center', inline: 'nearest'}}); }} catch (_) {{}}
    }}
    el.scrollIntoView({{block: 'nearest', inline: 'nearest'}});
    if (wantTrusted) {{
      let ox = 0;
      let oy = 0;
      for (const fr of (found.frames || [])) {{
        const ir = fr.getBoundingClientRect();
        ox += ir.left + (fr.clientLeft || 0);
        oy += ir.top + (fr.clientTop || 0);
      }}
      const r = el.getBoundingClientRect();
      if (r && r.width >= 1 && r.height >= 1) {{
        return {{
          ok: true,
          detail: 'cdp_trusted_coords',
          trusted_xy: [ox + r.left + r.width / 2, oy + r.top + r.height / 2]
        }};
      }}
    }}
    el.focus();
    el.click();
    if (verb === 'double') el.dispatchEvent(new MouseEvent('dblclick', {{bubbles: true, cancelable: true}}));
    return {{ok: true, detail: 'cdp_' + verb}};
  }}
  if (verb === 'fill' || verb === 'type') {{
    const text = {text_js};
    el.focus();
    if (el.tagName === 'SELECT') {{
      const targetLow = String(text).trim().toLowerCase();
      let matchedVal = null;
      const opts = Array.from(el.options || []);
      for (const opt of opts) {{
        if (opt.value === text || opt.text.trim() === text) {{ matchedVal = opt.value; break; }}
      }}
      if (matchedVal === null) {{
        for (const opt of opts) {{
          if (opt.value.toLowerCase() === targetLow || opt.text.trim().toLowerCase() === targetLow) {{ matchedVal = opt.value; break; }}
        }}
      }}
      if (matchedVal === null && targetLow) {{
        for (const opt of opts) {{
          if (opt.text.trim().toLowerCase().includes(targetLow)) {{ matchedVal = opt.value; break; }}
        }}
      }}
      el.value = matchedVal !== null ? matchedVal : text;
    }} else if (el.isContentEditable) {{
      el.textContent = (verb === 'type') ? ((el.textContent || '') + text) : text;
    }} else {{
      const nextVal = (verb === 'type') ? ((el.value || '') + text) : text;
      const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      if (setter) setter.call(el, nextVal);
      else el.value = nextVal;
    }}
    el.dispatchEvent(new Event('input', {{bubbles: true}}));
    el.dispatchEvent(new Event('change', {{bubbles: true}}));
    return {{ok: true, detail: 'cdp_' + verb}};
  }}
  return {{ok: false, detail: 'unsupported_verb'}};
}})()
"""
        try:
            res = self._eval_js(handle.ws_url, expr, max(0.8, self.timeout_s * 3.0))
            if isinstance(res, dict):
                if res.get("ok") and res.get("detail") == "cdp_trusted_coords":
                    xy = res.get("trusted_xy")
                    if isinstance(xy, list) and len(xy) == 2:
                        return self._dispatch_trusted_mouse_click(
                            handle.ws_url,
                            float(xy[0]),
                            float(xy[1]),
                            double=(verb == "double"),
                        )
                return (bool(res.get("ok")), str(res.get("detail") or ""))
            return (False, f"cdp returned unexpected payload: {res!r}")
        except Exception as exc:
            return (False, f"cdp error: {exc}")

    def navigate(
        self,
        url: str,
        active_window: Mapping[str, Any] | None = None,
        *,
        tab_id: str | int | None = None,
        wait_until: str = "none",
        wait_timeout_s: float = 8.0,
    ) -> tuple[bool, str]:
        """Navigate a Chromium tab (active or explicit `tab_id`) to `url` in-place via CDP."""
        clean_url = (url or "").strip()
        if not clean_url:
            return (False, "navigate requires a URL")
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        active = dict(active_window or {})
        app_name = str(active.get("app_name") or "")
        win_title = str(active.get("window_title") or "")
        if tab_id is None and (app_name or win_title) and not is_chromium_browser(app_name, win_title):
            return (False, f"Active window {app_name!r} is not a Chromium browser")

        ok, detail, pages = self.probe()
        if not ok or not pages:
            return (False, detail or "CDP endpoint unavailable")
        resolved_tab_id = ""
        if tab_id is not None:
            resolved_tab = self.resolve_tab(tab_id, active_window=active)
            if resolved_tab is None:
                return (False, f"No matching CDP tab: {tab_id!r}")
            ws_url = resolved_tab.ws_url
            resolved_tab_id = resolved_tab.tab_id
        else:
            if not win_title and self._active_tab_id:
                target = next((p for p in pages if str(p.get("id") or "") == self._active_tab_id), None)
                if target is None:
                    target = self.match_target(pages, win_title)
            else:
                target = self.match_target(pages, win_title)
            if target is None:
                return (False, "No matching CDP page target")
            ws_url = str(target.get("webSocketDebuggerUrl") or "")
            resolved_tab_id = str(target.get("id") or "")
        if not ws_url:
            return (False, "CDP page target missing webSocketDebuggerUrl")
        self.last_ws_url = ws_url

        if not self._custom_ws_eval and self._ws_eval is _sync_cdp_ws_eval:
            try:
                res = self._call_cdp(
                    ws_url,
                    "Page.navigate",
                    {"url": clean_url},
                    timeout=max(2.0, self.timeout_s * 6.0),
                )
                if res.get("errorText"):
                    return (False, f"cdp navigate failed: {res['errorText']}")
                self.invalidate_cache()
                if (wait_until or "none").strip().lower() != "none":
                    self.wait_for_load(
                        resolved_tab_id or tab_id,
                        wait_until=wait_until,
                        timeout_s=wait_timeout_s,
                        expected_url=clean_url,
                    )
                return (True, f"cdp_navigate:{clean_url}")
            except Exception as exc:
                return (False, f"cdp navigate error: {exc}")

        url_js = json.dumps(clean_url)
        expr = f"(() => {{ window.location.assign({url_js}); return {{ok: true, detail: 'cdp_navigate'}}; }})()"
        try:
            res = self._eval_js(ws_url, expr, max(0.8, self.timeout_s * 3.0))
            if isinstance(res, dict) and res.get("ok"):
                self.invalidate_cache()
                if (wait_until or "none").strip().lower() != "none":
                    self.wait_for_load(
                        resolved_tab_id or tab_id,
                        wait_until=wait_until,
                        timeout_s=wait_timeout_s,
                        expected_url=clean_url,
                    )
                return (True, f"cdp_navigate:{clean_url}")
            return (False, f"cdp navigate failed: {res!r}")
        except Exception as exc:
            return (False, f"cdp navigate error: {exc}")

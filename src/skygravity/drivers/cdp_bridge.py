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

from skygravity.core.contracts import BBoxPx, Command, Frame, RawAXNode, SceneNode, clean_ui_text
from skygravity.drivers._utils import compute_dhash
from skygravity.perception.page_profiles import sanitize_page_url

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
    "status": "static",
    "alert": "static",
    "region": "static",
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
    '[role="status"]',
    '[role="alert"]',
    '[role="region"]',
    '[aria-live]',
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
  const els = scopeRoot.querySelectorAll(selector);
  const nodes = [];
  const active = document.activeElement;

  for (let i = 0; i < els.length && nodes.length < maxNodes; i++) {
    const el = els[i];
    if (seen.has(el)) continue;
    seen.add(el);
    if (Array.isArray(excludeSelectors) && excludeSelectors.length > 0) {
      let excluded = false;
      for (let k = 0; k < excludeSelectors.length; k++) {
        const exSel = excludeSelectors[k];
        if (!exSel) continue;
        try {
          if (el.closest(exSel)) { excluded = true; break; }
        } catch (_) {}
      }
      if (excluded) continue;
    }
    const r = el.getBoundingClientRect();
    if (!r || r.width < 2 || r.height < 2) continue;
    if (r.bottom < 0 || r.right < 0 || r.top > vh || r.left > vw) continue;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
      continue;
    }

    const tag = (el.tagName || '').toLowerCase();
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
    let val = (typeof el.value === 'string' ? el.value : '').slice(0, 180);
    if (
      !editable &&
      !val &&
      ariaLabel &&
      text &&
      text !== ariaLabel &&
      (['region', 'status', 'alert', 'dialog', 'article'].includes(rawRole) || el.hasAttribute('aria-live'))
    ) {
      val = text.slice(0, 180);
    }

    if (!label && !val && !editable && rawRole !== 'canvas') continue;

    let ref = el.getAttribute('data-sky-ref');
    if (!ref || usedRefs.has(ref)) {
      window.__skyRefSeq = (window.__skyRefSeq || 0) + 1;
      ref = 'sky_' + window.__skyRefSeq + '_' + tag;
      try { el.setAttribute('data-sky-ref', ref); } catch (_) {}
    }
    usedRefs.add(ref);

    const dialogEl = el.closest('[role="dialog"], dialog');
    const dialogCtx = dialogEl ? (dialogEl.getAttribute('aria-label') || 'dialog').slice(0, 80) : '';

    nodes.push({
      ref,
      raw_role: rawRole,
      label,
      value: val,
      editable,
      enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
      focused: el === active,
      dialog_context: dialogCtx,
      automation_id: el.id || el.getAttribute('data-testid') || el.getAttribute('name') || '',
      rect: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
      path: 'cdp/' + tag + '[' + i + ']'
    });
  }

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


def _default_http_get_json(url: str, timeout: float = 0.25) -> Any:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=max(0.05, float(timeout))) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _default_http_request_json(url: str, method: str = "GET", timeout: float = 0.5) -> Any:
    req = urllib.request.Request(url, method=method.upper())
    with urllib.request.urlopen(req, timeout=max(0.05, float(timeout))) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"text": raw}


class _CDPWebSocketConnection:
    """Thread-safe synchronous RFC 6455 loopback WebSocket client for CDP Runtime.evaluate."""

    def __init__(self, ws_url: str, timeout: float = 1.0) -> None:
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

    def call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        t = max(0.1, float(self._timeout if timeout is None else timeout))
        with self._lock:
            try:
                if self._sock is None:
                    self._connect_locked(t)
                else:
                    self._sock.settimeout(t)

                self._req_id += 1
                req_id = self._req_id
                self._send_text_locked(
                    json.dumps(
                        {
                            "id": req_id,
                            "method": method,
                            "params": dict(params or {}),
                        },
                        ensure_ascii=False,
                    )
                )

                deadline = time.monotonic() + t
                while time.monotonic() < deadline:
                    raw_msg = self._recv_message_locked()
                    parsed_msg = json.loads(raw_msg)
                    if parsed_msg.get("id") != req_id:
                        continue
                    if "error" in parsed_msg:
                        raise RuntimeError(str(parsed_msg["error"]))
                    result_obj = parsed_msg.get("result") or {}
                    return result_obj if isinstance(result_obj, dict) else {}
                raise TimeoutError(f"Timed out waiting for CDP {method} response")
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


class CDPBrowserBridge:
    """Tier 0.5 bridge exposing live Chromium DOM nodes and cursorless DOM actions via CDP."""

    _WS_POOL_MAX = 16

    def __init__(
        self,
        endpoint_url: str | None = None,
        *,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 0.35,
        backoff_s: float = 3.0,
        target_cache_ttl_s: float = 1.0,
        http_get_json: Callable[[str, float], Any] | None = None,
        http_request_json: Callable[[str, str, float], Any] | None = None,
        ws_eval: Callable[[str, str, float], Any] | None = None,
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
        self._custom_http_get_json = http_get_json is not None
        self._http_get_json = http_get_json or _default_http_get_json
        self._custom_http_request_json = http_request_json is not None
        self._http_request_json = http_request_json or _default_http_request_json
        self._custom_ws_eval = ws_eval is not None
        self._ws_eval = ws_eval or _sync_cdp_ws_eval
        self._pool_lock = threading.Lock()
        self._ws_pool: dict[str, _CDPWebSocketConnection] = {}
        self._probe_lock = threading.Lock()
        self._tab_frame_seq: int = 0
        self._unavailable_until: float = 0.0
        self._cached_pages: list[dict[str, Any]] = []
        self._cached_detail: str = ""
        self._cached_at: float | None = None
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

    def _get_pooled_conn(self, ws_url: str, timeout: float) -> _CDPWebSocketConnection:
        evicted: _CDPWebSocketConnection | None = None
        with self._pool_lock:
            conn = self._ws_pool.pop(ws_url, None)
            if conn is not None:
                self._ws_pool[ws_url] = conn
                return conn
            if len(self._ws_pool) >= self._WS_POOL_MAX:
                oldest_url = next(iter(self._ws_pool))
                evicted = self._ws_pool.pop(oldest_url, None)
            conn = _CDPWebSocketConnection(ws_url, timeout=timeout)
            self._ws_pool[ws_url] = conn
        if evicted is not None:
            try:
                evicted.close()
            except Exception:
                pass
        return conn

    def _evict_pooled_conn(self, ws_url: str, conn: _CDPWebSocketConnection | None = None) -> None:
        if not ws_url:
            return
        removed: _CDPWebSocketConnection | None = None
        with self._pool_lock:
            existing = self._ws_pool.get(ws_url)
            if existing is not None and (conn is None or existing is conn):
                removed = self._ws_pool.pop(ws_url, None)
        if removed is not None:
            try:
                removed.close()
            except Exception:
                pass

    def close(self) -> None:
        """Close all open persistent loopback CDP WebSocket connections."""
        with self._pool_lock:
            conns = list(self._ws_pool.values())
            self._ws_pool.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def _call_cdp(
        self,
        ws_url: str,
        method: str,
        params: Mapping[str, Any] | None = None,
        timeout: float = 1.0,
    ) -> dict[str, Any]:
        for attempt in range(2):
            conn = self._get_pooled_conn(ws_url, timeout=timeout)
            try:
                return conn.call(method, params, timeout=timeout)
            except (ConnectionError, OSError, TimeoutError):
                self._evict_pooled_conn(ws_url, conn)
                if attempt == 1:
                    raise
        raise ConnectionError(f"CDP WebSocket {method} failed")

    def _eval_js(self, ws_url: str, expression: str, timeout: float) -> Any:
        if self._custom_ws_eval or self._ws_eval is not _sync_cdp_ws_eval:
            return self._ws_eval(ws_url, expression, timeout)
        for attempt in range(2):
            conn = self._get_pooled_conn(ws_url, timeout=timeout)
            try:
                return conn.evaluate(expression, timeout=timeout)
            except (ConnectionError, OSError, TimeoutError):
                self._evict_pooled_conn(ws_url, conn)
                if attempt == 1:
                    raise
        raise ConnectionError("CDP WebSocket evaluation failed")

    def probe(self, *, force: bool = False) -> tuple[bool, str, list[dict[str, Any]]]:
        """Check whether a local CDP endpoint is reachable and return available page targets."""
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL", [])
        now = time.monotonic()
        with self._probe_lock:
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
                with self._probe_lock:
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
            detail = f"CDP reachable at {self.endpoint_url} ({len(pages)} page targets)"
            with self._probe_lock:
                self.last_error = ""
                self._unavailable_until = 0.0
                self._cached_pages = [dict(p) for p in pages]
                self._cached_detail = detail
                self._cached_at = now
            return (True, detail, pages)
        except Exception as exc:
            err_str = f"{type(exc).__name__}: {exc}"
            with self._probe_lock:
                self.last_error = err_str
                self._unavailable_until = now + self.backoff_s
                self._cached_at = None
                self._cached_pages = []
            return (False, f"CDP unreachable at {self.endpoint_url} ({err_str})", [])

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

    def list_tabs(self, *, force: bool = False) -> list[dict[str, Any]]:
        """List available CDP page tabs with sanitized metadata."""
        ok, _, pages = self.probe(force=force)
        if not ok:
            return []
        tabs: list[dict[str, Any]] = []
        for p in pages:
            tab_id = str(p.get("id") or "")
            if not tab_id:
                continue
            tabs.append(
                {
                    "tab_id": tab_id,
                    "title": clean_ui_text(str(p.get("title") or "")),
                    "url": sanitize_page_url(str(p.get("url") or "")),
                    "ws_url": str(p.get("webSocketDebuggerUrl") or ""),
                }
            )
        return tabs

    def resolve_tab(self, tab_id: str, *, force: bool = False) -> dict[str, Any] | None:
        """Find a CDP page target by exact ID or unique prefix (len >= 6), refreshing once if needed."""
        tid = str(tab_id or "").strip()
        if not tid or not self.enabled:
            return None

        def _match(pages: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
            for p in pages:
                if str(p.get("id") or "") == tid:
                    return dict(p)
            if len(tid) >= 6:
                matches = [p for p in pages if str(p.get("id") or "").startswith(tid)]
                if len(matches) == 1:
                    return dict(matches[0])
            return None

        ok, _, pages = self.probe(force=force)
        if ok:
            hit = _match(pages)
            if hit is not None:
                return hit
        if not force:
            ok2, _, pages2 = self.probe(force=True)
            if ok2:
                return _match(pages2)
        return None

    def open_tab(self, url: str = "about:blank", *, background: bool = True) -> dict[str, Any]:
        """Open a new browser tab via CDP (preferring background Target.createTarget without stealing focus)."""
        raw_url = str(url or "about:blank").strip() or "about:blank"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_url):
            raise ValueError(f"Refusing control characters in tab URL: {raw_url!r}")
        if raw_url != "about:blank" and not raw_url.lower().startswith(("http://", "https://")):
            raise ValueError(f"Refusing non-HTTP(S) tab URL: {raw_url!r}")
        if not self.enabled:
            raise RuntimeError("CDP bridge disabled or non-loopback URL")

        # Strategy 1: True background tab via browser-level Target.createTarget
        if background and not self._custom_ws_eval:
            try:
                ver = self._http_get_json(f"{self.endpoint_url}/json/version", self.timeout_s)
                if isinstance(ver, Mapping):
                    browser_ws = str(ver.get("webSocketDebuggerUrl") or "")
                    if browser_ws.startswith(("ws://", "wss://")) and _is_loopback_url(browser_ws):
                        conn = _CDPWebSocketConnection(browser_ws, timeout=max(0.8, self.timeout_s * 3.0))
                        try:
                            res = conn.call("Target.createTarget", {"url": raw_url, "background": True})
                        finally:
                            conn.close()
                        target_id = str(res.get("targetId") or "")
                        if target_id:
                            ok, _, pages = self.probe(force=True)
                            matched = (
                                next((p for p in pages if str(p.get("id") or "") == target_id), None)
                                if ok
                                else None
                            )
                            return {
                                "tab_id": target_id,
                                "title": clean_ui_text(str((matched or {}).get("title") or "")),
                                "url": sanitize_page_url(str((matched or {}).get("url") or raw_url)),
                            }
            except Exception:
                pass

        # Strategy 2: Fallback to /json/new (PUT -> GET)
        new_url = f"{self.endpoint_url}/json/new?{urllib.parse.quote(raw_url, safe=':/?&=%')}"
        req_timeout = max(0.5, self.timeout_s * 2.0)
        resp: Any
        if self._custom_http_request_json:
            try:
                resp = self._http_request_json(new_url, "PUT", req_timeout)
            except Exception:
                resp = self._http_request_json(new_url, "GET", req_timeout)
        elif self._custom_http_get_json:
            resp = self._http_get_json(new_url, req_timeout)
        else:
            try:
                resp = self._http_request_json(new_url, "PUT", req_timeout)
            except Exception:
                resp = self._http_request_json(new_url, "GET", req_timeout)

        if not isinstance(resp, Mapping) or not resp.get("id"):
            raise RuntimeError(f"CDP /json/new returned invalid payload: {resp!r}")

        with self._probe_lock:
            self._cached_at = None
            self._unavailable_until = 0.0
        return {
            "tab_id": str(resp["id"]),
            "title": clean_ui_text(str(resp.get("title") or "")),
            "url": sanitize_page_url(str(resp.get("url") or raw_url)),
        }

    def close_tab(self, tab_id: str) -> bool:
        """Close a CDP tab by ID, evicting any pooled WebSocket connection."""
        tid = str(tab_id or "").strip()
        if not tid or not self.enabled:
            return False
        target = self.resolve_tab(tid)
        resolved_id = str(target.get("id") or tid) if target is not None else tid
        if target is not None:
            ws_url = str(target.get("webSocketDebuggerUrl") or "")
            if ws_url:
                self._evict_pooled_conn(ws_url)
        close_url = f"{self.endpoint_url}/json/close/{urllib.parse.quote(resolved_id, safe='')}"
        req_timeout = max(0.5, self.timeout_s * 2.0)
        try:
            if self._custom_http_request_json:
                self._http_request_json(close_url, "GET", req_timeout)
            elif self._custom_http_get_json:
                self._http_get_json(close_url, req_timeout)
            else:
                self._http_request_json(close_url, "GET", req_timeout)
        except Exception:
            if target is None:
                return False
            raise
        with self._probe_lock:
            self._cached_at = None
        return True

    @staticmethod
    def _build_raw_ax_nodes(
        raw_items: Sequence[Any],
        *,
        max_nodes: int,
        origin_x: int,
        origin_y: int,
        win_id: str,
        pid: int,
        page_title: str,
        win_title: str,
        app_name: str,
        ws_url: str,
        page_url: str,
    ) -> list[RawAXNode]:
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
                    ),
                    page_url=page_url,
                )
            )
        return out

    def read_dom_nodes(
        self,
        *,
        active_window: Mapping[str, Any],
        max_nodes: int = 200,
        root_selector: str | None = None,
        exclude_selectors: Sequence[str] | None = None,
    ) -> list[RawAXNode]:
        """Extract visible DOM nodes from the active Chromium tab as RawAXNodes."""
        app_name = str(active_window.get("app_name") or "")
        win_title = str(active_window.get("window_title") or "")
        if not self.enabled or not is_chromium_browser(app_name, win_title):
            return []

        ok, _, pages = self.probe()
        if not ok or not pages:
            return []
        target = self.match_target(pages, win_title)
        if target is None:
            return []
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return []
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

        win_bbox = active_window.get("bbox")
        vp = data.get("viewport") or [1280, 720]
        screen_origin = data.get("screen_origin") or [0, 0]
        if isinstance(win_bbox, BBoxPx) and len(vp) == 2:
            vw, vh = max(1, int(vp[0])), max(1, int(vp[1]))
            origin_x = win_bbox.x + max(0, (win_bbox.w - vw) // 2)
            origin_y = win_bbox.y + max(0, win_bbox.h - vh)
        else:
            origin_x = int(screen_origin[0]) if len(screen_origin) >= 1 else 0
            origin_y = int(screen_origin[1]) if len(screen_origin) >= 2 else 0

        win_id = str(active_window.get("window_id") or target.get("id") or "cdp_tab")
        pid = int(active_window.get("pid") or 0)
        page_title = clean_ui_text(str(data.get("title") or win_title))
        page_url = str(data.get("url") or "")
        return self._build_raw_ax_nodes(
            raw_items,
            max_nodes=max_nodes,
            origin_x=origin_x,
            origin_y=origin_y,
            win_id=win_id,
            pid=pid,
            page_title=page_title,
            win_title=win_title,
            app_name=app_name or "chromium",
            ws_url=ws_url,
            page_url=page_url,
        )

    def read_dom_nodes_for_tab(
        self,
        tab_id: str,
        *,
        max_nodes: int = 200,
        root_selector: str = "",
        exclude_selectors: Sequence[str] = (),
    ) -> tuple[dict[str, Any], list[RawAXNode]]:
        """Thread-safely extract visible DOM nodes from a specific CDP tab without touching shared scope state."""
        if not self.enabled:
            raise RuntimeError("CDP bridge disabled or non-loopback URL")
        target = self.resolve_tab(tab_id)
        if target is None:
            raise KeyError(f"CDP tab not found: {tab_id!r}")
        target_id = str(target.get("id") or tab_id)
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raise KeyError(f"CDP tab missing webSocketDebuggerUrl: {tab_id!r}")

        eff_root = str(root_selector or "").strip()
        eff_excludes = [str(s).strip() for s in exclude_selectors if str(s).strip()]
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
        data = self._eval_js(ws_url, expr, max(0.8, self.timeout_s * 3.0))
        if not isinstance(data, dict):
            fallback_meta = {
                "tab_id": target_id,
                "title": clean_ui_text(str(target.get("title") or "")),
                "url": str(target.get("url") or ""),
                "ws_url": ws_url,
                "viewport": (1280, 720),
            }
            return (fallback_meta, [])

        raw_items = data.get("nodes") or []
        if not isinstance(raw_items, list):
            raw_items = []
        vp = data.get("viewport") or [1280, 720]
        vw = max(1, int(vp[0])) if isinstance(vp, (list, tuple)) and len(vp) >= 1 else 1280
        vh = max(1, int(vp[1])) if isinstance(vp, (list, tuple)) and len(vp) >= 2 else 720
        page_title = clean_ui_text(str(data.get("title") or target.get("title") or ""))
        raw_url = str(data.get("url") or target.get("url") or "")
        tab_meta = {
            "tab_id": target_id,
            "title": page_title,
            "url": raw_url,
            "ws_url": ws_url,
            "viewport": (vw, vh),
        }
        nodes = self._build_raw_ax_nodes(
            raw_items,
            max_nodes=max_nodes,
            origin_x=0,
            origin_y=0,
            win_id=f"cdp_tab:{target_id}",
            pid=0,
            page_title=page_title,
            win_title=page_title,
            app_name="chromium",
            ws_url=ws_url,
            page_url=raw_url,
        )
        return (tab_meta, nodes)

    def act_node(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        """Execute cursorless Tier 0.5 DOM action (`click`, `double`, `focus`, `fill`, `type`, `scroll`)."""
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

        if verb not in {"click", "double", "focus", "fill", "type"}:
            return (False, f"Unsupported CDP verb: {verb!r}")

        ref_js = json.dumps(handle.ref)
        aid_js = json.dumps(handle.automation_id)
        verb_js = json.dumps(verb)
        text_js = json.dumps(command.text or "")
        css_esc_js = r"""const cssEsc = (s) => (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape(s) : String(s).replace(/([!"#$%&'()*+,./:;<=>?@[\\\]^`{|}~])/g, '\\$1');"""

        expr = f"""
(() => {{
  const ref = {ref_js};
  const aid = {aid_js};
  {css_esc_js}
  let el = ref ? document.querySelector('[data-sky-ref="' + cssEsc(ref) + '"]') : null;
  if (!el && aid) el = document.getElementById(aid) || document.querySelector('[data-testid="' + cssEsc(aid) + '"]');
  if (!el) return {{ok: false, detail: 'cdp_element_not_found'}};
  const verb = {verb_js};
  if (verb === 'focus') {{
    el.focus();
    return {{ok: true, detail: 'cdp_focused'}};
  }}
  if (verb === 'click' || verb === 'double') {{
    el.scrollIntoView({{block: 'nearest', inline: 'nearest'}});
    el.focus();
    el.click();
    if (verb === 'double') el.dispatchEvent(new MouseEvent('dblclick', {{bubbles: true, cancelable: true}}));
    return {{ok: true, detail: 'cdp_' + verb}};
  }}
  if (verb === 'fill' || verb === 'type') {{
    const text = {text_js};
    el.focus();
    if (el.isContentEditable) {{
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
                return (bool(res.get("ok")), str(res.get("detail") or ""))
            return (False, f"cdp returned unexpected payload: {res!r}")
        except Exception as exc:
            return (False, f"cdp error: {exc}")

    def navigate(
        self,
        url: str,
        active_window: Mapping[str, Any] | None = None,
    ) -> tuple[bool, str]:
        """Navigate the active Chromium tab to `url` in-place via CDP without opening a new tab."""
        clean_url = (url or "").strip()
        if not clean_url:
            return (False, "navigate requires a URL")
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        active = dict(active_window or {})
        app_name = str(active.get("app_name") or "")
        win_title = str(active.get("window_title") or "")
        if (app_name or win_title) and not is_chromium_browser(app_name, win_title):
            return (False, f"Active window {app_name!r} is not a Chromium browser")

        ok, detail, pages = self.probe()
        if not ok or not pages:
            return (False, detail or "CDP endpoint unavailable")
        target = self.match_target(pages, win_title)
        if target is None:
            return (False, "No matching CDP page target")
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return (False, "CDP page target missing webSocketDebuggerUrl")
        self.last_ws_url = ws_url

        url_js = json.dumps(clean_url)
        expr = f"(() => {{ window.location.assign({url_js}); return {{ok: true, detail: 'cdp_navigate'}}; }})()"
        try:
            res = self._eval_js(ws_url, expr, max(0.8, self.timeout_s * 3.0))
            if isinstance(res, dict) and res.get("ok"):
                with self._probe_lock:
                    self._cached_at = None
                return (True, f"cdp_navigate:{clean_url}")
            return (False, f"cdp navigate failed: {res!r}")
        except Exception as exc:
            return (False, f"cdp navigate error: {exc}")

    def navigate_tab(self, tab_id: str, url: str) -> tuple[bool, str]:
        """Navigate a specific CDP tab in-place without activating it."""
        clean_url = (url or "").strip()
        if not clean_url:
            return (False, "navigate requires a URL")
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL")
        target = self.resolve_tab(tab_id)
        if target is None:
            return (False, f"CDP tab not found: {tab_id!r}")
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return (False, "CDP tab missing webSocketDebuggerUrl")

        timeout = max(0.8, self.timeout_s * 3.0)
        try:
            if self._custom_ws_eval or self._ws_eval is not _sync_cdp_ws_eval:
                url_js = json.dumps(clean_url)
                expr = f"(() => {{ window.location.assign({url_js}); return {{ok: true, detail: 'cdp_navigate'}}; }})()"
                res = self._eval_js(ws_url, expr, timeout)
                if isinstance(res, dict) and res.get("ok"):
                    with self._probe_lock:
                        self._cached_at = None
                    return (True, f"cdp_navigate:{clean_url}")
                return (False, f"cdp navigate failed: {res!r}")
            res = self._call_cdp(ws_url, "Page.navigate", {"url": clean_url}, timeout=timeout)
            if isinstance(res, dict) and res.get("errorText"):
                return (False, f"cdp navigate failed: {res['errorText']}")
            with self._probe_lock:
                self._cached_at = None
            return (True, f"cdp_navigate:{clean_url}")
        except Exception as exc:
            return (False, f"cdp navigate error: {exc}")

    def capture_tab_frame(self, tab_id: str, *, quality: int = 70) -> Frame | None:
        """Capture a JPEG screenshot of a specific CDP tab via Page.captureScreenshot."""
        if not self.enabled:
            return None
        if self._custom_ws_eval or self._ws_eval is not _sync_cdp_ws_eval:
            return None
        target = self.resolve_tab(tab_id)
        if target is None:
            return None
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            return None

        q = max(10, min(100, int(quality)))
        try:
            res = self._call_cdp(
                ws_url,
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": q},
                timeout=max(1.5, self.timeout_s * 4.0),
            )
        except Exception:
            return None

        b64_data = res.get("data") if isinstance(res, dict) else None
        if not isinstance(b64_data, str) or not b64_data:
            return None
        try:
            jpeg_bytes = base64.b64decode(b64_data)
            with Image.open(io.BytesIO(jpeg_bytes)) as img:
                width, height = img.size
                dhash = compute_dhash(img)
        except Exception:
            return None

        with self._pool_lock:
            self._tab_frame_seq += 1
            seq = self._tab_frame_seq
        return Frame(
            jpeg_bytes=jpeg_bytes,
            width=width,
            height=height,
            timestamp=time.monotonic(),
            seq=seq,
            dhash=dhash,
        )

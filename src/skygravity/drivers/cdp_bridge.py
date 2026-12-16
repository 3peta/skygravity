"""Cross-platform Tier 0.5 Chrome DevTools Protocol (CDP) bridge for Chromium/Electron DOM perception and actuation."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from skygravity.core.contracts import BBoxPx, Command, RawAXNode, SceneNode, clean_ui_text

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

  const seen = new Set();
  const els = document.querySelectorAll(selector);
  const nodes = [];
  const active = document.activeElement;

  for (let i = 0; i < els.length && nodes.length < maxNodes; i++) {
    const el = els[i];
    if (seen.has(el)) continue;
    seen.add(el);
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
    const val = (typeof el.value === 'string' ? el.value : '').slice(0, 180);

    if (!label && !val && !editable && rawRole !== 'canvas') continue;

    let ref = el.getAttribute('data-sky-ref');
    if (!ref) {
      ref = 'sky_' + nodes.length + '_' + tag;
      try { el.setAttribute('data-sky-ref', ref); } catch (_) {}
    }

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


def _sync_cdp_ws_eval(ws_url: str, expression: str, timeout: float = 1.0) -> Any:
    """Minimal synchronous RFC 6455 loopback WebSocket client for one CDP Runtime.evaluate call."""
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    if host.lower() not in _LOOPBACK_HOSTS:
        raise ValueError(f"Refusing non-loopback CDP WebSocket host: {host!r}")
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    expected_accept = base64.b64encode(
        hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
    ).decode("ascii")

    sock = socket.create_connection((host, port), timeout=max(0.1, float(timeout)))
    try:
        sock.settimeout(max(0.1, float(timeout)))
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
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

        def send_text(text: str) -> None:
            payload = text.encode("utf-8")
            mask = secrets.token_bytes(4)
            n = len(payload)
            header = bytearray([0x81])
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
            sock.sendall(bytes(header) + masked)

        rx = bytearray(leftover)

        def recv_exact(count: int) -> bytes:
            while len(rx) < count:
                chunk = sock.recv(max(4096, count - len(rx)))
                if not chunk:
                    raise ConnectionError("CDP WebSocket closed prematurely")
                rx.extend(chunk)
            out = bytes(rx[:count])
            del rx[:count]
            return out

        def recv_message() -> str:
            chunks: list[bytes] = []
            while True:
                b0, b1 = recv_exact(2)
                fin = bool(b0 & 0x80)
                opcode = b0 & 0x0F
                masked = bool(b1 & 0x80)
                length = b1 & 0x7F
                if length == 126:
                    length = struct.unpack("!H", recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", recv_exact(8))[0]
                mask_key = recv_exact(4) if masked else b""
                data = recv_exact(length) if length else b""
                if masked:
                    data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
                if opcode == 0x8:  # close
                    raise ConnectionError("CDP WebSocket closed by remote")
                if opcode == 0x9:  # ping -> pong
                    continue
                if opcode in (0x1, 0x0):
                    chunks.append(data)
                    if fin:
                        return b"".join(chunks).decode("utf-8", errors="replace")

        req_id = 1
        send_text(
            json.dumps(
                {
                    "id": req_id,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": expression,
                        "returnByValue": True,
                        "awaitPromise": False,
                    },
                },
                ensure_ascii=False,
            )
        )

        deadline = time.monotonic() + max(0.1, float(timeout))
        while time.monotonic() < deadline:
            raw_msg = recv_message()
            parsed_msg = json.loads(raw_msg)
            if parsed_msg.get("id") != req_id:
                continue
            if "error" in parsed_msg:
                raise RuntimeError(str(parsed_msg["error"]))
            result_obj = parsed_msg.get("result") or {}
            if "exceptionDetails" in result_obj:
                raise RuntimeError(str(result_obj["exceptionDetails"]))
            inner = result_obj.get("result") or {}
            return inner.get("value")
        raise TimeoutError("Timed out waiting for CDP Runtime.evaluate response")
    finally:
        try:
            sock.close()
        except Exception:
            pass


class CDPBrowserBridge:
    """Tier 0.5 bridge exposing live Chromium DOM nodes and cursorless DOM actions via CDP."""

    def __init__(
        self,
        endpoint_url: str | None = None,
        *,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 0.35,
        backoff_s: float = 3.0,
        http_get_json: Callable[[str, float], Any] | None = None,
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
        self._http_get_json = http_get_json or _default_http_get_json
        self._ws_eval = ws_eval or _sync_cdp_ws_eval
        self._unavailable_until: float = 0.0
        self.last_ws_url: str = ""
        self.last_error: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.endpoint_url) and _is_loopback_url(self.endpoint_url)

    def probe(self, *, force: bool = False) -> tuple[bool, str, list[dict[str, Any]]]:
        """Check whether a local CDP endpoint is reachable and return available page targets."""
        if not self.enabled:
            return (False, "CDP bridge disabled or non-loopback URL", [])
        now = time.monotonic()
        if not force and now < self._unavailable_until:
            return (False, self.last_error or "CDP endpoint in backoff", [])
        try:
            targets = self._http_get_json(f"{self.endpoint_url}/json/list", self.timeout_s)
            if not isinstance(targets, list):
                self.last_error = "CDP /json/list returned non-list payload"
                self._unavailable_until = now + self.backoff_s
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
            return (True, f"CDP reachable at {self.endpoint_url} ({len(pages)} page targets)", pages)
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            self._unavailable_until = now + self.backoff_s
            return (False, f"CDP unreachable at {self.endpoint_url} ({self.last_error})", [])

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

    def read_dom_nodes(
        self,
        *,
        active_window: Mapping[str, Any],
        max_nodes: int = 200,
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

        expr = _DOM_EXTRACT_JS.replace("__MAX_NODES__", str(max(1, int(max_nodes))))
        try:
            data = self._ws_eval(ws_url, expr, max(0.8, self.timeout_s * 3.0))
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
                )
            )
        return out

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
                res = self._ws_eval(handle.ws_url, expr, max(0.8, self.timeout_s * 3.0))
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

        expr = f"""
(() => {{
  const ref = {ref_js};
  const aid = {aid_js};
  let el = ref ? document.querySelector('[data-sky-ref="' + ref.replace(/"/g, '\\\\"') + '"]') : null;
  if (!el && aid) el = document.getElementById(aid) || document.querySelector('[data-testid="' + aid.replace(/"/g, '\\\\"') + '"]');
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
            res = self._ws_eval(handle.ws_url, expr, max(0.8, self.timeout_s * 3.0))
            if isinstance(res, dict):
                return (bool(res.get("ok")), str(res.get("detail") or ""))
            return (False, f"cdp returned unexpected payload: {res!r}")
        except Exception as exc:
            return (False, f"cdp error: {exc}")

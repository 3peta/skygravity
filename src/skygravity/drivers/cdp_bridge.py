"""Cross-platform Tier 0.5 Chrome DevTools Protocol (CDP) bridge for Chromium/Electron DOM perception and actuation."""

from __future__ import annotations

import base64
import io
import json
import os
import threading
import time
import urllib.error
import urllib.parse
from typing import Any, Callable, Mapping, Sequence

from PIL import Image

from skygravity.core.contracts import BBoxPx, BrowserTab, Command, Frame, RawAXNode, SceneNode, clean_ui_text
from skygravity.perception.page_profiles import sanitize_page_url
from ._utils import compute_dhash
from .cdp_js import (
    CDPNodeHandle,
    DEFAULT_CDP_URL,
    VALID_WAIT_UNTIL,
    _BROWSER_APP_MARKERS,
    _BROWSER_TITLE_SUFFIXES,
    _CDP_KEY_DEFS,
    _CDP_MODIFIER_BITS,
    _CDP_ROLE_MAP,
    _DOM_EXTRACT_JS,
    _LOOPBACK_HOSTS,
    is_chromium_browser,
    strip_browser_title_suffix,
)
from .cdp_ws import (
    _CDPWebSocketConnection,
    _LOOPBACK_NO_PROXY_OPENER,
    _default_http_get_json,
    _default_http_request,
    _is_loopback_url,
    _sync_cdp_ws_eval,
)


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

    def create_ephemeral_context(self) -> str:
        """Create a fresh, non-default browser context for one managed job."""
        if not self.enabled:
            raise RuntimeError("CDP bridge unavailable")
        browser_ws = self._get_browser_ws_url()
        if not browser_ws:
            raise RuntimeError("Browser CDP endpoint required for tab isolation")
        result = self._call_cdp(
            browser_ws, "Target.createBrowserContext", {"disposeOnDetach": True},
            timeout=max(1.5, self.timeout_s * 5.0),
        )
        context_id = str(result.get("browserContextId") or "")
        if not context_id:
            raise RuntimeError("CDP returned no isolated context ID")
        return context_id

    def dispose_ephemeral_context(self, context_id: str) -> None:
        """Acknowledge disposal or raise; never hide uncertain cleanup."""
        if not context_id:
            raise ValueError("Browser context ID required")
        browser_ws = self._get_browser_ws_url()
        if not browser_ws:
            raise RuntimeError("Browser CDP endpoint unavailable during context disposal")
        self._call_cdp(
            browser_ws, "Target.disposeBrowserContext", {"browserContextId": context_id},
            timeout=max(1.5, self.timeout_s * 5.0),
        )
        self.invalidate_cache()

    def _create_target_raw(
        self,
        clean_url: str,
        *,
        background: bool,
        new_window: bool = False,
        browser_context_id: str | None = None,
    ) -> tuple[str, dict[str, Any] | None, str]:
        created_id = ""
        created_dict: dict[str, Any] | None = None
        target_params: dict[str, Any] = {"url": clean_url, "background": bool(background)}
        if new_window:
            target_params["newWindow"] = True

        if browser_context_id:
            # The legacy HTTP endpoint creates targets in the default context.
            # Never fall back to it for an isolated job.
            browser_ws = self._get_browser_ws_url()
            if not browser_ws:
                return ("", None, "Browser CDP endpoint required for tab isolation")
            target_params["browserContextId"] = browser_context_id
            try:
                result = self._call_cdp(
                    browser_ws, "Target.createTarget", target_params,
                    timeout=max(1.5, self.timeout_s * 5.0),
                )
            except Exception:
                return ("", None, "Failed to create isolated tab")
            target_id = str(result.get("targetId") or "")
            return (target_id, None, "" if target_id else "CDP returned no isolated tab ID")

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
        browser_context_id: str | None = None,
    ) -> tuple[bool, BrowserTab | None, str]:
        """Open a new browser tab via CDP (enforces `max_tabs`, supports background, `new_window`, & `wait_until`)."""
        if not self.enabled:
            return (False, None, "CDP bridge disabled or non-loopback URL")
        existing_tabs = self.list_tabs(force=False)
        if len(existing_tabs) >= self.max_tabs:
            return (False, None, f"max_tabs limit reached ({len(existing_tabs)}/{self.max_tabs}); close a tab first")

        clean_url = (url or "about:blank").strip() or "about:blank"
        prev_active = self._active_tab_id
        context_arg = {"browser_context_id": browser_context_id} if browser_context_id else {}
        created_id, created_dict, err = self._create_target_raw(
            clean_url,
            background=background,
            new_window=new_window,
            **context_arg,
        )
        if not created_id:
            return (False, None, err or "cdp new_tab did not return a target ID")

        self.invalidate_cache()
        if browser_context_id and background:
            self._active_tab_id = prev_active
        elif background and prev_active:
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
        resolved_tab: BrowserTab | None = None,
        ready_timeout_s: float | None = None,
        ready_cancel: threading.Event | None = None,
        page_info: dict[str, str] | None = None,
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

        if resolved_tab is not None:
            if tab_id != resolved_tab.tab_id:
                raise ValueError("Resolved CDP tab does not match the requested tab")
            target = {
                "id": resolved_tab.tab_id,
                "title": resolved_tab.title,
                "url": resolved_tab.url,
                "webSocketDebuggerUrl": resolved_tab.ws_url,
            }
        else:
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

        def extraction_expression(page_url: str, require_ready: bool) -> str:
            eff_root = self._root_selector if root_selector is None else str(root_selector or "").strip()
            eff_excludes = (
                list(self._exclude_selectors)
                if exclude_selectors is None
                else [str(s).strip() for s in exclude_selectors if str(s).strip()]
            )
            if not eff_root and not eff_excludes and self._scope_resolver is not None and page_url:
                try:
                    res_root, res_excludes = self._scope_resolver(page_url)
                    eff_root = str(res_root or "").strip()
                    eff_excludes = [str(s).strip() for s in res_excludes if str(s).strip()]
                except Exception:
                    pass
            expression = (
                _DOM_EXTRACT_JS.replace("__MAX_NODES__", str(max(1, int(max_nodes))))
                .replace("__ROOT_SELECTOR__", json.dumps(eff_root))
                .replace("__EXCLUDE_SELECTORS__", json.dumps(eff_excludes))
            ).strip().removesuffix(";")
            if not require_ready:
                return expression
            return (
                "(() => { const ready = document.readyState;"
                "if (!/^https?:$/.test(location.protocol) || "
                "(ready !== 'interactive' && ready !== 'complete')) return null;"
                f"if (location.href !== {json.dumps(page_url)}) "
                "return {scope_changed: true, url: location.href};"
                f"return {expression}; }})()"
            )

        target_url = str(target.get("url") or "")
        expr = extraction_expression(target_url, ready_timeout_s is not None)
        if ready_timeout_s is not None:
            # An already loaded document requires one CDP evaluation, not two.
            deadline = time.monotonic() + max(0.2, ready_timeout_s)
            while True:
                if ready_cancel is not None and ready_cancel.is_set():
                    raise TimeoutError("Page read cancelled")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Page load timed out")
                try:
                    data = self._eval_js(ws_url, expr, min(1.5, max(0.2, remaining)))
                except (OSError, TimeoutError, ConnectionError):
                    data = None
                if isinstance(data, dict):
                    if data.get("scope_changed") is True:
                        target_url = str(data.get("url") or "")
                        expr = extraction_expression(target_url, True)
                        continue
                    break
                time.sleep(min(0.04, max(0, deadline - time.monotonic())))
        else:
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

        if page_info is not None:
            page_info["title"] = page_title
            page_info["url"] = page_url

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

    def _dispatch_trusted_mouse_click(
        self, ws_url: str, x: float, y: float, *, double: bool = False, hidden: bool = False
    ) -> tuple[bool, str]:
        clicks = 2 if double else 1
        timeout = max(0.8, self.timeout_s * 3.0)
        try:
            # Hidden tabs can defer mouse movement acknowledgements until the next paint.
            # Press and release already carry the target coordinates.
            if not hidden:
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
          hidden: document.hidden,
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
                            hidden=res.get("hidden") is True,
                        )
                return (bool(res.get("ok")), str(res.get("detail") or ""))
            return (False, f"cdp returned unexpected payload: {res!r}")
        except Exception as exc:
            return (False, f"cdp error: {exc}")

    def refresh_fixed_source(self, tab_id: str, url: str, cancel: threading.Event) -> bool:
        """Observe a fresh, committed main document for a previously validated source."""
        tab = self.resolve_tab(tab_id)
        if tab is None or tab.tab_id != tab_id or not tab.ws_url:
            return False
        ws = tab.ws_url
        try:
            # Do not let a warm HTTP cache hide a changed source.
            for command, params in (
                ("Network.setCacheDisabled", {"cacheDisabled": True}),
                ("Network.setBypassServiceWorker", {"bypass": True}),
            ):
                if cancel.is_set():
                    return False
                self._call_cdp(ws, command, params, timeout=1.0)
            if cancel.is_set():
                return False
            result = self._call_cdp(ws, "Page.navigate", {"url": url}, timeout=2.0)
            loader = result.get("loaderId")
            if result.get("errorText") or result.get("isDownload") or not loader:
                return False
            deadline = time.monotonic() + 4.0
            while not cancel.is_set() and time.monotonic() < deadline:
                tree = self._call_cdp(ws, "Page.getFrameTree", timeout=1.0)
                frame = tree.get("frameTree", {}).get("frame", {})
                if frame.get("loaderId") == loader:
                    self.invalidate_cache()
                    return True
                time.sleep(0.04)
        except Exception:
            pass
        return False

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

"""SkyGravity v0.3 6-Pane Live Research Board: CDP backend, Hub, HTTP/SSE server, and CLI helper."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import dataclasses
import json
import os
import queue
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

from skygravity.drivers.browser import CDPBrowserDriver
from skygravity.perception.page_profiles import sanitize_page_url
from skygravity.runtime.live_board_ui import BOARD_HTML

SLOT_COUNT = 6
VIEWPORT_W = 960
VIEWPORT_H = 540
MAX_BODY_BYTES = 262144

VALID_LAYOUTS: tuple[str, ...] = ("auto", "2x3", "3x2")
VALID_PHASES: tuple[str, ...] = ("standby", "running", "confirm", "done")
VALID_CONFIRM_STATES: tuple[str, ...] = ("idle", "awaiting_confirm", "done")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

SLOT_SPECS: list[dict[str, str]] = [
    {"id": "1", "color": "#38bdf8", "badge_bg": "#0284c7", "default_label": "Worker-1"},
    {"id": "2", "color": "#22c55e", "badge_bg": "#15803d", "default_label": "Worker-2"},
    {"id": "3", "color": "#a855f7", "badge_bg": "#7e22ce", "default_label": "Worker-3"},
    {"id": "4", "color": "#f472b6", "badge_bg": "#be185d", "default_label": "Worker-4"},
    {"id": "5", "color": "#eab308", "badge_bg": "#a16207", "default_label": "Worker-5"},
    {"id": "6", "color": "#f59e0b", "badge_bg": "#b45309", "default_label": "Lead · 統合まとめ"},
]

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_DISMISS_COOKIES_JS = """(() => {
    try {
        for (const b of [...document.querySelectorAll('button, a')]) {
            const t = (b.innerText || '').trim();
            if (/^(OK|Accept|Agree|I agree|Got it|OK, got it|同意|了承|すべて同意|閉じる)$/i.test(t) || t.includes('OK, got it')) {
                try { b.click(); } catch (e) {}
            }
        }
        for (const el of [...document.querySelectorAll('[role="dialog"], [class*="cookie"], [id*="cookie"], [class*="consent"], [id*="consent"], glue-cookie-notification-bar')]) {
            try { el.style.display = 'none'; } catch (e) {}
        }
    } catch (e) {}
    return true;
})()"""


def _build_locate_js(focus_text: str | list[str] | None, scroll_y: int | None) -> str:
    if isinstance(focus_text, str):
        needles = [focus_text] if focus_text.strip() else []
    elif isinstance(focus_text, list):
        needles = [str(x) for x in focus_text if str(x).strip()]
    else:
        needles = []
    needles_json = json.dumps(needles, ensure_ascii=False)
    scroll_json = json.dumps(int(scroll_y) if scroll_y is not None else None)
    return f"""(() => {{
    const needles = {needles_json};
    const scrollYVal = {scroll_json};
    let found = null;
    if (needles.length > 0) {{
        const root = document.querySelector('main, article') || document.body || document.documentElement;
        if (root) {{
            const els = [...root.querySelectorAll('h1, h2, h3, p, li, tr, td, div')];
            let target = null;
            for (const needle of needles) {{
                const low = String(needle || '').toLowerCase();
                if (!low) continue;
                for (const el of els) {{
                    const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                    if (!t || !t.toLowerCase().includes(low)) continue;
                    if (t.length > 420 && el.tagName === 'DIV') continue;
                    const r = el.getBoundingClientRect();
                    if (r.width > 80 && r.height > 12 && r.height < 360) {{
                        target = el;
                        break;
                    }}
                }}
                if (target) break;
            }}
            if (target) {{
                const r0 = target.getBoundingClientRect();
                const top = Math.max(0, r0.top + window.scrollY - 140);
                window.scrollTo(0, top);
                for (const el of [target, ...document.querySelectorAll('main *, article *')]) {{
                    try {{
                        const cs = getComputedStyle(el);
                        if (parseFloat(cs.opacity) < 0.9 && cs.visibility !== 'hidden' && cs.display !== 'none') {{
                            el.style.opacity = '1';
                            el.style.transform = 'none';
                        }}
                    }} catch (e) {{}}
                }}
                const r = target.getBoundingClientRect();
                const vw = window.innerWidth || {VIEWPORT_W};
                const vh = window.innerHeight || {VIEWPORT_H};
                found = {{
                    x: Math.max(0, Math.min(1, r.left / vw)),
                    y: Math.max(0, Math.min(1, r.top / vh)),
                    w: Math.max(0, Math.min(1, r.width / vw)),
                    h: Math.max(0, Math.min(1, r.height / vh)),
                    cx: Math.max(0.08, Math.min(0.92, (r.left + r.width * 0.48) / vw)),
                    cy: Math.max(0.10, Math.min(0.88, (r.top + r.height * 0.50) / vh)),
                    matched_text: (target.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 160),
                }};
            }}
        }}
    }}
    if (!found && scrollYVal !== null) {{
        window.scrollTo(0, scrollYVal);
    }}
    const title = String(document.title || '');
    if (found) {{
        found.title = title;
        return found;
    }}
    return {{ cx: 0.48, cy: 0.42, x: null, y: null, w: null, h: null, matched_text: '', title }};
}})()"""


def validate_board_url(url: str) -> str:
    """Validate that a board slot URL is HTTP(S) with a hostname and no embedded credentials."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("url must be a non-empty http(s) URL")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("url must be an http(s) URL with a hostname and no credentials")
    return cleaned


def validate_slot_id(slot_id: Any) -> int:
    """Validate that a slot identifier is an integer in 1..6 (rejecting bool)."""
    if isinstance(slot_id, bool):
        raise ValueError("slot id must be an integer between 1 and 6")
    try:
        sid = int(slot_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("slot id must be an integer between 1 and 6") from exc
    if not (1 <= sid <= SLOT_COUNT):
        raise ValueError("slot id must be an integer between 1 and 6")
    return sid


def _sanitize_thought(text: Any) -> str:
    raw = _CTRL_CHARS_RE.sub(" ", str(text or "")).strip()
    return raw[:120]


def _normalize_highlight(loc: dict[str, Any]) -> dict[str, float] | None:
    if loc.get("x") is None or not loc.get("w"):
        return None
    try:
        return {
            "x": max(0.0, min(1.0, float(loc["x"]))),
            "y": max(0.0, min(1.0, float(loc["y"]))),
            "w": max(0.0, min(1.0, float(loc["w"]))),
            "h": max(0.0, min(1.0, float(loc["h"]))),
        }
    except (TypeError, ValueError):
        return None


def _is_loopback_host(host: str) -> bool:
    return (host or "").strip().lower().strip("[]") in _LOOPBACK_HOSTS


@dataclasses.dataclass(slots=True)
class BrowseCapture:
    """Snapshot produced by a board browser backend after browsing or focusing a slot."""

    jpeg_bytes: bytes
    title: str
    highlight: dict[str, float] | None
    cursor_x: float
    cursor_y: float
    matched_text: str


class BoardBrowserBackend(Protocol):
    """Protocol implemented by Live Board browser rendering backends."""

    def browse(
        self,
        slot_id: int,
        url: str,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
        wait_s: float = 0.8,
    ) -> BrowseCapture: ...

    def focus(
        self,
        slot_id: int,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
    ) -> BrowseCapture: ...

    def close_slot(self, slot_id: int) -> None: ...

    def close_all(self) -> None: ...

    def shutdown(self) -> None: ...


class CDPBoardBackend:
    """Zero-extra-dependency Live Board backend built on SkyGravity's native CDPBrowserDriver."""

    def __init__(self, driver: CDPBrowserDriver | None = None) -> None:
        self._driver = driver or CDPBrowserDriver(
            endpoint_url="",
            auto_launch=True,
            headless=True,
            width=VIEWPORT_W,
            height=VIEWPORT_H,
            max_tabs=14,
            extra_args=(
                "--deny-permission-prompts",
                "--hide-scrollbars",
                "--lang=ja-JP",
                "--disable-features=CalculateNativeWinOcclusion,Translate,TranslateUI,LocalNetworkAccessChecks",
            ),
        )
        self._browser_lock = threading.Lock()
        self._slot_locks: dict[int, threading.Lock] = {i: threading.Lock() for i in range(1, SLOT_COUNT + 1)}
        self._slot_tabs: dict[int, tuple[str, str, str | None]] = {}

    def _ensure_started(self) -> CDPBrowserDriver:
        with self._browser_lock:
            if not self._driver.ensure_started():
                raise RuntimeError("Failed to start managed headless Chromium for live board")
            return self._driver

    def _dispose_tab(self, tab_id: str, ctx_id: str | None) -> None:
        cdp = self._driver.cdp
        if ctx_id:
            try:
                cdp.dispose_ephemeral_context(ctx_id)
                cdp.invalidate_cache()
            except Exception:
                pass
        elif tab_id:
            try:
                cdp.close_tab(tab_id)
            except Exception:
                pass

    def _capture_jpeg(self, ws_url: str) -> bytes:
        cdp = self._driver.cdp
        res = cdp._call_cdp(
            ws_url,
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": 78, "fromSurface": True},
            timeout=12.0,
        )
        b64_data = str(res.get("data") or "")
        if not b64_data:
            raise RuntimeError("CDP Page.captureScreenshot returned empty image data")
        return base64.b64decode(b64_data)

    def browse(
        self,
        slot_id: int,
        url: str,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
        wait_s: float = 0.8,
    ) -> BrowseCapture:
        sid = validate_slot_id(slot_id)
        safe_url = validate_board_url(url)
        driver = self._ensure_started()
        cdp = driver.cdp

        with self._slot_locks[sid]:
            prev = self._slot_tabs.pop(sid, None)
            if prev is not None:
                self._dispose_tab(prev[0], prev[2])

            ctx_id: str | None = None
            tab_id = ""
            ws_url = ""
            with self._browser_lock:
                try:
                    ctx_id = cdp.create_ephemeral_context()
                except Exception:
                    ctx_id = None
                ok, tab, err = cdp.new_tab(
                    safe_url,
                    background=True,
                    wait_until="none",
                    browser_context_id=ctx_id,
                )
                if not ok or tab is None or not tab.ws_url:
                    self._dispose_tab(tab.tab_id if tab is not None else "", ctx_id)
                    raise RuntimeError(err or "Failed to open tab for live board slot")
                tab_id = tab.tab_id
                ws_url = tab.ws_url

            try:
                try:
                    cdp._call_cdp(
                        ws_url,
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": VIEWPORT_W,
                            "height": VIEWPORT_H,
                            "deviceScaleFactor": 1,
                            "mobile": False,
                        },
                        timeout=2.0,
                    )
                except Exception:
                    pass

                cdp.wait_for_load(
                    tab_id,
                    wait_until="domcontentloaded",
                    timeout_s=20.0,
                    expected_url=safe_url,
                )
                clamped_wait = max(0.0, min(5.0, float(wait_s)))
                if clamped_wait > 0:
                    time.sleep(clamped_wait)

                try:
                    cdp._eval_js(ws_url, _DISMISS_COOKIES_JS, timeout=3.0)
                except Exception:
                    pass

                loc_raw = cdp._eval_js(ws_url, _build_locate_js(focus_text, scroll_y), timeout=4.0)
                loc = loc_raw if isinstance(loc_raw, dict) else {}
                time.sleep(0.12)
                jpeg = self._capture_jpeg(ws_url)
                self._slot_tabs[sid] = (tab_id, ws_url, ctx_id)
                return BrowseCapture(
                    jpeg_bytes=jpeg,
                    title=str(loc.get("title") or ""),
                    highlight=_normalize_highlight(loc),
                    cursor_x=max(0.05, min(0.95, float(loc.get("cx", 0.48)))),
                    cursor_y=max(0.08, min(0.92, float(loc.get("cy", 0.42)))),
                    matched_text=str(loc.get("matched_text") or ""),
                )
            except Exception:
                self._dispose_tab(tab_id, ctx_id)
                raise

    def focus(
        self,
        slot_id: int,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
    ) -> BrowseCapture:
        sid = validate_slot_id(slot_id)
        with self._slot_locks[sid]:
            entry = self._slot_tabs.get(sid)
            if entry is None:
                raise ValueError(f"Slot {sid} has no open web page; call browse first")
            _, ws_url, _ = entry
            cdp = self._driver.cdp
            loc_raw = cdp._eval_js(ws_url, _build_locate_js(focus_text, scroll_y), timeout=4.0)
            loc = loc_raw if isinstance(loc_raw, dict) else {}
            time.sleep(0.12)
            jpeg = self._capture_jpeg(ws_url)
            return BrowseCapture(
                jpeg_bytes=jpeg,
                title=str(loc.get("title") or ""),
                highlight=_normalize_highlight(loc),
                cursor_x=max(0.05, min(0.95, float(loc.get("cx", 0.48)))),
                cursor_y=max(0.08, min(0.92, float(loc.get("cy", 0.42)))),
                matched_text=str(loc.get("matched_text") or ""),
            )

    def close_slot(self, slot_id: int) -> None:
        sid = validate_slot_id(slot_id)
        with self._slot_locks[sid]:
            entry = self._slot_tabs.pop(sid, None)
            if entry is not None:
                self._dispose_tab(entry[0], entry[2])

    def close_all(self) -> None:
        for sid in range(1, SLOT_COUNT + 1):
            self.close_slot(sid)

    def shutdown(self) -> None:
        self.close_all()
        try:
            self._driver.close()
        except Exception:
            pass


def _find_chrome_executable_pw() -> str | None:
    env_bin = os.environ.get("SKYGRAVITY_CHROME_BIN", "").strip()
    if env_bin and Path(env_bin).exists():
        return env_bin
    for path in (
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ):
        if Path(path).exists():
            return path
    for name in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


class PlaywrightBoardBackend:
    """Optional Playwright-based Live Board backend (lazy-imports playwright only if selected)."""

    def __init__(self) -> None:
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._pages: dict[int, Any] = {}
        self._slot_locks: dict[int, asyncio.Lock] = {}
        self._browser_lock: asyncio.Lock | None = None
        self._closed = False
        self._loop_ready = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="sg-board-pw-loop", daemon=True)
        self._thread.start()
        self._loop_ready.wait(timeout=5.0)

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._browser_lock = asyncio.Lock()
        for i in range(1, SLOT_COUNT + 1):
            self._slot_locks[i] = asyncio.Lock()
        self._loop_ready.set()
        self._loop.run_forever()

    def _run_async(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout=45.0)

    async def _ensure_browser(self) -> Any:
        assert self._browser_lock is not None
        async with self._browser_lock:
            if self._context is not None:
                return self._context
            from playwright.async_api import async_playwright

            self._pw = await async_playwright().start()
            exe = _find_chrome_executable_pw()
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-features=CalculateNativeWinOcclusion,Translate,TranslateUI,LocalNetworkAccessChecks",
                    "--deny-permission-prompts",
                    "--hide-scrollbars",
                    "--lang=ja-JP",
                ],
            }
            if exe:
                launch_kwargs["executable_path"] = exe
            self._browser = await self._pw.chromium.launch(**launch_kwargs)
            self._context = await self._browser.new_context(
                viewport={"width": VIEWPORT_W, "height": VIEWPORT_H},
                locale="ja-JP",
                device_scale_factor=1,
            )
            return self._context

    async def _browse_async(
        self,
        slot_id: int,
        url: str,
        focus_text: str | list[str] | None,
        scroll_y: int | None,
        wait_s: float,
    ) -> BrowseCapture:
        async with self._slot_locks[slot_id]:
            ctx = await self._ensure_browser()
            pg = self._pages.get(slot_id)
            if pg is None:
                pg = await ctx.new_page()
                self._pages[slot_id] = pg
            await pg.goto(url, wait_until="domcontentloaded", timeout=25000)
            clamped_wait = max(0.0, min(5.0, float(wait_s)))
            if clamped_wait > 0:
                await asyncio.sleep(clamped_wait)
            try:
                await pg.evaluate(_DISMISS_COOKIES_JS)
            except Exception:
                pass
            loc_raw = await pg.evaluate(_build_locate_js(focus_text, scroll_y))
            loc = loc_raw if isinstance(loc_raw, dict) else {}
            await asyncio.sleep(0.12)
            jpeg = await pg.screenshot(type="jpeg", quality=78)
            return BrowseCapture(
                jpeg_bytes=jpeg,
                title=str(loc.get("title") or ""),
                highlight=_normalize_highlight(loc),
                cursor_x=max(0.05, min(0.95, float(loc.get("cx", 0.48)))),
                cursor_y=max(0.08, min(0.92, float(loc.get("cy", 0.42)))),
                matched_text=str(loc.get("matched_text") or ""),
            )

    async def _focus_async(
        self,
        slot_id: int,
        focus_text: str | list[str] | None,
        scroll_y: int | None,
    ) -> BrowseCapture:
        async with self._slot_locks[slot_id]:
            pg = self._pages.get(slot_id)
            if pg is None:
                raise ValueError(f"Slot {slot_id} has no open web page; call browse first")
            loc_raw = await pg.evaluate(_build_locate_js(focus_text, scroll_y))
            loc = loc_raw if isinstance(loc_raw, dict) else {}
            await asyncio.sleep(0.12)
            jpeg = await pg.screenshot(type="jpeg", quality=78)
            return BrowseCapture(
                jpeg_bytes=jpeg,
                title=str(loc.get("title") or ""),
                highlight=_normalize_highlight(loc),
                cursor_x=max(0.05, min(0.95, float(loc.get("cx", 0.48)))),
                cursor_y=max(0.08, min(0.92, float(loc.get("cy", 0.42)))),
                matched_text=str(loc.get("matched_text") or ""),
            )

    async def _close_page_async(self, slot_id: int) -> None:
        lock = self._slot_locks.get(slot_id)
        if lock is None:
            return
        async with lock:
            pg = self._pages.pop(slot_id, None)
            if pg is not None:
                try:
                    await pg.close()
                except Exception:
                    pass

    async def _close_all_async(self) -> None:
        for sid in list(self._pages.keys()):
            await self._close_page_async(sid)

    def browse(
        self,
        slot_id: int,
        url: str,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
        wait_s: float = 0.8,
    ) -> BrowseCapture:
        sid = validate_slot_id(slot_id)
        safe_url = validate_board_url(url)
        return self._run_async(self._browse_async(sid, safe_url, focus_text, scroll_y, wait_s))

    def focus(
        self,
        slot_id: int,
        *,
        focus_text: str | list[str] | None = None,
        scroll_y: int | None = None,
    ) -> BrowseCapture:
        sid = validate_slot_id(slot_id)
        return self._run_async(self._focus_async(sid, focus_text, scroll_y))

    def close_slot(self, slot_id: int) -> None:
        sid = validate_slot_id(slot_id)
        self._run_async(self._close_page_async(sid))

    def close_all(self) -> None:
        self._run_async(self._close_all_async())

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            async def _cleanup() -> None:
                await self._close_all_async()
                if self._context is not None:
                    await self._context.close()
                if self._browser is not None:
                    await self._browser.close()
                if self._pw is not None:
                    await self._pw.stop()

            asyncio.run_coroutine_threadsafe(_cleanup(), self._loop).result(timeout=8.0)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)


def _default_slot(spec: dict[str, str]) -> dict[str, Any]:
    return {
        "id": int(spec["id"]),
        "mode": "standby",
        "color": spec["color"],
        "badge_bg": spec["badge_bg"],
        "label": spec["default_label"],
        "site_label": "",
        "url": "",
        "title": "",
        "status": "STANDBY",
        "thought_line": "",
        "thought_seq": 0,
        "cursor": {"x": 0.5, "y": 0.5, "click_seq": 0, "state": "idle"},
        "highlight": None,
        "frame_seq": 0,
        "report": {
            "heading": "並列調査まとめノート",
            "cards": [],
            "table_headers": ["比較項目", "従来 / 比較A", "新 / 比較B"],
            "table_rows": [],
            "hint": "ワーカーからの同期を待機中...",
            "confirm_label": "結果を保存・共有",
            "confirm_state": "idle",
        },
        "updated_at": time.time(),
    }


def _create_backend(backend_name: str = "cdp") -> BoardBrowserBackend:
    name = (backend_name or "cdp").strip().lower()
    if name == "cdp":
        return CDPBoardBackend()
    if name == "playwright":
        return PlaywrightBoardBackend()
    raise ValueError(f"Unsupported board backend: {backend_name!r} (expected 'cdp' or 'playwright')")


class BoardHub:
    """Thread-safe 6-pane Live Board state store, JPEG frame cache, and SSE broadcaster."""

    def __init__(self, backend: BoardBrowserBackend | None = None) -> None:
        self._lock = threading.RLock()
        self._backend: BoardBrowserBackend = backend if backend is not None else CDPBoardBackend()
        self.session: dict[str, Any] = {
            "query": "待機中 — 調査・検索リクエストが来ると自動で並列稼働します",
            "phase": "standby",
            "phase_label": "待機中 · 6スロット準備完了",
            "layout": "auto",
            "started_at": None,
            "finished_at": None,
        }
        self.slots: dict[int, dict[str, Any]] = {
            int(s["id"]): _default_slot(s) for s in SLOT_SPECS
        }
        self._frames: dict[int, bytes] = {}
        self._last_matched_text: dict[int, str] = {}
        self._frame_counter: int = 0
        self._subscribers: set[queue.Queue[str]] = set()
        self._closed = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            active_count = sum(1 for s in self.slots.values() if s["mode"] != "standby")
            return {
                "session": dict(self.session),
                "active_count": active_count,
                "slots": [json.loads(json.dumps(self.slots[i])) for i in range(1, SLOT_COUNT + 1)],
                "server_time": time.time(),
            }

    def compact_snapshot(self) -> dict[str, Any]:
        """Return a token-efficient board state summary suitable for LLM tool responses."""
        with self._lock:
            active_count = sum(1 for s in self.slots.values() if s["mode"] != "standby")
            compact_slots: list[dict[str, Any]] = []
            for i in range(1, SLOT_COUNT + 1):
                s = self.slots[i]
                item: dict[str, Any] = {
                    "id": s["id"],
                    "mode": s["mode"],
                    "label": s["label"],
                    "status": s["status"],
                }
                if s["mode"] == "web":
                    if s["site_label"]:
                        item["site_label"] = s["site_label"]
                    if s["thought_line"]:
                        item["thought_line"] = s["thought_line"]
                    matched = self._last_matched_text.get(i, "")
                    if matched:
                        item["matched_text"] = matched
                elif s["mode"] == "report":
                    if s["thought_line"]:
                        item["thought_line"] = s["thought_line"]
                    item["cards_count"] = len(s["report"]["cards"])
                    item["table_rows_count"] = len(s["report"]["table_rows"])
                compact_slots.append(item)
            return {
                "session": {
                    "query": self.session["query"],
                    "phase": self.session["phase"],
                    "phase_label": self.session["phase_label"],
                    "layout": self.session["layout"],
                },
                "active_count": active_count,
                "slots": compact_slots,
            }

    def get_frame(self, slot_id: int) -> bytes | None:
        sid = validate_slot_id(slot_id)
        with self._lock:
            return self._frames.get(sid)

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=32)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self) -> None:
        payload = json.dumps(self.snapshot(), ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            dead: list[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(payload)
                    except Exception:
                        dead.append(q)
            for q in dead:
                self._subscribers.discard(q)

    def update_session(self, body: dict[str, Any]) -> dict[str, Any]:
        reset = bool(body.get("reset", False))
        if reset:
            self._backend.close_all()
        with self._lock:
            if reset:
                self._frames.clear()
                self._last_matched_text.clear()
                for spec in SLOT_SPECS:
                    self.slots[int(spec["id"])] = _default_slot(spec)
                self.session["started_at"] = time.time()
                self.session["finished_at"] = None
            if "query" in body and body["query"] is not None:
                self.session["query"] = str(body["query"])
            if "layout" in body and body["layout"] in VALID_LAYOUTS:
                self.session["layout"] = body["layout"]
            if "phase" in body and body["phase"] in VALID_PHASES:
                self.session["phase"] = body["phase"]
                if body["phase"] == "running" and self.session["started_at"] is None:
                    self.session["started_at"] = time.time()
                    self.session["finished_at"] = None
                elif body["phase"] == "done":
                    self.session["finished_at"] = time.time()
            if "phase_label" in body and body["phase_label"] is not None:
                self.session["phase_label"] = str(body["phase_label"])
            elif body.get("phase") == "running":
                self.session["phase_label"] = "並列調査中"
            elif body.get("phase") == "confirm":
                self.session["phase_label"] = "確認待ち（安全ゲート）"
            elif body.get("phase") == "done":
                self.session["phase_label"] = "全タスク完了 ✓"
            elif body.get("phase") == "standby":
                self.session["phase_label"] = "待機中 · 6スロット準備完了"
        self._broadcast()
        return self.snapshot()

    def set_slot_standby(self, slot_id: int) -> dict[str, Any]:
        sid = validate_slot_id(slot_id)
        self._backend.close_slot(sid)
        with self._lock:
            spec = SLOT_SPECS[sid - 1]
            self.slots[sid] = _default_slot(spec)
            self._frames.pop(sid, None)
            self._last_matched_text.pop(sid, None)
            out = json.loads(json.dumps(self.slots[sid]))
        self._broadcast()
        return out

    def set_all_standby(self) -> dict[str, Any]:
        self._backend.close_all()
        with self._lock:
            self._frames.clear()
            self._last_matched_text.clear()
            for spec in SLOT_SPECS:
                self.slots[int(spec["id"])] = _default_slot(spec)
            self.session["phase"] = "standby"
            self.session["phase_label"] = "待機中 · 6スロット準備完了"
        self._broadcast()
        return self.snapshot()

    def set_slot_say(self, slot_id: int, body: dict[str, Any]) -> dict[str, Any]:
        sid = validate_slot_id(slot_id)
        with self._lock:
            slot = self.slots[sid]
            if body.get("label"):
                slot["label"] = str(body["label"])
            if "status" in body and body["status"] is not None:
                slot["status"] = str(body["status"])
            if "thought_line" in body:
                slot["thought_line"] = _sanitize_thought(body["thought_line"])
                slot["thought_seq"] += 1
            if "x" in body and body["x"] is not None:
                slot["cursor"]["x"] = max(0.05, min(0.95, float(body["x"])))
            if "y" in body and body["y"] is not None:
                slot["cursor"]["y"] = max(0.08, min(0.92, float(body["y"])))
            if body.get("click"):
                slot["cursor"]["click_seq"] += 1
            if "cursor_state" in body and body["cursor_state"] is not None:
                slot["cursor"]["state"] = str(body["cursor_state"])
            slot["updated_at"] = time.time()
            out = json.loads(json.dumps(slot))
        self._broadcast()
        return out

    def update_slot_report(self, slot_id: int, body: dict[str, Any]) -> dict[str, Any]:
        sid = validate_slot_id(slot_id)
        with self._lock:
            slot = self.slots[sid]
            slot["mode"] = "report"
            if self.session["phase"] == "standby":
                self.session["phase"] = "running"
                self.session["phase_label"] = "並列調査中"
                self.session["started_at"] = self.session["started_at"] or time.time()
            rep = slot["report"]
            if body.get("label"):
                slot["label"] = str(body["label"])
            if body.get("heading"):
                rep["heading"] = str(body["heading"])
            if body.get("status"):
                slot["status"] = str(body["status"])
            elif slot["status"] == "STANDBY":
                slot["status"] = "統合中"
            if body.get("clear_cards"):
                rep["cards"] = []
                rep["table_rows"] = []
                rep["confirm_state"] = "idle"

            added_card = False
            raw_cards: list[dict[str, Any]] = []
            if isinstance(body.get("card"), dict):
                raw_cards.append(body["card"])
            if isinstance(body.get("cards"), list):
                raw_cards.extend(c for c in body["cards"] if isinstance(c, dict))
            for item in raw_cards:
                text = str(item.get("text") or "").strip()
                if not text:
                    continue
                rep["cards"].append(
                    {
                        "tag": str(item.get("tag") or "Info")[:24],
                        "color": str(item.get("color") or slot["color"]),
                        "text": text,
                    }
                )
                added_card = True
            if added_card:
                rep["cards"] = rep["cards"][-6:]
                slot["cursor"]["x"] = 0.72
                slot["cursor"]["y"] = min(0.68, 0.22 + len(rep["cards"]) * 0.11)
                slot["cursor"]["click_seq"] += 1

            if isinstance(body.get("table_headers"), list):
                rep["table_headers"] = [str(x) for x in body["table_headers"][:4]]
            if isinstance(body.get("table_rows"), list):
                rep["table_rows"] = [[str(c) for c in row[:4]] for row in body["table_rows"][:5] if isinstance(row, list)]
                slot["cursor"]["x"] = 0.65
                slot["cursor"]["y"] = 0.72
                slot["cursor"]["click_seq"] += 1
            if "hint" in body and body["hint"] is not None:
                rep["hint"] = str(body["hint"])
            if body.get("confirm_label"):
                rep["confirm_label"] = str(body["confirm_label"])
            confirm_state = body.get("confirm_state")
            if confirm_state in VALID_CONFIRM_STATES:
                rep["confirm_state"] = confirm_state
                if confirm_state == "awaiting_confirm":
                    slot["status"] = "確認待ち"
                    slot["cursor"]["x"] = 0.80
                    slot["cursor"]["y"] = 0.90
                    slot["cursor"]["state"] = "confirm"
                    self.session["phase"] = "confirm"
                    self.session["phase_label"] = "確認待ち（安全ゲート）"
                elif confirm_state == "done":
                    slot["status"] = "完了 ✓"
                    slot["cursor"]["x"] = 0.80
                    slot["cursor"]["y"] = 0.90
                    slot["cursor"]["click_seq"] += 1
                    slot["cursor"]["state"] = "done"
                    self.session["phase"] = "done"
                    self.session["phase_label"] = "全タスク完了 ✓"
                    self.session["finished_at"] = time.time()
            if "thought_line" in body:
                slot["thought_line"] = _sanitize_thought(body["thought_line"])
                slot["thought_seq"] += 1
            slot["updated_at"] = time.time()
            out = json.loads(json.dumps(slot))
        self._broadcast()
        return out

    def browse_slot(self, slot_id: int, body: dict[str, Any]) -> dict[str, Any]:
        sid = validate_slot_id(slot_id)
        raw_url = validate_board_url(str(body.get("url") or ""))
        sanitized_url = sanitize_page_url(raw_url)
        host = urllib.parse.urlsplit(raw_url).hostname or sanitized_url

        with self._lock:
            slot = self.slots[sid]
            slot["mode"] = "web"
            slot["url"] = sanitized_url
            slot["site_label"] = str(body.get("site_label") or host)
            if body.get("label"):
                slot["label"] = str(body["label"])
            slot["status"] = str(body.get("loading_status") or "読込中...")
            if body.get("loading_thought"):
                slot["thought_line"] = _sanitize_thought(body["loading_thought"])
                slot["thought_seq"] += 1
            elif not slot["thought_line"]:
                slot["thought_line"] = _sanitize_thought(f"{host} を開いてるよ…")
                slot["thought_seq"] += 1
            if self.session["phase"] == "standby":
                self.session["phase"] = "running"
                self.session["phase_label"] = "並列調査中"
                self.session["started_at"] = self.session["started_at"] or time.time()
            slot["updated_at"] = time.time()
        self._broadcast()

        focus_arg = body.get("focus_text") if body.get("focus_text") not in (None, "") else body.get("target_text")
        scroll_y = int(body["scroll_y"]) if body.get("scroll_y") is not None else None
        wait_s = float(body.get("wait_s", 0.8))
        try:
            capture = self._backend.browse(
                sid,
                raw_url,
                focus_text=focus_arg,
                scroll_y=scroll_y,
                wait_s=wait_s,
            )
        except Exception:
            with self._lock:
                slot = self.slots[sid]
                slot["status"] = "取得エラー"
                slot["updated_at"] = time.time()
            self._broadcast()
            raise

        with self._lock:
            slot = self.slots[sid]
            slot["title"] = capture.title
            slot["status"] = str(body.get("status") or "調査中")
            if "thought_line" in body and body["thought_line"] is not None:
                slot["thought_line"] = _sanitize_thought(body["thought_line"])
                slot["thought_seq"] += 1
            slot["cursor"]["x"] = max(0.05, min(0.95, float(capture.cursor_x)))
            slot["cursor"]["y"] = max(0.08, min(0.92, float(capture.cursor_y)))
            slot["cursor"]["click_seq"] += 1
            slot["cursor"]["state"] = str(body.get("cursor_state") or "working")
            slot["highlight"] = capture.highlight
            self._frames[sid] = capture.jpeg_bytes
            self._last_matched_text[sid] = capture.matched_text
            self._frame_counter += 1
            slot["frame_seq"] = self._frame_counter
            slot["updated_at"] = time.time()
            out = json.loads(json.dumps(slot))
        self._broadcast()
        out["matched_text"] = capture.matched_text
        return out

    def focus_slot(self, slot_id: int, body: dict[str, Any]) -> dict[str, Any]:
        sid = validate_slot_id(slot_id)
        focus_arg = body.get("focus_text") if body.get("focus_text") not in (None, "") else body.get("target_text")
        scroll_y = int(body["scroll_y"]) if body.get("scroll_y") is not None else None
        capture = self._backend.focus(sid, focus_text=focus_arg, scroll_y=scroll_y)

        with self._lock:
            slot = self.slots[sid]
            if body.get("label"):
                slot["label"] = str(body["label"])
            if body.get("status"):
                slot["status"] = str(body["status"])
            if "thought_line" in body and body["thought_line"] is not None:
                slot["thought_line"] = _sanitize_thought(body["thought_line"])
                slot["thought_seq"] += 1
            slot["cursor"]["x"] = max(0.05, min(0.95, float(capture.cursor_x)))
            slot["cursor"]["y"] = max(0.08, min(0.92, float(capture.cursor_y)))
            slot["cursor"]["click_seq"] += 1
            if body.get("cursor_state"):
                slot["cursor"]["state"] = str(body["cursor_state"])
            slot["highlight"] = capture.highlight
            self._frames[sid] = capture.jpeg_bytes
            self._last_matched_text[sid] = capture.matched_text
            self._frame_counter += 1
            slot["frame_seq"] = self._frame_counter
            slot["updated_at"] = time.time()
            out = json.loads(json.dumps(slot))
        self._broadcast()
        out["matched_text"] = capture.matched_text
        return out

    def run_slots_parallel(self, action: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Execute browse, focus, or say across 1..6 slots concurrently, preserving input order."""
        act = (action or "browse").strip().lower()
        if act not in {"browse", "focus", "say"}:
            raise ValueError(f"Unsupported batch board action: {act!r}")
        if not isinstance(items, list) or not (1 <= len(items) <= SLOT_COUNT):
            raise ValueError("slots must be a non-empty list of 1 to 6 slot operations")

        def _exec(item: dict[str, Any]) -> dict[str, Any]:
            if not isinstance(item, dict):
                return {"slot": None, "ok": False, "error": "slot item must be an object"}
            try:
                sid = validate_slot_id(item.get("slot"))
                if act == "browse":
                    res = self.browse_slot(sid, item)
                elif act == "focus":
                    res = self.focus_slot(sid, item)
                else:
                    res = self.set_slot_say(sid, item)
                out: dict[str, Any] = {
                    "slot": sid,
                    "ok": True,
                    "mode": res.get("mode", ""),
                }
                if res.get("title"):
                    out["title"] = res["title"]
                if res.get("matched_text"):
                    out["matched_text"] = res["matched_text"]
                return out
            except Exception as exc:
                return {"slot": item.get("slot"), "ok": False, "error": str(exc)}

        max_workers = max(1, min(5, len(items)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            return list(pool.map(_exec, items))

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._backend.shutdown()


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_board_handler(hub: BoardHub):
    """Build an HTTP/SSE request handler bound to `hub`."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len or 0)
            except ValueError as exc:
                raise ValueError("invalid Content-Length header") from exc
            if length < 0:
                raise ValueError("negative Content-Length header")
            if length > MAX_BODY_BYTES:
                raise OverflowError(f"request body exceeds {MAX_BODY_BYTES} bytes")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:
            path = urllib.parse.urlparse(self.path).path

            if path in ("/", "/index.html"):
                raw = BOARD_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/state":
                self._send_json(hub.snapshot())
                return

            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = hub.subscribe()
                try:
                    initial = json.dumps(hub.snapshot(), ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=15.0)
                            self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    hub.unsubscribe(q)
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "slot" and parts[3] == "frame":
                try:
                    sid = validate_slot_id(parts[2])
                except ValueError:
                    self._send_json({"error": "invalid slot id"}, 400)
                    return
                frame = hub.get_frame(sid)
                if not frame:
                    self.send_response(HTTPStatus.NO_CONTENT)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(frame)
                return

            self._send_json({"error": "not found"}, 404)

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json()
            except OverflowError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 413)
                return
            except Exception as exc:
                self._send_json({"ok": False, "error": f"invalid json: {exc}"}, 400)
                return

            if path == "/api/session":
                try:
                    self._send_json({"ok": True, "state": hub.update_session(body)})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return

            if path == "/api/batch":
                try:
                    action = str(body.get("action") or "browse")
                    slots = body.get("slots")
                    if not isinstance(slots, list):
                        raise ValueError("slots must be a list")
                    results = hub.run_slots_parallel(action, slots)
                    self._send_json({"ok": all(r.get("ok") for r in results), "results": results})
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return

            parts = [p for p in path.split("/") if p]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "slot":
                try:
                    sid = validate_slot_id(parts[2])
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                    return
                action = parts[3]
                try:
                    if action == "browse":
                        res = hub.browse_slot(sid, body)
                    elif action == "focus":
                        res = hub.focus_slot(sid, body)
                    elif action == "say":
                        res = hub.set_slot_say(sid, body)
                    elif action == "report":
                        res = hub.update_slot_report(sid, body)
                    elif action == "standby":
                        res = hub.set_slot_standby(sid)
                    else:
                        self._send_json({"ok": False, "error": f"unknown action: {action}"}, 404)
                        return
                    self._send_json({"ok": True, "slot": res})
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 500)
                return

            self._send_json({"ok": False, "error": "not found"}, 404)

    return Handler


class LiveBoardServer:
    """Managed HTTP/SSE server wrapping a `BoardHub`."""

    def __init__(
        self,
        hub: BoardHub | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 8787,
        backend: str = "cdp",
        allow_non_loopback: bool = False,
    ) -> None:
        if not allow_non_loopback and not _is_loopback_host(host):
            raise ValueError(
                f"Refusing to bind live board to non-loopback host {host!r} without allow_non_loopback=True"
            )
        self.host = host
        self.requested_port = int(port)
        self.hub = hub if hub is not None else BoardHub(backend=_create_backend(backend))
        self._server = _ReuseThreadingHTTPServer((self.host, self.requested_port), make_board_handler(self.hub))
        self.port = int(self._server.server_address[1])
        self._thread: threading.Thread | None = None
        self._closed = False

    @property
    def url(self) -> str:
        host_fmt = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"http://{host_fmt}:{self.port}/"

    @property
    def is_running(self) -> bool:
        return (not self._closed) and (self._thread is not None and self._thread.is_alive())

    def start_background(self) -> str:
        """Start serving HTTP/SSE in a daemon thread and return the board URL."""
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._server.serve_forever,
                name="sg-live-board-http",
                daemon=True,
            )
            self._thread.start()
        return self.url

    def serve_forever(self) -> None:
        """Serve HTTP/SSE in the foreground until interrupted or shut down."""
        try:
            self._server.serve_forever()
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        """Stop the HTTP server, close its socket, and shut down the BoardHub/browser backend."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._thread is not None and self._thread.is_alive():
                self._server.shutdown()
                self._thread.join(timeout=3.0)
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass
        self.hub.shutdown()


def board_http_request(
    base_url: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """Send a JSON GET/POST request to a LiveBoardServer (bypassing proxy env vars for loopback)."""
    full_url = base_url.rstrip("/") + path
    parsed = urllib.parse.urlsplit(full_url)
    is_loopback = _is_loopback_host(parsed.hostname or "")
    if payload is None:
        req = urllib.request.Request(full_url, method="GET")
    else:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            full_url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
    opener = _NO_PROXY_OPENER if is_loopback else urllib.request.build_opener()
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def run_board_ctl(
    base_url: str,
    cmd: str,
    *,
    query: str = "",
    layout: str = "auto",
    no_reset: bool = False,
    phase: str = "",
    phase_label: str = "",
    slot: int | None = None,
    url: str = "",
    focus_text: str = "",
    scroll_y: int | None = None,
    thought_line: str = "",
    loading_thought: str = "",
    label: str = "",
    site_label: str = "",
    status: str | None = None,
    wait_s: float = 0.8,
    x: float | None = None,
    y: float | None = None,
    click: bool = False,
    heading: str = "",
    card_tag: str = "",
    card_color: str = "",
    card_text: str = "",
    table_json: str = "",
    hint: str | None = None,
    confirm_label: str = "",
    confirm_state: str = "",
    clear_cards: bool = False,
    timeout: float = 40.0,
) -> dict[str, Any]:
    """Execute a CLI control action against a running LiveBoardServer."""
    if cmd == "state":
        return board_http_request(base_url, "/api/state", timeout=timeout)
    if cmd == "start":
        return board_http_request(
            base_url,
            "/api/session",
            {
                "query": query,
                "layout": layout,
                "phase": "running",
                "reset": not no_reset,
            },
            timeout=timeout,
        )
    if cmd == "phase":
        payload: dict[str, Any] = {"phase": phase}
        if phase_label:
            payload["phase_label"] = phase_label
        return board_http_request(base_url, "/api/session", payload, timeout=timeout)
    if cmd == "browse":
        sid = validate_slot_id(slot)
        payload = {"url": url, "status": status or "調査中", "wait_s": wait_s}
        if focus_text:
            payload["focus_text"] = focus_text
        if thought_line:
            payload["thought_line"] = thought_line
        if loading_thought:
            payload["loading_thought"] = loading_thought
        if label:
            payload["label"] = label
        if site_label:
            payload["site_label"] = site_label
        return board_http_request(base_url, f"/api/slot/{sid}/browse", payload, timeout=timeout)
    if cmd == "focus":
        sid = validate_slot_id(slot)
        payload = {}
        if focus_text:
            payload["focus_text"] = focus_text
        if scroll_y is not None:
            payload["scroll_y"] = scroll_y
        if thought_line:
            payload["thought_line"] = thought_line
        if status:
            payload["status"] = status
        if label:
            payload["label"] = label
        return board_http_request(base_url, f"/api/slot/{sid}/focus", payload, timeout=timeout)
    if cmd == "say":
        sid = validate_slot_id(slot)
        payload = {"thought_line": thought_line, "click": bool(click)}
        if status is not None:
            payload["status"] = status
        if label:
            payload["label"] = label
        if x is not None:
            payload["x"] = x
        if y is not None:
            payload["y"] = y
        return board_http_request(base_url, f"/api/slot/{sid}/say", payload, timeout=timeout)
    if cmd == "report":
        sid = validate_slot_id(6 if slot is None else slot)
        payload = {}
        if heading:
            payload["heading"] = heading
        if label:
            payload["label"] = label
        if clear_cards:
            payload["clear_cards"] = True
        if card_text:
            payload["card"] = {
                "tag": card_tag or "Worker",
                "color": card_color or "#38bdf8",
                "text": card_text,
            }
        if table_json:
            tbl = json.loads(table_json)
            if isinstance(tbl, dict):
                if "headers" in tbl:
                    payload["table_headers"] = tbl["headers"]
                if "rows" in tbl:
                    payload["table_rows"] = tbl["rows"]
        if hint is not None:
            payload["hint"] = hint
        if confirm_label:
            payload["confirm_label"] = confirm_label
        if confirm_state:
            payload["confirm_state"] = confirm_state
        if thought_line:
            payload["thought_line"] = thought_line
        return board_http_request(base_url, f"/api/slot/{sid}/report", payload, timeout=timeout)
    if cmd == "standby":
        sid = validate_slot_id(slot)
        return board_http_request(base_url, f"/api/slot/{sid}/standby", {}, timeout=timeout)
    raise ValueError(f"Unknown board ctl command: {cmd!r}")


__all__ = [
    "BOARD_HTML",
    "BoardBrowserBackend",
    "BoardHub",
    "BrowseCapture",
    "CDPBoardBackend",
    "LiveBoardServer",
    "MAX_BODY_BYTES",
    "PlaywrightBoardBackend",
    "SLOT_COUNT",
    "SLOT_SPECS",
    "VALID_CONFIRM_STATES",
    "VALID_LAYOUTS",
    "VALID_PHASES",
    "VIEWPORT_H",
    "VIEWPORT_W",
    "board_http_request",
    "make_board_handler",
    "run_board_ctl",
    "validate_board_url",
    "validate_slot_id",
]

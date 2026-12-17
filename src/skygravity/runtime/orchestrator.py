"""SkyGravity runtime orchestrator: perception, 5-tier execution ladder, safety gate, and live events."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import json
import math
import os
import threading
import time
import uuid
from collections import deque
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Sequence

from skygravity.config import SkyGravityConfig, load_config
from skygravity.core.commands import CommandParseError, parse_command_batch
from skygravity.core.contracts import (
    EXECUTION_MODES,
    MUTATING_VERBS,
    TAB_VERBS,
    ActionEnvelope,
    ActionMode,
    BBoxPx,
    BrowserTab,
    Command,
    DecisionAnswer,
    DecisionQuestion,
    ExecOutcome,
    Frame,
    IntuitionAssessment,
    LiveEvent,
    OSDriver,
    Observation,
    RawAXNode,
    SceneDelta,
    SceneNode,
    SessionState,
    TabLease,
    TaskTriage,
    VerifyVerdict,
    clean_ui_text,
)
from skygravity.drivers import OverlayHUD, create_os_driver
from skygravity.perception.capture import FrameRingBuffer, crop_frame, hamming_distance
from skygravity.perception.page_profiles import PageProfileStore, normalize_page_key, sanitize_page_url
from skygravity.perception.resolver import PIDQueryLimiter, TargetResolver
from skygravity.perception.scene_graph import SceneGraph
from skygravity.providers.decider import assess_plan_intuition
from skygravity.providers.factory import create_decider, create_grounder, create_planner
from skygravity.safety.gate import SafetyGate
from skygravity.safety.utterance_buffer import UtteranceSpeculativeBuffer


@dataclasses.dataclass
class TabSession:
    """Isolated per-tab perception state, revision history, resolver, and lock for concurrent multi-tab work."""

    tab_id: str
    scene_graph: SceneGraph
    ring: FrameRingBuffer
    resolver: TargetResolver
    delta_history: deque[SceneDelta] = dataclasses.field(default_factory=lambda: deque(maxlen=64))
    rev_node_snapshots: dict[int, dict[str, tuple[str, str, tuple[int, int]]]] = dataclasses.field(default_factory=dict)
    rev_order: deque[int] = dataclasses.field(default_factory=lambda: deque(maxlen=64))
    last_canvas_crop: Frame | None = None
    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    action_lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)


class SkyGravityOrchestrator:
    """Coordinates OS perception, 4-layer safety, 5-tier actuation, verification, and Live/Planner routing."""

    def __init__(
        self,
        config: SkyGravityConfig | None = None,
        driver: OSDriver | None = None,
        decider: Any = None,
        grounder: Any = None,
        live_client: Any = None,
        overlay: OverlayHUD | None = None,
        confirm_responder: Callable[[str, str, str], Awaitable[bool]] | None = None,
        page_profiles: PageProfileStore | None = None,
    ) -> None:
        self.config: SkyGravityConfig = config or load_config()
        self.driver: OSDriver = driver or create_os_driver()
        if hasattr(self.driver, "_cjk_clipboard_paste") and not self.config.cjk_clipboard_paste:
            self.driver._cjk_clipboard_paste = False  # type: ignore[attr-defined]

        if decider is None:
            self.decider: Any = create_decider(self.config)
        else:
            self.decider = decider

        if grounder is None:
            self.grounder: Any = create_grounder(self.config)
        else:
            self.grounder = grounder

        self.live_client: Any = live_client
        self.overlay: OverlayHUD = overlay if overlay is not None else OverlayHUD()
        self.confirm_responder = confirm_responder

        self.state: str = SessionState.IDLE
        self.mode: str = self.config.default_mode
        self.scene_graph: SceneGraph = SceneGraph()
        self.ring: FrameRingBuffer = FrameRingBuffer(capacity=16)
        platform_name = getattr(self.driver, "platform_name", "")
        is_test_runner = bool(os.environ.get("PYTEST_CURRENT_TEST")) or (
            "unittest" in __import__("sys").modules and not self.config.page_cache_path
        )
        is_synthetic_driver = (
            platform_name == "mock"
            or bool(getattr(self.driver, "_custom_runner", False))
            or bool(getattr(self.driver, "_custom_ps_runner", False))
            or bool(getattr(self.driver, "_is_benchmark_driver", False))
            or (is_test_runner and not self.config.page_cache_path)
        )
        if page_profiles is not None:
            self.page_profiles: PageProfileStore = page_profiles
        elif is_synthetic_driver:
            self.page_profiles = PageProfileStore(
                persist=False,
                enabled=self.config.enable_page_cache,
            )
        else:
            self.page_profiles = PageProfileStore(
                path=self.config.page_cache_path or None,
                enabled=self.config.enable_page_cache,
            )
        cdp = getattr(self.driver, "_cdp", None)
        if cdp is not None and callable(getattr(cdp, "set_scope_resolver", None)):
            cdp.set_scope_resolver(self._resolve_cdp_scope)

        self.pid_limiter: PIDQueryLimiter = PIDQueryLimiter(
            max_hz=0.0 if platform_name in {"mock", "browser"} else 4.0,
            timeout_s=2.5 if platform_name == "windows" else 0.15,
        )
        self.resolver: TargetResolver = TargetResolver(
            self.scene_graph,
            decider=self.decider,
            grounder=self.grounder,
            page_profiles=self.page_profiles,
        )
        self.safety_gate: SafetyGate = SafetyGate(
            confirm_threshold=self.config.confirm_threshold,
            require_confirmations=self.config.require_confirmations,
        )
        self.utterance_buffer: UtteranceSpeculativeBuffer = UtteranceSpeculativeBuffer(
            clause_pause_s=self.config.clause_pause_s,
        )
        self.delta_history: deque[SceneDelta] = deque(maxlen=64)
        self.last_canvas_crop: Frame | None = None

        self._last_raw_nodes: list[RawAXNode] = []
        self._rev_node_snapshots: dict[int, dict[str, tuple[str, str, tuple[int, int]]]] = {}
        self._rev_order: deque[int] = deque(maxlen=64)
        self._pending_tool_tasks: dict[str, asyncio.Task[Any]] = {}

        self._tab_sessions: dict[str, TabSession] = {}
        self._tab_leases: dict[str, TabLease] = {}
        self._lease_lock = threading.RLock()
        self.active_tab_id: str = ""
        self._active_action_count: int = 0
        self._reviewing_count: int = 0
        self._base_state: str = SessionState.IDLE
        self._pre_acting_state: str = SessionState.IDLE
        self._last_decider_tab_id: str = ""
        self._last_decider_scene_rev: int = 0
        self._fallback_browser: Any = None
        self._fallback_browser_lock = threading.RLock()
        self._using_fallback_browser: bool = False
        self._last_cdp_unavailable_reason: str = ""

        self.metrics: dict[str, Any] = {
            "observe_count": 0,
            "observe_latencies_ms": [],
            "act_count": 0,
            "act_success_count": 0,
            "act_denied_count": 0,
            "act_stale_count": 0,
            "act_error_count": 0,
            "local_verify_count": 0,
            "decider_verify_count": 0,
            "decider_call_count": 0,
            "decider_triage_count": 0,
            "decider_latencies_ms": [],
            "intuition_act_now_count": 0,
            "intuition_needs_plan_count": 0,
            "intuition_mid_task_escalations": 0,
            "leases_acquired": 0,
            "leases_released": 0,
            "leases_reaped": 0,
            "lease_conflicts": 0,
            "grounder_fallback_count": 0,
            "page_cache_hits": 0,
            "action_latencies_ms": [],
            "tier_counts": {},
            "interrupts_triggered": 0,
            "last_error": "",
        }

    # --- Interrupts & session lifecycle ---

    def check_interrupts(self) -> str | None:
        """Poll hardware kill-switch (double-Esc) and physical human takeover."""
        if self.driver.poll_kill_switch():
            self.metrics["interrupts_triggered"] += 1
            self.emergency_stop("double_esc")
            return "terminated"
        if self.mode == ActionMode.DRIVE and self.driver.poll_physical_takeover():
            self.metrics["interrupts_triggered"] += 1
            self.pause("physical_takeover")
            return "paused"
        return None

    def emergency_stop(self, reason: str = "user_stop") -> dict[str, Any]:
        """Immediately halt automation, clear deferred queue, release held inputs, and clear overlay."""
        self.state = SessionState.TERMINATED
        self.utterance_buffer.reset()
        self.driver.release_all_inputs()
        self.overlay.pending_confirmation = None
        self.overlay.clear()
        for task in list(self._pending_tool_tasks.values()):
            if not task.done():
                task.cancel()
        self._pending_tool_tasks.clear()
        return {
            "ok": True,
            "state": self.state,
            "mode": self.mode,
            "reason": reason,
            "scene_revision": self.scene_graph.rev,
        }

    def pause(self, reason: str = "user_pause") -> dict[str, Any]:
        """Pause active execution and release all held synthetic inputs."""
        self.state = SessionState.PAUSED
        self.driver.release_all_inputs()
        return {
            "ok": True,
            "state": self.state,
            "mode": self.mode,
            "reason": reason,
            "scene_revision": self.scene_graph.rev,
        }

    def resume(self) -> dict[str, Any]:
        """Reset session state from PAUSED or TERMINATED back to IDLE."""
        if self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
            self.state = SessionState.IDLE
        return {
            "ok": True,
            "state": self.state,
            "mode": self.mode,
            "scene_revision": self.scene_graph.rev,
        }

    def close(self) -> None:
        """Close the underlying OS/browser driver and overlay HUD, releasing any managed Chromium process."""
        for task in list(self._pending_tool_tasks.values()):
            if not task.done():
                task.cancel()
        self._pending_tool_tasks.clear()
        with self._lease_lock:
            self._tab_leases.clear()
        with self._fallback_browser_lock:
            fb = self._fallback_browser
            self._fallback_browser = None
            self._using_fallback_browser = False
        for target in (fb, self.driver, self.overlay):
            if target is None:
                continue
            close_fn = getattr(target, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def __enter__(self) -> SkyGravityOrchestrator:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def provider_diagnostics(self) -> dict[str, Any]:
        """Return latest non-secret diagnostics for decider, grounder, and OS UIA driver."""
        diag: dict[str, Any] = {
            "decider": dict(getattr(self.decider, "last_diagnostic", {}) or {}),
            "grounder": dict(getattr(self.grounder, "last_diagnostic", {}) or {}),
        }
        uia_fn = getattr(self.driver, "uia_diagnostics", None)
        if callable(uia_fn):
            diag["uia"] = uia_fn()
        return diag

    def _current_page_key(self) -> str:
        return normalize_page_key(
            self.scene_graph.page_url,
            self.scene_graph.app_name,
            self.scene_graph.window_title,
        )

    def _resolve_cdp_scope(self, page_url: str) -> tuple[str, tuple[str, ...]]:
        if not self.page_profiles.enabled:
            return ("", ())
        key = normalize_page_key(
            page_url,
            self.scene_graph.app_name,
            self.scene_graph.window_title,
        )
        prof = self.page_profiles.get(key) if key else None
        if prof is None:
            return ("", ())
        return (prof.cdp_root_selector, tuple(prof.exclude_selectors))

    # --- Multi-tab session & lifecycle management ---

    @property
    def using_fallback_browser(self) -> bool:
        return bool(self._using_fallback_browser and self._fallback_browser is not None)

    @staticmethod
    def _auto_launch_fallback_enabled() -> bool:
        raw = str(os.environ.get("SKYGRAVITY_AUTO_LAUNCH_BROWSER", "1") or "").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    def _managed_browser_fallback_note(self) -> str:
        endpoint = str(getattr(getattr(self.driver, "_cdp", None), "endpoint_url", "") or "http://127.0.0.1:9222")
        return (
            f"Launched isolated managed Chromium (unauthenticated profile) because no browser CDP endpoint "
            f"was reachable at {endpoint}. To reuse an existing Chrome session, start Chrome with "
            "--remote-debugging-port=9222 (or set SKYGRAVITY_AUTO_LAUNCH_BROWSER=0 to disable fallback)."
        )

    def _format_cdp_unavailable_hint(self, endpoint: str = "", detail: str = "") -> str:
        ep = (endpoint or "http://127.0.0.1:9222").strip()
        plat = getattr(self.driver, "platform_name", "unknown")
        if plat == "windows":
            launch_cmd = 'chrome.exe --remote-debugging-port=9222 --user-data-dir="%TEMP%\\skygravity-cdp"'
        elif plat == "macos":
            launch_cmd = 'open -na "Google Chrome" --args --remote-debugging-port=9222 --user-data-dir=/tmp/skygravity-cdp'
        else:
            launch_cmd = "google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/skygravity-cdp"
        extra = f" ({detail})" if detail else ""
        return (
            f"CDP endpoint {ep} is not reachable{extra}. "
            f"Start Chrome with `{launch_cmd}` to attach to an existing desktop browser, "
            "or run SkyGravity with `--platform browser` for managed headless Chromium."
        )

    def _create_fallback_browser_driver(self) -> Any:
        from skygravity.drivers.browser import CDPBrowserDriver

        return CDPBrowserDriver(headless=True, auto_launch=True)

    def _attach_scope_resolver(self, cdp: Any) -> Any:
        if cdp is not None and callable(getattr(cdp, "set_scope_resolver", None)):
            if getattr(cdp, "_scope_resolver", None) is None:
                cdp.set_scope_resolver(self._resolve_cdp_scope)
        return cdp

    def _get_cdp(self, *, ensure_started: bool = True) -> Any:
        # 1. Native CDPBrowserDriver (already owns managed browser lifecycle)
        ensure_fn = getattr(self.driver, "ensure_started", None)
        if callable(ensure_fn):
            if ensure_started:
                try:
                    ensure_fn()
                except Exception:
                    pass
            return self._attach_scope_resolver(getattr(self.driver, "_cdp", None))

        # 2. Reuse active managed Chromium fallback if already started
        with self._fallback_browser_lock:
            if self._fallback_browser is not None:
                if getattr(self._fallback_browser, "is_running", False):
                    return self._attach_scope_resolver(self._fallback_browser.cdp)
                self._using_fallback_browser = False

        driver_cdp = getattr(self.driver, "_cdp", None)
        if not ensure_started:
            return self._attach_scope_resolver(driver_cdp)

        # 3. Probe existing desktop browser CDP endpoint first
        probe_detail = ""
        if driver_cdp is not None and getattr(driver_cdp, "enabled", False):
            probe_fn = getattr(driver_cdp, "probe", None)
            if not callable(probe_fn):
                self._last_cdp_unavailable_reason = ""
                return self._attach_scope_resolver(driver_cdp)
            try:
                ok, probe_detail, _ = probe_fn(force=False)
            except Exception as exc:
                ok, probe_detail = (False, str(exc))
            if ok:
                self._last_cdp_unavailable_reason = ""
                return self._attach_scope_resolver(driver_cdp)

        # Preserve mock/synthetic driver behavior in unit tests without spawning Chrome
        platform_name = getattr(self.driver, "platform_name", "unknown")
        if platform_name == "mock":
            self._last_cdp_unavailable_reason = ""
            return self._attach_scope_resolver(driver_cdp)

        endpoint = str(getattr(driver_cdp, "endpoint_url", "") or "http://127.0.0.1:9222")

        # 4. Auto-launch isolated managed Chromium fallback unless explicitly disabled
        if not self._auto_launch_fallback_enabled():
            self._last_cdp_unavailable_reason = self._format_cdp_unavailable_hint(endpoint, probe_detail)
            return None

        with self._fallback_browser_lock:
            if self._fallback_browser is not None and getattr(self._fallback_browser, "is_running", False):
                self._using_fallback_browser = True
                return self._attach_scope_resolver(self._fallback_browser.cdp)
            try:
                fb = self._create_fallback_browser_driver()
                ok_start, start_detail = fb.start()
                if ok_start:
                    self._fallback_browser = fb
                    self._using_fallback_browser = True
                    self._last_cdp_unavailable_reason = ""
                    return self._attach_scope_resolver(fb.cdp)
                try:
                    fb.close()
                except Exception:
                    pass
                self._last_cdp_unavailable_reason = self._format_cdp_unavailable_hint(
                    endpoint,
                    f"auto-fallback failed: {start_detail}",
                )
                return None
            except Exception as exc:
                self._last_cdp_unavailable_reason = self._format_cdp_unavailable_hint(
                    endpoint,
                    f"auto-fallback error: {exc}",
                )
                return None

    async def _get_cdp_async(self, *, ensure_started: bool = True) -> Any:
        """Non-blocking variant of `_get_cdp` that offloads browser startup/probes off the event loop."""
        if not ensure_started:
            return self._get_cdp(ensure_started=False)
        return await asyncio.to_thread(self._get_cdp, ensure_started=True)

    def _get_or_create_tab_session(self, tab_id: str) -> TabSession:
        tid = str(tab_id or "").strip()
        existing = self._tab_sessions.get(tid)
        if existing is not None:
            return existing
        if not self._tab_sessions and self.scene_graph.rev == 0:
            session = TabSession(
                tab_id=tid,
                scene_graph=self.scene_graph,
                ring=self.ring,
                resolver=self.resolver,
                delta_history=self.delta_history,
                rev_node_snapshots=self._rev_node_snapshots,
                rev_order=self._rev_order,
                last_canvas_crop=self.last_canvas_crop,
            )
        else:
            sg = SceneGraph()
            ring = FrameRingBuffer(capacity=16)
            resolver = TargetResolver(
                sg,
                decider=self.decider,
                grounder=self.grounder,
                page_profiles=self.page_profiles,
            )
            session = TabSession(
                tab_id=tid,
                scene_graph=sg,
                ring=ring,
                resolver=resolver,
            )
        self._tab_sessions[tid] = session
        return session

    def _bind_active_tab(self, tab_id: str) -> TabSession:
        session = self._get_or_create_tab_session(tab_id)
        self.active_tab_id = session.tab_id
        self.scene_graph = session.scene_graph
        self.ring = session.ring
        self.resolver = session.resolver
        self.delta_history = session.delta_history
        self._rev_node_snapshots = session.rev_node_snapshots
        self._rev_order = session.rev_order
        self.last_canvas_crop = session.last_canvas_crop
        cdp = (
            self._fallback_browser.cdp
            if self._fallback_browser is not None
            else getattr(self.driver, "_cdp", None)
        )
        if cdp is not None and hasattr(cdp, "active_tab_id"):
            cdp.active_tab_id = session.tab_id
        return session

    def _prune_closed_tab_sessions(self, live_tab_ids: set[str]) -> None:
        if not live_tab_ids:
            return
        stale = [tid for tid in self._tab_sessions if tid not in live_tab_ids]
        for tid in stale:
            self._tab_sessions.pop(tid, None)
        with self._lease_lock:
            stale_leases = [tid for tid in self._tab_leases if tid not in live_tab_ids]
            for tid in stale_leases:
                self._tab_leases.pop(tid, None)

    def _tab_wire_entry(self, tab: BrowserTab) -> dict[str, Any]:
        entry = tab.to_wire_dict()
        raw_url = str(tab.url or "").strip()
        if raw_url.lower() == "about:blank":
            entry["url"] = "about:blank"
        else:
            entry["url"] = sanitize_page_url(raw_url)
        sess = self._tab_sessions.get(tab.tab_id)
        if sess is not None:
            entry["scene_revision"] = sess.scene_graph.rev
            entry["node_count"] = len(sess.scene_graph.nodes)
            entry["focused_id"] = sess.scene_graph.focused_id
        else:
            entry["scene_revision"] = 0
            entry["node_count"] = 0
            entry["focused_id"] = None
        lease = self._get_active_lease(tab.tab_id)
        entry["lease"] = lease.to_wire_dict() if lease is not None else None
        return entry

    def _sync_tabs_list(self, tabs: list[BrowserTab]) -> list[dict[str, Any]]:
        if tabs:
            self._prune_closed_tab_sessions({t.tab_id for t in tabs})
            active_t = next((t for t in tabs if t.active), tabs[0])
            if not self.active_tab_id or self.active_tab_id not in {t.tab_id for t in tabs}:
                self._bind_active_tab(active_t.tab_id)
        return [self._tab_wire_entry(t) for t in tabs]

    def list_tabs(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Return open CDP tabs enriched with per-tab SceneGraph revision and node counts."""
        cdp = self._get_cdp(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "list_tabs", None)):
            return []
        tabs: list[BrowserTab] = cdp.list_tabs(force=force)
        return self._sync_tabs_list(tabs)

    async def list_tabs_async(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Non-blocking async variant of `list_tabs`."""
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "list_tabs", None)):
            return []
        tabs: list[BrowserTab] = await asyncio.to_thread(cdp.list_tabs, force=force)
        return self._sync_tabs_list(tabs)

    async def open_tab(
        self,
        url: str = "about:blank",
        *,
        background: bool = False,
        wait_until: str = "domcontentloaded",
        wait_timeout_s: float = 8.0,
        new_window: bool = False,
    ) -> dict[str, Any]:
        """Validate URL through SafetyGate and open a new CDP browser tab."""
        clean_url = (url or "about:blank").strip() or "about:blank"
        cmd = Command(
            verb="new_tab",
            text=clean_url,
            raw=f'new_tab {"--bg " if background else ""}"{clean_url}"',
            meta={"background": bool(background)},
        )
        verdict = await self.safety_gate.evaluate(
            cmd,
            decider=self.decider,
            platform=getattr(self.driver, "platform_name", "unknown"),
        )
        if not verdict.allowed:
            return {
                "ok": False,
                "status": "denied" if verdict.decision == "deny" else "awaiting_confirm",
                "error": verdict.reason,
                "tab": None,
            }
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "new_tab", None)):
            return {
                "ok": False,
                "status": "error",
                "error": self._last_cdp_unavailable_reason or "CDP bridge unavailable",
                "tab": None,
            }

        new_tab_kwargs: dict[str, Any] = {
            "background": bool(background),
            "wait_until": wait_until,
            "wait_timeout_s": wait_timeout_s,
        }
        if new_window:
            new_tab_kwargs["new_window"] = True
        ok, tab, detail = await asyncio.to_thread(cdp.new_tab, clean_url, **new_tab_kwargs)
        if not ok or tab is None:
            return {"ok": False, "status": "error", "error": detail, "tab": None}
        self._get_or_create_tab_session(tab.tab_id)
        if not background:
            self._bind_active_tab(tab.tab_id)
            tab.active = True
        out: dict[str, Any] = {
            "ok": True,
            "status": "ok",
            "detail": detail,
            "tab": self._tab_wire_entry(tab),
            "active_tab_id": self.active_tab_id,
        }
        if self.using_fallback_browser:
            out["managed_browser_fallback"] = True
            out["managed_browser_note"] = self._managed_browser_fallback_note()
        return out

    async def open_tabs(
        self,
        urls: Sequence[str],
        *,
        background: bool = True,
        wait_until: str = "domcontentloaded",
        wait_timeout_s: float = 8.0,
        new_window: bool = False,
    ) -> list[dict[str, Any]]:
        """Batch-open multiple browser tabs concurrently after SafetyGate URL validation."""
        url_list = [str(u or "about:blank").strip() or "about:blank" for u in urls]
        if not url_list:
            return []

        results: list[dict[str, Any] | None] = [None] * len(url_list)
        safe_indices: list[int] = []
        safe_urls: list[str] = []
        platform_name = getattr(self.driver, "platform_name", "unknown")

        for idx, clean_url in enumerate(url_list):
            cmd = Command(
                verb="new_tab",
                text=clean_url,
                raw=f'new_tab {"--bg " if background else ""}"{clean_url}"',
                meta={"background": bool(background)},
            )
            verdict = await self.safety_gate.evaluate(
                cmd,
                decider=self.decider,
                platform=platform_name,
            )
            if not verdict.allowed:
                results[idx] = {
                    "ok": False,
                    "status": "denied" if verdict.decision == "deny" else "awaiting_confirm",
                    "error": verdict.reason,
                    "tab": None,
                }
            else:
                safe_indices.append(idx)
                safe_urls.append(clean_url)

        if not safe_urls:
            return [r for r in results if r is not None]

        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "new_tabs", None)):
            err_msg = self._last_cdp_unavailable_reason or "CDP bridge unavailable"
            for idx in safe_indices:
                results[idx] = {"ok": False, "status": "error", "error": err_msg, "tab": None}
            return [r for r in results if r is not None]

        # Batch-create all safe targets with a single /json/list refresh, then wait for load in parallel
        batch_kwargs: dict[str, Any] = {
            "background": bool(background),
            "wait_until": "none",
        }
        if new_window:
            batch_kwargs["new_window"] = True
        batch_raw = await asyncio.to_thread(cdp.new_tabs, safe_urls, **batch_kwargs)

        created_tabs: list[tuple[int, str, BrowserTab]] = []
        for pos, (ok, tab, detail) in enumerate(batch_raw):
            orig_idx = safe_indices[pos]
            if not ok or tab is None:
                results[orig_idx] = {"ok": False, "status": "error", "error": detail, "tab": None}
                continue
            self._get_or_create_tab_session(tab.tab_id)
            created_tabs.append((orig_idx, safe_urls[pos], tab))
            results[orig_idx] = {
                "ok": True,
                "status": "ok",
                "detail": detail,
                "tab": self._tab_wire_entry(tab),
                "active_tab_id": self.active_tab_id,
            }

        if not background and created_tabs:
            final_tab = created_tabs[-1][2]
            self._bind_active_tab(final_tab.tab_id)

        eff_wait = (wait_until or "none").strip().lower()
        if eff_wait != "none" and created_tabs and callable(getattr(cdp, "wait_for_load", None)):
            await asyncio.gather(
                *[
                    asyncio.to_thread(
                        cdp.wait_for_load,
                        tab.tab_id,
                        wait_until=eff_wait,
                        timeout_s=wait_timeout_s,
                        expected_url=orig_url,
                    )
                    for _, orig_url, tab in created_tabs
                ]
            )
            refreshed = await asyncio.to_thread(cdp.list_tabs, force=True)
            ref_by_id = {t.tab_id: t for t in refreshed}
            for orig_idx, _, tab in created_tabs:
                upd = ref_by_id.get(tab.tab_id, tab)
                if results[orig_idx] is not None:
                    results[orig_idx]["tab"] = self._tab_wire_entry(upd)
                    results[orig_idx]["active_tab_id"] = self.active_tab_id

        return [r for r in results if r is not None]

    def _get_active_lease(self, tab_id: str, *, now: float | None = None) -> TabLease | None:
        tid = str(tab_id or "").strip()
        if not tid:
            return None
        ts = time.time() if now is None else float(now)
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None or lease.is_expired(ts):
                return None
            return lease

    def _check_tab_lease(
        self,
        tab_id: str | None,
        owner_id: str | None = None,
        *,
        renew_ttl_s: float | None = None,
    ) -> tuple[bool, str]:
        """Verify exclusive tab lease ownership; slide TTL forward on matching owner activity."""
        tid = str(tab_id or "").strip()
        if not tid:
            return (True, "")
        caller = str(owner_id or "").strip()
        now = time.time()
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None or lease.is_expired(now):
                return (True, "")
            if lease.owner_id != caller:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return (
                    False,
                    f"Tab {tid} is exclusively leased by owner {lease.owner_id!r} (lease_id={lease.lease_id})",
                )
            if renew_ttl_s is not None and renew_ttl_s > 0.0:
                lease.expires_at = max(lease.expires_at, now + float(renew_ttl_s))
            return (True, "")

    def list_tab_leases(self, *, include_expired: bool = False) -> list[dict[str, Any]]:
        """List active (and optionally expired) tab leases."""
        now = time.time()
        with self._lease_lock:
            out: list[dict[str, Any]] = []
            for lease in self._tab_leases.values():
                if not include_expired and lease.is_expired(now):
                    continue
                out.append(lease.to_wire_dict(now=now))
            return out

    async def reap_expired_leases(
        self,
        *,
        now: float | None = None,
        close_ephemeral: bool = True,
    ) -> list[dict[str, Any]]:
        """Reap expired leases and auto-close expired ephemeral worker tabs to prevent orphan leaks."""
        ts = time.time() if now is None else float(now)
        expired: list[TabLease] = []
        with self._lease_lock:
            for tid, lease in list(self._tab_leases.items()):
                if lease.is_expired(ts):
                    expired.append(self._tab_leases.pop(tid))

        reaped: list[dict[str, Any]] = []
        for lease in expired:
            closed = False
            close_detail = ""
            if close_ephemeral and lease.ephemeral:
                res = await self.close_tab(lease.tab_id, force=True)
                closed = bool(res.get("ok"))
                close_detail = str(res.get("detail") or res.get("error") or "")
            self.metrics["leases_reaped"] = int(self.metrics.get("leases_reaped", 0)) + 1
            reaped.append(
                {
                    "lease_id": lease.lease_id,
                    "tab_id": lease.tab_id,
                    "owner_id": lease.owner_id,
                    "ephemeral": bool(lease.ephemeral),
                    "closed_tab": closed,
                    "detail": close_detail,
                }
            )
        return reaped

    async def acquire_tab_lease(
        self,
        owner_id: str,
        *,
        tab_id: str | None = None,
        url: str = "about:blank",
        auto_close: bool | None = None,
        ttl_s: float = 180.0,
        background: bool = True,
        wait_until: str = "domcontentloaded",
        wait_timeout_s: float = 8.0,
        label: str = "",
    ) -> dict[str, Any]:
        """Acquire an exclusive tab lease for a worker agent (opening a new ephemeral tab if tab_id is omitted)."""
        owner = str(owner_id or "").strip()
        if not owner:
            return {"ok": False, "status": "error", "error": "`owner_id` is required to acquire a tab lease"}
        eff_ttl = max(1.0, min(3600.0, float(ttl_s)))
        await self.reap_expired_leases(close_ephemeral=True)

        req_tab_id = str(tab_id).strip() if tab_id not in (None, "") else ""
        now = time.time()

        if req_tab_id:
            cdp = await self._get_cdp_async(ensure_started=True)
            if cdp is None or not callable(getattr(cdp, "resolve_tab", None)):
                return {"ok": False, "status": "error", "error": "CDP bridge unavailable"}
            resolved = await asyncio.to_thread(cdp.resolve_tab, req_tab_id, force=False)
            if resolved is None:
                resolved = await asyncio.to_thread(cdp.resolve_tab, req_tab_id, force=True)
            if resolved is None:
                return {"ok": False, "status": "error", "error": f"Tab not found: {req_tab_id}"}

            with self._lease_lock:
                existing = self._tab_leases.get(resolved.tab_id)
                if existing is not None and not existing.is_expired(now):
                    if existing.owner_id != owner:
                        self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                        return {
                            "ok": False,
                            "status": "lease_conflict",
                            "error": f"Tab {resolved.tab_id} is already leased by owner {existing.owner_id!r}",
                            "lease": existing.to_wire_dict(now=now),
                        }
                    existing.expires_at = now + eff_ttl
                    if label:
                        existing.label = str(label).strip()
                    lease = existing
                else:
                    ephemeral = False if auto_close is None else bool(auto_close)
                    lease = TabLease(
                        lease_id=f"lease_{uuid.uuid4().hex[:10]}",
                        tab_id=resolved.tab_id,
                        owner_id=owner,
                        ephemeral=ephemeral,
                        acquired_at=now,
                        expires_at=now + eff_ttl,
                        label=str(label or "").strip(),
                    )
                    self._tab_leases[resolved.tab_id] = lease
                    self.metrics["leases_acquired"] = int(self.metrics.get("leases_acquired", 0)) + 1

            return {
                "ok": True,
                "status": "ok",
                "tab_id": resolved.tab_id,
                "tab": self._tab_wire_entry(resolved),
                "lease": lease.to_wire_dict(now=now),
                "active_tab_id": self.active_tab_id,
            }

        opened = await self.open_tab(
            url,
            background=background,
            wait_until=wait_until,
            wait_timeout_s=wait_timeout_s,
        )
        if not opened.get("ok") or not isinstance(opened.get("tab"), dict):
            return {
                "ok": False,
                "status": str(opened.get("status") or "error"),
                "error": str(opened.get("error") or opened.get("detail") or "Failed to open leased tab"),
            }
        new_tid = str(opened["tab"].get("tab_id") or "")
        ephemeral = True if auto_close is None else bool(auto_close)
        now = time.time()
        lease = TabLease(
            lease_id=f"lease_{uuid.uuid4().hex[:10]}",
            tab_id=new_tid,
            owner_id=owner,
            ephemeral=ephemeral,
            acquired_at=now,
            expires_at=now + eff_ttl,
            label=str(label or "").strip(),
        )
        with self._lease_lock:
            self._tab_leases[new_tid] = lease
            self.metrics["leases_acquired"] = int(self.metrics.get("leases_acquired", 0)) + 1

        tab_wire = dict(opened["tab"])
        tab_wire["lease"] = lease.to_wire_dict(now=now)
        return {
            "ok": True,
            "status": "ok",
            "tab_id": new_tid,
            "tab": tab_wire,
            "lease": lease.to_wire_dict(now=now),
            "active_tab_id": self.active_tab_id,
        }

    def renew_tab_lease(self, tab_id: str, owner_id: str, *, ttl_s: float = 180.0) -> dict[str, Any]:
        """Extend the TTL of an existing tab lease held by `owner_id`."""
        tid = str(tab_id or "").strip()
        owner = str(owner_id or "").strip()
        eff_ttl = max(1.0, min(3600.0, float(ttl_s)))
        now = time.time()
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None or lease.is_expired(now):
                return {"ok": False, "status": "error", "error": f"No active lease for tab {tid!r}"}
            if lease.owner_id != owner:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return {
                    "ok": False,
                    "status": "lease_conflict",
                    "error": f"Tab {tid} is leased by {lease.owner_id!r}, not {owner!r}",
                }
            lease.expires_at = now + eff_ttl
            return {"ok": True, "status": "ok", "tab_id": tid, "lease": lease.to_wire_dict(now=now)}

    async def release_tab_lease(
        self,
        tab_id: str,
        *,
        owner_id: str | None = None,
        close_tab: bool | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Release a tab lease and automatically close the tab if ephemeral (or `close_tab=True`)."""
        tid = str(tab_id or "").strip()
        caller = str(owner_id or "").strip()
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None:
                return {"ok": True, "status": "ok", "released": False, "closed_tab": False, "tab_id": tid}
            if not force and caller and lease.owner_id != caller:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return {
                    "ok": False,
                    "status": "lease_conflict",
                    "error": f"Tab {tid} is leased by {lease.owner_id!r}, not {caller!r}",
                    "tab_id": tid,
                }
            if not force and not caller:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return {
                    "ok": False,
                    "status": "lease_conflict",
                    "error": f"`owner_id` (or force=True) is required to release lease on tab {tid}",
                    "tab_id": tid,
                }
            self._tab_leases.pop(tid, None)
            self.metrics["leases_released"] = int(self.metrics.get("leases_released", 0)) + 1

        should_close = lease.ephemeral if close_tab is None else bool(close_tab)
        closed_ok = False
        close_detail = ""
        if should_close:
            res = await self.close_tab(tid, force=True)
            closed_ok = bool(res.get("ok"))
            close_detail = str(res.get("detail") or res.get("error") or "")

        return {
            "ok": True,
            "status": "ok",
            "released": True,
            "closed_tab": closed_ok if should_close else False,
            "close_requested": should_close,
            "detail": close_detail,
            "tab_id": tid,
            "owner_id": lease.owner_id,
            "lease_id": lease.lease_id,
            "active_tab_id": self.active_tab_id,
        }

    async def release_owner_leases(
        self,
        owner_id: str,
        *,
        close_ephemeral: bool = True,
    ) -> dict[str, Any]:
        """Clean up a finished worker agent and all of its leased ephemeral tabs in one call."""
        owner = str(owner_id or "").strip()
        if not owner:
            return {"ok": False, "status": "error", "error": "`owner_id` is required", "released": []}
        with self._lease_lock:
            owned_tids = [tid for tid, l in self._tab_leases.items() if l.owner_id == owner]

        results: list[dict[str, Any]] = []
        for tid in owned_tids:
            with self._lease_lock:
                lease = self._tab_leases.get(tid)
                ephemeral = bool(lease.ephemeral) if lease is not None else False
            res = await self.release_tab_lease(
                tid,
                owner_id=owner,
                close_tab=(ephemeral and close_ephemeral),
                force=True,
            )
            results.append(res)

        return {
            "ok": True,
            "status": "ok",
            "owner_id": owner,
            "released_count": len(results),
            "closed_count": sum(1 for r in results if r.get("closed_tab")),
            "results": results,
            "active_tab_id": self.active_tab_id,
        }

    @contextlib.asynccontextmanager
    async def leased_tab(
        self,
        owner_id: str,
        *,
        tab_id: str | None = None,
        url: str = "about:blank",
        auto_close: bool | None = None,
        ttl_s: float = 180.0,
        background: bool = True,
        wait_until: str = "domcontentloaded",
        label: str = "",
    ) -> AsyncIterator[tuple[dict[str, Any], TabLease]]:
        """Async context manager coupling a worker agent's lifetime to an exclusively leased tab."""
        acq = await self.acquire_tab_lease(
            owner_id,
            tab_id=tab_id,
            url=url,
            auto_close=auto_close,
            ttl_s=ttl_s,
            background=background,
            wait_until=wait_until,
            label=label,
        )
        if not acq.get("ok"):
            raise RuntimeError(str(acq.get("error") or "Failed to acquire tab lease"))
        tid = str(acq["tab_id"])
        lease = self._get_active_lease(tid)
        if lease is None:
            raise RuntimeError(f"Lease missing immediately after acquisition for tab {tid}")
        try:
            yield (dict(acq["tab"]), lease)
        finally:
            await self.release_tab_lease(tid, owner_id=owner_id, force=True)

    async def _resolve_canonical_tab_id(
        self,
        tab_ref: str | int | None,
        *,
        ensure_started: bool = False,
    ) -> str:
        """Resolve an index, short prefix, or @query tab reference to its canonical full tab_id."""
        if tab_ref is None:
            return ""
        raw = str(tab_ref).strip()
        if not raw:
            return ""
        cdp = await self._get_cdp_async(ensure_started=ensure_started)
        if cdp is not None and callable(getattr(cdp, "resolve_tab", None)):
            target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=False)
            if target is None:
                target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=True)
            if target is not None and getattr(target, "tab_id", ""):
                return str(target.tab_id)
        return raw

    async def switch_tab(self, tab_ref: str | int, *, owner_id: str | None = None) -> dict[str, Any]:
        """Switch active browser tab and rebind orchestrator's active SceneGraph."""
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "activate_tab", None)):
            return {
                "ok": False,
                "status": "error",
                "error": self._last_cdp_unavailable_reason or "CDP bridge unavailable",
                "tab": None,
            }
        if callable(getattr(cdp, "resolve_tab", None)):
            target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=False)
            if target is None:
                target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=True)
            if target is not None:
                ok_lease, lease_err = self._check_tab_lease(target.tab_id, owner_id, renew_ttl_s=180.0)
                if not ok_lease:
                    return {"ok": False, "status": "lease_conflict", "error": lease_err, "tab": None}
        ok, tab, detail = await asyncio.to_thread(cdp.activate_tab, tab_ref)
        if not ok or tab is None:
            return {"ok": False, "status": "error", "error": detail, "tab": None}
        self._bind_active_tab(tab.tab_id)
        tab.active = True
        return {
            "ok": True,
            "status": "ok",
            "detail": detail,
            "tab": self._tab_wire_entry(tab),
            "active_tab_id": self.active_tab_id,
        }

    async def close_tab(
        self,
        tab_ref: str | int | None = None,
        *,
        owner_id: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Close a browser tab and dispose of its isolated TabSession (respecting exclusive tab leases)."""
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "close_tab", None)):
            return {
                "ok": False,
                "status": "error",
                "error": self._last_cdp_unavailable_reason or "CDP bridge unavailable",
                "closed_tab_id": "",
            }
        if not force:
            eff_ref = tab_ref if (tab_ref is not None and str(tab_ref).strip() != "") else (self.active_tab_id or None)
            target = None
            if eff_ref is not None and callable(getattr(cdp, "resolve_tab", None)):
                target = await asyncio.to_thread(cdp.resolve_tab, eff_ref, force=False)
                if target is None:
                    target = await asyncio.to_thread(cdp.resolve_tab, eff_ref, force=True)
            check_tid = target.tab_id if target is not None else (str(eff_ref).strip() if eff_ref is not None else "")
            if check_tid:
                ok_lease, lease_err = self._check_tab_lease(check_tid, owner_id)
                if not ok_lease:
                    return {
                        "ok": False,
                        "status": "lease_conflict",
                        "error": lease_err,
                        "closed_tab_id": "",
                    }
        ok, closed_id, detail = await asyncio.to_thread(cdp.close_tab, tab_ref)
        if not ok:
            return {"ok": False, "status": "error", "error": detail, "closed_tab_id": closed_id}
        if closed_id:
            self._tab_sessions.pop(closed_id, None)
            with self._lease_lock:
                self._tab_leases.pop(closed_id, None)
        remaining = await asyncio.to_thread(cdp.list_tabs, force=True)
        if remaining:
            next_active = next((t for t in remaining if t.active), remaining[0])
            self._bind_active_tab(next_active.tab_id)
        else:
            self.active_tab_id = ""
        return {
            "ok": True,
            "status": "ok",
            "detail": detail,
            "closed_tab_id": closed_id,
            "active_tab_id": self.active_tab_id,
            "remaining_tabs": [self._tab_wire_entry(t) for t in remaining],
        }

    def status_summary(self) -> dict[str, Any]:
        """Return non-secret runtime status, scene metadata, open tabs, leases, and latency telemetry."""
        page_key = self._current_page_key()
        prof = self.page_profiles.get(page_key) if page_key else None
        tabs_summary: list[dict[str, Any]] = []
        cdp = (
            self._fallback_browser.cdp
            if self._fallback_browser is not None
            else getattr(self.driver, "_cdp", None)
        )
        if cdp is not None and getattr(cdp, "enabled", False) and callable(getattr(cdp, "list_tabs", None)):
            try:
                tabs_summary = [self._tab_wire_entry(t) for t in cdp.list_tabs(force=False)]
            except Exception:
                tabs_summary = []
        proxy_summary: dict[str, Any] | None = None
        tls_summary: dict[str, Any] | None = None
        proxy_src = self._fallback_browser if self._fallback_browser is not None else self.driver
        proxy_info_fn = getattr(proxy_src, "proxy_info", None)
        if callable(proxy_info_fn):
            try:
                proxy_summary = dict(proxy_info_fn())
            except Exception:
                proxy_summary = None
        tls_info_fn = getattr(proxy_src, "tls_info", None)
        if callable(tls_info_fn):
            try:
                tls_summary = dict(tls_info_fn())
            except Exception:
                tls_summary = None
        elif getattr(self.driver, "platform_name", "") != "mock":
            try:
                from skygravity.drivers.browser import resolve_browser_tls_config

                env_tls = resolve_browser_tls_config(env=os.environ).to_public_dict()
                if env_tls.get("ignore_certificate_errors") or env_tls.get("custom_ca_count"):
                    tls_summary = env_tls
            except Exception:
                tls_summary = None
        res_summary: dict[str, Any] = {
            "ok": True,
            "state": self.state,
            "mode": self.mode,
            "platform": getattr(self.driver, "platform_name", "unknown"),
            "scene_revision": self.scene_graph.rev,
            "app": self.scene_graph.app_name,
            "window": self.scene_graph.window_title,
            "page_key": page_key,
            "page_profile": prof.to_summary_dict() if prof is not None else None,
            "focused_id": self.scene_graph.focused_id,
            "node_count": len(self.scene_graph.nodes),
            "active_tab_id": self.active_tab_id,
            "tabs": tabs_summary,
            "leases": self.list_tab_leases(),
            "metrics": dict(self.metrics),
            "diagnostics": self.provider_diagnostics(),
            "config": self.config.to_public_dict(),
        }
        if self.using_fallback_browser:
            res_summary["managed_browser_fallback"] = True
            res_summary["managed_browser_note"] = self._managed_browser_fallback_note()
        if proxy_summary is not None:
            res_summary["proxy"] = proxy_summary
        if tls_summary is not None:
            res_summary["tls"] = tls_summary
            warn_msg = str(tls_summary.get("warning") or "").strip()
            if warn_msg:
                res_summary["warnings"] = [warn_msg]
        return res_summary

    # --- Perception & diffs ---

    def _record_rev_snapshot(
        self,
        rev: int,
        *,
        scene_graph: SceneGraph | None = None,
        rev_snapshots: dict[int, dict[str, tuple[str, str, tuple[int, int]]]] | None = None,
        rev_order: deque[int] | None = None,
    ) -> None:
        if rev <= 0:
            return
        sg = self.scene_graph if scene_graph is None else scene_graph
        snaps = self._rev_node_snapshots if rev_snapshots is None else rev_snapshots
        order = self._rev_order if rev_order is None else rev_order
        if rev not in snaps:
            if len(order) >= (order.maxlen or 64):
                evicted = order.popleft()
                snaps.pop(evicted, None)
            order.append(rev)
        snaps[rev] = {
            nid: (node.role, node.label, node.bbox_px.center)
            for nid, node in sg.nodes.items()
        }

    def _is_pid_tripped(self, pid: int, now: float) -> bool:
        st = self.pid_limiter._states.get(pid)
        return st is not None and st.tripped_until > now

    async def _observe_cdp_tab(
        self,
        tab_ref: str | int,
        *,
        include_frame: bool = False,
        region: BBoxPx | None = None,
        node_id: str | None = None,
        bind_active: bool = False,
    ) -> tuple[Observation, SceneDelta]:
        """Observe a specific CDP tab in its isolated TabSession without stealing focus."""
        t0 = time.perf_counter()
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "resolve_tab", None)):
            raise RuntimeError("CDP bridge unavailable for tab observation")

        tab = await asyncio.to_thread(cdp.resolve_tab, tab_ref)
        if tab is None:
            raise KeyError(f"Tab not found: {tab_ref!r}")

        session = self._bind_active_tab(tab.tab_id) if bind_active else self._get_or_create_tab_session(tab.tab_id)
        async with session.lock:
            screen_size = self.driver.get_screen_size()
            now_mono = time.monotonic()

            read_kwargs: dict[str, Any] = {
                "active_window": {
                    "app_name": "chromium",
                    "window_title": tab.title,
                    "window_id": tab.tab_id,
                    "pid": 0,
                },
                "max_nodes": 250,
                "tab_id": tab.tab_id,
            }
            if tab.url:
                tab_root, tab_excludes = self._resolve_cdp_scope(tab.url)
                if tab_root or tab_excludes:
                    read_kwargs["root_selector"] = tab_root
                    read_kwargs["exclude_selectors"] = tab_excludes
            raw_nodes = await asyncio.to_thread(cdp.read_dom_nodes, **read_kwargs)

            frame: Frame | None = None
            changed_frac = 0.0
            diff_box: BBoxPx | None = None
            need_shot = include_frame or (not raw_nodes)
            if need_shot:
                shot = await asyncio.to_thread(
                    cdp.capture_tab_screenshot,
                    tab.tab_id,
                    region=None,
                )
                if shot is not None:
                    frame, changed_frac, diff_box = session.ring.push(shot)

            canvas_rect = (
                diff_box
                if (diff_box is not None and changed_frac > 0.0005 and diff_box.w >= 12 and diff_box.h >= 12)
                else None
            )
            eff_title = (raw_nodes[0].window_title if raw_nodes else "") or tab.title
            eff_url = (raw_nodes[0].page_url if raw_nodes else "") or tab.url
            frame_dhash = frame.dhash if frame is not None else 0

            delta = session.scene_graph.ingest_ax(
                raw_nodes,
                screen_size=screen_size,
                app_name="chromium",
                window_title=eff_title,
                now=now_mono,
                scroll_debounce_s=self.config.scroll_debounce_s,
                canvas_dirty_rect=canvas_rect,
                dhash=frame_dhash,
                page_url=eff_url,
            )

            page_key = normalize_page_key(
                session.scene_graph.page_url,
                session.scene_graph.app_name,
                session.scene_graph.window_title,
            )
            if page_key:
                canvas_only = bool((not raw_nodes and canvas_rect is not None) or delta.transition == "canvas_updated")
                self.page_profiles.record_observe(
                    page_key,
                    uia_truncated=False,
                    canvas_only=canvas_only,
                )

            if not delta.is_empty():
                session.delta_history.append(delta)
                self._record_rev_snapshot(
                    session.scene_graph.rev,
                    scene_graph=session.scene_graph,
                    rev_snapshots=session.rev_node_snapshots,
                    rev_order=session.rev_order,
                )
            elif session.scene_graph.rev > 0 and session.scene_graph.rev not in session.rev_node_snapshots:
                self._record_rev_snapshot(
                    session.scene_graph.rev,
                    scene_graph=session.scene_graph,
                    rev_snapshots=session.rev_node_snapshots,
                    rev_order=session.rev_order,
                )

            if frame is not None and delta.transition == "canvas_updated" and delta.canvas_dirty_rect is not None:
                session.last_canvas_crop = crop_frame(frame, delta.canvas_dirty_rect)
            elif delta.transition in {"app_switched", "modal_opened", "modal_closed", "elements_mutated"}:
                session.last_canvas_crop = None
            if bind_active:
                self.last_canvas_crop = session.last_canvas_crop

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            self.metrics["observe_count"] += 1
            self.metrics["observe_latencies_ms"].append(elapsed_ms)
            if len(self.metrics["observe_latencies_ms"]) > 128:
                del self.metrics["observe_latencies_ms"][:-128]

            out_frame: Frame | None = None
            if include_frame and frame is not None:
                crop_target = region
                if crop_target is None and node_id:
                    nid = str(node_id).strip()
                    if nid.startswith("#"):
                        nid = nid[1:]
                    target_node = session.scene_graph.get_node(nid)
                    if target_node is not None:
                        crop_target = target_node.bbox_px
                if crop_target is not None:
                    scale_x = frame.width / float(max(1, screen_size[0]))
                    scale_y = frame.height / float(max(1, screen_size[1]))
                    if abs(scale_x - 1.0) > 0.02 or abs(scale_y - 1.0) > 0.02:
                        scaled_box = BBoxPx(
                            int(round(crop_target.x * scale_x)),
                            int(round(crop_target.y * scale_y)),
                            max(1, int(round(crop_target.w * scale_x))),
                            max(1, int(round(crop_target.h * scale_y))),
                        )
                    else:
                        scaled_box = crop_target
                    out_frame = crop_frame(frame, scaled_box, pad=0)
                else:
                    out_frame = frame

            obs = session.scene_graph.snapshot(
                frame=out_frame,
                dhash=frame_dhash,
            )
            obs.page_key = page_key
            obs.page_url = session.scene_graph.page_url
            obs.tab_id = tab.tab_id
            return (obs, delta)

    async def observe(
        self,
        include_frame: bool = False,
        *,
        force_ax: bool = False,
        region: BBoxPx | None = None,
        node_id: str | None = None,
        tab_id: str | None = None,
    ) -> tuple[Observation, SceneDelta]:
        """Capture frame + AX tree (or specific CDP tab without focus change) and ingest SceneDelta."""
        if tab_id is not None and str(tab_id).strip() != "":
            return await self._observe_cdp_tab(
                tab_id,
                include_frame=include_frame,
                region=region,
                node_id=node_id,
                bind_active=False,
            )

        if getattr(self.driver, "platform_name", "") == "browser":
            cdp = await self._get_cdp_async(ensure_started=True)
            if cdp is not None:
                active_tab = await asyncio.to_thread(cdp.resolve_tab, self.active_tab_id or None)
                if active_tab is not None:
                    return await self._observe_cdp_tab(
                        active_tab.tab_id,
                        include_frame=include_frame,
                        region=region,
                        node_id=node_id,
                        bind_active=True,
                    )

        t0 = time.perf_counter()

        raw_frame = self.driver.capture_frame(exclude_apps=self.config.exclude_apps)
        frame, changed_frac, diff_box = self.ring.push(raw_frame)

        active_win = self.driver.get_active_window() or {}
        screen_size = self.driver.get_screen_size()
        pid = int(active_win.get("pid", 0) or 0)
        now_mono = time.monotonic()

        active_app = str(active_win.get("app_name", "") or "")
        active_title = str(active_win.get("window_title", "") or "")
        cdp = getattr(self.driver, "_cdp", None)
        if cdp is not None and callable(getattr(cdp, "set_page_scope", None)):
            same_win = (
                active_app == self.scene_graph.app_name
                and active_title == self.scene_graph.window_title
            )
            pre_key = normalize_page_key(
                self.scene_graph.page_url if same_win else "",
                active_app,
                active_title,
            )
            pre_prof = self.page_profiles.get(pre_key) if pre_key else None
            if pre_prof is not None and (pre_prof.cdp_root_selector or pre_prof.exclude_selectors):
                cdp.set_page_scope(pre_prof.cdp_root_selector, pre_prof.exclude_selectors)
            else:
                cdp.set_page_scope("", ())

        should_query_ax = False
        if pid == 0 or self.scene_graph.rev == 0:
            should_query_ax = True
            self.pid_limiter.allow_query(pid, now=now_mono)
        elif force_ax:
            should_query_ax = not self._is_pid_tripped(pid, now_mono)
        else:
            should_query_ax = self.pid_limiter.allow_query(pid, now=now_mono)

        if should_query_ax:
            t_ax0 = time.perf_counter()
            raw_nodes = self.driver.read_ax_tree(exclude_apps=self.config.exclude_apps)
            elapsed_ax = time.perf_counter() - t_ax0
            if pid != 0:
                if elapsed_ax > self.pid_limiter.timeout_s:
                    self.pid_limiter.record_timeout(pid)
                else:
                    self.pid_limiter.record_success(pid, elapsed_ax)
            self._last_raw_nodes = list(raw_nodes)
        else:
            raw_nodes = self._last_raw_nodes

        canvas_rect = (
            diff_box
            if (diff_box is not None and changed_frac > 0.0005 and diff_box.w >= 12 and diff_box.h >= 12)
            else None
        )
        delta = self.scene_graph.ingest_ax(
            raw_nodes,
            screen_size=screen_size,
            app_name=active_app,
            window_title=active_title,
            now=now_mono,
            scroll_debounce_s=self.config.scroll_debounce_s,
            canvas_dirty_rect=canvas_rect,
            dhash=frame.dhash,
        )

        page_key = self._current_page_key()
        if page_key:
            uia_truncated = bool(should_query_ax and getattr(self.driver, "_uia_last_truncated", False))
            canvas_only = bool(
                (should_query_ax and not raw_nodes and canvas_rect is not None)
                or delta.transition == "canvas_updated"
            )
            self.page_profiles.record_observe(
                page_key,
                uia_truncated=uia_truncated,
                canvas_only=canvas_only,
            )

        if not delta.is_empty():
            self.delta_history.append(delta)
            self._record_rev_snapshot(self.scene_graph.rev)
        elif self.scene_graph.rev > 0 and self.scene_graph.rev not in self._rev_node_snapshots:
            self._record_rev_snapshot(self.scene_graph.rev)

        if delta.transition == "canvas_updated" and delta.canvas_dirty_rect is not None:
            self.last_canvas_crop = crop_frame(frame, delta.canvas_dirty_rect)
        elif delta.transition in {"app_switched", "modal_opened", "modal_closed", "elements_mutated"}:
            self.last_canvas_crop = None

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self.metrics["observe_count"] += 1
        self.metrics["observe_latencies_ms"].append(elapsed_ms)
        if len(self.metrics["observe_latencies_ms"]) > 128:
            del self.metrics["observe_latencies_ms"][:-128]

        out_frame: Frame | None = None
        if include_frame:
            crop_target = region
            if crop_target is None and node_id:
                nid = str(node_id).strip()
                if nid.startswith("#"):
                    nid = nid[1:]
                target_node = self.scene_graph.get_node(nid)
                if target_node is not None:
                    crop_target = target_node.bbox_px
            if crop_target is not None:
                scale_x = frame.width / float(max(1, screen_size[0]))
                scale_y = frame.height / float(max(1, screen_size[1]))
                if abs(scale_x - 1.0) > 0.02 or abs(scale_y - 1.0) > 0.02:
                    scaled_box = BBoxPx(
                        int(round(crop_target.x * scale_x)),
                        int(round(crop_target.y * scale_y)),
                        max(1, int(round(crop_target.w * scale_x))),
                        max(1, int(round(crop_target.h * scale_y))),
                    )
                else:
                    scaled_box = crop_target
                out_frame = crop_frame(frame, scaled_box, pad=0)
            else:
                out_frame = frame

        obs = self.scene_graph.snapshot(
            frame=out_frame,
            dhash=frame.dhash,
        )
        obs.page_key = page_key
        obs.page_url = self.scene_graph.page_url
        obs.tab_id = str(active_win.get("tab_id") or self.active_tab_id or "")
        return (obs, delta)

    async def observe_tabs(
        self,
        tab_ids: Sequence[str] | None = None,
        *,
        include_frame: bool = False,
    ) -> list[tuple[BrowserTab, Observation, SceneDelta]]:
        """Concurrently observe multiple (or all open) CDP tabs without switching focus."""
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "list_tabs", None)):
            return []
        open_tabs: list[BrowserTab] = await asyncio.to_thread(cdp.list_tabs, force=True)
        if not open_tabs:
            return []
        self._prune_closed_tab_sessions({t.tab_id for t in open_tabs})

        if tab_ids is not None:
            selected: list[BrowserTab] = []
            for ref in tab_ids:
                resolved = cdp.resolve_tab(ref)
                if resolved is not None and all(t.tab_id != resolved.tab_id for t in selected):
                    selected.append(resolved)
        else:
            selected = open_tabs

        async def _one(tab: BrowserTab) -> tuple[BrowserTab, Observation, SceneDelta]:
            obs, delta = await self._observe_cdp_tab(
                tab.tab_id,
                include_frame=include_frame,
                bind_active=(tab.tab_id == self.active_tab_id),
            )
            return (tab, obs, delta)

        return list(await asyncio.gather(*[_one(t) for t in selected]))

    def diff_since(self, since_rev: int = 0, *, tab_id: str | None = None) -> dict[str, Any]:
        """Aggregate/replay recent SceneDeltas after `since_rev` (optionally scoped to `tab_id`)."""
        rev_floor = int(since_rev)
        if tab_id is not None and str(tab_id).strip() != "":
            resolved_id = str(tab_id).strip()
            cdp = getattr(self.driver, "_cdp", None)
            if cdp is not None and callable(getattr(cdp, "resolve_tab", None)):
                resolved = cdp.resolve_tab(resolved_id)
                if resolved is not None:
                    resolved_id = resolved.tab_id
            sess = self._tab_sessions.get(resolved_id)
            if sess is None:
                return {
                    "since_rev": rev_floor,
                    "current_rev": 0,
                    "count": 0,
                    "deltas": [],
                    "app": "chromium",
                    "window": "",
                    "focused": None,
                    "tab_id": resolved_id,
                }
            deltas = [d for d in sess.delta_history if d.rev > rev_floor]
            return {
                "since_rev": rev_floor,
                "current_rev": sess.scene_graph.rev,
                "count": len(deltas),
                "deltas": [d.to_wire_dict() for d in deltas],
                "app": sess.scene_graph.app_name,
                "window": sess.scene_graph.window_title,
                "focused": sess.scene_graph.focused_id,
                "tab_id": resolved_id,
            }

        deltas = [d for d in self.delta_history if d.rev > rev_floor]
        out: dict[str, Any] = {
            "since_rev": rev_floor,
            "current_rev": self.scene_graph.rev,
            "count": len(deltas),
            "deltas": [d.to_wire_dict() for d in deltas],
            "app": self.scene_graph.app_name,
            "window": self.scene_graph.window_title,
            "focused": self.scene_graph.focused_id,
        }
        if self.active_tab_id:
            out["tab_id"] = self.active_tab_id
        return out

    # --- Stale-scene check & confirmation helpers ---

    def _check_stale_scene(
        self,
        envelope: ActionEnvelope,
        *,
        scene_graph: SceneGraph | None = None,
        rev_snapshots: dict[int, dict[str, tuple[str, str, tuple[int, int]]]] | None = None,
        ring: FrameRingBuffer | None = None,
    ) -> str | None:
        sg = self.scene_graph if scene_graph is None else scene_graph
        snaps = self._rev_node_snapshots if rev_snapshots is None else rev_snapshots
        eff_ring = self.ring if ring is None else ring
        if envelope.scene_revision <= 0 or envelope.scene_revision == sg.rev:
            return None

        cmd = envelope.command
        if cmd.target_id:
            nid = cmd.target_id[1:] if cmd.target_id.startswith("#") else cmd.target_id
            cur = sg.get_node(nid)
            if cur is None:
                return f"stale_scene: target {cmd.target_id} no longer exists at rev {sg.rev}"
            prev_snap = snaps.get(envelope.scene_revision, {}).get(nid)
            if prev_snap is None:
                return (
                    f"stale_scene: revision {envelope.scene_revision} mismatch "
                    f"(current={sg.rev}) and no baseline for {cmd.target_id}"
                )
            prev_role, prev_label, prev_center = prev_snap
            if cur.role != prev_role or cur.label != prev_label:
                return (
                    f"stale_scene: target {cmd.target_id} identity changed "
                    f"({prev_role}/{prev_label!r} -> {cur.role}/{cur.label!r})"
                )
            cx, cy = cur.bbox_px.center
            dist = math.hypot(cx - prev_center[0], cy - prev_center[1])
            if dist > 16.0:
                return (
                    f"stale_scene: target {cmd.target_id} moved {dist:.1f}px (>16px) "
                    f"between rev {envelope.scene_revision} and {sg.rev}"
                )
            return None

        if envelope.expected_dhash is not None:
            newest = eff_ring.newest()
            newest_dhash = newest.dhash if newest is not None else 0
            dist = hamming_distance(envelope.expected_dhash, newest_dhash)
            if dist <= 10:
                return None
            return f"stale_scene: frame dhash distance {dist} > 10"

        return (
            f"stale_scene: envelope scene_revision={envelope.scene_revision} "
            f"!= current rev={sg.rev}"
        )

    def _make_confirm_callable(
        self,
        command_id: str,
        summary: str,
        reason: str,
    ) -> Callable[[], Awaitable[bool]]:
        responder = self.confirm_responder
        assert responder is not None
        try:
            sig = inspect.signature(responder)
            param_count = len(sig.parameters)
        except (TypeError, ValueError):
            param_count = 3

        async def _call() -> bool:
            if param_count == 0:
                res = responder()  # type: ignore[call-arg]
            else:
                res = responder(command_id, summary, reason)
            if inspect.isawaitable(res):
                return bool(await res)
            return bool(res)

        return _call

    # --- Execution, working-agent decisions & closed-loop verification ---

    @staticmethod
    def _normalize_decision_questions(
        questions: Sequence[DecisionQuestion | Mapping[str, Any] | str],
    ) -> list[DecisionQuestion]:
        normalized: list[DecisionQuestion] = []
        used_names: set[str] = set()
        for idx, item in enumerate(questions):
            if isinstance(item, DecisionQuestion):
                q = DecisionQuestion(
                    name=str(item.name or f"q_{idx}").strip() or f"q_{idx}",
                    kind=str(item.kind or "yes_no").strip().lower(),
                    prompt=str(item.prompt or "").strip(),
                    options=[str(o).strip() for o in item.options if str(o).strip()],
                )
            elif isinstance(item, Mapping):
                raw_prompt = str(item.get("prompt") or item.get("question") or "").strip()
                if not raw_prompt:
                    continue
                raw_name = str(item.get("name") or f"q_{idx}").strip() or f"q_{idx}"
                raw_kind = str(item.get("kind") or ("choice" if item.get("options") else "yes_no")).strip().lower()
                raw_opts = item.get("options") or ()
                opts = [str(o).strip() for o in raw_opts if str(o).strip()] if isinstance(raw_opts, (list, tuple)) else []
                q = DecisionQuestion(
                    name=raw_name,
                    kind=raw_kind,
                    prompt=raw_prompt,
                    options=opts,
                )
            else:
                raw_prompt = str(item or "").strip()
                if not raw_prompt:
                    continue
                q = DecisionQuestion(
                    name=f"q_{idx}",
                    kind="yes_no",
                    prompt=raw_prompt,
                )

            if not q.prompt:
                continue
            if q.kind not in {"yes_no", "choice", "risk_score"}:
                raise ValueError(f"Unsupported decision question kind {q.kind!r} (expected yes_no, choice, or risk_score)")
            if q.kind == "choice" and len(q.options) < 2:
                raise ValueError(f"Decision question {q.name!r} with kind='choice' requires at least 2 options")
            base_name = q.name
            suffix = 1
            while q.name in used_names:
                q.name = f"{base_name}_{suffix}"
                suffix += 1
            used_names.add(q.name)
            normalized.append(q)
        return normalized

    async def decide_questions(
        self,
        questions: Sequence[DecisionQuestion | Mapping[str, Any] | str],
        *,
        tab_id: str | None = None,
        context: str = "",
        include_frame: bool = True,
        include_scene: bool = True,
        include_tabs: bool = False,
        timeout_s: float = 5.0,
    ) -> list[DecisionAnswer]:
        """Evaluate typed yes/no, choice, or risk_score questions in a single decider call."""
        qs = self._normalize_decision_questions(questions)
        if not qs or self.decider is None:
            return []

        session: TabSession | None = None
        resolved_tab_id = ""
        req_tid = str(tab_id).strip() if tab_id not in (None, "") else ""
        if req_tid:
            if req_tid in self._tab_sessions:
                resolved_tab_id = req_tid
                session = self._tab_sessions[req_tid]
            else:
                cdp = await self._get_cdp_async(
                    ensure_started=(getattr(self.driver, "platform_name", "") == "browser")
                )
                if cdp is not None and callable(getattr(cdp, "resolve_tab", None)):
                    resolved = await asyncio.to_thread(cdp.resolve_tab, req_tid, force=False)
                    if resolved is None:
                        resolved = await asyncio.to_thread(cdp.resolve_tab, req_tid, force=True)
                    if resolved is None:
                        raise KeyError(f"Tab not found: {req_tid!r}")
                    resolved_tab_id = str(resolved.tab_id)
                    session = self._tab_sessions.get(resolved_tab_id)
                else:
                    raise KeyError(f"Tab not found: {req_tid!r}")

            if session is None or (
                (include_scene and session.scene_graph.rev == 0)
                or (include_frame and session.ring.newest() is None)
            ):
                cdp_obs = await self._get_cdp_async(
                    ensure_started=(getattr(self.driver, "platform_name", "") == "browser")
                )
                if cdp_obs is not None and getattr(cdp_obs, "enabled", False):
                    await self._observe_cdp_tab(
                        resolved_tab_id,
                        include_frame=include_frame,
                        bind_active=False,
                    )
                    session = self._tab_sessions.get(resolved_tab_id)
                elif session is None:
                    raise KeyError(f"Tab session not available: {resolved_tab_id!r}")
        elif self.active_tab_id:
            session = self._tab_sessions.get(self.active_tab_id)
            resolved_tab_id = session.tab_id if session is not None else self.active_tab_id

        sg = session.scene_graph if session is not None else self.scene_graph
        ring = session.ring if session is not None else self.ring
        self._last_decider_tab_id = resolved_tab_id
        self._last_decider_scene_rev = sg.rev

        frames: Sequence[Frame] = ()
        if include_frame:
            newest = ring.newest()
            if newest is not None:
                frames = [newest]

        context_parts: list[str] = []
        extra_ctx = str(context or "").strip()
        if extra_ctx:
            context_parts.append(extra_ctx)

        if include_tabs:
            cdp_tabs = getattr(self.driver, "_cdp", None)
            if cdp_tabs is not None and getattr(cdp_tabs, "enabled", False):
                try:
                    open_tabs = await self.list_tabs_async(force=False)
                except Exception:
                    open_tabs = []
                if open_tabs:
                    compact_tabs = [
                        {
                            "tab_id": t.get("tab_id", ""),
                            "title": t.get("title", ""),
                            "url": sanitize_page_url(str(t.get("url", "") or "")),
                            "active": bool(t.get("active", False)),
                        }
                        for t in open_tabs[:20]
                    ]
                    context_parts.append(
                        f"OpenTabs({len(compact_tabs)}): {json.dumps(compact_tabs, ensure_ascii=False, separators=(',', ':'))}"
                    )

        if include_scene:
            tab_label = f"TabId={session.tab_id!r}, " if session is not None else ""
            context_parts.append(
                f"{tab_label}App={sg.app_name!r}, Window={sg.window_title!r}, "
                f"Rev={sg.rev}, Focused={sg.focused_id!r}, "
                f"Nodes={[n.to_wire_dict() for n in list(sg.nodes.values())[:40]]}"
            )

        context_text = "\n".join(context_parts)
        eff_timeout = max(0.5, min(30.0, float(timeout_s)))

        try:
            sig = inspect.signature(self.decider.decide)
            has_timeout = "timeout_s" in sig.parameters
        except (TypeError, ValueError):
            has_timeout = False

        t0 = time.perf_counter()
        if has_timeout:
            res = self.decider.decide(qs, frames=frames, context_text=context_text, timeout_s=eff_timeout)
        else:
            res = self.decider.decide(qs, frames=frames, context_text=context_text)
        if inspect.isawaitable(res):
            res = await res
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        self.metrics["decider_call_count"] = int(self.metrics.get("decider_call_count", 0)) + 1
        lats = self.metrics.setdefault("decider_latencies_ms", [])
        lats.append(elapsed_ms)
        if len(lats) > 128:
            del lats[:-128]

        return list(res) if isinstance(res, Sequence) else [res]

    async def check_questions(
        self,
        questions: Sequence[DecisionQuestion | Mapping[str, Any] | str],
        *,
        tab_id: str | None = None,
        context: str = "",
        include_frame: bool = True,
        include_scene: bool = True,
        include_tabs: bool = False,
        timeout_s: float = 5.0,
    ) -> list[DecisionAnswer]:
        """Batch yes/no, choice, or risk_score verification questions into a single decider call."""
        return await self.decide_questions(
            questions,
            tab_id=tab_id,
            context=context,
            include_frame=include_frame,
            include_scene=include_scene,
            include_tabs=include_tabs,
            timeout_s=timeout_s,
        )

    def _effective_triage_max_workers(self, max_workers: int) -> int:
        cap = max(1, min(10, int(max_workers)))
        drv_max_tabs = getattr(self.driver, "max_tabs", None)
        if isinstance(drv_max_tabs, int) and drv_max_tabs > 0:
            cap = min(cap, drv_max_tabs)
        cdp = getattr(self.driver, "_cdp", None)
        cdp_max_tabs = getattr(cdp, "max_tabs", None)
        if isinstance(cdp_max_tabs, int) and cdp_max_tabs > 0:
            cap = min(cap, cdp_max_tabs)
        return max(1, cap)

    def assess_intuition(
        self,
        goal: str,
        *,
        urls: Sequence[str] = (),
        subtasks: Sequence[str] = (),
        open_tab_count: int = 0,
        context: str = "",
        solo_threshold_s: float = 120.0,
        elapsed_s: float = 0.0,
        steps_taken: int = 0,
        discovered_items: int = 0,
    ) -> IntuitionAssessment:
        """Zero-latency System-1 check: act immediately on small tasks (<2 min solo), pause to plan on heavy ones."""
        return assess_plan_intuition(
            goal,
            urls=urls,
            subtasks=subtasks,
            open_tab_count=open_tab_count,
            context=context,
            solo_threshold_s=solo_threshold_s,
            elapsed_s=elapsed_s,
            steps_taken=steps_taken,
            discovered_items=discovered_items,
        )

    async def triage_task(
        self,
        goal: str,
        *,
        urls: Sequence[str] = (),
        subtasks: Sequence[str] = (),
        max_workers: int = 5,
        min_confidence: float = 0.60,
        tab_id: str | None = None,
        include_tabs: bool = True,
        include_frame: bool = False,
        context: str = "",
        timeout_s: float = 5.0,
        respect_intuition: bool = False,
        solo_threshold_s: float = 120.0,
        elapsed_s: float = 0.0,
        steps_taken: int = 0,
        discovered_items: int = 0,
    ) -> TaskTriage:
        """Pre-flight task triage: optional 0ms intuition fast-path + single batched decider call."""
        t0 = time.perf_counter()
        clean_goal = str(goal or "").strip()
        eff_max = self._effective_triage_max_workers(max_workers)
        eff_min_conf = max(0.0, min(1.0, float(min_confidence)))

        sanitized_urls = [sanitize_page_url(str(u).strip()) for u in urls if str(u).strip()]
        clean_subtasks = [str(s).strip() for s in subtasks if str(s).strip()]

        open_tab_count = len(self._tab_sessions)
        intuition = self.assess_intuition(
            clean_goal,
            urls=sanitized_urls,
            subtasks=clean_subtasks,
            open_tab_count=open_tab_count,
            context=context,
            solo_threshold_s=solo_threshold_s,
            elapsed_s=elapsed_s,
            steps_taken=steps_taken,
            discovered_items=discovered_items,
        )
        intuition_wire = intuition.to_wire_dict()

        if respect_intuition and not intuition.should_plan:
            self.metrics["intuition_act_now_count"] = int(self.metrics.get("intuition_act_now_count", 0)) + 1
            return TaskTriage(
                goal=clean_goal,
                execution_mode="single_tab",
                recommended_agents=1,
                max_workers=eff_max,
                has_side_effects=False,
                needs_visual_check=False,
                confidence=1.0,
                side_effect_policy="read_only_ok",
                rationale=intuition.rationale,
                via="intuition_fast_path",
                skipped_decider=True,
                intuition=intuition_wire,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        if intuition.should_plan:
            self.metrics["intuition_needs_plan_count"] = int(self.metrics.get("intuition_needs_plan_count", 0)) + 1
            if intuition.escalated_mid_task:
                self.metrics["intuition_mid_task_escalations"] = (
                    int(self.metrics.get("intuition_mid_task_escalations", 0)) + 1
                )

        if self.decider is None or not clean_goal:
            return TaskTriage(
                goal=clean_goal,
                execution_mode="single_tab",
                recommended_agents=1,
                max_workers=eff_max,
                has_side_effects=False,
                needs_visual_check=False,
                confidence=0.0,
                side_effect_policy="read_only_ok",
                rationale="Decider unavailable or empty goal; failing closed to single_tab (1 agent).",
                via="fail_closed",
                skipped_decider=True,
                intuition=intuition_wire,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

        agent_options = [str(i) for i in range(1, eff_max + 1)]
        questions: list[DecisionQuestion] = [
            DecisionQuestion(
                name="triage_execution_mode",
                kind="choice",
                prompt=(
                    "Choose the best browser execution strategy for this task:\n"
                    "- single_tab: single site/page, sequential dependencies, shared cart/wizard state, or interactive visual/layout tuning.\n"
                    "- batch_tabs: multiple independent URLs/pages that only need one-step opening and DOM/text reading or comparison by 1 agent.\n"
                    "- multi_agent: 2+ independent sites/subtasks where each tab needs its own multi-turn search/filter/navigation/form loop."
                ),
                options=["single_tab", "batch_tabs", "multi_agent"],
            ),
            DecisionQuestion(
                name="triage_recommended_agents",
                kind="choice",
                prompt=(
                    f"How many parallel worker agents (1..{eff_max}) should run concurrently? "
                    "Choose '1' for single_tab or batch_tabs; choose 2..N only for multi_agent tasks with independent multi-turn tabs."
                ),
                options=agent_options if len(agent_options) >= 2 else ["1", "2"],
            ),
            DecisionQuestion(
                name="triage_has_side_effects",
                kind="yes_no",
                prompt=(
                    "Does this task include external side effects or irreversible mutations "
                    "(purchase, payment, submit, publish, post, delete, booking, transfer) that require confirmation?"
                ),
            ),
            DecisionQuestion(
                name="triage_needs_visual_check",
                kind="yes_no",
                prompt=(
                    "Does this task primarily depend on visual/canvas/map/layout/PDF inspection "
                    "rather than structured DOM text?"
                ),
            ),
        ]

        ctx_lines = [f"Goal: {clean_goal}"]
        if sanitized_urls:
            ctx_lines.append(
                f"URLs({len(sanitized_urls)}): {json.dumps(sanitized_urls[:20], ensure_ascii=False, separators=(',', ':'))}"
            )
        if clean_subtasks:
            ctx_lines.append(
                f"Subtasks({len(clean_subtasks)}): {json.dumps(clean_subtasks[:20], ensure_ascii=False, separators=(',', ':'))}"
            )
        if discovered_items > 0:
            ctx_lines.append(f"DiscoveredItems({int(discovered_items)}): newly discovered candidate links/items on page")
        if elapsed_s > 0.0 or steps_taken > 0:
            ctx_lines.append(f"Progress: elapsed_s={float(elapsed_s):.1f}, steps_taken={int(steps_taken)}")
        extra_ctx = str(context or "").strip()
        if extra_ctx:
            ctx_lines.append(f"ExtraContext: {extra_ctx}")

        answers = await self.decide_questions(
            questions,
            tab_id=tab_id,
            context="\n".join(ctx_lines),
            include_frame=include_frame,
            include_scene=bool(tab_id or include_frame),
            include_tabs=include_tabs,
            timeout_s=timeout_s,
        )
        self.metrics["decider_triage_count"] = int(self.metrics.get("decider_triage_count", 0)) + 1

        by_name = {a.name: a for a in answers}
        mode_ans = by_name.get("triage_execution_mode")
        agents_ans = by_name.get("triage_recommended_agents")
        side_ans = by_name.get("triage_has_side_effects")
        visual_ans = by_name.get("triage_needs_visual_check")

        raw_mode = (mode_ans.choice.strip().lower() if mode_ans else "") or "single_tab"
        if raw_mode not in EXECUTION_MODES:
            raw_mode = "single_tab"
        mode_prob = float(mode_ans.probability) if mode_ans else 0.0

        raw_agents = 1
        if agents_ans and str(agents_ans.choice).strip().isdigit():
            raw_agents = int(str(agents_ans.choice).strip())
        agents_prob = float(agents_ans.probability) if agents_ans else 0.0

        has_side_effects = bool(
            side_ans is not None
            and (side_ans.choice.strip().lower() == "yes" or side_ans.probability >= 0.5)
        )
        needs_visual_check = bool(
            visual_ans is not None
            and (visual_ans.choice.strip().lower() == "yes" or visual_ans.probability >= 0.5)
        )

        explicit_multi = len(sanitized_urls) >= 2 or len(clean_subtasks) >= 2
        eff_mode = raw_mode
        eff_agents = max(1, min(eff_max, raw_agents))
        downgraded_from = ""
        reasons: list[str] = []

        if mode_ans and mode_ans.reason:
            reasons.append(mode_ans.reason)

        # Fail-closed guardrails for parallel multi-agent fan-out
        if eff_mode == "multi_agent":
            if eff_max < 2:
                downgraded_from = "multi_agent"
                eff_mode = "batch_tabs" if explicit_multi else "single_tab"
                eff_agents = 1
                reasons.append("Downgraded: max_workers < 2.")
            elif mode_prob < eff_min_conf or (eff_agents >= 2 and agents_prob < eff_min_conf):
                downgraded_from = "multi_agent"
                eff_mode = "batch_tabs" if explicit_multi else "single_tab"
                eff_agents = 1
                reasons.append(
                    f"Fail-closed downgrade: confidence (mode={mode_prob:.2f}, agents={agents_prob:.2f}) < min_confidence={eff_min_conf:.2f}."
                )
            elif needs_visual_check and mode_prob < max(eff_min_conf, 0.75):
                downgraded_from = "multi_agent"
                eff_mode = "single_tab"
                eff_agents = 1
                reasons.append("Fail-closed downgrade: visual inspection task without high multi-agent confidence.")
            else:
                if eff_agents < 2:
                    if agents_prob >= eff_min_conf and raw_agents == 1:
                        downgraded_from = "multi_agent"
                        eff_mode = "batch_tabs" if explicit_multi else "single_tab"
                        eff_agents = 1
                        reasons.append("Aligned to 1 agent because decider recommended 1 worker.")
                    else:
                        eff_agents = min(eff_max, 2)
                if len(clean_subtasks) >= 2:
                    eff_agents = min(eff_agents, len(clean_subtasks))

        if eff_mode in {"single_tab", "batch_tabs"}:
            eff_agents = 1

        if has_side_effects:
            side_effect_policy = (
                "collect_parallel_confirm_parent" if eff_mode == "multi_agent" else "serial_confirm_required"
            )
        else:
            side_effect_policy = "read_only_ok"

        confidence = min(mode_prob, agents_prob) if eff_mode == "multi_agent" else mode_prob
        via = (mode_ans.via if mode_ans and mode_ans.via else (answers[0].via if answers else ""))
        dec_diag = getattr(self.decider, "last_diagnostic", None)
        diagnostic = dict(dec_diag) if isinstance(dec_diag, dict) else {}

        return TaskTriage(
            goal=clean_goal,
            execution_mode=eff_mode,
            recommended_agents=eff_agents,
            max_workers=eff_max,
            has_side_effects=has_side_effects,
            needs_visual_check=needs_visual_check,
            confidence=confidence,
            downgraded_from=downgraded_from,
            side_effect_policy=side_effect_policy,
            rationale=" ".join(r for r in reasons if r).strip(),
            via=via,
            skipped_decider=False,
            intuition=intuition_wire,
            answers=list(answers),
            diagnostic=diagnostic,
            latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
        )

    async def _verify_with_decider(
        self,
        cmd: Command,
        expected_effect: str,
        obs: Observation,
        *,
        frame: Frame | None = None,
    ) -> VerifyVerdict:
        q = DecisionQuestion(
            name="verify_effect",
            kind="yes_no",
            prompt=(
                f"Did the UI satisfy expected effect {expected_effect!r} after command "
                f"{(cmd.raw or cmd.verb)!r}? App={obs.app_name!r}, Window={obs.window_title!r}, "
                f"Focused={obs.focused_id!r}, Rev={obs.scene_revision}."
            ),
        )
        newest = frame if frame is not None else (obs.frame if obs.frame is not None else self.ring.newest())
        frames = [newest] if newest is not None else ()
        res = self.decider.decide([q], frames=frames)
        if inspect.isawaitable(res):
            res = await res
        ans: DecisionAnswer | None = None
        if isinstance(res, DecisionAnswer):
            ans = res
        elif isinstance(res, Sequence) and res:
            ans = res[0]
        if ans is None:
            return VerifyVerdict(
                status="uncertain",
                reason="Decider returned empty verification answer",
                confidence=0.0,
                via="decision_api",
            )
        confirmed = ans.choice.strip().lower() == "yes" or ans.probability >= 0.5
        return VerifyVerdict(
            status="confirmed" if confirmed else "contradicted",
            reason=ans.reason or f"decider:{ans.choice or ans.probability:.2f}",
            confidence=ans.probability if confirmed else (1.0 - ans.probability),
            via="decision_api",
        )

    def _record_outcome_metrics(self, outcome: ExecOutcome, started_perf: float) -> ExecOutcome:
        elapsed_ms = round((time.perf_counter() - started_perf) * 1000.0, 3)
        self.metrics["act_count"] += 1
        self.metrics["action_latencies_ms"].append(elapsed_ms)
        if len(self.metrics["action_latencies_ms"]) > 128:
            del self.metrics["action_latencies_ms"][:-128]
        if outcome.tier_used:
            tc = self.metrics["tier_counts"]
            tc[outcome.tier_used] = tc.get(outcome.tier_used, 0) + 1
        if outcome.ok:
            self.metrics["act_success_count"] += 1
        elif outcome.status == "denied":
            self.metrics["act_denied_count"] += 1
        elif outcome.status == "stale_scene":
            self.metrics["act_stale_count"] += 1
        else:
            self.metrics["act_error_count"] += 1
            if outcome.detail:
                self.metrics["last_error"] = outcome.detail
        return outcome

    def _enter_transient_state(self, kind: str) -> None:
        """Enter ACTING or REVIEWING with ref-counting so concurrent multi-tab calls never corrupt SessionState."""
        if (
            self._active_action_count == 0
            and self._reviewing_count == 0
            and self.state not in {SessionState.ACTING, SessionState.REVIEWING}
        ):
            self._base_state = self.state
            self._pre_acting_state = self.state
        if kind == "reviewing":
            self._reviewing_count += 1
        else:
            self._active_action_count += 1
        if self.state not in {SessionState.PAUSED, SessionState.TERMINATED}:
            self.state = SessionState.REVIEWING if self._reviewing_count > 0 else SessionState.ACTING

    def _exit_transient_state(self, kind: str) -> None:
        """Exit ACTING or REVIEWING and restore base state only when all concurrent operations finish."""
        if kind == "reviewing":
            self._reviewing_count = max(0, self._reviewing_count - 1)
        else:
            self._active_action_count = max(0, self._active_action_count - 1)
        if self.state in {SessionState.ACTING, SessionState.REVIEWING}:
            if self._reviewing_count > 0:
                self.state = SessionState.REVIEWING
            elif self._active_action_count > 0:
                self.state = SessionState.ACTING
            else:
                self.state = self._base_state

    async def execute_envelope(
        self,
        envelope: ActionEnvelope,
        *,
        from_mcp: bool = False,
    ) -> ExecOutcome:
        """Execute a single ActionEnvelope through stale-lock, resolver, safety gate, 5-tier ladder, and verification."""
        t0 = time.perf_counter()

        # Resolve optional target tab session (keeps active tab untouched for background tab actions)
        eff_tab_id: str | None = None
        tab_sess: TabSession | None = None
        if envelope.tab_id is not None and str(envelope.tab_id).strip() != "":
            cdp_for_tab = await self._get_cdp_async(ensure_started=True)
            if cdp_for_tab is not None and callable(getattr(cdp_for_tab, "resolve_tab", None)):
                resolved_tab = await asyncio.to_thread(cdp_for_tab.resolve_tab, envelope.tab_id)
                if resolved_tab is None and envelope.command.verb not in TAB_VERBS:
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status="error",
                            detail=f"Tab not found: {envelope.tab_id!r}",
                            new_scene_revision=self.scene_graph.rev,
                            tab_id=str(envelope.tab_id),
                        ),
                        t0,
                    )
                eff_tab_id = resolved_tab.tab_id if resolved_tab is not None else str(envelope.tab_id).strip()
            else:
                eff_tab_id = str(envelope.tab_id).strip()
            tab_sess = self._get_or_create_tab_session(eff_tab_id)
        elif getattr(self.driver, "platform_name", "") == "browser" and self.active_tab_id:
            eff_tab_id = self.active_tab_id
            tab_sess = self._get_or_create_tab_session(eff_tab_id)

        if tab_sess is not None:
            async with tab_sess.action_lock:
                return await self._execute_envelope_body(
                    envelope,
                    eff_tab_id=eff_tab_id,
                    tab_sess=tab_sess,
                    t0=t0,
                    from_mcp=from_mcp,
                )
        return await self._execute_envelope_body(
            envelope,
            eff_tab_id=eff_tab_id,
            tab_sess=None,
            t0=t0,
            from_mcp=from_mcp,
        )

    async def _execute_envelope_body(
        self,
        envelope: ActionEnvelope,
        *,
        eff_tab_id: str | None,
        tab_sess: TabSession | None,
        t0: float,
        from_mcp: bool = False,
    ) -> ExecOutcome:
        sg = tab_sess.scene_graph if tab_sess is not None else self.scene_graph
        eff_ring = tab_sess.ring if tab_sess is not None else self.ring
        eff_resolver = tab_sess.resolver if tab_sess is not None else self.resolver
        eff_rev_snaps = tab_sess.rev_node_snapshots if tab_sess is not None else self._rev_node_snapshots
        eff_last_canvas = tab_sess.last_canvas_crop if tab_sess is not None else self.last_canvas_crop
        is_browser_platform = getattr(self.driver, "platform_name", "") == "browser"
        out_tab_id = eff_tab_id or (self.active_tab_id if is_browser_platform else "")

        # Enforce exclusive tab lease ownership on the resolved canonical tab_id
        if out_tab_id and envelope.command.verb not in TAB_VERBS:
            ok_lease, lease_err = self._check_tab_lease(out_tab_id, envelope.owner_id, renew_ttl_s=180.0)
            if not ok_lease:
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="lease_conflict",
                        detail=lease_err,
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )

        interrupt = self.check_interrupts()
        if interrupt is not None or self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=False,
                    command_id=envelope.command_id,
                    status="paused",
                    detail=f"Execution blocked: session state is {self.state}",
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        if (envelope.expected_app or envelope.expected_window) and envelope.tab_id is None:
            active = self.driver.get_active_window() or {}
            act_app = str(active.get("app_name") or "")
            act_win = str(active.get("window_title") or "")
            if envelope.expected_app and envelope.expected_app.lower() not in f"{act_app} {act_win}".lower():
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="focus_mismatch",
                        detail=(
                            f"Active app {act_app!r} (window {act_win!r}) does not match "
                            f"expected_app={envelope.expected_app!r}; aborting to avoid stealing focus"
                        ),
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )
            if envelope.expected_window and envelope.expected_window.lower() not in act_win.lower():
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="focus_mismatch",
                        detail=(
                            f"Active window {act_win!r} does not match "
                            f"expected_window={envelope.expected_window!r}; aborting to avoid stealing focus"
                        ),
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )

        if (
            envelope.mode == ActionMode.DRIVE
            and self.config.pause_on_human_input
            and envelope.command.verb in MUTATING_VERBS
        ):
            idle_fn = getattr(self.driver, "seconds_since_human_input", None)
            if callable(idle_fn):
                idle_s = idle_fn()
                if idle_s is not None and 0.0 <= float(idle_s) < self.config.human_input_cooldown_s:
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status="human_active",
                            detail=(
                                f"Recent human input detected ({float(idle_s):.2f}s ago < "
                                f"{self.config.human_input_cooldown_s:.2f}s cooldown); "
                                "pausing drive action to avoid interrupting user typing"
                            ),
                            new_scene_revision=sg.rev,
                            tab_id=out_tab_id,
                        ),
                        t0,
                    )

        if envelope.command.verb not in TAB_VERBS:
            stale_err = self._check_stale_scene(
                envelope,
                scene_graph=sg,
                rev_snapshots=eff_rev_snaps,
                ring=eff_ring,
            )
            if stale_err is not None:
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="stale_scene",
                        detail=stale_err,
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )

        cmd = dataclasses.replace(envelope.command, meta=dict(envelope.command.meta))
        # Auto-observe an untouched CDP tab once when targeting by query/id with no explicit scene_revision
        if (
            eff_tab_id is not None
            and sg.rev == 0
            and envelope.scene_revision <= 0
            and cmd.verb not in TAB_VERBS
            and (cmd.target_id or cmd.target_query)
        ):
            try:
                await self._observe_cdp_tab(
                    eff_tab_id,
                    include_frame=False,
                    bind_active=(envelope.tab_id is None),
                )
            except Exception:
                pass

        target_node: SceneNode | None = None
        if cmd.verb not in TAB_VERBS and (cmd.target_id or cmd.target_query):
            res_frame = eff_last_canvas or eff_ring.newest()
            resolved = await eff_resolver.resolve(
                target_id=cmd.target_id,
                query=cmd.target_query,
                frame=res_frame,
            )
            if resolved is None:
                detail_msg = f"Target not found: {cmd.target_id or cmd.target_query}"
                g_diag = getattr(self.grounder, "last_diagnostic", None)
                if isinstance(g_diag, dict) and g_diag.get("status") not in (None, "", "idle", "ok"):
                    g_reason = g_diag.get("reason") or g_diag.get("status")
                    g_detail = g_diag.get("detail") or ""
                    detail_msg += f" (grounder: {g_reason}" + (f" - {g_detail})" if g_detail else ")")
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="error",
                        detail=detail_msg,
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )
            target_node = resolved.node
            cmd.x = resolved.x
            cmd.y = resolved.y
            if target_node is not None:
                cmd.meta["bbox_px"] = target_node.bbox_px
                cmd.meta["window_id"] = target_node.window_id
                cmd.meta["app_name"] = target_node.app_name
                cmd.meta["window_title"] = target_node.window_title
                cmd.meta["pid"] = target_node.pid
                cmd.meta["role"] = target_node.role
                cmd.meta["raw_role"] = target_node.raw_role
            if resolved.via == "vision_grounder":
                self.metrics["grounder_fallback_count"] += 1
            elif resolved.via == "page_profile_cache":
                self.metrics["page_cache_hits"] += 1

        page_key = normalize_page_key(sg.page_url, sg.app_name, sg.window_title)
        page_profile = self.page_profiles.get(page_key) if page_key else None
        if (
            page_profile is not None
            and target_node is not None
            and page_profile.confirm_labels
            and target_node.risk != "deny"
        ):
            target_lbl_l = clean_ui_text(target_node.label).lower()
            if target_lbl_l and any(
                (cl := clean_ui_text(lbl).lower()) and (cl == target_lbl_l or cl in target_lbl_l)
                for lbl in page_profile.confirm_labels
            ):
                target_node = dataclasses.replace(target_node, risk="confirm")

        focused_node = sg.get_node(sg.focused_id) if sg.focused_id else None

        verdict = await self.safety_gate.evaluate(
            cmd,
            target_node=target_node,
            focused_node=focused_node,
            decider=self.decider,
            frame=eff_ring.newest(),
            platform=getattr(self.driver, "platform_name", "unknown"),
        )

        if verdict.decision == "deny":
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=False,
                    command_id=envelope.command_id,
                    status="denied",
                    detail=verdict.reason,
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        if verdict.decision == "confirm":
            if envelope.mode == ActionMode.DRY_RUN:
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=True,
                        command_id=envelope.command_id,
                        status="dry_run",
                        detail=f"would_confirm: {verdict.reason}",
                        tier_used="dry_run",
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )

            # Security invariant: MCP arguments can never provide a responder or auto-approve;
            # only a local human responder bound at host startup may respond.
            _ = from_mcp
            responder_fn = (
                self._make_confirm_callable(
                    envelope.command_id,
                    cmd.raw or cmd.verb,
                    verdict.reason,
                )
                if self.confirm_responder is not None
                else None
            )

            self._enter_transient_state("reviewing")
            try:
                confirmed = await self.overlay.request_confirmation(
                    envelope.command_id,
                    cmd.raw or cmd.verb,
                    verdict.reason,
                    responder=responder_fn,
                )
            finally:
                self._exit_transient_state("reviewing")

            if self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="paused",
                        detail=f"Interrupted during confirmation ({self.state})",
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )

            if not confirmed:
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="denied",
                        detail=f"confirmation_denied: {verdict.reason}",
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )

        # Tier: Overlay / Guide
        if cmd.is_draw_only():
            self.overlay.apply_draw_command(
                cmd,
                target_box=(target_node.bbox_px if target_node is not None else None),
            )
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=True,
                    command_id=envelope.command_id,
                    status="ok",
                    detail=f"overlay:{cmd.verb}",
                    tier_used="overlay",
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        if envelope.mode == ActionMode.GUIDE:
            guide_box = target_node.bbox_px if target_node is not None else None
            guide_verb = "box" if guide_box is not None else "circle"
            guide_cmd = Command(
                verb=guide_verb,
                x=cmd.x or 0,
                y=cmd.y or 0,
                text=cmd.raw or cmd.verb,
                ttl_ms=cmd.ttl_ms,
                raw=cmd.raw,
            )
            self.overlay.apply_draw_command(guide_cmd, target_box=guide_box)
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=True,
                    command_id=envelope.command_id,
                    status="ok",
                    detail=f"guided:{cmd.raw or cmd.verb}",
                    tier_used="overlay",
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        if envelope.mode == ActionMode.DRY_RUN:
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=True,
                    command_id=envelope.command_id,
                    status="dry_run",
                    detail=f"dry_run:{cmd.raw or cmd.verb}",
                    tier_used="dry_run",
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        if cmd.verb == "say":
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=True,
                    command_id=envelope.command_id,
                    status="ok",
                    detail=cmd.text or "",
                    tier_used="overlay",
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        if cmd.verb == "wait":
            await asyncio.sleep(max(0, cmd.ttl_ms) / 1000.0)
            if self.check_interrupts() is not None or self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="paused",
                        detail=f"Interrupted during wait ({self.state})",
                        tier_used="tier2_reflex",
                        new_scene_revision=sg.rev,
                        tab_id=out_tab_id,
                    ),
                    t0,
                )
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=True,
                    command_id=envelope.command_id,
                    status="ok",
                    detail=f"waited {cmd.ttl_ms}ms",
                    tier_used="tier2_reflex",
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        if cmd.verb == "cli_bypass":
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=True,
                    command_id=envelope.command_id,
                    status="ok",
                    detail=cmd.text or "cli_bypass",
                    tier_used="tier0_bypass",
                    new_scene_revision=sg.rev,
                    tab_id=out_tab_id,
                ),
                t0,
            )

        # Tier 0.5: First-class CDP multi-tab management DSL verbs
        if cmd.verb in TAB_VERBS:
            if cmd.verb == "list_tabs":
                tabs = await self.list_tabs_async(force=True)
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=True,
                        command_id=envelope.command_id,
                        status="ok",
                        detail=json.dumps(tabs, ensure_ascii=False),
                        tier_used="tier0_5_cdp",
                        new_scene_revision=self.scene_graph.rev,
                        tab_id=self.active_tab_id,
                    ),
                    t0,
                )
            if cmd.verb == "new_tab":
                bg = bool(cmd.meta.get("background", False))
                res = await self.open_tab(cmd.text or "about:blank", background=bg)
                if not res.get("ok"):
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status=str(res.get("status") or "error"),
                            detail=str(res.get("error") or "new_tab failed"),
                            tier_used="tier0_5_cdp",
                            new_scene_revision=self.scene_graph.rev,
                            tab_id=self.active_tab_id,
                        ),
                        t0,
                    )
                new_tid = str((res.get("tab") or {}).get("tab_id") or "")
                new_rev = self.scene_graph.rev
                if new_tid:
                    try:
                        post_obs, _ = await self._observe_cdp_tab(new_tid, include_frame=False, bind_active=(not bg))
                        new_rev = post_obs.scene_revision
                    except Exception:
                        pass
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=True,
                        command_id=envelope.command_id,
                        status="ok",
                        detail=str(res.get("detail") or f"cdp_new_tab:{new_tid}"),
                        tier_used="tier0_5_cdp",
                        new_scene_revision=new_rev,
                        tab_id=new_tid or self.active_tab_id,
                    ),
                    t0,
                )
            if cmd.verb == "switch_tab":
                ref = cmd.text or cmd.target_query or ""
                res = await self.switch_tab(ref, owner_id=envelope.owner_id)
                if not res.get("ok"):
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status=str(res.get("status") or "error"),
                            detail=str(res.get("error") or f"switch_tab failed: {ref!r}"),
                            tier_used="tier0_5_cdp",
                            new_scene_revision=self.scene_graph.rev,
                            tab_id=self.active_tab_id,
                        ),
                        t0,
                    )
                sw_tid = str((res.get("tab") or {}).get("tab_id") or self.active_tab_id)
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=True,
                        command_id=envelope.command_id,
                        status="ok",
                        detail=str(res.get("detail") or f"cdp_switch_tab:{sw_tid}"),
                        tier_used="tier0_5_cdp",
                        new_scene_revision=self.scene_graph.rev,
                        tab_id=sw_tid,
                    ),
                    t0,
                )
            if cmd.verb == "close_tab":
                ref = cmd.text or cmd.target_query or envelope.tab_id
                res = await self.close_tab(ref, owner_id=envelope.owner_id)
                if not res.get("ok"):
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status=str(res.get("status") or "error"),
                            detail=str(res.get("error") or "close_tab failed"),
                            tier_used="tier0_5_cdp",
                            new_scene_revision=self.scene_graph.rev,
                            tab_id=self.active_tab_id,
                        ),
                        t0,
                    )
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=True,
                        command_id=envelope.command_id,
                        status="ok",
                        detail=str(res.get("detail") or f"cdp_close_tab:{res.get('closed_tab_id')}"),
                        tier_used="tier0_5_cdp",
                        new_scene_revision=self.scene_graph.rev,
                        tab_id=self.active_tab_id,
                    ),
                    t0,
                )

        # Mutating / UI execution ladder with up to 2 verification attempts
        max_attempts = 2 if (cmd.verb in MUTATING_VERBS and cmd.verb != "navigate") else 1
        last_msg = ""
        last_tier = ""
        last_verify: VerifyVerdict | None = None
        is_browser_tab_exec = (eff_tab_id is not None) or (getattr(self.driver, "platform_name", "") == "browser")

        self._enter_transient_state("acting")
        try:
            for attempt in range(max_attempts):
                if self.check_interrupts() is not None or self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status="paused",
                            detail=f"Interrupted during execution ({self.state})",
                            new_scene_revision=sg.rev,
                            tab_id=out_tab_id,
                        ),
                        t0,
                    )

                prev_nodes = dict(sg.nodes)
                prev_focused = sg.focused_id

                bg_node = target_node if target_node is not None else focused_node
                is_cursorless_kbd = (
                    cmd.verb == "press"
                    or (cmd.verb == "scroll" and cmd.x is None and cmd.y is None)
                )
                use_background = (
                    envelope.mode == ActionMode.BACKGROUND
                    and bg_node is not None
                    and bg_node.source == "ax"
                    and cmd.verb not in {"open_app", "navigate"}
                )
                use_drive = (
                    envelope.mode == ActionMode.DRIVE
                    or (
                        target_node is not None
                        and target_node.source == "visual"
                        and self.mode == ActionMode.DRIVE
                    )
                    or (envelope.mode == ActionMode.BACKGROUND and cmd.verb == "open_app")
                )

                if cmd.verb == "navigate":
                    cdp = (await self._get_cdp_async(ensure_started=True)) if is_browser_tab_exec else getattr(self.driver, "_cdp", None)
                    active_win = {} if envelope.tab_id is not None else (self.driver.get_active_window() or {})
                    ok = False
                    msg = ""
                    tier_used = ""
                    if cdp is not None and callable(getattr(cdp, "navigate", None)):
                        if is_browser_tab_exec:
                            ok, msg = await asyncio.to_thread(
                                cdp.navigate,
                                cmd.text or "",
                                active_window=active_win,
                                tab_id=eff_tab_id,
                                wait_until="domcontentloaded",
                            )
                        else:
                            ok, msg = cdp.navigate(cmd.text or "", active_window=active_win, tab_id=eff_tab_id)
                        tier_used = "tier0_5_cdp"
                    if not ok:
                        if (
                            envelope.mode == ActionMode.DRIVE
                            or getattr(self.driver, "platform_name", "") == "mock"
                        ):
                            ok, msg = self.driver.act_drive(cmd)
                            tier_used = "tier3_drive"
                        elif not tier_used:
                            return self._record_outcome_metrics(
                                ExecOutcome(
                                    ok=False,
                                    command_id=envelope.command_id,
                                    status="error",
                                    detail=(
                                        "Cannot execute navigate in background mode without CDP "
                                        "(hint: retry with mode='drive' or launch browser with --remote-debugging-port=9222)"
                                    ),
                                    new_scene_revision=sg.rev,
                                    tab_id=out_tab_id,
                                ),
                                t0,
                            )
                elif use_background:
                    assert bg_node is not None
                    if is_browser_tab_exec:
                        bg_driver = self._fallback_browser if self.using_fallback_browser else self.driver
                        ok, msg = await asyncio.to_thread(bg_driver.act_background, bg_node, cmd)
                    else:
                        ok, msg = self.driver.act_background(bg_node, cmd)
                    tier_used = "tier1_ax_bg"
                    if not ok and self.config.background_keyboard_fallback and is_cursorless_kbd:
                        if is_browser_tab_exec:
                            cdp = await self._get_cdp_async(ensure_started=True)
                            if cdp is not None and cmd.verb == "press":
                                ok_kbd, msg_kbd = await asyncio.to_thread(cdp.dispatch_key_event, cmd.keys, tab_id=eff_tab_id)
                            elif cdp is not None and cmd.verb == "scroll":
                                ok_kbd, msg_kbd = await asyncio.to_thread(cdp.scroll_tab, cmd.dx, cmd.dy, tab_id=eff_tab_id)
                            else:
                                ok_kbd, msg_kbd = (False, "")
                        else:
                            ok_kbd, msg_kbd = self.driver.act_drive(cmd)
                        if ok_kbd:
                            ok, msg = ok_kbd, msg_kbd
                            tier_used = "tier2_bg_kbd"
                elif is_browser_tab_exec and cmd.verb in {"press", "type", "scroll"}:
                    cdp = await self._get_cdp_async(ensure_started=True)
                    if cdp is None:
                        ok, msg, tier_used = (
                            False,
                            self._last_cdp_unavailable_reason or "CDP bridge unavailable",
                            "tier0_5_cdp",
                        )
                    elif cmd.verb == "press":
                        ok, msg = await asyncio.to_thread(cdp.dispatch_key_event, cmd.keys, tab_id=eff_tab_id)
                        tier_used = "tier0_5_cdp"
                    elif cmd.verb == "type":
                        ok, msg = await asyncio.to_thread(cdp.insert_text, cmd.text or "", tab_id=eff_tab_id)
                        tier_used = "tier0_5_cdp"
                    else:
                        ok, msg = await asyncio.to_thread(cdp.scroll_tab, cmd.dx, cmd.dy, tab_id=eff_tab_id)
                        tier_used = "tier0_5_cdp"
                elif use_drive:
                    if eff_tab_id is not None and (
                        getattr(self.driver, "platform_name", "") == "browser" or self.using_fallback_browser
                    ):
                        drive_driver = self._fallback_browser if self.using_fallback_browser else self.driver
                        ok, msg = await asyncio.to_thread(drive_driver.act_drive, cmd, tab_id=eff_tab_id)  # type: ignore[call-arg]
                    else:
                        ok, msg = self.driver.act_drive(cmd)
                    tier_used = "tier3_drive"
                elif (
                    envelope.mode == ActionMode.BACKGROUND
                    and self.config.background_keyboard_fallback
                    and is_cursorless_kbd
                ):
                    ok, msg = self.driver.act_drive(cmd)
                    tier_used = "tier2_bg_kbd"
                else:
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status="error",
                            detail=(
                                "Target cannot be executed in background mode without an AX node "
                                "(hint: retry with mode='drive' for visual/non-AX targets, or enable browser CDP/accessibility)"
                            ),
                            new_scene_revision=sg.rev,
                            tab_id=out_tab_id,
                        ),
                        t0,
                    )

                last_msg = msg
                last_tier = tier_used
                if page_key:
                    self.page_profiles.record_act_outcome(
                        page_key,
                        tier_used=tier_used,
                        ok=ok,
                        detail=msg,
                    )
                if not ok:
                    if (
                        envelope.mode == ActionMode.BACKGROUND
                        and tier_used == "tier1_ax_bg"
                        and "hint:" not in msg
                    ):
                        msg = (
                            f"{msg} (hint: retry with mode='drive' for non-AX windows, "
                            "or enable browser CDP/accessibility)"
                        )
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status="error",
                            detail=msg,
                            tier_used=tier_used,
                            new_scene_revision=sg.rev,
                            tab_id=out_tab_id,
                        ),
                        t0,
                    )

                if cmd.verb in {"scroll", "navigate", "open_app"}:
                    sg.clear_visual_nodes()

                if envelope.tab_id is not None:
                    post_obs, _ = await self.observe(include_frame=False, force_ax=True, tab_id=eff_tab_id)
                else:
                    post_obs, _ = await self.observe(include_frame=False, force_ax=True)
                verify = sg.verify_effect_locally(prev_nodes, prev_focused, cmd)
                if verify is not None:
                    self.metrics["local_verify_count"] += 1
                elif envelope.expected_effect and self.decider is not None:
                    self.metrics["decider_verify_count"] += 1
                    verify = await self._verify_with_decider(
                        cmd,
                        envelope.expected_effect,
                        post_obs,
                        frame=eff_ring.newest(),
                    )

                last_verify = verify
                if verify is None or verify.status != "contradicted":
                    break
        finally:
            self._exit_transient_state("acting")

        return self._record_outcome_metrics(
            ExecOutcome(
                ok=True,
                command_id=envelope.command_id,
                status="ok",
                detail=last_msg,
                tier_used=last_tier,
                new_scene_revision=sg.rev,
                verification=last_verify,
                tab_id=out_tab_id,
            ),
            t0,
        )

    async def execute_lines(
        self,
        lines: Sequence[str] | str,
        *,
        scene_revision: int | None = None,
        mode: str | None = None,
        from_mcp: bool = False,
        expected_effect: str = "",
        expected_app: str = "",
        expected_window: str = "",
        tab_id: str | None = None,
        owner_id: str | None = None,
    ) -> list[ExecOutcome]:
        """Parse command lines via `parse_command_batch` and execute sequentially until failure."""
        is_browser_platform = getattr(self.driver, "platform_name", "") == "browser"
        try:
            commands = parse_command_batch(lines)
        except CommandParseError as exc:
            return [
                ExecOutcome(
                    ok=False,
                    command_id=f"cmd_{uuid.uuid4().hex[:8]}",
                    status="error",
                    detail=f"Command parse error: {exc}",
                    new_scene_revision=self.scene_graph.rev,
                    tab_id=str(tab_id or (self.active_tab_id if is_browser_platform else "")),
                )
            ]

        eff_mode = mode if (mode and mode in ActionMode.ALL) else self.mode
        running_tab_id: str | None = str(tab_id).strip() if (tab_id is not None and str(tab_id).strip()) else None
        if running_tab_id is not None:
            resolved_running = await self._resolve_canonical_tab_id(
                running_tab_id,
                ensure_started=is_browser_platform,
            )
            if resolved_running:
                running_tab_id = resolved_running
        if scene_revision is not None:
            running_rev = int(scene_revision)
        elif running_tab_id is not None and running_tab_id in self._tab_sessions:
            running_rev = self._tab_sessions[running_tab_id].scene_graph.rev
        else:
            running_rev = self.scene_graph.rev

        # Enforce exclusive tab lease ownership on canonical tab_id before mutating a leased tab
        has_non_tab_cmd = any(c.verb not in TAB_VERBS for c in commands)
        check_tid = running_tab_id or (self.active_tab_id if (has_non_tab_cmd and is_browser_platform) else "")
        if check_tid and (running_tab_id is not None or has_non_tab_cmd):
            ok_lease, lease_err = self._check_tab_lease(check_tid, owner_id, renew_ttl_s=180.0)
            if not ok_lease:
                return [
                    ExecOutcome(
                        ok=False,
                        command_id=f"cmd_{uuid.uuid4().hex[:8]}",
                        status="lease_conflict",
                        detail=lease_err,
                        new_scene_revision=running_rev,
                        tab_id=check_tid,
                    )
                ]

        outcomes: list[ExecOutcome] = []
        address_bar_focused = False
        _ADDR_BAR_CHORDS = frozenset(
            {
                frozenset({"ctrl", "l"}),
                frozenset({"control", "l"}),
                frozenset({"cmd", "l"}),
                frozenset({"command", "l"}),
                frozenset({"alt", "d"}),
                frozenset({"option", "d"}),
                frozenset({"f6"}),
            }
        )

        for cmd in commands:
            if cmd.verb in {"close_tab", "switch_tab"}:
                raw_target_ref = cmd.text or cmd.target_query or (
                    (running_tab_id or self.active_tab_id) if cmd.verb == "close_tab" else ""
                )
                if raw_target_ref:
                    canonical_ref = await self._resolve_canonical_tab_id(
                        raw_target_ref,
                        ensure_started=(getattr(self.driver, "platform_name", "") == "browser"),
                    )
                    ok_t, err_t = self._check_tab_lease(canonical_ref, owner_id, renew_ttl_s=180.0)
                    if not ok_t:
                        outcomes.append(
                            ExecOutcome(
                                ok=False,
                                command_id=f"cmd_{uuid.uuid4().hex[:8]}",
                                status="lease_conflict",
                                detail=err_t,
                                new_scene_revision=running_rev,
                                tab_id=canonical_ref,
                            )
                        )
                        break
            eff_cmd = cmd
            if address_bar_focused and cmd.verb in {"type", "fill", "press"}:
                if cmd.verb != "press" or frozenset(k.lower() for k in cmd.keys) in {
                    frozenset({"enter"}),
                    frozenset({"return"}),
                }:
                    eff_cmd = dataclasses.replace(
                        cmd,
                        meta={**cmd.meta, "address_bar_focused": True},
                    )
            env = ActionEnvelope(
                command_id=f"cmd_{uuid.uuid4().hex[:8]}",
                scene_revision=running_rev,
                command=eff_cmd,
                mode=eff_mode,
                expected_effect=expected_effect,
                expected_app=expected_app,
                expected_window=expected_window,
                tab_id=running_tab_id,
                owner_id=owner_id,
            )
            outcome = await self.execute_envelope(env, from_mcp=from_mcp)
            outcomes.append(outcome)
            if not outcome.ok:
                break
            if outcome.new_scene_revision is not None:
                running_rev = outcome.new_scene_revision

            if cmd.verb == "switch_tab" and outcome.tab_id:
                running_tab_id = outcome.tab_id
            elif cmd.verb == "new_tab" and outcome.tab_id and not bool(cmd.meta.get("background", False)):
                running_tab_id = outcome.tab_id
            elif cmd.verb == "close_tab":
                running_tab_id = outcome.tab_id or None

            if cmd.verb == "press":
                norm_keys = frozenset(k.lower() for k in cmd.keys)
                if norm_keys in _ADDR_BAR_CHORDS:
                    address_bar_focused = True
                elif norm_keys in {frozenset({"enter"}), frozenset({"return"}), frozenset({"esc"}), frozenset({"escape"})}:
                    address_bar_focused = False
            elif cmd.verb in {"click", "double", "focus", "navigate", "open_app", "new_tab", "switch_tab", "close_tab"}:
                address_bar_focused = False

        return outcomes

    async def execute_parallel(
        self,
        tab_actions: Sequence[dict[str, Any]],
        *,
        mode: str | None = None,
        from_mcp: bool = False,
        owner_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Execute independent DSL command batches concurrently across multiple browser tabs."""
        async def _run_one(item: dict[str, Any]) -> dict[str, Any]:
            tid = str(item.get("tab_id") or "").strip()
            item_owner = str(item.get("owner_id") or owner_id or "").strip() or None
            raw_lines = item.get("lines") or []
            if isinstance(raw_lines, str):
                lines: list[str] | str = raw_lines
            elif isinstance(raw_lines, list):
                lines = [str(x) for x in raw_lines]
            else:
                return {
                    "ok": False,
                    "tab_id": tid,
                    "error": "`lines` must be a list of command strings",
                    "outcomes": [],
                }
            rev_arg = item.get("scene_revision")
            parsed_rev = int(rev_arg) if rev_arg is not None else None
            item_mode = str(item["mode"]) if item.get("mode") is not None else mode
            outcomes = await self.execute_lines(
                lines,
                scene_revision=parsed_rev,
                mode=item_mode,
                from_mcp=from_mcp,
                tab_id=tid or None,
                owner_id=item_owner,
            )
            sess = self._tab_sessions.get(tid)
            return {
                "ok": all(o.ok for o in outcomes),
                "tab_id": (outcomes[-1].tab_id if outcomes and outcomes[-1].tab_id else tid),
                "scene_revision": (
                    outcomes[-1].new_scene_revision
                    if outcomes and outcomes[-1].new_scene_revision is not None
                    else (sess.scene_graph.rev if sess is not None else self.scene_graph.rev)
                ),
                "outcomes": [dataclasses.asdict(o) for o in outcomes],
            }

        return list(await asyncio.gather(*[_run_one(item) for item in tab_actions]))

    async def run_goal(
        self,
        goal: str,
        *,
        max_steps: int = 8,
        mode: str | None = None,
        planner: Any = None,
        preflight_triage: bool = True,
        respect_intuition: bool = True,
        solo_threshold_s: float = 120.0,
        escalate_mid_task: bool = True,
        max_workers: int = 5,
        urls: Sequence[str] = (),
        subtasks: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Execute a natural-language multi-step goal turn-by-turn using SceneGraph JSON + SafetyGate."""
        eff_planner = planner if planner is not None else create_planner(self.config)
        eff_mode = mode if (mode and mode in ActionMode.ALL) else self.mode
        steps_limit = max(1, int(max_steps))
        goal_t0 = time.monotonic()

        triage_wire: dict[str, Any] | None = None
        escalated_once = False
        if preflight_triage and self.decider is not None:
            try:
                triage_obj = await self.triage_task(
                    goal,
                    urls=urls,
                    subtasks=subtasks,
                    max_workers=max_workers,
                    include_frame=False,
                    respect_intuition=respect_intuition,
                    solo_threshold_s=solo_threshold_s,
                )
                triage_wire = triage_obj.to_wire_dict()
            except Exception:
                triage_wire = None

        def _with_triage(payload: dict[str, Any]) -> dict[str, Any]:
            if triage_wire is not None:
                payload["triage"] = triage_wire
            return payload

        need_image = True
        step_history: list[str] = []
        steps_taken: list[dict[str, Any]] = []
        image_bytes_by_step: list[int] = []
        last_summary = ""

        for step_idx in range(1, steps_limit + 1):
            interrupt = self.check_interrupts()
            if interrupt is not None or self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
                return _with_triage(
                    {
                        "ok": False,
                        "done": False,
                        "goal": goal,
                        "status": "paused",
                        "summary": f"Execution blocked: session state is {self.state}",
                        "steps": steps_taken,
                        "final_rev": self.scene_graph.rev,
                        "image_bytes_by_step": image_bytes_by_step,
                    }
                )

            include_frame = (step_idx == 1) or need_image
            obs, _ = await self.observe(include_frame=include_frame)
            if not include_frame and len(obs.nodes) == 0:
                obs, _ = await self.observe(include_frame=True)

            # Dynamic Mid-Task Escalation: if initial intuition chose act_now, re-check once if page/time grew big
            if (
                escalate_mid_task
                and not escalated_once
                and triage_wire is not None
                and bool(triage_wire.get("skipped_decider"))
                and self.decider is not None
            ):
                elapsed_now = time.monotonic() - goal_t0
                discovered_links = sum(
                    1
                    for n in obs.nodes
                    if isinstance(n, dict) and str(n.get("role", "")).lower() in {"link", "menuitem", "tab"}
                )
                mid_int = self.assess_intuition(
                    goal,
                    urls=urls,
                    subtasks=subtasks,
                    open_tab_count=len(self._tab_sessions),
                    solo_threshold_s=solo_threshold_s,
                    elapsed_s=elapsed_now,
                    steps_taken=step_idx,
                    discovered_items=discovered_links if discovered_links >= 6 else 0,
                )
                if mid_int.escalated_mid_task:
                    escalated_once = True
                    try:
                        esc_obj = await self.triage_task(
                            goal,
                            urls=urls,
                            subtasks=subtasks,
                            max_workers=max_workers,
                            include_frame=False,
                            respect_intuition=True,
                            solo_threshold_s=solo_threshold_s,
                            elapsed_s=elapsed_now,
                            steps_taken=step_idx,
                            discovered_items=discovered_links if discovered_links >= 6 else 0,
                        )
                        triage_wire = esc_obj.to_wire_dict()
                    except Exception:
                        pass

            img_bytes = len(obs.frame.jpeg_bytes) if obs.frame is not None else 0
            image_bytes_by_step.append(img_bytes)

            open_tabs: list[dict[str, Any]] = []
            cdp_goal = getattr(self.driver, "_cdp", None)
            if cdp_goal is not None and getattr(cdp_goal, "enabled", False):
                try:
                    open_tabs = await self.list_tabs_async(force=False)
                except Exception:
                    open_tabs = []

            plan_kwargs: dict[str, Any] = {
                "goal": goal,
                "observation": obs,
                "recent_deltas": list(self.delta_history)[-5:],
                "step_history": step_history,
            }
            try:
                sig = inspect.signature(eff_planner.plan_step)
                if "tabs" in sig.parameters:
                    plan_kwargs["tabs"] = open_tabs
                if "triage" in sig.parameters and triage_wire is not None:
                    plan_kwargs["triage"] = triage_wire
            except (TypeError, ValueError):
                pass
            plan_call = eff_planner.plan_step(**plan_kwargs)
            plan_res = await plan_call if inspect.isawaitable(plan_call) else plan_call
            if not isinstance(plan_res, dict):
                return _with_triage(
                    {
                        "ok": False,
                        "done": False,
                        "goal": goal,
                        "summary": "Planner returned invalid response",
                        "error": "invalid_planner_response",
                        "steps": steps_taken,
                        "final_rev": self.scene_graph.rev,
                        "image_bytes_by_step": image_bytes_by_step,
                    }
                )

            last_summary = str(plan_res.get("summary", "") or "")
            need_image = bool(plan_res.get("need_image", False))

            if plan_res.get("error"):
                return _with_triage(
                    {
                        "ok": False,
                        "done": False,
                        "goal": goal,
                        "summary": last_summary,
                        "error": plan_res.get("error"),
                        "steps": steps_taken,
                        "final_rev": self.scene_graph.rev,
                        "image_bytes_by_step": image_bytes_by_step,
                    }
                )

            lines = [str(ln).strip() for ln in (plan_res.get("lines") or ()) if str(ln).strip()]
            outcomes: list[ExecOutcome] = []
            if lines:
                outcomes = await self.execute_lines(
                    lines,
                    scene_revision=obs.scene_revision,
                    mode=eff_mode,
                )
                for ln, out in zip(lines, outcomes):
                    step_history.append(f"step {step_idx}: {ln} -> {out.status} ({out.detail})")

            steps_taken.append(
                {
                    "step": step_idx,
                    "rev": obs.scene_revision,
                    "image_bytes": img_bytes,
                    "summary": last_summary,
                    "lines": lines,
                    "outcomes": [dataclasses.asdict(o) for o in outcomes],
                    "done": bool(plan_res.get("done", False)),
                    "need_image": need_image,
                }
            )

            if outcomes and any(not o.ok for o in outcomes):
                failed = next(o for o in outcomes if not o.ok)
                return _with_triage(
                    {
                        "ok": False,
                        "done": False,
                        "goal": goal,
                        "status": failed.status,
                        "summary": last_summary or failed.detail,
                        "detail": failed.detail,
                        "steps": steps_taken,
                        "final_rev": self.scene_graph.rev,
                        "image_bytes_by_step": image_bytes_by_step,
                    }
                )

            if plan_res.get("done"):
                return _with_triage(
                    {
                        "ok": True,
                        "done": True,
                        "goal": goal,
                        "summary": last_summary,
                        "steps": steps_taken,
                        "final_rev": self.scene_graph.rev,
                        "image_bytes_by_step": image_bytes_by_step,
                    }
                )

            if not lines and not need_image:
                break

        return _with_triage(
            {
                "ok": False,
                "done": False,
                "goal": goal,
                "summary": last_summary or "max_steps reached",
                "steps": steps_taken,
                "final_rev": self.scene_graph.rev,
                "image_bytes_by_step": image_bytes_by_step,
            }
        )

    # --- Gemini Live event integration ---

    async def _send_live_tool_response(
        self,
        call_id: str,
        name: str,
        result: dict[str, Any],
        *,
        silent: bool = False,
    ) -> None:
        if call_id and self.live_client is not None and self.live_client.connected:
            await self.live_client.send_tool_response(
                call_id=call_id,
                name=name,
                result=result,
                silent=silent,
            )

    async def handle_live_event(self, ev: LiveEvent) -> list[ExecOutcome]:
        """Handle a single Gemini Live event with UtteranceSpeculativeBuffer integration."""
        kind = ev.kind

        if kind == "activity":
            self.utterance_buffer.on_vad_activity(ev.active)
            if not ev.active:
                ready = self.utterance_buffer.flush_ready()
                if ready:
                    return await self._run_buffered_commands(ready)
            return []

        if kind == "transcript_in":
            keep_going = self.utterance_buffer.on_transcript(ev.text, ev.final)
            if not keep_going:
                self.overlay.clear()
                return []
            if ev.final:
                ready = self.utterance_buffer.flush_ready()
                if ready:
                    return await self._run_buffered_commands(ready)
            return []

        if kind == "interrupted":
            self.utterance_buffer.reset()
            self.driver.release_all_inputs()
            return []

        if kind == "turn_complete":
            if not self.utterance_buffer.deferred_queue:
                self.utterance_buffer.reset()
            return []

        if kind == "go_away":
            if self.live_client is not None:
                await self.live_client.rotate_session()
            return []

        if kind == "tool_cancel":
            self.utterance_buffer.deferred_queue.clear()
            if ev.call_id and ev.call_id in self._pending_tool_tasks:
                t = self._pending_tool_tasks.pop(ev.call_id)
                if not t.done():
                    t.cancel()
            return []

        if kind == "tool_call":
            name = ev.name
            args = ev.args or {}
            call_id = ev.call_id

            if name == "act":
                raw_lines = args.get("lines") or []
                if isinstance(raw_lines, str):
                    raw_lines = raw_lines.splitlines()
                try:
                    cmds = parse_command_batch(raw_lines)
                except CommandParseError as exc:
                    err = ExecOutcome(
                        ok=False,
                        command_id=call_id or f"live_{uuid.uuid4().hex[:8]}",
                        status="error",
                        detail=f"Command parse error: {exc}",
                        new_scene_revision=self.scene_graph.rev,
                    )
                    await self._send_live_tool_response(
                        call_id,
                        name,
                        {"ok": False, "error": err.detail},
                    )
                    return [err]

                immediate, deferred = self.utterance_buffer.partition_commands(cmds)
                outcomes = await self._run_buffered_commands(immediate)
                await self._send_live_tool_response(
                    call_id,
                    name,
                    {
                        "ok": all(o.ok for o in outcomes),
                        "executed": [dataclasses.asdict(o) for o in outcomes],
                        "deferred_count": len(deferred),
                        "aborted": self.utterance_buffer.aborted,
                    },
                    silent=bool(deferred and not outcomes),
                )
                return outcomes

            if name == "draw":
                raw_lines = args.get("lines") or []
                outcomes = await self.execute_lines(raw_lines, mode=ActionMode.GUIDE)
                await self._send_live_tool_response(
                    call_id,
                    name,
                    {"ok": all(o.ok for o in outcomes), "count": len(outcomes)},
                    silent=True,
                )
                return outcomes

            if name == "find":
                query = str(args.get("query", "") or "")
                resolved = await self.resolver.resolve(
                    query=query,
                    frame=self.last_canvas_crop or self.ring.newest(),
                )
                await self._send_live_tool_response(
                    call_id,
                    name,
                    {
                        "found": resolved is not None,
                        "x": resolved.x if resolved else None,
                        "y": resolved.y if resolved else None,
                        "node_id": resolved.node.id if (resolved and resolved.node) else None,
                        "via": resolved.via if resolved else None,
                    },
                )
                return []

            if name == "check":
                q = str(args.get("question", "") or "")
                answers = await self.check_questions([q] if q else [])
                ans = answers[0] if answers else None
                await self._send_live_tool_response(
                    call_id,
                    name,
                    {
                        "choice": ans.choice if ans else "",
                        "probability": ans.probability if ans else 0.0,
                        "reason": ans.reason if ans else "",
                    },
                )
                return []

            if name == "say":
                txt = str(args.get("text", "") or "")
                outcome = ExecOutcome(
                    ok=True,
                    command_id=call_id or f"say_{uuid.uuid4().hex[:8]}",
                    status="ok",
                    detail=txt,
                    tier_used="overlay",
                    new_scene_revision=self.scene_graph.rev,
                )
                await self._send_live_tool_response(call_id, name, {"ok": True}, silent=True)
                return [outcome]

            if name == "delegate":
                task_desc = str(args.get("task", "") or "")
                outcome = ExecOutcome(
                    ok=True,
                    command_id=call_id or f"del_{uuid.uuid4().hex[:8]}",
                    status="ok",
                    detail=f"delegated:{task_desc}",
                    tier_used="tier0_bypass",
                    new_scene_revision=self.scene_graph.rev,
                )
                await self._send_live_tool_response(call_id, name, {"accepted": True})
                return [outcome]

        return []

    async def _run_buffered_commands(self, cmds: Sequence[Command]) -> list[ExecOutcome]:
        outcomes: list[ExecOutcome] = []
        for cmd in cmds:
            env = ActionEnvelope(
                command_id=f"live_{uuid.uuid4().hex[:8]}",
                scene_revision=self.scene_graph.rev,
                command=cmd,
                mode=self.mode,
            )
            outcome = await self.execute_envelope(env)
            outcomes.append(outcome)
            if not outcome.ok:
                break
        return outcomes

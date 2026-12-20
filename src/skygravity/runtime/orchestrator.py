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


from skygravity.runtime.live_session import _OrchestratorLiveMixin
from skygravity.runtime.supervisor import TaskSupervisor
from skygravity.runtime.tab_manager import TabSession, _OrchestratorTabMixin
from skygravity.runtime.triage import _OrchestratorDecisionMixin


class SkyGravityOrchestrator(_OrchestratorTabMixin, _OrchestratorDecisionMixin, _OrchestratorLiveMixin):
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
        self._last_ax_window: tuple[int, str, str, str] | None = None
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
        self.supervisor: TaskSupervisor = TaskSupervisor(self)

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
        aborted_tasks = self.supervisor.abort_all(reason=reason)
        return {
            "ok": True,
            "state": self.state,
            "mode": self.mode,
            "reason": reason,
            "scene_revision": self.scene_graph.rev,
            "aborted_task_ids": aborted_tasks,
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
        self.supervisor.abort_all(reason="orchestrator_closed")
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
            "tasks": self.supervisor.status_snapshot(),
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
        fixed_url_read: bool = False,
        cdp_override: Any = None,
    ) -> tuple[Observation, SceneDelta]:
        """Observe a specific CDP tab in its isolated TabSession without stealing focus."""
        t0 = time.perf_counter()
        cdp = cdp_override if cdp_override is not None else await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "resolve_tab", None)):
            raise RuntimeError("CDP bridge unavailable for tab observation")

        tab = await asyncio.to_thread(cdp.resolve_tab, tab_ref)
        if tab is None and fixed_url_read:
            tab = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=True)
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
            if tab.url and not fixed_url_read:
                tab_root, tab_excludes = self._resolve_cdp_scope(tab.url)
                if tab_root or tab_excludes:
                    read_kwargs["root_selector"] = tab_root
                    read_kwargs["exclude_selectors"] = tab_excludes
            page_info: dict[str, str] = {}
            read_cancel = threading.Event() if fixed_url_read else None
            if fixed_url_read:
                read_kwargs.update(resolved_tab=tab, ready_timeout_s=8.0,
                                   ready_cancel=read_cancel, page_info=page_info)
            try:
                raw_nodes = await asyncio.to_thread(cdp.read_dom_nodes, **read_kwargs)
            finally:
                if read_cancel is not None:
                    read_cancel.set()

            frame: Frame | None = None
            changed_frac = 0.0
            diff_box: BBoxPx | None = None
            need_shot = not fixed_url_read and (include_frame or not raw_nodes)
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
            eff_title = (raw_nodes[0].window_title if raw_nodes else "") or page_info.get("title") or tab.title
            eff_url = (raw_nodes[0].page_url if raw_nodes else "") or page_info.get("url") or tab.url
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

    async def observe_fixed_url(self, tab_id: str, *, owner_id: str, cdp: Any) -> Observation:
        """Read initial page labels without plan, actions, or screenshot fallback."""
        lease = self._get_active_lease(tab_id)
        if lease is None or lease.owner_id != owner_id:
            raise RuntimeError("A matching worker tab lease is required")
        obs, _ = await self._observe_cdp_tab(tab_id, fixed_url_read=True, cdp_override=cdp)
        return obs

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
        active_window = (pid, str(active_win.get("window_id") or ""), active_app, active_title)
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
            self._last_ax_window = active_window
        elif self._last_ax_window == active_window:
            raw_nodes = self._last_raw_nodes
        else:
            # A throttled read must not attach the old window's AX nodes to the new frame.
            raw_nodes = []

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

    async def run_task(
        self,
        goal: str,
        *,
        forced_track: str = "auto",
        max_steps: int = 16,
        max_workers: int = 5,
        mode: str | None = None,
        urls: Sequence[str] = (),
        subtasks: Sequence[str] = (),
        constraints: Sequence[str] = (),
        context: str = "",
    ) -> dict[str, Any]:
        """Execute a goal through the v0.3 unified 4-track TaskSupervisor with dynamic promote/demote."""
        return await self.supervisor.dispatch_task(
            goal,
            forced_track=forced_track,
            urls=urls,
            subtasks=subtasks,
            constraints=constraints,
            max_workers=max_workers,
            context=context,
            mode=mode,
            run_immediately=True,
            max_steps=max_steps,
        )


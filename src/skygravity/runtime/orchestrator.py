"""SkyGravity runtime orchestrator: perception, 5-tier execution ladder, safety gate, and live events."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import math
import time
import uuid
from collections import deque
from typing import Any, Awaitable, Callable, Mapping, Sequence

from skygravity.config import SkyGravityConfig, load_config
from skygravity.core.commands import CommandParseError, parse_command_batch
from skygravity.core.contracts import (
    MUTATING_VERBS,
    ActionEnvelope,
    ActionMode,
    BBoxPx,
    Command,
    DecisionAnswer,
    DecisionQuestion,
    ExecOutcome,
    Frame,
    LiveEvent,
    OSDriver,
    Observation,
    RawAXNode,
    SceneDelta,
    SceneNode,
    SessionState,
    VerifyVerdict,
    clean_ui_text,
)
from skygravity.drivers import CDPBrowserBridge, CDPNodeHandle, OverlayHUD, create_os_driver
from skygravity.perception.capture import FrameRingBuffer, crop_frame, hamming_distance
from skygravity.perception.page_profiles import PageProfileStore, normalize_page_key, sanitize_page_url
from skygravity.perception.resolver import PIDQueryLimiter, TargetResolver
from skygravity.perception.scene_graph import SceneGraph
from skygravity.providers.factory import create_decider, create_grounder, create_planner
from skygravity.safety.gate import SafetyGate
from skygravity.safety.utterance_buffer import UtteranceSpeculativeBuffer

_TAB_INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "link",
        "textbox",
        "searchbox",
        "checkbox",
        "combobox",
        "menuitem",
        "tab",
        "radio",
        "slider",
    }
)


@dataclasses.dataclass(slots=True)
class TabSession:
    """Isolated per-tab SceneGraph, TargetResolver, delta history, and async lock for concurrent CDP tabs."""

    tab_id: str
    scene_graph: SceneGraph
    resolver: TargetResolver
    delta_history: deque[SceneDelta] = dataclasses.field(default_factory=lambda: deque(maxlen=32))
    rev_node_snapshots: dict[int, dict[str, tuple[str, str, tuple[int, int]]]] = dataclasses.field(
        default_factory=dict
    )
    rev_order: deque[int] = dataclasses.field(default_factory=lambda: deque(maxlen=32))
    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    last_frame: Frame | None = None

    def record_rev_snapshot(self, rev: int) -> None:
        if rev <= 0:
            return
        if rev not in self.rev_node_snapshots:
            if len(self.rev_order) >= (self.rev_order.maxlen or 32):
                evicted = self.rev_order.popleft()
                self.rev_node_snapshots.pop(evicted, None)
            self.rev_order.append(rev)
        self.rev_node_snapshots[rev] = {
            nid: (node.role, node.label, node.bbox_px.center)
            for nid, node in self.scene_graph.nodes.items()
        }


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
        is_synthetic_driver = (
            platform_name == "mock"
            or bool(getattr(self.driver, "_custom_runner", False))
            or bool(getattr(self.driver, "_custom_ps_runner", False))
            or bool(getattr(self.driver, "_is_benchmark_driver", False))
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
            max_hz=0.0 if platform_name == "mock" else 4.0,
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
        """Return non-secret runtime status, scene metadata, and latency telemetry."""
        page_key = self._current_page_key()
        prof = self.page_profiles.get(page_key) if page_key else None
        return {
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
            "metrics": dict(self.metrics),
            "diagnostics": self.provider_diagnostics(),
            "config": self.config.to_public_dict(),
        }

    # --- Perception & diffs ---

    def _record_rev_snapshot(self, rev: int) -> None:
        if rev <= 0:
            return
        if rev not in self._rev_node_snapshots:
            if len(self._rev_order) >= (self._rev_order.maxlen or 64):
                evicted = self._rev_order.popleft()
                self._rev_node_snapshots.pop(evicted, None)
            self._rev_order.append(rev)
        self._rev_node_snapshots[rev] = {
            nid: (node.role, node.label, node.bbox_px.center)
            for nid, node in self.scene_graph.nodes.items()
        }

    def _is_pid_tripped(self, pid: int, now: float) -> bool:
        st = self.pid_limiter._states.get(pid)
        return st is not None and st.tripped_until > now

    async def observe(
        self,
        include_frame: bool = False,
        *,
        force_ax: bool = False,
        region: BBoxPx | None = None,
        node_id: str | None = None,
    ) -> tuple[Observation, SceneDelta]:
        """Capture frame + AX tree (respecting PIDQueryLimiter) and ingest SceneDelta."""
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
        return (obs, delta)

    def diff_since(self, since_rev: int = 0) -> dict[str, Any]:
        """Aggregate/replay recent SceneDeltas after `since_rev`."""
        rev_floor = int(since_rev)
        deltas = [d for d in self.delta_history if d.rev > rev_floor]
        return {
            "since_rev": rev_floor,
            "current_rev": self.scene_graph.rev,
            "count": len(deltas),
            "deltas": [d.to_wire_dict() for d in deltas],
            "app": self.scene_graph.app_name,
            "window": self.scene_graph.window_title,
            "focused": self.scene_graph.focused_id,
        }

    # --- Stale-scene check & confirmation helpers ---

    @staticmethod
    def _check_stale_scene_state(
        scene_graph: SceneGraph,
        rev_node_snapshots: Mapping[int, Mapping[str, tuple[str, str, tuple[int, int]]]],
        envelope: ActionEnvelope,
        newest_frame: Frame | None = None,
    ) -> str | None:
        if envelope.scene_revision <= 0 or envelope.scene_revision == scene_graph.rev:
            return None

        cmd = envelope.command
        if cmd.target_id:
            nid = cmd.target_id[1:] if cmd.target_id.startswith("#") else cmd.target_id
            cur = scene_graph.get_node(nid)
            if cur is None:
                return f"stale_scene: target {cmd.target_id} no longer exists at rev {scene_graph.rev}"
            prev_snap = rev_node_snapshots.get(envelope.scene_revision, {}).get(nid)
            if prev_snap is None:
                return (
                    f"stale_scene: revision {envelope.scene_revision} mismatch "
                    f"(current={scene_graph.rev}) and no baseline for {cmd.target_id}"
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
                    f"between rev {envelope.scene_revision} and {scene_graph.rev}"
                )
            return None

        if envelope.expected_dhash is not None:
            newest_dhash = newest_frame.dhash if newest_frame is not None else 0
            dist = hamming_distance(envelope.expected_dhash, newest_dhash)
            if dist <= 10:
                return None
            return f"stale_scene: frame dhash distance {dist} > 10"

        return (
            f"stale_scene: envelope scene_revision={envelope.scene_revision} "
            f"!= current rev={scene_graph.rev}"
        )

    def _check_stale_scene(self, envelope: ActionEnvelope) -> str | None:
        return self._check_stale_scene_state(
            self.scene_graph,
            self._rev_node_snapshots,
            envelope,
            newest_frame=self.ring.newest(),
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

    # --- Execution & closed-loop verification ---

    async def check_questions(self, questions: Sequence[str]) -> list[DecisionAnswer]:
        """Batch arbitrary boolean/verification questions into a single gemini-decision-2 call."""
        qs = [
            DecisionQuestion(
                name=f"q_{idx}",
                kind="yes_no",
                prompt=str(q),
            )
            for idx, q in enumerate(questions)
            if str(q).strip()
        ]
        if not qs:
            return []
        newest = self.ring.newest()
        frames = [newest] if newest is not None else ()
        context_text = (
            f"App={self.scene_graph.app_name!r}, Window={self.scene_graph.window_title!r}, "
            f"Rev={self.scene_graph.rev}, Focused={self.scene_graph.focused_id!r}, "
            f"Nodes={[n.to_wire_dict() for n in list(self.scene_graph.nodes.values())[:40]]}"
        )
        if self.decider is None:
            return []
        try:
            sig = inspect.signature(self.decider.decide)
            has_timeout = "timeout_s" in sig.parameters
        except (TypeError, ValueError):
            has_timeout = False
        if has_timeout:
            res = self.decider.decide(qs, frames=frames, context_text=context_text, timeout_s=5.0)
        else:
            res = self.decider.decide(qs, frames=frames, context_text=context_text)
        if inspect.isawaitable(res):
            res = await res
        return list(res) if isinstance(res, Sequence) else [res]

    async def _verify_with_decider(
        self,
        cmd: Command,
        expected_effect: str,
        obs: Observation,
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
        newest = self.ring.newest()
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

    async def execute_envelope(
        self,
        envelope: ActionEnvelope,
        *,
        from_mcp: bool = False,
    ) -> ExecOutcome:
        """Execute a single ActionEnvelope through stale-lock, resolver, safety gate, 5-tier ladder, and verification."""
        t0 = time.perf_counter()

        interrupt = self.check_interrupts()
        if interrupt is not None or self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=False,
                    command_id=envelope.command_id,
                    status="paused",
                    detail=f"Execution blocked: session state is {self.state}",
                    new_scene_revision=self.scene_graph.rev,
                ),
                t0,
            )

        if envelope.expected_app or envelope.expected_window:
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
                        new_scene_revision=self.scene_graph.rev,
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
                        new_scene_revision=self.scene_graph.rev,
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
                            new_scene_revision=self.scene_graph.rev,
                        ),
                        t0,
                    )

        stale_err = self._check_stale_scene(envelope)
        if stale_err is not None:
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=False,
                    command_id=envelope.command_id,
                    status="stale_scene",
                    detail=stale_err,
                    new_scene_revision=self.scene_graph.rev,
                ),
                t0,
            )

        cmd = dataclasses.replace(envelope.command, meta=dict(envelope.command.meta))
        target_node: SceneNode | None = None
        if cmd.target_id or cmd.target_query:
            res_frame = self.last_canvas_crop or self.ring.newest()
            resolved = await self.resolver.resolve(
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
                        new_scene_revision=self.scene_graph.rev,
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

        page_key = self._current_page_key()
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

        focused_node = (
            self.scene_graph.get_node(self.scene_graph.focused_id)
            if self.scene_graph.focused_id
            else None
        )

        verdict = await self.safety_gate.evaluate(
            cmd,
            target_node=target_node,
            focused_node=focused_node,
            decider=self.decider,
            frame=self.ring.newest(),
            platform=getattr(self.driver, "platform_name", "unknown"),
        )

        if verdict.decision == "deny":
            return self._record_outcome_metrics(
                ExecOutcome(
                    ok=False,
                    command_id=envelope.command_id,
                    status="denied",
                    detail=verdict.reason,
                    new_scene_revision=self.scene_graph.rev,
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
                        new_scene_revision=self.scene_graph.rev,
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

            prev_state = self.state
            self.state = SessionState.REVIEWING
            try:
                confirmed = await self.overlay.request_confirmation(
                    envelope.command_id,
                    cmd.raw or cmd.verb,
                    verdict.reason,
                    responder=responder_fn,
                )
            finally:
                if self.state == SessionState.REVIEWING:
                    self.state = prev_state

            if self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
                return self._record_outcome_metrics(
                    ExecOutcome(
                        ok=False,
                        command_id=envelope.command_id,
                        status="paused",
                        detail=f"Interrupted during confirmation ({self.state})",
                        new_scene_revision=self.scene_graph.rev,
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
                        new_scene_revision=self.scene_graph.rev,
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
                    new_scene_revision=self.scene_graph.rev,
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
                    new_scene_revision=self.scene_graph.rev,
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
                    new_scene_revision=self.scene_graph.rev,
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
                    new_scene_revision=self.scene_graph.rev,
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
                        new_scene_revision=self.scene_graph.rev,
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
                    new_scene_revision=self.scene_graph.rev,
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
                    new_scene_revision=self.scene_graph.rev,
                ),
                t0,
            )

        # Mutating / UI execution ladder with up to 2 verification attempts
        max_attempts = 2 if (cmd.verb in MUTATING_VERBS and cmd.verb != "navigate") else 1
        last_msg = ""
        last_tier = ""
        last_verify: VerifyVerdict | None = None

        prev_state = self.state
        self.state = SessionState.ACTING
        try:
            for attempt in range(max_attempts):
                if self.check_interrupts() is not None or self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
                    return self._record_outcome_metrics(
                        ExecOutcome(
                            ok=False,
                            command_id=envelope.command_id,
                            status="paused",
                            detail=f"Interrupted during execution ({self.state})",
                            new_scene_revision=self.scene_graph.rev,
                        ),
                        t0,
                    )

                prev_nodes = dict(self.scene_graph.nodes)
                prev_focused = self.scene_graph.focused_id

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
                    cdp = getattr(self.driver, "_cdp", None)
                    active_win = self.driver.get_active_window() or {}
                    ok = False
                    msg = ""
                    tier_used = ""
                    if cdp is not None and callable(getattr(cdp, "navigate", None)):
                        ok, msg = cdp.navigate(cmd.text or "", active_window=active_win)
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
                                    new_scene_revision=self.scene_graph.rev,
                                ),
                                t0,
                            )
                elif use_background:
                    assert bg_node is not None
                    ok, msg = self.driver.act_background(bg_node, cmd)
                    tier_used = "tier1_ax_bg"
                    if not ok and self.config.background_keyboard_fallback and is_cursorless_kbd:
                        ok_kbd, msg_kbd = self.driver.act_drive(cmd)
                        if ok_kbd:
                            ok, msg = ok_kbd, msg_kbd
                            tier_used = "tier2_bg_kbd"
                elif use_drive:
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
                            new_scene_revision=self.scene_graph.rev,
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
                            new_scene_revision=self.scene_graph.rev,
                        ),
                        t0,
                    )

                if cmd.verb in {"scroll", "navigate", "open_app"}:
                    self.scene_graph.clear_visual_nodes()

                post_obs, _ = await self.observe(include_frame=False, force_ax=True)
                verify = self.scene_graph.verify_effect_locally(prev_nodes, prev_focused, cmd)
                if verify is not None:
                    self.metrics["local_verify_count"] += 1
                elif envelope.expected_effect and self.decider is not None:
                    self.metrics["decider_verify_count"] += 1
                    verify = await self._verify_with_decider(cmd, envelope.expected_effect, post_obs)

                last_verify = verify
                if verify is None or verify.status != "contradicted":
                    break
        finally:
            if self.state == SessionState.ACTING:
                self.state = prev_state

        return self._record_outcome_metrics(
            ExecOutcome(
                ok=True,
                command_id=envelope.command_id,
                status="ok",
                detail=last_msg,
                tier_used=last_tier,
                new_scene_revision=self.scene_graph.rev,
                verification=last_verify,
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
    ) -> list[ExecOutcome]:
        """Parse command lines via `parse_command_batch` and execute sequentially until failure."""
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
                )
            ]

        eff_mode = mode if (mode and mode in ActionMode.ALL) else self.mode
        running_rev = self.scene_graph.rev if scene_revision is None else int(scene_revision)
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
            )
            outcome = await self.execute_envelope(env, from_mcp=from_mcp)
            outcomes.append(outcome)
            if not outcome.ok:
                break
            if outcome.new_scene_revision is not None:
                running_rev = outcome.new_scene_revision

            if cmd.verb == "press":
                norm_keys = frozenset(k.lower() for k in cmd.keys)
                if norm_keys in _ADDR_BAR_CHORDS:
                    address_bar_focused = True
                elif norm_keys in {frozenset({"enter"}), frozenset({"return"}), frozenset({"esc"}), frozenset({"escape"})}:
                    address_bar_focused = False
            elif cmd.verb in {"click", "double", "focus", "navigate", "open_app"}:
                address_bar_focused = False

        return outcomes

    async def run_goal(
        self,
        goal: str,
        *,
        max_steps: int = 8,
        mode: str | None = None,
        planner: Any = None,
    ) -> dict[str, Any]:
        """Execute a natural-language multi-step goal turn-by-turn using SceneGraph JSON + SafetyGate."""
        eff_planner = planner if planner is not None else create_planner(self.config)
        eff_mode = mode if (mode and mode in ActionMode.ALL) else self.mode
        steps_limit = max(1, int(max_steps))

        need_image = True
        step_history: list[str] = []
        steps_taken: list[dict[str, Any]] = []
        image_bytes_by_step: list[int] = []
        last_summary = ""

        for step_idx in range(1, steps_limit + 1):
            interrupt = self.check_interrupts()
            if interrupt is not None or self.state in {SessionState.PAUSED, SessionState.TERMINATED}:
                return {
                    "ok": False,
                    "done": False,
                    "goal": goal,
                    "status": "paused",
                    "summary": f"Execution blocked: session state is {self.state}",
                    "steps": steps_taken,
                    "final_rev": self.scene_graph.rev,
                    "image_bytes_by_step": image_bytes_by_step,
                }

            include_frame = (step_idx == 1) or need_image
            obs, _ = await self.observe(include_frame=include_frame)
            if not include_frame and len(obs.nodes) == 0:
                obs, _ = await self.observe(include_frame=True)

            img_bytes = len(obs.frame.jpeg_bytes) if obs.frame is not None else 0
            image_bytes_by_step.append(img_bytes)

            plan_call = eff_planner.plan_step(
                goal=goal,
                observation=obs,
                recent_deltas=list(self.delta_history)[-5:],
                step_history=step_history,
            )
            plan_res = await plan_call if inspect.isawaitable(plan_call) else plan_call
            if not isinstance(plan_res, dict):
                return {
                    "ok": False,
                    "done": False,
                    "goal": goal,
                    "summary": "Planner returned invalid response",
                    "error": "invalid_planner_response",
                    "steps": steps_taken,
                    "final_rev": self.scene_graph.rev,
                    "image_bytes_by_step": image_bytes_by_step,
                }

            last_summary = str(plan_res.get("summary", "") or "")
            need_image = bool(plan_res.get("need_image", False))

            if plan_res.get("error"):
                return {
                    "ok": False,
                    "done": False,
                    "goal": goal,
                    "summary": last_summary,
                    "error": plan_res.get("error"),
                    "steps": steps_taken,
                    "final_rev": self.scene_graph.rev,
                    "image_bytes_by_step": image_bytes_by_step,
                }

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
                return {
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

            if plan_res.get("done"):
                return {
                    "ok": True,
                    "done": True,
                    "goal": goal,
                    "summary": last_summary,
                    "steps": steps_taken,
                    "final_rev": self.scene_graph.rev,
                    "image_bytes_by_step": image_bytes_by_step,
                }

            if not lines and not need_image:
                break

        return {
            "ok": False,
            "done": False,
            "goal": goal,
            "summary": last_summary or "max_steps reached",
            "steps": steps_taken,
            "final_rev": self.scene_graph.rev,
            "image_bytes_by_step": image_bytes_by_step,
        }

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

    # --- Multi-Tab Concurrent Background CDP Operations ---

    def _require_cdp(self) -> CDPBrowserBridge:
        cdp = getattr(self.driver, "_cdp", None)
        if cdp is None or not getattr(cdp, "enabled", False):
            raise RuntimeError("CDPBrowserBridge is not enabled on current driver")
        return cdp

    def get_tab_session(self, tab_id: str) -> TabSession:
        tid = str(tab_id or "").strip()
        if not tid:
            raise ValueError("tab_id must be non-empty")
        session = self._tab_sessions.get(tid)
        if session is None:
            sg = SceneGraph()
            session = TabSession(
                tab_id=tid,
                scene_graph=sg,
                resolver=TargetResolver(
                    sg,
                    decider=self.decider,
                    grounder=self.grounder,
                    page_profiles=self.page_profiles,
                ),
            )
            self._tab_sessions[tid] = session
        return session

    async def list_tabs(self, *, force: bool = True) -> list[dict[str, Any]]:
        """List available CDP tabs without touching foreground OS state."""
        cdp = self._require_cdp()
        raw_tabs = await asyncio.to_thread(cdp.list_tabs, force=force)
        return [
            {
                "tab_id": str(t.get("tab_id") or ""),
                "title": str(t.get("title") or ""),
                "url": str(t.get("url") or ""),
            }
            for t in raw_tabs
        ]

    async def open_tab(self, url: str = "about:blank", *, background: bool = True) -> dict[str, Any]:
        """Validate URL via SafetyGate, open a CDP tab (default background), and create its TabSession."""
        cdp = self._require_cdp()
        raw_url = str(url or "about:blank").strip() or "about:blank"
        if raw_url != "about:blank":
            verdict = await self.safety_gate.evaluate(
                Command(verb="navigate", text=raw_url, raw=f'navigate "{raw_url}"'),
                decider=self.decider,
                platform="chromium",
            )
            if verdict.decision == "deny":
                raise ValueError(f"SafetyGate denied tab URL {raw_url!r}: {verdict.reason}")

        tab = await asyncio.to_thread(cdp.open_tab, raw_url, background=background)
        self.get_tab_session(tab["tab_id"])
        return {
            "tab_id": str(tab.get("tab_id") or ""),
            "title": str(tab.get("title") or ""),
            "url": str(tab.get("url") or ""),
        }

    async def close_tab(self, tab_id: str) -> bool:
        """Close a CDP tab and remove its isolated TabSession."""
        cdp = self._require_cdp()
        tid = str(tab_id or "").strip()
        closed = await asyncio.to_thread(cdp.close_tab, tid)
        self._tab_sessions.pop(tid, None)
        return bool(closed)

    async def _observe_tab_locked(
        self,
        cdp: CDPBrowserBridge,
        session: TabSession,
        *,
        include_frame: bool = False,
        region: BBoxPx | None = None,
        node_id: str | None = None,
    ) -> tuple[Observation, SceneDelta]:
        t0 = time.perf_counter()

        eff_root = ""
        eff_excludes: tuple[str, ...] = ()
        if self.page_profiles.enabled:
            pre_url = session.scene_graph.page_url
            if not pre_url:
                target_info = await asyncio.to_thread(cdp.resolve_tab, session.tab_id)
                if target_info is not None:
                    pre_url = str(target_info.get("url") or "")
            pre_key = normalize_page_key(
                pre_url,
                session.scene_graph.app_name or "chromium",
                session.scene_graph.window_title,
            )
            pre_prof = self.page_profiles.get(pre_key) if pre_key else None
            if pre_prof is not None:
                eff_root = pre_prof.cdp_root_selector
                eff_excludes = tuple(pre_prof.exclude_selectors)

        tab_meta, raw_nodes = await asyncio.to_thread(
            cdp.read_dom_nodes_for_tab,
            session.tab_id,
            root_selector=eff_root,
            exclude_selectors=eff_excludes,
        )

        vp = tab_meta.get("viewport")
        if isinstance(vp, (tuple, list)) and len(vp) == 2:
            screen_size = (max(1, int(vp[0])), max(1, int(vp[1])))
        else:
            screen_size = (1280, 720)

        frame: Frame | None = None
        if include_frame:
            frame = await asyncio.to_thread(cdp.capture_tab_frame, session.tab_id)
            if frame is not None:
                session.last_frame = frame

        now_mono = time.monotonic()
        delta = session.scene_graph.ingest_ax(
            raw_nodes,
            screen_size=screen_size,
            app_name="chromium",
            window_title=str(tab_meta.get("title") or ""),
            now=now_mono,
            scroll_debounce_s=self.config.scroll_debounce_s,
            dhash=frame.dhash if frame is not None else 0,
        )
        if not session.scene_graph.page_url and tab_meta.get("url"):
            session.scene_graph.page_url = str(tab_meta["url"])

        page_key = normalize_page_key(
            session.scene_graph.page_url,
            session.scene_graph.app_name,
            session.scene_graph.window_title,
        )
        if page_key:
            self.page_profiles.record_observe(
                page_key,
                uia_truncated=False,
                canvas_only=False,
            )

        if not delta.is_empty():
            session.delta_history.append(delta)
            session.record_rev_snapshot(session.scene_graph.rev)
        elif session.scene_graph.rev > 0 and session.scene_graph.rev not in session.rev_node_snapshots:
            session.record_rev_snapshot(session.scene_graph.rev)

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
            dhash=frame.dhash if frame is not None else 0,
        )
        obs.page_key = page_key
        obs.page_url = session.scene_graph.page_url
        return (obs, delta)

    async def observe_tab(
        self,
        tab_id: str,
        *,
        include_frame: bool = False,
        region: BBoxPx | None = None,
        node_id: str | None = None,
    ) -> tuple[Observation, SceneDelta]:
        """Observe a background CDP tab into its isolated TabSession without touching foreground OS state."""
        cdp = self._require_cdp()
        session = self.get_tab_session(tab_id)
        async with session.lock:
            return await self._observe_tab_locked(
                cdp,
                session,
                include_frame=include_frame,
                region=region,
                node_id=node_id,
            )

    def diff_tab_since(self, tab_id: str, since_rev: int = 0) -> dict[str, Any]:
        """Return recent SceneDeltas recorded for a specific CDP tab after `since_rev`."""
        session = self.get_tab_session(tab_id)
        rev_floor = int(since_rev)
        deltas = [d for d in session.delta_history if d.rev > rev_floor]
        return {
            "tab_id": session.tab_id,
            "since_rev": rev_floor,
            "current_rev": session.scene_graph.rev,
            "count": len(deltas),
            "deltas": [d.to_wire_dict() for d in deltas],
            "app": session.scene_graph.app_name,
            "window": session.scene_graph.window_title,
            "focused": session.scene_graph.focused_id,
        }

    def _check_tab_emergency_stop(self) -> bool:
        if self.driver.poll_kill_switch():
            self.metrics["interrupts_triggered"] += 1
            self.emergency_stop("double_esc")
            return True
        return self.state in {SessionState.PAUSED, SessionState.TERMINATED}

    async def execute_tab_lines(
        self,
        tab_id: str,
        lines: Sequence[str] | str,
        *,
        scene_revision: int | None = None,
        from_mcp: bool = False,
    ) -> list[ExecOutcome]:
        """Execute DSL commands cursorlessly on a specific CDP tab with full SafetyGate & local verification."""
        cdp = self._require_cdp()
        session = self.get_tab_session(tab_id)
        try:
            commands = parse_command_batch(lines)
        except CommandParseError as exc:
            return [
                ExecOutcome(
                    ok=False,
                    command_id=f"cmd_{uuid.uuid4().hex[:8]}",
                    status="error",
                    detail=f"Command parse error: {exc}",
                    new_scene_revision=session.scene_graph.rev,
                )
            ]

        outcomes: list[ExecOutcome] = []
        async with session.lock:
            if (
                scene_revision is None
                and session.scene_graph.rev == 0
                and any(c.target_id or c.target_query for c in commands)
            ):
                await self._observe_tab_locked(cdp, session, include_frame=False)

            running_rev = session.scene_graph.rev if scene_revision is None else int(scene_revision)
            for raw_cmd in commands:
                cmd_t0 = time.perf_counter()
                cmd_id = f"cmd_{uuid.uuid4().hex[:8]}"

                if self._check_tab_emergency_stop():
                    outcomes.append(
                        self._record_outcome_metrics(
                            ExecOutcome(
                                ok=False,
                                command_id=cmd_id,
                                status="paused",
                                detail=f"Execution blocked: session state is {self.state}",
                                new_scene_revision=session.scene_graph.rev,
                            ),
                            cmd_t0,
                        )
                    )
                    break

                env = ActionEnvelope(
                    command_id=cmd_id,
                    scene_revision=running_rev,
                    command=raw_cmd,
                    mode=ActionMode.BACKGROUND,
                )
                stale_err = self._check_stale_scene_state(
                    session.scene_graph,
                    session.rev_node_snapshots,
                    env,
                    newest_frame=session.last_frame,
                )
                if stale_err is not None:
                    outcomes.append(
                        self._record_outcome_metrics(
                            ExecOutcome(
                                ok=False,
                                command_id=cmd_id,
                                status="stale_scene",
                                detail=stale_err,
                                new_scene_revision=session.scene_graph.rev,
                            ),
                            cmd_t0,
                        )
                    )
                    break

                cmd = dataclasses.replace(raw_cmd, meta=dict(raw_cmd.meta))
                target_node: SceneNode | None = None
                if cmd.target_id or cmd.target_query:
                    resolved = await session.resolver.resolve(
                        target_id=cmd.target_id,
                        query=cmd.target_query,
                        frame=session.last_frame,
                    )
                    if resolved is None:
                        outcomes.append(
                            self._record_outcome_metrics(
                                ExecOutcome(
                                    ok=False,
                                    command_id=cmd_id,
                                    status="error",
                                    detail=f"Target not found: {cmd.target_id or cmd.target_query}",
                                    new_scene_revision=session.scene_graph.rev,
                                ),
                                cmd_t0,
                            )
                        )
                        break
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

                page_key = normalize_page_key(
                    session.scene_graph.page_url,
                    session.scene_graph.app_name,
                    session.scene_graph.window_title,
                )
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

                focused_node = (
                    session.scene_graph.get_node(session.scene_graph.focused_id)
                    if session.scene_graph.focused_id
                    else None
                )

                verdict = await self.safety_gate.evaluate(
                    cmd,
                    target_node=target_node,
                    focused_node=focused_node,
                    decider=self.decider,
                    frame=session.last_frame,
                    platform="chromium",
                )

                if verdict.decision == "deny":
                    outcomes.append(
                        self._record_outcome_metrics(
                            ExecOutcome(
                                ok=False,
                                command_id=cmd_id,
                                status="denied",
                                detail=verdict.reason,
                                new_scene_revision=session.scene_graph.rev,
                            ),
                            cmd_t0,
                        )
                    )
                    break

                if verdict.decision == "confirm":
                    _ = from_mcp
                    responder_fn = (
                        self._make_confirm_callable(
                            cmd_id,
                            cmd.raw or cmd.verb,
                            verdict.reason,
                        )
                        if self.confirm_responder is not None
                        else None
                    )
                    confirmed = await self.overlay.request_confirmation(
                        cmd_id,
                        cmd.raw or cmd.verb,
                        verdict.reason,
                        responder=responder_fn,
                    )
                    if self._check_tab_emergency_stop():
                        outcomes.append(
                            self._record_outcome_metrics(
                                ExecOutcome(
                                    ok=False,
                                    command_id=cmd_id,
                                    status="paused",
                                    detail=f"Interrupted during confirmation ({self.state})",
                                    new_scene_revision=session.scene_graph.rev,
                                ),
                                cmd_t0,
                            )
                        )
                        break
                    if not confirmed:
                        outcomes.append(
                            self._record_outcome_metrics(
                                ExecOutcome(
                                    ok=False,
                                    command_id=cmd_id,
                                    status="denied",
                                    detail=f"confirmation_denied: {verdict.reason}",
                                    new_scene_revision=session.scene_graph.rev,
                                ),
                                cmd_t0,
                            )
                        )
                        break

                if cmd.verb == "say":
                    outcomes.append(
                        self._record_outcome_metrics(
                            ExecOutcome(
                                ok=True,
                                command_id=cmd_id,
                                status="ok",
                                detail=cmd.text or "",
                                tier_used="overlay",
                                new_scene_revision=session.scene_graph.rev,
                            ),
                            cmd_t0,
                        )
                    )
                    continue

                if cmd.verb == "wait":
                    await asyncio.sleep(max(0, cmd.ttl_ms) / 1000.0)
                    if self._check_tab_emergency_stop():
                        outcomes.append(
                            self._record_outcome_metrics(
                                ExecOutcome(
                                    ok=False,
                                    command_id=cmd_id,
                                    status="paused",
                                    detail=f"Interrupted during wait ({self.state})",
                                    tier_used="tier0_5_cdp",
                                    new_scene_revision=session.scene_graph.rev,
                                ),
                                cmd_t0,
                            )
                        )
                        break
                    outcomes.append(
                        self._record_outcome_metrics(
                            ExecOutcome(
                                ok=True,
                                command_id=cmd_id,
                                status="ok",
                                detail=f"waited {cmd.ttl_ms}ms",
                                tier_used="tier0_5_cdp",
                                new_scene_revision=session.scene_graph.rev,
                            ),
                            cmd_t0,
                        )
                    )
                    continue

                prev_nodes = dict(session.scene_graph.nodes)
                prev_focused = session.scene_graph.focused_id
                tier_used = "tier0_5_cdp"
                ok = False
                msg = ""

                if cmd.verb == "navigate":
                    ok, msg = await asyncio.to_thread(cdp.navigate_tab, session.tab_id, cmd.text or "")
                elif cmd.verb in {"click", "double", "focus", "fill", "type", "scroll"}:
                    act_target = target_node if target_node is not None else focused_node
                    if act_target is None and cmd.verb == "scroll":
                        target_info = await asyncio.to_thread(cdp.resolve_tab, session.tab_id)
                        ws_url = str((target_info or {}).get("webSocketDebuggerUrl") or "")
                        if ws_url:
                            act_target = SceneNode(
                                id="tab_scroll",
                                role="static",
                                label="",
                                norm_box=(0, 0, 1000, 1000),
                                bbox_px=BBoxPx(0, 0, 1280, 720),
                                native_handle=CDPNodeHandle(ws_url=ws_url, ref=""),
                            )
                    if act_target is None:
                        outcomes.append(
                            self._record_outcome_metrics(
                                ExecOutcome(
                                    ok=False,
                                    command_id=cmd_id,
                                    status="error",
                                    detail=f"Target node required for CDP tab verb {cmd.verb!r}",
                                    tier_used=tier_used,
                                    new_scene_revision=session.scene_graph.rev,
                                ),
                                cmd_t0,
                            )
                        )
                        break
                    ok, msg = await asyncio.to_thread(cdp.act_node, act_target, cmd)
                else:
                    outcomes.append(
                        self._record_outcome_metrics(
                            ExecOutcome(
                                ok=False,
                                command_id=cmd_id,
                                status="error",
                                detail=f"Unsupported background tab verb: {cmd.verb!r}",
                                tier_used=tier_used,
                                new_scene_revision=session.scene_graph.rev,
                            ),
                            cmd_t0,
                        )
                    )
                    break

                if page_key:
                    self.page_profiles.record_act_outcome(
                        page_key,
                        tier_used=tier_used,
                        ok=ok,
                        detail=msg,
                    )
                if not ok:
                    outcomes.append(
                        self._record_outcome_metrics(
                            ExecOutcome(
                                ok=False,
                                command_id=cmd_id,
                                status="error",
                                detail=msg,
                                tier_used=tier_used,
                                new_scene_revision=session.scene_graph.rev,
                            ),
                            cmd_t0,
                        )
                    )
                    break

                verify: VerifyVerdict | None = None
                if cmd.verb in (MUTATING_VERBS | {"focus"}):
                    await self._observe_tab_locked(cdp, session, include_frame=False)
                    verify = session.scene_graph.verify_effect_locally(prev_nodes, prev_focused, cmd)
                    if verify is not None:
                        self.metrics["local_verify_count"] += 1

                running_rev = session.scene_graph.rev
                outcomes.append(
                    self._record_outcome_metrics(
                        ExecOutcome(
                            ok=True,
                            command_id=cmd_id,
                            status="ok",
                            detail=msg,
                            tier_used=tier_used,
                            new_scene_revision=session.scene_graph.rev,
                            verification=verify,
                        ),
                        cmd_t0,
                    )
                )

        return outcomes

    async def run_parallel_tabs(
        self,
        tasks: Sequence[Mapping[str, Any]],
        *,
        from_mcp: bool = False,
    ) -> dict[str, Any]:
        """Execute multiple per-tab workflows concurrently via asyncio.gather with timing metrics."""

        async def _run_one(idx: int, spec: Mapping[str, Any]) -> dict[str, Any]:
            t_tab0 = time.perf_counter()
            tab_id = str(spec.get("tab_id") or "").strip()
            url = str(spec.get("url") or "").strip()
            raw_lines = spec.get("lines")
            observe_after = bool(spec.get("observe_after", True))
            close_when_done = bool(spec.get("close_when_done", False))
            interactive_only = bool(spec.get("interactive_only", True))
            raw_rev = spec.get("scene_revision")
            parsed_rev = int(raw_rev) if raw_rev is not None else None

            if raw_lines is None:
                lines: list[str] | str = []
            elif isinstance(raw_lines, str):
                lines = raw_lines
            elif isinstance(raw_lines, Sequence):
                lines = [str(x) for x in raw_lines]
            else:
                lines = [str(raw_lines)]

            opened_url = ""
            try:
                if not tab_id:
                    if not url:
                        return {
                            "index": idx,
                            "tab_id": "",
                            "ok": False,
                            "status": "error",
                            "detail": "Task spec must provide either 'tab_id' or 'url'",
                            "outcomes": [],
                            "duration_ms": round((time.perf_counter() - t_tab0) * 1000.0, 3),
                        }
                    tab_info = await self.open_tab(url, background=True)
                    tab_id = tab_info["tab_id"]
                    opened_url = tab_info.get("url") or sanitize_page_url(url)

                outcomes: list[ExecOutcome] = []
                if lines:
                    outcomes = await self.execute_tab_lines(
                        tab_id,
                        lines,
                        scene_revision=parsed_rev,
                        from_mcp=from_mcp,
                    )

                all_ok = all(o.ok for o in outcomes)
                session = self.get_tab_session(tab_id)
                obs_payload: dict[str, Any] | None = None
                if observe_after and all_ok:
                    if not outcomes or session.scene_graph.rev == 0:
                        obs, _ = await self.observe_tab(tab_id, include_frame=False)
                    else:
                        obs = session.scene_graph.snapshot()
                        obs.page_key = normalize_page_key(
                            session.scene_graph.page_url,
                            session.scene_graph.app_name,
                            session.scene_graph.window_title,
                        )
                    nodes = list(obs.nodes)
                    if interactive_only:
                        nodes = [
                            n
                            for n in nodes
                            if n.get("editable") is True
                            or n.get("focused") is True
                            or n.get("role") in _TAB_INTERACTIVE_ROLES
                        ]
                    obs_payload = {
                        "scene_revision": obs.scene_revision,
                        "window": obs.window_title,
                        "page_key": obs.page_key,
                        "page_url": sanitize_page_url(obs.page_url) or opened_url,
                        "total_node_count": len(obs.nodes),
                        "returned_node_count": len(nodes),
                        "nodes": nodes,
                    }

                result: dict[str, Any] = {
                    "index": idx,
                    "tab_id": tab_id,
                    "ok": all_ok,
                    "status": "ok" if all_ok else (outcomes[-1].status if outcomes else "error"),
                    "detail": (outcomes[-1].detail if outcomes else ""),
                    "scene_revision": session.scene_graph.rev,
                    "outcomes": [dataclasses.asdict(o) for o in outcomes],
                    "duration_ms": round((time.perf_counter() - t_tab0) * 1000.0, 3),
                }
                if obs_payload is not None:
                    result["observation"] = obs_payload
                return result
            except ValueError as exc:
                return {
                    "index": idx,
                    "tab_id": tab_id,
                    "ok": False,
                    "status": "denied",
                    "detail": str(exc),
                    "outcomes": [],
                    "duration_ms": round((time.perf_counter() - t_tab0) * 1000.0, 3),
                }
            except Exception as exc:
                return {
                    "index": idx,
                    "tab_id": tab_id,
                    "ok": False,
                    "status": "error",
                    "detail": f"{type(exc).__name__}: {exc}",
                    "outcomes": [],
                    "duration_ms": round((time.perf_counter() - t_tab0) * 1000.0, 3),
                }
            finally:
                if close_when_done and tab_id:
                    try:
                        await self.close_tab(tab_id)
                    except Exception:
                        pass

        t_wall0 = time.perf_counter()
        results = list(await asyncio.gather(*(_run_one(idx, spec) for idx, spec in enumerate(tasks))))
        wall_ms = round((time.perf_counter() - t_wall0) * 1000.0, 3)
        sum_tab_ms = round(sum(float(r.get("duration_ms", 0.0)) for r in results), 3)
        speedup = round(sum_tab_ms / max(0.1, wall_ms), 2) if results else 0.0
        return {
            "ok": all(bool(r.get("ok")) for r in results),
            "task_count": len(results),
            "succeeded_count": sum(1 for r in results if r.get("ok")),
            "failed_count": sum(1 for r in results if not r.get("ok")),
            "wall_ms": wall_ms,
            "sum_tab_ms": sum_tab_ms,
            "concurrency_speedup_x": speedup,
            "results": results,
        }

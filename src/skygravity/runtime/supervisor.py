"""Real-time TaskSupervisor: TaskLedger Single Source of Truth, Event Bus, and Dynamic Promote/Demote."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from typing import Any, Awaitable, Callable, Mapping, Sequence

from skygravity.core.contracts import (
    TASK_TRACKS,
    TRACK_ORDER,
    ExecutionPlan,
    InterruptDecision,
    PlanPhase,
    RealizationSignal,
    ReviewDecision,
    SessionState,
    TaskEvent,
    TaskLedger,
    TopologySpec,
    TransitionRecord,
    VoiceRouteDecision,
)
from skygravity.providers.factory import create_leader, create_planner, create_worker
from skygravity.runtime.tracks import (
    ExecutionTrack,
    ExternalAgentTrack,
    LeaderWorkersTrack,
    ReflexLiveTrack,
    SoloWorkerTrack,
    TrackStepResult,
)

_ACTIVE_STATES: frozenset[str] = frozenset({"queued", "running", "awaiting_confirm", "awaiting_external"})


class TaskEventBus:
    """Non-blocking fan-out event bus decoupling TaskSupervisor from Live WebSocket lifetime."""

    def __init__(self, history_maxlen: int = 128) -> None:
        self._history: deque[TaskEvent] = deque(maxlen=max(16, int(history_maxlen)))
        self._subscribers: set[asyncio.Queue[TaskEvent]] = set()

    def publish(self, event: TaskEvent) -> None:
        self._history.append(event)
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except Exception:
                    pass

    def subscribe(self, maxsize: int = 64) -> asyncio.Queue[TaskEvent]:
        q: asyncio.Queue[TaskEvent] = asyncio.Queue(maxsize=max(8, int(maxsize)))
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[TaskEvent]) -> None:
        self._subscribers.discard(q)

    def recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        n = max(1, int(limit))
        return [ev.to_wire_dict() for ev in list(self._history)[-n:]]


class TaskSupervisor:
    """Supervises all 4 unified tracks with Decider-driven routing, multi-checkpoint review, and lossless handoffs."""

    def __init__(
        self,
        orch: Any,
        *,
        leader_client: Any = None,
        worker_client: Any = None,
        fallback_leader_client: Any = None,
        reflex_handler: Callable[[TaskLedger, Any], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
        external_adapter: Callable[[TaskLedger, Any], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
        min_promote_confidence: float = 0.60,
        min_demote_confidence: float = 0.70,
        min_dwell_steps: int = 2,
    ) -> None:
        self.orch = orch
        self._leader_client = leader_client
        self._worker_client = worker_client
        self._fallback_leader_client = fallback_leader_client
        self.min_promote_confidence = float(min_promote_confidence)
        self.min_demote_confidence = float(min_demote_confidence)
        self.min_dwell_steps = max(0, int(min_dwell_steps))

        self.events = TaskEventBus()
        self.ledgers: dict[str, TaskLedger] = {}
        self._bg_tasks: dict[str, asyncio.Task[Any]] = {}
        self._task_locks: dict[str, asyncio.Lock] = {}
        self._confirm_waiters: dict[str, asyncio.Future[bool]] = {}
        self._tracks: dict[str, ExecutionTrack] = {
            "reflex_live": ReflexLiveTrack(reflex_handler=reflex_handler),
            "solo_worker": SoloWorkerTrack(),
            "leader_workers": LeaderWorkersTrack(),
            "external_agent": ExternalAgentTrack(adapter=external_adapter),
        }

    def _get_task_lock(self, task_id: str) -> asyncio.Lock:
        lock = self._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._task_locks[task_id] = lock
        return lock

    # --- Role client factories (multi-provider, lazy, testable) ---

    def set_role_clients(
        self,
        *,
        leader_client: Any = None,
        worker_client: Any = None,
        fallback_leader_client: Any = None,
        reflex_handler: Callable[[TaskLedger, Any], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
        external_adapter: Callable[[TaskLedger, Any], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
    ) -> None:
        if leader_client is not None:
            self._leader_client = leader_client
        if worker_client is not None:
            self._worker_client = worker_client
        if fallback_leader_client is not None:
            self._fallback_leader_client = fallback_leader_client
        if reflex_handler is not None:
            self._tracks["reflex_live"] = ReflexLiveTrack(reflex_handler=reflex_handler)
        if external_adapter is not None:
            self._tracks["external_agent"] = ExternalAgentTrack(adapter=external_adapter)

    def get_leader_client(self) -> Any:
        if self._leader_client is None:
            self._leader_client = create_leader(self.orch.config)
        return self._leader_client

    def get_worker_client(self) -> Any:
        if self._worker_client is None:
            self._worker_client = create_worker(self.orch.config)
        return self._worker_client

    def get_fallback_leader_client(self) -> Any:
        if self._fallback_leader_client is None:
            self._fallback_leader_client = create_planner(self.orch.config)
        return self._fallback_leader_client

    # --- Ledger inspection ---

    def active_ledgers(self) -> list[TaskLedger]:
        return [ld for ld in self.ledgers.values() if ld.state in _ACTIVE_STATES]

    def get_ledger(self, task_id: str) -> TaskLedger:
        tid = str(task_id or "").strip()
        if tid not in self.ledgers:
            raise KeyError(f"Task not found: {tid!r}")
        return self.ledgers[tid]

    def list_tasks(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        items = self.active_ledgers() if active_only else list(self.ledgers.values())
        return [ld.compact_summary() for ld in items]

    def status_snapshot(self) -> dict[str, Any]:
        active = self.active_ledgers()
        return {
            "total_tasks": len(self.ledgers),
            "active_tasks": len(active),
            "tasks": [ld.compact_summary() for ld in active[:10]],
            "recent_events": self.events.recent_events(limit=10),
        }

    # --- Tab lease management on demotion/abort/completion ---

    def _release_task_leases(self, ledger: TaskLedger, *, keep_count: int = 0) -> list[str]:
        """Release excess or all tab leases held by this task cleanly without affecting other tasks."""
        released: list[str] = []
        keep = max(0, int(keep_count))
        tab_items = list(ledger.leased_tabs.items())
        if len(tab_items) <= keep:
            return released
        to_drop = tab_items[keep:]
        release_fn = getattr(self.orch, "release_tab_lease", None)
        is_async = asyncio.iscoroutinefunction(release_fn)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        for tab_id, owner_id in to_drop:
            ledger.leased_tabs.pop(tab_id, None)
            released.append(tab_id)
            if callable(release_fn):
                if is_async:
                    if loop is not None and not loop.is_closed():
                        t = loop.create_task(release_fn(tab_id=tab_id, owner_id=owner_id))
                        t.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
                    else:
                        lock = getattr(self.orch, "_lease_lock", None)
                        leases = getattr(self.orch, "_tab_leases", None)
                        if lock is not None and isinstance(leases, dict):
                            with lock:
                                cur = leases.get(tab_id)
                                if cur is not None and cur.owner_id == owner_id:
                                    leases.pop(tab_id, None)
                else:
                    try:
                        release_fn(tab_id=tab_id, owner_id=owner_id)
                    except Exception:
                        pass
        return released

    def _emit(self, kind: str, task_id: str, message: str = "", payload: Mapping[str, Any] | None = None) -> TaskEvent:
        ev = TaskEvent(
            kind=kind,
            task_id=task_id,
            message=message,
            payload=dict(payload or {}),
        )
        self.events.publish(ev)
        return ev

    # --- Dispatch & initial plan construction ---

    async def dispatch_task(
        self,
        goal: str,
        *,
        forced_track: str = "auto",
        urls: Sequence[str] = (),
        subtasks: Sequence[str] = (),
        constraints: Sequence[str] = (),
        max_workers: int = 5,
        context: str = "",
        mode: str | None = None,
        run_immediately: bool = False,
        background: bool = False,
        max_steps: int = 16,
    ) -> dict[str, Any]:
        """Route a new goal via Decider first, create a TaskLedger, and optionally execute or spawn it."""
        clean_goal = str(goal or "").strip()
        if not clean_goal:
            return {"ok": False, "error": "goal must be non-empty"}

        route: VoiceRouteDecision = await self.orch.route_voice_intent(
            clean_goal,
            forced_track=forced_track,
            urls=urls,
            subtasks=subtasks,
            max_workers=max_workers,
            context=context,
        )
        topo = route.topology
        task_id = f"tsk_{uuid.uuid4().hex[:8]}"
        clean_urls = [str(u).strip() for u in urls if str(u).strip()]
        clean_subtasks = [str(s).strip() for s in subtasks if str(s).strip()]

        initial_phase = PlanPhase(
            phase_id="p1",
            title=f"Initial {topo.track}",
            goal=clean_goal,
            topology=topo,
            subtasks=clean_subtasks if clean_subtasks else ([f"Process {u}" for u in clean_urls] if clean_urls else [clean_goal]),
            urls=clean_urls,
            status="active",
            exit_criteria="Initial phase goal completed",
        )
        plan = ExecutionPlan(
            plan_rev=1,
            goal=clean_goal,
            phases=[initial_phase],
            active_phase_index=0,
            created_by="decider",
            rationale=route.rationale or f"Initial route to {topo.track}",
        )
        now = time.time()
        ledger = TaskLedger(
            task_id=task_id,
            goal=clean_goal,
            active_topology=topo,
            plan=plan,
            state="running" if (run_immediately or background) else "queued",
            constraints=[str(c).strip() for c in constraints if str(c).strip()],
            last_review_ts=now,
            last_transition_ts=now,
            created_at=now,
            updated_at=now,
        )
        self.ledgers[task_id] = ledger
        self._emit(
            "task_started",
            task_id,
            f"Started task on track={topo.track} (leader={topo.leader_model}, worker={topo.worker_model or 'none'})",
            {"route": route.to_wire_dict(), "topology": topo.to_wire_dict()},
        )

        if run_immediately:
            run_res = await self.run_task(task_id, max_steps=max_steps, mode=mode)
            run_res["route"] = route.to_wire_dict()
            return run_res

        if background:
            bg = asyncio.create_task(
                self.run_task(task_id, max_steps=max_steps, mode=mode, wait_for_confirm=True),
                name=f"sky_task_{task_id}",
            )
            self._bg_tasks[task_id] = bg
            bg.add_done_callback(lambda _t, tid=task_id: self._bg_tasks.pop(tid, None))

        return {
            "ok": True,
            "task_id": task_id,
            "state": ledger.state,
            "route": route.to_wire_dict(),
            "ledger": ledger.to_wire_dict(),
        }

    # --- Unified Realization & Dynamic Promote/Demote/Replan State Machine ---

    async def handle_realization(
        self,
        task_id: str,
        signal: RealizationSignal,
        *,
        max_workers: int = 5,
    ) -> ReviewDecision:
        """Evaluate a realization signal via Decider (Stage 1) and apply promote/demote/replan (Stage 2)."""
        ledger = self.get_ledger(task_id)
        ledger.realizations.append(signal)
        ledger.updated_at = time.time()

        review = await self.orch.review_task_checkpoint(
            ledger,
            signal,
            max_workers=max_workers,
            min_promote_confidence=self.min_promote_confidence,
            min_demote_confidence=self.min_demote_confidence,
            min_dwell_steps=self.min_dwell_steps,
        )
        ledger.steps_since_last_review = 0
        ledger.last_review_ts = time.time()

        old_topo = ledger.active_topology
        old_dict = old_topo.to_wire_dict()

        if review.action == "abort":
            self.abort_task(task_id, reason=review.reason or signal.summary or "aborted_by_review")
            return review

        if review.action == "ask_user":
            ledger.state = "awaiting_confirm"
            ledger.updated_at = time.time()
            self._emit(
                "confirm_requested",
                task_id,
                review.reason or signal.summary or "User input required",
                {"signal": signal.to_wire_dict(), "review": review.to_wire_dict()},
            )
            return review

        if review.action in {"promote", "demote", "handoff_external"}:
            target_track = review.recommended_track if review.recommended_track in TASK_TRACKS else old_topo.track
            new_topo = self.orch.build_topology_for_track(
                target_track,
                scale=review.recommended_scale,
                worker_count=review.recommended_workers,
                needs_visual=bool(review.needs_visual or old_topo.needs_visual),
                max_workers=max_workers,
            )
            if target_track != old_topo.track or new_topo.worker_count != old_topo.worker_count:
                # On demotion or worker reduction, release unneeded tab leases immediately
                if TRACK_ORDER.get(target_track, 0) < TRACK_ORDER.get(old_topo.track, 0):
                    keep = 0 if target_track == "reflex_live" else max(1, new_topo.worker_count)
                    self._release_task_leases(ledger, keep_count=keep)
                ledger.active_topology = new_topo
                phase = ledger.plan.active_phase()
                if phase is not None:
                    phase.topology = new_topo
                ledger.steps_since_last_transition = 0
                ledger.last_transition_ts = time.time()
                ledger.error_streak = 0
                rec = TransitionRecord(
                    seq=len(ledger.transitions) + 1,
                    timestamp=time.time(),
                    trigger=signal.kind,
                    action=review.action,
                    from_topology=old_dict,
                    to_topology=new_topo.to_wire_dict(),
                    reason=review.reason,
                    confidence=review.confidence,
                )
                ledger.transitions.append(rec)
                self._emit(
                    "topology_changed",
                    task_id,
                    f"{review.action}: {old_topo.track} -> {new_topo.track} ({review.reason})",
                    {"transition": rec.to_wire_dict()},
                )
                if new_topo.track == "external_agent":
                    ledger.state = "awaiting_external"
                    self._emit(
                        "external_handoff",
                        task_id,
                        f"Handed off task {task_id} to external_agent",
                        {"ledger": ledger.compact_summary()},
                    )
            return review

        if review.action == "reconfigure_workers":
            new_topo = self.orch.build_topology_for_track(
                old_topo.track,
                scale=old_topo.scale,
                worker_count=review.recommended_workers,
                needs_visual=bool(review.needs_visual),
                max_workers=max_workers,
            )
            if new_topo.worker_count < old_topo.worker_count:
                self._release_task_leases(ledger, keep_count=new_topo.worker_count)
            ledger.active_topology = new_topo
            phase = ledger.plan.active_phase()
            if phase is not None:
                phase.topology = new_topo
            rec = TransitionRecord(
                seq=len(ledger.transitions) + 1,
                timestamp=time.time(),
                trigger=signal.kind,
                action="reconfigure_workers",
                from_topology=old_dict,
                to_topology=new_topo.to_wire_dict(),
                reason=review.reason,
                confidence=review.confidence,
            )
            ledger.transitions.append(rec)
            self._emit(
                "topology_changed",
                task_id,
                f"reconfigure_workers: workers={new_topo.worker_count}, visual={new_topo.needs_visual}",
                {"transition": rec.to_wire_dict()},
            )
            return review

        if review.action == "replan_with_leader":
            lw_track = self._tracks["leader_workers"]
            assert isinstance(lw_track, LeaderWorkersTrack)
            new_plan = await lw_track.plan_or_replan_with_leader(
                ledger,
                self,
                reason=review.reason or signal.summary or signal.kind,
            )
            ledger.plan = new_plan
            new_phase = new_plan.active_phase()
            new_topo = new_phase.topology if new_phase is not None else old_topo
            ledger.active_topology = new_topo
            ledger.steps_since_last_transition = 0
            ledger.last_transition_ts = time.time()
            ledger.error_streak = 0
            rec = TransitionRecord(
                seq=len(ledger.transitions) + 1,
                timestamp=time.time(),
                trigger=signal.kind,
                action="replan_with_leader",
                from_topology=old_dict,
                to_topology=new_topo.to_wire_dict(),
                reason=review.reason or new_plan.rationale,
                confidence=review.confidence,
            )
            ledger.transitions.append(rec)
            self._emit(
                "phase_changed",
                task_id,
                f"Leader replanned (rev={new_plan.plan_rev}, track={new_topo.track})",
                {"plan_rev": new_plan.plan_rev, "transition": rec.to_wire_dict()},
            )
            return review

        return review

    # --- Unified Execution Loop across all 4 tracks ---

    def _heartbeat_due(self, ledger: TaskLedger) -> bool:
        topo = ledger.active_topology
        if topo.review_every_steps > 0 and ledger.steps_since_last_review >= topo.review_every_steps:
            return True
        if topo.review_every_seconds > 0.0 and (time.time() - ledger.last_review_ts) >= topo.review_every_seconds:
            return True
        return False

    async def run_task(
        self,
        task_id: str,
        *,
        max_steps: int = 16,
        mode: str | None = None,
        wait_for_confirm: bool = False,
        confirm_timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Run a task across dynamic track promotions/demotions until completed, paused, awaiting external/confirm, or max_steps."""
        ledger = self.get_ledger(task_id)
        if ledger.state in {"completed", "aborted"}:
            return {
                "ok": ledger.state == "completed",
                "task_id": task_id,
                "state": ledger.state,
                "summary": ledger.result_summary,
                "ledger": ledger.to_wire_dict(),
            }

        task_lock = self._get_task_lock(task_id)
        ledger.state = "running"
        ledger.updated_at = time.time()
        limit = max(1, int(max_steps))

        for _ in range(limit):
            if ledger.state != "running":
                break
            interrupt = self.orch.check_interrupts()
            if interrupt == "terminated" or self.orch.state == SessionState.TERMINATED:
                self.abort_task(task_id, reason="session_terminated")
                break
            if interrupt == "paused" or self.orch.state == SessionState.PAUSED:
                ledger.state = "paused"
                break

            # Drain any unreviewed human steers under per-task lock before stepping
            async with task_lock:
                unreviewed = [s for s in ledger.pending_steers if not s.get("reviewed")]
                if unreviewed:
                    for s in unreviewed:
                        s["reviewed"] = True
                    combined = "; ".join(str(s.get("text", "")) for s in unreviewed if s.get("text"))
                    if combined:
                        await self.handle_realization(
                            task_id,
                            RealizationSignal(
                                kind="human_steer",
                                source="live",
                                summary=combined,
                            ),
                        )
                if ledger.state != "running":
                    break
                cur_track_name = ledger.active_topology.track
                track = self._tracks.get(cur_track_name) or self._tracks["solo_worker"]

            step_res: TrackStepResult = await track.step(ledger, self, mode=mode)

            async with task_lock:
                if ledger.state == "aborted":
                    break
                ledger.step_count += 1
                ledger.steps_since_last_review += 1
                ledger.steps_since_last_transition += 1
                ledger.updated_at = time.time()

                for f in step_res.facts:
                    if f and (not ledger.facts or ledger.facts[-1] != f):
                        ledger.facts.append(f)

                if step_res.ok:
                    ledger.error_streak = 0
                else:
                    ledger.error_streak += 1

                if step_res.waiting_external:
                    ledger.state = "awaiting_external"
                    ledger.result_summary = step_res.summary
                    self._emit(
                        "external_handoff",
                        task_id,
                        step_res.summary or f"Awaiting external_agent for {task_id}",
                        {"ledger": ledger.compact_summary()},
                    )
                    break

                if step_res.waiting_confirm:
                    creq = step_res.confirm_request or {"action": step_res.summary, "reason": "SafetyGate confirmation"}
                    c_res = self.request_confirmation(
                        task_id,
                        action=str(creq.get("action") or step_res.summary),
                        reason=str(creq.get("reason") or "Confirmation required"),
                        tab_id=str(creq.get("tab_id") or ""),
                    )
                    cid = str(c_res["confirmation"]["confirm_id"])
                    if not wait_for_confirm:
                        break
                    loop = asyncio.get_running_loop()
                    waiter: asyncio.Future[bool] = loop.create_future()
                    self._confirm_waiters[cid] = waiter
                else:
                    waiter = None
                    cid = ""

            if waiter is not None:
                try:
                    approved = await asyncio.wait_for(waiter, timeout=max(0.1, float(confirm_timeout_s)))
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    self._confirm_waiters.pop(cid, None)
                    break
                if not approved or ledger.state != "running":
                    break
                ledger.facts.append(f"confirm_approved:{cid}")
                continue

            async with task_lock:
                if ledger.state != "running":
                    break

                # Explicit handoff from an external adapter back to an internal track
                if step_res.handoff_track and step_res.handoff_track in TASK_TRACKS:
                    self.handoff_task(
                        task_id,
                        step_res.handoff_track,
                        reason=step_res.summary or f"Handoff to {step_res.handoff_track}",
                    )
                    continue

                # Advance planned phase if current phase finished
                planned_phase_switched = False
                if step_res.phase_done:
                    cur_phase = ledger.plan.active_phase()
                    if cur_phase is not None:
                        cur_phase.status = "done"
                    if ledger.plan.active_phase_index + 1 < len(ledger.plan.phases):
                        ledger.plan.active_phase_index += 1
                        next_phase = ledger.plan.active_phase()
                        if next_phase is not None:
                            next_phase.status = "active"
                            old_topo = ledger.active_topology
                            if next_phase.topology.track != old_topo.track or next_phase.topology.worker_count != old_topo.worker_count:
                                if TRACK_ORDER.get(next_phase.topology.track, 0) < TRACK_ORDER.get(old_topo.track, 0):
                                    keep = 0 if next_phase.topology.track == "reflex_live" else max(1, next_phase.topology.worker_count)
                                    self._release_task_leases(ledger, keep_count=keep)
                                ledger.active_topology = next_phase.topology
                                ledger.steps_since_last_transition = 0
                                ledger.last_transition_ts = time.time()
                                planned_phase_switched = True
                                rec = TransitionRecord(
                                    seq=len(ledger.transitions) + 1,
                                    timestamp=time.time(),
                                    trigger="phase_complete",
                                    action=(
                                        "demote"
                                        if TRACK_ORDER.get(next_phase.topology.track, 0) < TRACK_ORDER.get(old_topo.track, 0)
                                        else (
                                            "promote"
                                            if TRACK_ORDER.get(next_phase.topology.track, 0) > TRACK_ORDER.get(old_topo.track, 0)
                                            else "reconfigure_workers"
                                        )
                                    ),
                                    from_topology=old_topo.to_wire_dict(),
                                    to_topology=next_phase.topology.to_wire_dict(),
                                    reason=f"Planned phase transition to {next_phase.title}",
                                    confidence=1.0,
                                )
                                ledger.transitions.append(rec)
                                self._emit(
                                    "phase_changed",
                                    task_id,
                                    f"Advanced to phase '{next_phase.title}' on track={next_phase.topology.track}",
                                    {"phase": next_phase.to_wire_dict(), "transition": rec.to_wire_dict()},
                                )

                # Complete if task finished
                if step_res.done:
                    self.complete_task(task_id, summary=step_res.summary)
                    break

                # Realization-triggered review OR periodic heartbeat review (long/medium horizon)
                sig_to_review = step_res.signal
                if planned_phase_switched and sig_to_review is not None and sig_to_review.kind == "phase_complete":
                    sig_to_review = None
                if sig_to_review is None and not planned_phase_switched and self._heartbeat_due(ledger):
                    sig_to_review = RealizationSignal(
                        kind="heartbeat",
                        source="heartbeat",
                        summary=f"Periodic checkpoint at step {ledger.step_count}",
                        metrics={"step_count": ledger.step_count, "error_streak": ledger.error_streak},
                    )
                if sig_to_review is not None:
                    await self.handle_realization(task_id, sig_to_review)

        return {
            "ok": ledger.state == "completed",
            "done": ledger.state == "completed",
            "task_id": task_id,
            "state": ledger.state,
            "summary": ledger.result_summary,
            "ledger": ledger.to_wire_dict(),
        }

    # --- Real-time human voice utterance entry (Routes new tasks OR classifies running-task interrupts) ---

    async def handle_voice_utterance(
        self,
        utterance: str,
        *,
        forced_track: str = "auto",
        background: bool = True,
        max_steps: int = 16,
    ) -> dict[str, Any]:
        """Unified voice entry: classify interrupt when tasks are active, else route & dispatch via Decider."""
        text = str(utterance or "").strip()
        if not text:
            return {"ok": False, "error": "empty_utterance"}

        active = self.active_ledgers()
        if active:
            has_confirm = any(
                any(c.get("status") == "pending" for c in ld.pending_confirmations) or ld.state == "awaiting_confirm"
                for ld in active
            )
            decision: InterruptDecision = await self.orch.classify_interrupt(
                text,
                active_tasks=[ld.compact_summary() for ld in active],
                has_pending_confirm=has_confirm,
            )
            primary = active[0]
            resolved_ld = (
                self.ledgers.get(decision.target_task_id)
                if (decision.target_task_id and decision.target_task_id != "all")
                else None
            )
            target_ld = resolved_ld if (resolved_ld is not None and resolved_ld.state in _ACTIVE_STATES) else primary

            if decision.intent == "status_query":
                return {
                    "ok": True,
                    "handled_as": "status_query",
                    "interrupt": decision.to_wire_dict(),
                    "tasks": [ld.compact_summary() for ld in active],
                }

            if decision.intent == "confirm_reply":
                confirm_ld = (
                    target_ld
                    if (
                        any(c.get("status") == "pending" for c in target_ld.pending_confirmations)
                        or target_ld.state == "awaiting_confirm"
                    )
                    else next(
                        (
                            ld
                            for ld in active
                            if any(c.get("status") == "pending" for c in ld.pending_confirmations)
                            or ld.state == "awaiting_confirm"
                        ),
                        target_ld,
                    )
                )
                pending = next(
                    (c for c in confirm_ld.pending_confirmations if c.get("status") == "pending"),
                    None,
                )
                approved = bool(decision.confirm_approved)
                res = self.resolve_confirmation(
                    confirm_ld.task_id,
                    pending["confirm_id"] if pending else "",
                    approved,
                    note=text,
                )
                return {
                    "ok": True,
                    "handled_as": "confirm_reply",
                    "task_id": confirm_ld.task_id,
                    "interrupt": decision.to_wire_dict(),
                    "confirmation": res,
                }

            if decision.intent == "abort":
                if len(active) >= 2 and resolved_ld is not None and decision.target_task_id != "all":
                    self.abort_task(resolved_ld.task_id, reason=f"voice_abort:{text}")
                    aborted = [resolved_ld.task_id]
                else:
                    aborted = self.abort_all(reason=f"voice_abort:{text}")
                return {
                    "ok": True,
                    "handled_as": "abort",
                    "interrupt": decision.to_wire_dict(),
                    "aborted_task_ids": aborted,
                }

            if decision.intent == "steer":
                t_lock = self._get_task_lock(target_ld.task_id)
                async with t_lock:
                    steer_res = self.inject_steer(target_ld.task_id, text, source="voice")
                    steer_res["steer"]["reviewed"] = True
                    review = await self.handle_realization(
                        target_ld.task_id,
                        RealizationSignal(
                            kind="human_steer",
                            source="live",
                            summary=text,
                        ),
                    )
                return {
                    "ok": True,
                    "handled_as": "steer",
                    "task_id": target_ld.task_id,
                    "interrupt": decision.to_wire_dict(),
                    "review": review.to_wire_dict(),
                    "topology": target_ld.active_topology.to_wire_dict(),
                }

            if decision.intent == "parallel_new":
                dispatched = await self.dispatch_task(
                    text,
                    forced_track=forced_track,
                    background=background,
                    run_immediately=not background,
                    max_steps=max_steps,
                )
                return {
                    "ok": bool(dispatched.get("ok")),
                    "handled_as": "parallel_new",
                    "interrupt": decision.to_wire_dict(),
                    "dispatched": dispatched,
                }

            return {
                "ok": True,
                "handled_as": "chatter",
                "interrupt": decision.to_wire_dict(),
            }

        dispatched = await self.dispatch_task(
            text,
            forced_track=forced_track,
            background=background,
            run_immediately=not background,
            max_steps=max_steps,
        )
        return {
            "ok": bool(dispatched.get("ok")),
            "handled_as": "new_task",
            "dispatched": dispatched,
        }

    # --- Unified Peer / External Agent Control Verbs (shared with MCP `sky_task`) ---

    def claim_external_task(self, task_id: str, owner_id: str) -> dict[str, Any]:
        ledger = self.get_ledger(task_id)
        owner = str(owner_id or "").strip()
        if not owner:
            raise ValueError("owner_id is required to claim an external task")
        if ledger.external_owner and ledger.external_owner != owner and ledger.state == "running":
            return {
                "ok": False,
                "error": f"Task {task_id} is already claimed by {ledger.external_owner!r}",
                "task_id": task_id,
            }
        ledger.external_owner = owner
        ledger.state = "running"
        ledger.updated_at = time.time()
        return {
            "ok": True,
            "task_id": task_id,
            "external_owner": owner,
            "ledger": ledger.to_wire_dict(),
        }

    def update_plan(
        self,
        task_id: str,
        phases: Sequence[Mapping[str, Any]],
        *,
        created_by: str = "external_agent",
        rationale: str = "",
    ) -> dict[str, Any]:
        ledger = self.get_ledger(task_id)
        parsed: list[PlanPhase] = []
        for idx, raw in enumerate(phases):
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            topo_raw = item.get("topology")
            if isinstance(topo_raw, Mapping):
                topo = self.orch.build_topology_for_track(
                    str(topo_raw.get("track") or ledger.active_topology.track),
                    scale=str(topo_raw.get("scale") or ""),
                    worker_count=int(topo_raw.get("worker_count", 1) or 1),
                    needs_visual=bool(topo_raw.get("needs_visual", False)),
                )
                item["topology"] = topo.to_wire_dict()
            else:
                item["topology"] = ledger.active_topology.to_wire_dict()
            parsed.append(PlanPhase.from_wire_dict(item, index=idx))
        if not parsed:
            raise ValueError("At least one valid phase is required for update_plan")
        parsed[0].status = "active"
        old_topo = ledger.active_topology
        ledger.plan = ExecutionPlan(
            plan_rev=ledger.plan.plan_rev + 1,
            goal=ledger.goal,
            phases=parsed,
            active_phase_index=0,
            created_by=created_by,
            rationale=rationale or f"Plan updated by {created_by}",
        )
        ledger.active_topology = parsed[0].topology
        ledger.updated_at = time.time()
        if ledger.active_topology.to_wire_dict() != old_topo.to_wire_dict():
            rec = TransitionRecord(
                seq=len(ledger.transitions) + 1,
                timestamp=time.time(),
                trigger="phase_complete",
                action="replan_with_leader",
                from_topology=old_topo.to_wire_dict(),
                to_topology=ledger.active_topology.to_wire_dict(),
                reason=ledger.plan.rationale,
                confidence=1.0,
            )
            ledger.transitions.append(rec)
        self._emit(
            "phase_changed",
            task_id,
            f"Plan rev {ledger.plan.plan_rev} updated by {created_by}",
            {"plan": ledger.plan.to_wire_dict()},
        )
        return {"ok": True, "task_id": task_id, "plan": ledger.plan.to_wire_dict()}

    def inject_steer(self, task_id: str, text: str, *, source: str = "human") -> dict[str, Any]:
        ledger = self.get_ledger(task_id)
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("steer text must be non-empty")
        entry = {
            "steer_id": f"str_{uuid.uuid4().hex[:6]}",
            "text": clean,
            "source": source,
            "timestamp": round(time.time(), 3),
        }
        ledger.pending_steers.append(entry)
        ledger.constraints.append(f"steer:{clean}")
        ledger.updated_at = time.time()
        self._emit("steer_injected", task_id, clean, entry)
        return {"ok": True, "task_id": task_id, "steer": entry}

    def request_confirmation(
        self,
        task_id: str,
        action: str,
        reason: str,
        *,
        tab_id: str = "",
    ) -> dict[str, Any]:
        ledger = self.get_ledger(task_id)
        cid = f"cfm_{uuid.uuid4().hex[:6]}"
        entry = {
            "confirm_id": cid,
            "action": str(action or "").strip(),
            "reason": str(reason or "").strip(),
            "tab_id": str(tab_id or "").strip(),
            "status": "pending",
            "created_at": round(time.time(), 3),
        }
        ledger.pending_confirmations.append(entry)
        ledger.state = "awaiting_confirm"
        ledger.updated_at = time.time()
        self._emit(
            "confirm_requested",
            task_id,
            f"Confirmation requested for {entry['action']}: {entry['reason']}",
            entry,
        )
        return {"ok": True, "task_id": task_id, "confirmation": entry}

    def resolve_confirmation(
        self,
        task_id: str,
        confirm_id: str,
        approved: bool,
        *,
        note: str = "",
    ) -> dict[str, Any]:
        ledger = self.get_ledger(task_id)
        target: dict[str, Any] | None = None
        for item in ledger.pending_confirmations:
            if confirm_id and item.get("confirm_id") == confirm_id:
                target = item
                break
            if not confirm_id and item.get("status") == "pending":
                target = item
                break
        if target is not None:
            target["status"] = "approved" if approved else "denied"
            target["note"] = str(note or "")
            target["resolved_at"] = round(time.time(), 3)
            fut = self._confirm_waiters.pop(str(target.get("confirm_id", "")), None)
            if fut is not None and not fut.done():
                fut.set_result(bool(approved))
        if not any(c.get("status") == "pending" for c in ledger.pending_confirmations):
            if ledger.state == "awaiting_confirm":
                ledger.state = "running" if approved else "paused"
        ledger.updated_at = time.time()
        payload = {
            "confirm_id": target["confirm_id"] if target else confirm_id,
            "approved": bool(approved),
            "note": str(note or ""),
            "state": ledger.state,
        }
        self._emit(
            "confirm_resolved",
            task_id,
            f"Confirmation {'approved' if approved else 'denied'}",
            payload,
        )
        return {"ok": True, "task_id": task_id, **payload}

    def handoff_task(
        self,
        task_id: str,
        target_track: str,
        *,
        reason: str = "",
        facts: Sequence[str] = (),
        remaining_subtasks: Sequence[str] = (),
        worker_count: int | None = None,
    ) -> dict[str, Any]:
        """Explicitly promote/demote/handoff a task to another track preserving full TaskLedger state."""
        ledger = self.get_ledger(task_id)
        eff_target = str(target_track or "").strip().lower()
        if eff_target not in TASK_TRACKS:
            raise ValueError(f"Unsupported target_track {target_track!r}; expected one of {sorted(TASK_TRACKS)}")
        old_topo = ledger.active_topology
        new_topo = self.orch.build_topology_for_track(
            eff_target,
            worker_count=worker_count,
            needs_visual=old_topo.needs_visual,
        )
        for f in facts:
            clean_f = str(f).strip()
            if clean_f:
                ledger.facts.append(clean_f)
        phase = ledger.plan.active_phase()
        if phase is not None:
            phase.topology = new_topo
            if remaining_subtasks:
                phase.subtasks = [str(s).strip() for s in remaining_subtasks if str(s).strip()]

        old_ord = TRACK_ORDER.get(old_topo.track, 0)
        new_ord = TRACK_ORDER.get(eff_target, 0)
        if new_ord < old_ord:
            action = "demote"
            keep = 0 if eff_target == "reflex_live" else max(1, new_topo.worker_count)
            self._release_task_leases(ledger, keep_count=keep)
        elif eff_target == "external_agent":
            action = "handoff_external"
        elif new_ord > old_ord:
            action = "promote"
        else:
            action = "reconfigure_workers"

        ledger.active_topology = new_topo
        ledger.steps_since_last_transition = 0
        ledger.last_transition_ts = time.time()
        if eff_target == "external_agent":
            ledger.state = "awaiting_external"
        else:
            ledger.external_owner = ""
            if ledger.state == "awaiting_external":
                ledger.state = "running"
        ledger.updated_at = time.time()
        rec = TransitionRecord(
            seq=len(ledger.transitions) + 1,
            timestamp=time.time(),
            trigger="phase_complete",
            action=action,
            from_topology=old_topo.to_wire_dict(),
            to_topology=new_topo.to_wire_dict(),
            reason=reason or f"Explicit handoff {old_topo.track} -> {eff_target}",
            confidence=1.0,
        )
        ledger.transitions.append(rec)
        self._emit(
            "topology_changed",
            task_id,
            f"Handoff ({action}): {old_topo.track} -> {eff_target}",
            {"transition": rec.to_wire_dict()},
        )
        return {
            "ok": True,
            "task_id": task_id,
            "action": action,
            "transition_action": action,
            "topology": new_topo.to_wire_dict(),
            "ledger": ledger.to_wire_dict(),
        }

    def complete_task(
        self,
        task_id: str,
        *,
        summary: str = "",
        facts: Sequence[str] = (),
    ) -> dict[str, Any]:
        ledger = self.get_ledger(task_id)
        for f in facts:
            clean_f = str(f).strip()
            if clean_f:
                ledger.facts.append(clean_f)
        self._release_task_leases(ledger, keep_count=0)
        ledger.state = "completed"
        ledger.result_summary = str(summary or ledger.result_summary or "Task completed")
        ledger.updated_at = time.time()
        self._emit(
            "task_completed",
            task_id,
            ledger.result_summary,
            {"summary": ledger.result_summary, "facts_count": len(ledger.facts)},
        )
        return {
            "ok": True,
            "task_id": task_id,
            "state": ledger.state,
            "summary": ledger.result_summary,
            "ledger": ledger.to_wire_dict(),
        }

    def abort_task(self, task_id: str, *, reason: str = "aborted") -> dict[str, Any]:
        ledger = self.get_ledger(task_id)
        for item in ledger.pending_confirmations:
            cid = str(item.get("confirm_id") or "")
            fut = self._confirm_waiters.pop(cid, None)
            if fut is not None and not fut.done():
                fut.set_result(False)
        bg = self._bg_tasks.pop(task_id, None)
        if bg is not None and not bg.done():
            bg.cancel()
        self._release_task_leases(ledger, keep_count=0)
        ledger.state = "aborted"
        ledger.result_summary = str(reason or "aborted")
        ledger.updated_at = time.time()
        self._emit("task_aborted", task_id, ledger.result_summary, {"reason": ledger.result_summary})
        return {
            "ok": True,
            "task_id": task_id,
            "state": ledger.state,
            "reason": ledger.result_summary,
        }

    def abort_all(self, *, reason: str = "emergency_stop") -> list[str]:
        aborted: list[str] = []
        for ld in self.active_ledgers():
            self.abort_task(ld.task_id, reason=reason)
            aborted.append(ld.task_id)
        return aborted

    async def wait_all_background(self, *, timeout_s: float = 10.0) -> list[Any]:
        """Await all currently running background tasks up to `timeout_s`."""
        tasks = [t for t in list(self._bg_tasks.values()) if not t.done()]
        if not tasks:
            return []
        return list(
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=max(0.1, float(timeout_s)),
            )
        )


__all__ = [
    "TaskEventBus",
    "TaskSupervisor",
]

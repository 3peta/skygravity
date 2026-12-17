"""Unified 4-track execution engines (`reflex_live`, `solo_worker`, `leader_workers`, `external_agent`).

All four tracks operate on the exact same `TaskLedger`, `ExecutionPlan`, `TopologySpec`,
and `RealizationSignal` grammar so promotion, demotion, and external handoffs are lossless.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence, runtime_checkable

from skygravity.core.commands import CommandParseError, parse_command_batch
from skygravity.core.contracts import (
    ActionMode,
    ExecOutcome,
    ExecutionPlan,
    PlanPhase,
    RealizationSignal,
    TaskLedger,
    TopologySpec,
)


@dataclass(slots=True)
class TrackStepResult:
    """Normalized result returned by one bounded step of any ExecutionTrack."""

    ok: bool = True
    done: bool = False
    phase_done: bool = False
    waiting_confirm: bool = False
    waiting_external: bool = False
    summary: str = ""
    facts: list[str] = field(default_factory=list)
    outcomes: list[ExecOutcome] = field(default_factory=list)
    signal: RealizationSignal | None = None
    confirm_request: dict[str, Any] | None = None
    handoff_track: str = ""
    error: str = ""


@runtime_checkable
class ExecutionTrack(Protocol):
    """Unified execution track interface implemented by all 4 v0.3 tracks."""

    track_name: str

    async def step(
        self,
        ledger: TaskLedger,
        supervisor: Any,
        *,
        mode: str | None = None,
    ) -> TrackStepResult: ...


def _extract_realization_from_response(
    resp: Mapping[str, Any],
    source: str,
) -> RealizationSignal | None:
    """Convert optional structured realization hints from a model/adapter response into a RealizationSignal."""
    raw_sig = resp.get("realization")
    if isinstance(raw_sig, RealizationSignal):
        return raw_sig
    if isinstance(raw_sig, Mapping):
        kind = str(raw_sig.get("kind") or "heartbeat").strip().lower()
        return RealizationSignal(
            kind=kind,
            source=str(raw_sig.get("source") or source),
            summary=str(raw_sig.get("summary") or ""),
            metrics=dict(raw_sig.get("metrics") or {}) if isinstance(raw_sig.get("metrics"), Mapping) else {},
            suggested_direction=str(raw_sig.get("suggested_direction") or "").strip().lower(),
        )

    if resp.get("needs_external_tools"):
        return RealizationSignal(
            kind="external_tools_required",
            source=source,
            summary=str(resp.get("summary") or "External code/file/MCP tools required"),
            metrics={"needs_external_tools": True},
            suggested_direction="handoff_external",
        )
    if resp.get("needs_visual"):
        return RealizationSignal(
            kind="visual_required",
            source=source,
            summary=str(resp.get("summary") or "Visual/canvas grounding required"),
            metrics={"needs_visual": True},
            suggested_direction="promote",
        )
    discovered = int(resp.get("discovered_items", 0) or 0)
    if discovered >= 4:
        return RealizationSignal(
            kind="complexity_discovered",
            source=source,
            summary=str(resp.get("summary") or f"Discovered {discovered} candidate items"),
            metrics={"discovered_items": discovered},
            suggested_direction="promote",
        )
    if resp.get("simplified"):
        return RealizationSignal(
            kind="simplification_discovered",
            source=source,
            summary=str(resp.get("summary") or "Task scope simplified"),
            metrics={"remaining_subtasks": int(resp.get("remaining_subtasks", 1) or 1)},
            suggested_direction="demote",
        )
    return None


def _compose_worker_goal(ledger: TaskLedger, subtask: str = "") -> str:
    """Build a compact structured prompt context preserving constraints, steers, and accumulated facts."""
    phase = ledger.plan.active_phase()
    parts = [f"TaskGoal: {ledger.goal}"]
    if phase is not None and phase.goal and phase.goal != ledger.goal:
        parts.append(f"Phase({phase.phase_id}: {phase.title}): {phase.goal}")
    eff_subtask = subtask or (phase.subtasks[0] if (phase is not None and phase.subtasks) else "")
    if eff_subtask and eff_subtask != ledger.goal:
        parts.append(f"Subtask: {eff_subtask}")
    if ledger.constraints:
        parts.append(f"Constraints: {json.dumps(ledger.constraints[-6:], ensure_ascii=False)}")
    if ledger.facts:
        parts.append(f"KnownFacts: {json.dumps(ledger.facts[-8:], ensure_ascii=False)}")
    if ledger.pending_steers:
        steers = [str(s.get("text", "")) for s in ledger.pending_steers[-4:] if s.get("text")]
        if steers:
            parts.append(f"LatestUserSteers: {json.dumps(steers, ensure_ascii=False)}")
    return "\n".join(parts)


async def _call_model_step(
    client: Any,
    *,
    goal: str,
    observation: Any,
    recent_deltas: Sequence[Any],
    step_history: Sequence[str],
    tabs: Sequence[Mapping[str, Any]] = (),
    triage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Invoke a Leader or Worker client's `plan_step` tolerating both sync and async implementations."""
    kwargs: dict[str, Any] = {
        "goal": goal,
        "observation": observation,
        "recent_deltas": recent_deltas,
        "step_history": step_history,
    }
    try:
        sig = inspect.signature(client.plan_step)
        if "tabs" in sig.parameters:
            kwargs["tabs"] = tabs
        if "triage" in sig.parameters and triage is not None:
            kwargs["triage"] = triage
    except (TypeError, ValueError):
        pass
    res = client.plan_step(**kwargs)
    if inspect.isawaitable(res):
        res = await res
    return res if isinstance(res, dict) else {"error": "invalid_model_response", "done": False, "lines": []}


class ReflexLiveTrack:
    """Track 1 (`reflex_live`): <300ms direct Live/DSL execution with instant promotion on complexity/error."""

    track_name = "reflex_live"

    def __init__(
        self,
        reflex_handler: Callable[[TaskLedger, Any], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
    ) -> None:
        self._reflex_handler = reflex_handler

    async def step(
        self,
        ledger: TaskLedger,
        supervisor: Any,
        *,
        mode: str | None = None,
    ) -> TrackStepResult:
        orch = supervisor.orch
        eff_mode = mode if (mode and mode in ActionMode.ALL) else orch.mode

        if self._reflex_handler is not None:
            raw = self._reflex_handler(ledger, supervisor)
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, TrackStepResult):
                return raw
            if isinstance(raw, Mapping):
                sig = _extract_realization_from_response(raw, source="live")
                lines = [str(x).strip() for x in (raw.get("lines") or ()) if str(x).strip()]
                outcomes: list[ExecOutcome] = []
                if lines:
                    obs, _ = await orch.observe(include_frame=False)
                    outcomes = await orch.execute_lines(lines, scene_revision=obs.scene_revision, mode=eff_mode)
                failed = next((o for o in outcomes if not o.ok), None)
                if failed is not None:
                    if failed.status in {"awaiting_confirm", "denied"}:
                        return TrackStepResult(
                            ok=False,
                            waiting_confirm=True,
                            summary=failed.detail,
                            outcomes=outcomes,
                            confirm_request={
                                "action": failed.detail,
                                "reason": f"SafetyGate {failed.status}",
                                "tab_id": failed.tab_id,
                            },
                        )
                    return TrackStepResult(
                        ok=False,
                        summary=failed.detail,
                        outcomes=outcomes,
                        error=failed.detail,
                        signal=sig
                        or RealizationSignal(
                            kind="stalled_or_failed",
                            source="live",
                            summary=failed.detail,
                            suggested_direction="promote",
                        ),
                    )
                facts = [str(f) for f in (raw.get("facts") or ()) if str(f).strip()]
                return TrackStepResult(
                    ok=True,
                    done=bool(raw.get("done", not sig)),
                    summary=str(raw.get("summary") or "Reflex action completed"),
                    facts=facts,
                    outcomes=outcomes,
                    signal=sig,
                )

        # Direct DSL fast-path: if the goal itself is valid SkyGravity DSL, execute in <300ms
        goal_lines = [ln.strip() for ln in ledger.goal.splitlines() if ln.strip()]
        if goal_lines:
            try:
                parse_command_batch(goal_lines)
                obs, _ = await orch.observe(include_frame=False)
                outcomes = await orch.execute_lines(goal_lines, scene_revision=obs.scene_revision, mode=eff_mode)
                failed = next((o for o in outcomes if not o.ok), None)
                if failed is not None:
                    if failed.status in {"awaiting_confirm", "denied"}:
                        return TrackStepResult(
                            ok=False,
                            waiting_confirm=True,
                            summary=failed.detail,
                            outcomes=outcomes,
                            confirm_request={
                                "action": goal_lines[0],
                                "reason": failed.detail,
                                "tab_id": failed.tab_id,
                            },
                        )
                    return TrackStepResult(
                        ok=False,
                        summary=failed.detail,
                        outcomes=outcomes,
                        error=failed.detail,
                        signal=RealizationSignal(
                            kind="stalled_or_failed",
                            source="live",
                            summary=f"Reflex DSL failed: {failed.detail}",
                            suggested_direction="promote",
                        ),
                    )
                return TrackStepResult(
                    ok=True,
                    done=True,
                    summary=f"Executed {len(outcomes)} reflex command(s) directly.",
                    facts=[f"reflex:{o.detail or o.status}" for o in outcomes],
                    outcomes=outcomes,
                )
            except CommandParseError:
                pass

        # Natural-language reflex goal without direct DSL: try fast single-step worker if available, else promote
        worker = supervisor.get_worker_client()
        if worker is not None and getattr(worker, "protocol", "") != "offline":
            obs, _ = await orch.observe(include_frame=False)
            res = await _call_model_step(
                worker,
                goal=_compose_worker_goal(ledger),
                observation=obs,
                recent_deltas=list(orch.delta_history)[-3:],
                step_history=list(ledger.facts[-5:]),
            )
            sig = _extract_realization_from_response(res, source="live")
            if res.get("error"):
                return TrackStepResult(
                    ok=False,
                    summary=str(res.get("summary") or res.get("error")),
                    error=str(res.get("error")),
                    signal=sig
                    or RealizationSignal(
                        kind="complexity_discovered",
                        source="live",
                        summary=f"Reflex model error ({res.get('error')}); promote to solo_worker",
                        suggested_direction="promote",
                    ),
                )
            lines = [str(ln).strip() for ln in (res.get("lines") or ()) if str(ln).strip()]
            outcomes = (
                await orch.execute_lines(lines, scene_revision=obs.scene_revision, mode=eff_mode)
                if lines
                else []
            )
            failed = next((o for o in outcomes if not o.ok), None)
            if failed is not None:
                return TrackStepResult(
                    ok=False,
                    summary=failed.detail,
                    outcomes=outcomes,
                    error=failed.detail,
                    signal=RealizationSignal(
                        kind="stalled_or_failed",
                        source="live",
                        summary=failed.detail,
                        suggested_direction="promote",
                    ),
                )
            done = bool(res.get("done", bool(outcomes)))
            return TrackStepResult(
                ok=True,
                done=done,
                summary=str(res.get("summary") or "Reflex action completed"),
                facts=[str(f) for f in (res.get("facts") or ()) if str(f).strip()],
                outcomes=outcomes,
                signal=sig,
            )

        # No reflex handler and natural language cannot be parsed as raw DSL -> promote cleanly to solo_worker
        return TrackStepResult(
            ok=True,
            done=False,
            summary="Natural-language goal requires structured worker loop; promoting from reflex_live.",
            signal=RealizationSignal(
                kind="complexity_discovered",
                source="live",
                summary="Reflex track cannot directly execute unstructured goal without DSL/Live tool call",
                suggested_direction="promote",
            ),
        )


class SoloWorkerTrack:
    """Track 2 (`solo_worker`): Fast single Worker model loop (default: Gemini 4 Hydrogen / configurable)."""

    track_name = "solo_worker"

    async def step(
        self,
        ledger: TaskLedger,
        supervisor: Any,
        *,
        mode: str | None = None,
        tab_id: str | None = None,
        subtask: str = "",
    ) -> TrackStepResult:
        orch = supervisor.orch
        eff_mode = mode if (mode and mode in ActionMode.ALL) else orch.mode
        worker = supervisor.get_worker_client()
        if worker is None:
            return TrackStepResult(
                ok=False,
                error="worker_unavailable",
                summary="Worker model client is unavailable",
                signal=RealizationSignal(
                    kind="stalled_or_failed",
                    source="worker",
                    summary="Worker model unavailable",
                    suggested_direction="promote",
                ),
            )

        include_frame = bool(ledger.active_topology.needs_visual or ledger.step_count == 0)
        if tab_id:
            obs, _ = await orch.observe_tab(tab_id, include_frame=include_frame)
        else:
            obs, _ = await orch.observe(include_frame=include_frame)

        triage_hint = {
            "execution_mode": "single_tab",
            "recommended_agents": 1,
            "has_side_effects": False,
            "side_effect_policy": "serial_confirm_required",
            "needs_visual_check": bool(ledger.active_topology.needs_visual),
            "topology": ledger.active_topology.to_wire_dict(),
        }
        res = await _call_model_step(
            worker,
            goal=_compose_worker_goal(ledger, subtask=subtask),
            observation=obs,
            recent_deltas=list(orch.delta_history)[-5:],
            step_history=list(ledger.facts[-10:]),
            triage=triage_hint,
        )
        sig = _extract_realization_from_response(res, source="worker")
        summary = str(res.get("summary") or "")
        extra_facts = [str(f) for f in (res.get("facts") or ()) if str(f).strip()]
        if summary and not extra_facts:
            extra_facts.append(f"worker:{summary}")

        if res.get("error"):
            err = str(res.get("error"))
            return TrackStepResult(
                ok=False,
                summary=summary or err,
                facts=extra_facts,
                error=err,
                signal=sig
                or RealizationSignal(
                    kind="stalled_or_failed",
                    source="worker",
                    summary=f"Worker error: {err}",
                    suggested_direction="promote",
                ),
            )

        lines = [str(ln).strip() for ln in (res.get("lines") or ()) if str(ln).strip()]
        outcomes: list[ExecOutcome] = []
        if lines:
            if tab_id:
                owner_id = ledger.leased_tabs.get(tab_id)
                outcomes = await orch.execute_tab_lines(
                    tab_id,
                    lines,
                    scene_revision=obs.scene_revision,
                    mode=eff_mode,
                    owner_id=owner_id,
                )
            else:
                outcomes = await orch.execute_lines(
                    lines,
                    scene_revision=obs.scene_revision,
                    mode=eff_mode,
                )

        failed = next((o for o in outcomes if not o.ok), None)
        if failed is not None:
            if failed.status in {"awaiting_confirm", "denied"}:
                return TrackStepResult(
                    ok=False,
                    waiting_confirm=True,
                    summary=failed.detail or summary,
                    facts=extra_facts,
                    outcomes=outcomes,
                    confirm_request={
                        "action": lines[0] if lines else failed.detail,
                        "reason": failed.detail or f"SafetyGate {failed.status}",
                        "tab_id": tab_id or failed.tab_id,
                    },
                    signal=RealizationSignal(
                        kind="safety_gate",
                        source="safety_gate",
                        summary=failed.detail or "Action requires user confirmation",
                        suggested_direction="ask_user",
                    ),
                )
            return TrackStepResult(
                ok=False,
                summary=failed.detail or summary,
                facts=extra_facts,
                outcomes=outcomes,
                error=failed.detail or failed.status,
                signal=sig
                or RealizationSignal(
                    kind="stalled_or_failed",
                    source="worker",
                    summary=f"Worker action failed ({failed.status}): {failed.detail}",
                    suggested_direction="promote",
                ),
            )

        done_flag = bool(res.get("done", False))
        phase_done = bool(res.get("phase_done", False))
        return TrackStepResult(
            ok=True,
            done=done_flag and not phase_done,
            phase_done=phase_done,
            summary=summary or "Worker step completed",
            facts=extra_facts,
            outcomes=outcomes,
            signal=sig,
        )


class LeaderWorkersTrack:
    """Track 3 (`leader_workers`): Strong Leader plans/revises per-phase TopologySpec + parallel Worker fan-out."""

    track_name = "leader_workers"

    def __init__(self) -> None:
        self._solo = SoloWorkerTrack()

    async def plan_or_replan_with_leader(
        self,
        ledger: TaskLedger,
        supervisor: Any,
        *,
        reason: str = "",
    ) -> ExecutionPlan:
        """Invoke Leader model (default: Gemini 4 Neon, with fallback to planner) to build/revise multi-phase plan."""
        orch = supervisor.orch
        leader = supervisor.get_leader_client()
        used_fallback = False

        raw_plan: dict[str, Any] | None = None
        if leader is not None and callable(getattr(leader, "plan_phases", None)):
            try:
                call = leader.plan_phases(ledger=ledger, reason=reason)
                raw = await call if inspect.isawaitable(call) else call
                if isinstance(raw, Mapping) and not raw.get("error"):
                    raw_plan = dict(raw)
                elif isinstance(raw, Mapping) and raw.get("error"):
                    raw_plan = await self._try_fallback_plan_phases(ledger, supervisor, reason, str(raw.get("error")))
                    used_fallback = raw_plan is not None
            except Exception as exc:
                raw_plan = await self._try_fallback_plan_phases(ledger, supervisor, reason, str(exc))
                used_fallback = raw_plan is not None
        elif leader is not None and getattr(leader, "protocol", "") != "offline":
            obs, _ = await orch.observe(include_frame=False)
            prompt = (
                f"{_compose_worker_goal(ledger)}\n"
                f"ReplanReason: {reason or 'initial_leader_plan'}\n"
                "You are the Leader model. Decompose the goal into phases with explicit per-phase topology "
                "(track: solo_worker|leader_workers|reflex_live|external_agent, worker_count, subtasks)."
            )
            res = await _call_model_step(
                leader,
                goal=prompt,
                observation=obs,
                recent_deltas=list(orch.delta_history)[-5:],
                step_history=list(ledger.facts[-10:]),
            )
            if isinstance(res, Mapping) and res.get("error"):
                fb = supervisor.get_fallback_leader_client()
                if fb is not None and fb is not leader and getattr(fb, "protocol", "") != "offline":
                    fb_res = await _call_model_step(
                        fb,
                        goal=prompt,
                        observation=obs,
                        recent_deltas=list(orch.delta_history)[-5:],
                        step_history=list(ledger.facts[-10:]),
                    )
                    if isinstance(fb_res, Mapping) and not fb_res.get("error"):
                        res = fb_res
                        used_fallback = True
            if isinstance(res, Mapping) and not res.get("error"):
                raw_plan = dict(res)

        next_rev = ledger.plan.plan_rev + 1
        phases: list[PlanPhase] = []

        if raw_plan and isinstance(raw_plan.get("phases"), list) and raw_plan["phases"]:
            for idx, item in enumerate(raw_plan["phases"]):
                if not isinstance(item, Mapping):
                    continue
                item_dict = dict(item)
                topo_in = item_dict.get("topology")
                if isinstance(topo_in, Mapping):
                    base_topo = orch.build_topology_for_track(
                        str(topo_in.get("track") or ledger.active_topology.track),
                        scale=str(topo_in.get("scale") or ""),
                        worker_count=int(topo_in.get("worker_count", ledger.active_topology.worker_count) or 1),
                        needs_visual=bool(topo_in.get("needs_visual", ledger.active_topology.needs_visual)),
                    )
                    if topo_in.get("leader_model"):
                        base_topo.leader_model = str(topo_in["leader_model"])
                    if topo_in.get("worker_model"):
                        base_topo.worker_model = str(topo_in["worker_model"])
                    item_dict["topology"] = base_topo.to_wire_dict()
                else:
                    sub_cnt = len(item_dict.get("subtasks") or ())
                    ph_track = "leader_workers" if sub_cnt >= 2 else "solo_worker"
                    item_dict["topology"] = orch.build_topology_for_track(
                        ph_track,
                        worker_count=max(2, sub_cnt) if ph_track == "leader_workers" else 1,
                        needs_visual=bool(ledger.active_topology.needs_visual),
                    ).to_wire_dict()
                phases.append(PlanPhase.from_wire_dict(item_dict, index=idx))

        if not phases:
            # Structured deterministic synthesis preserving existing subtasks/URLs across gather + wrap-up phases
            cur_phase = ledger.plan.active_phase()
            subtasks = list(cur_phase.subtasks) if (cur_phase and cur_phase.subtasks) else []
            urls = list(cur_phase.urls) if (cur_phase and cur_phase.urls) else []
            if not subtasks and urls:
                subtasks = [f"Process {u}" for u in urls]
            if len(subtasks) >= 2:
                gather_topo = orch.build_topology_for_track(
                    "leader_workers",
                    scale="long_horizon",
                    worker_count=min(len(subtasks), max(2, ledger.active_topology.worker_count)),
                    needs_visual=ledger.active_topology.needs_visual,
                )
                synth_topo = orch.build_topology_for_track(
                    "solo_worker",
                    scale="medium_structured",
                    worker_count=1,
                    needs_visual=ledger.active_topology.needs_visual,
                )
                phases = [
                    PlanPhase(
                        phase_id=f"p{next_rev}_1",
                        title="Parallel Worker Execution",
                        goal=ledger.goal,
                        topology=gather_topo,
                        subtasks=subtasks,
                        urls=urls,
                        status="active",
                        exit_criteria="All parallel worker subtasks completed",
                    ),
                    PlanPhase(
                        phase_id=f"p{next_rev}_2",
                        title="Convergent Wrap-Up",
                        goal=f"Synthesize and finalize: {ledger.goal}",
                        topology=synth_topo,
                        subtasks=[f"Finalize {ledger.goal}"],
                        status="pending",
                        exit_criteria="Final verification completed",
                    ),
                ]
            else:
                single_topo = orch.build_topology_for_track(
                    ledger.active_topology.track,
                    scale=ledger.active_topology.scale,
                    worker_count=max(1, ledger.active_topology.worker_count),
                    needs_visual=ledger.active_topology.needs_visual,
                )
                phases = [
                    PlanPhase(
                        phase_id=f"p{next_rev}_1",
                        title="Leader-Guided Execution",
                        goal=ledger.goal,
                        topology=single_topo,
                        subtasks=subtasks or [ledger.goal],
                        urls=urls,
                        status="active",
                        exit_criteria="Goal verified",
                    )
                ]

        if phases:
            phases[0].status = "active"
        if used_fallback:
            ledger.facts.append("leader_fallback:used_fallback_planner_model")

        return ExecutionPlan(
            plan_rev=next_rev,
            goal=ledger.goal,
            phases=phases,
            active_phase_index=0,
            created_by="leader_model",
            rationale=(
                str(raw_plan.get("rationale") or raw_plan.get("summary") or reason or "Leader plan")
                if raw_plan
                else (reason or "Leader structured plan")
            ),
        )

    async def _try_fallback_plan_phases(
        self,
        ledger: TaskLedger,
        supervisor: Any,
        reason: str,
        primary_error: str,
    ) -> dict[str, Any] | None:
        fb = supervisor.get_fallback_leader_client()
        if fb is None or not callable(getattr(fb, "plan_phases", None)):
            return None
        try:
            call = fb.plan_phases(ledger=ledger, reason=f"{reason} (fallback after {primary_error})")
            raw = await call if inspect.isawaitable(call) else call
            if isinstance(raw, Mapping) and not raw.get("error"):
                return dict(raw)
        except Exception:
            return None
        return None

    async def step(
        self,
        ledger: TaskLedger,
        supervisor: Any,
        *,
        mode: str | None = None,
    ) -> TrackStepResult:
        orch = supervisor.orch
        # Ensure Leader has produced a structured plan at least once when running on leader_workers
        if ledger.plan.created_by != "leader_model":
            ledger.plan = await self.plan_or_replan_with_leader(
                ledger, supervisor, reason="initial_leader_decomposition"
            )
            active_p = ledger.plan.active_phase()
            if active_p is not None:
                ledger.active_topology = active_p.topology

        phase = ledger.plan.active_phase()
        if phase is None:
            return TrackStepResult(ok=True, done=True, summary="All planned phases completed.")

        subtasks = list(phase.subtasks)
        urls = list(phase.urls)
        worker_cap = max(1, int(ledger.active_topology.worker_count or 1))

        # Parallel fan-out when 2+ independent subtasks exist in the active phase
        if len(subtasks) >= 2 and worker_cap >= 2:
            batch = subtasks[:worker_cap]
            remaining_after = subtasks[worker_cap:]
            batch_urls = urls[: len(batch)]

            leased: list[tuple[str, str]] = []  # (tab_id, owner_id)
            cdp_avail = getattr(orch.driver, "_cdp", None)
            has_cdp = bool(cdp_avail is not None and getattr(cdp_avail, "enabled", False))

            async def _run_subtask(idx: int, sub: str, url: str) -> TrackStepResult:
                tid: str | None = None
                owner_id = f"task:{ledger.task_id}:w{idx}"
                if has_cdp and url:
                    try:
                        opened = await orch.open_tab(
                            url,
                            background=True,
                            owner_id=owner_id,
                            ephemeral=True,
                        )
                        if opened.get("ok") and opened.get("tab_id"):
                            tid = str(opened["tab_id"])
                            leased.append((tid, owner_id))
                            ledger.leased_tabs[tid] = owner_id
                    except Exception:
                        tid = None
                return await self._solo.step(ledger, supervisor, mode=mode, tab_id=tid, subtask=sub)

            coros = [
                _run_subtask(i, sub, batch_urls[i] if i < len(batch_urls) else "")
                for i, sub in enumerate(batch)
            ]
            results: list[TrackStepResult] = list(await asyncio.gather(*coros))

            all_facts: list[str] = []
            all_outcomes: list[ExecOutcome] = []
            confirm_req: dict[str, Any] | None = None
            first_sig: RealizationSignal | None = None
            errors: list[str] = []

            for sub, res in zip(batch, results):
                all_facts.extend(res.facts)
                all_outcomes.extend(res.outcomes)
                if res.waiting_confirm and confirm_req is None:
                    confirm_req = res.confirm_request
                if res.signal is not None and first_sig is None:
                    first_sig = res.signal
                if not res.ok and not res.waiting_confirm:
                    errors.append(res.error or res.summary or f"subtask_failed:{sub}")

            phase.subtasks = remaining_after
            if batch_urls:
                phase.urls = urls[len(batch_urls) :]

            if confirm_req is not None:
                return TrackStepResult(
                    ok=False,
                    waiting_confirm=True,
                    summary="Parallel worker hit safety confirmation gate.",
                    facts=all_facts,
                    outcomes=all_outcomes,
                    confirm_request=confirm_req,
                    signal=RealizationSignal(
                        kind="safety_gate",
                        source="safety_gate",
                        summary=str(confirm_req.get("reason") or "Parallel worker confirmation needed"),
                        suggested_direction="ask_user",
                    ),
                )

            if errors:
                return TrackStepResult(
                    ok=False,
                    summary="; ".join(errors[:3]),
                    facts=all_facts,
                    outcomes=all_outcomes,
                    error="; ".join(errors[:3]),
                    signal=first_sig
                    or RealizationSignal(
                        kind="stalled_or_failed",
                        source="worker",
                        summary=f"Parallel worker errors: {errors[0]}",
                        suggested_direction="replan",
                    ),
                )

            if not phase.subtasks:
                phase.status = "done"
                next_idx = ledger.plan.active_phase_index + 1
                has_next = next_idx < len(ledger.plan.phases)
                next_rem = len(ledger.plan.phases[next_idx].subtasks) if has_next else 0
                return TrackStepResult(
                    ok=True,
                    done=not has_next,
                    phase_done=has_next,
                    summary=f"Completed {len(batch)} parallel worker subtask(s) in {phase.title}.",
                    facts=all_facts,
                    outcomes=all_outcomes,
                    signal=first_sig
                    or (
                        RealizationSignal(
                            kind="phase_complete",
                            source="leader",
                            summary=f"Phase '{phase.title}' finished; next phase has {next_rem} subtask(s).",
                            metrics={"remaining_subtasks": next_rem},
                            suggested_direction="demote" if next_rem <= 1 else "",
                        )
                        if has_next
                        else None
                    ),
                )

            return TrackStepResult(
                ok=True,
                done=False,
                summary=f"Completed {len(batch)} parallel subtask(s); {len(phase.subtasks)} remaining.",
                facts=all_facts,
                outcomes=all_outcomes,
                signal=first_sig,
            )

        # Single subtask / convergent synthesis step inside leader_workers
        target_sub = subtasks[0] if subtasks else phase.goal
        res = await self._solo.step(ledger, supervisor, mode=mode, subtask=target_sub)
        if res.ok and subtasks:
            phase.subtasks = subtasks[1:]
        if res.ok and (res.done or not phase.subtasks):
            phase.status = "done"
            next_idx = ledger.plan.active_phase_index + 1
            has_next = next_idx < len(ledger.plan.phases)
            return TrackStepResult(
                ok=True,
                done=not has_next,
                phase_done=has_next,
                summary=res.summary,
                facts=res.facts,
                outcomes=res.outcomes,
                signal=res.signal
                or (
                    RealizationSignal(
                        kind="phase_complete",
                        source="leader",
                        summary=f"Phase '{phase.title}' completed.",
                        metrics={"remaining_subtasks": len(ledger.plan.phases[next_idx].subtasks)},
                    )
                    if has_next
                    else None
                ),
            )
        return res


class ExternalAgentTrack:
    """Track 4 (`external_agent`): Unified peer grammar for MCP clients (Antigravity/Claude Code) or adapters."""

    track_name = "external_agent"

    def __init__(
        self,
        adapter: Callable[[TaskLedger, Any], Awaitable[dict[str, Any]] | dict[str, Any]] | None = None,
    ) -> None:
        self._adapter = adapter

    async def step(
        self,
        ledger: TaskLedger,
        supervisor: Any,
        *,
        mode: str | None = None,
    ) -> TrackStepResult:
        _ = mode
        if self._adapter is not None:
            raw = self._adapter(ledger, supervisor)
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, TrackStepResult):
                return raw
            if isinstance(raw, Mapping):
                sig = _extract_realization_from_response(raw, source="external_agent")
                facts = [str(f) for f in (raw.get("facts") or ()) if str(f).strip()]
                handoff = str(raw.get("handoff_track") or "").strip().lower()
                if raw.get("waiting_confirm") or raw.get("confirm_request"):
                    creq = raw.get("confirm_request")
                    return TrackStepResult(
                        ok=False,
                        waiting_confirm=True,
                        summary=str(raw.get("summary") or "External agent requested user confirmation"),
                        facts=facts,
                        confirm_request=dict(creq) if isinstance(creq, Mapping) else {"action": str(raw.get("summary") or "confirm")},
                        signal=RealizationSignal(
                            kind="safety_gate",
                            source="external_agent",
                            summary=str(raw.get("summary") or "External confirmation required"),
                            suggested_direction="ask_user",
                        ),
                    )
                if handoff:
                    return TrackStepResult(
                        ok=True,
                        done=False,
                        summary=str(raw.get("summary") or f"External agent handing off to {handoff}"),
                        facts=facts,
                        handoff_track=handoff,
                        signal=sig
                        or RealizationSignal(
                            kind="simplification_discovered",
                            source="external_agent",
                            summary=str(raw.get("summary") or f"Hand off back to {handoff}"),
                            suggested_direction="demote",
                        ),
                    )
                if raw.get("error"):
                    return TrackStepResult(
                        ok=False,
                        summary=str(raw.get("summary") or raw.get("error")),
                        facts=facts,
                        error=str(raw.get("error")),
                        signal=sig,
                    )
                return TrackStepResult(
                    ok=True,
                    done=bool(raw.get("done", False)),
                    waiting_external=bool(raw.get("waiting_external", False)),
                    summary=str(raw.get("summary") or "External agent step completed"),
                    facts=facts,
                    signal=sig,
                )

        # No in-process adapter -> suspend in awaiting_external so MCP `sky_task` external peer can claim & drive
        return TrackStepResult(
            ok=True,
            done=False,
            waiting_external=True,
            summary=f"Task {ledger.task_id} queued for external_agent via MCP sky_task.",
        )


__all__ = [
    "ExecutionTrack",
    "ExternalAgentTrack",
    "LeaderWorkersTrack",
    "ReflexLiveTrack",
    "SoloWorkerTrack",
    "TrackStepResult",
]

"""Working-agent decision queries, 0ms intuition assessment, task triage, and decider verification mixin."""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from typing import Any, Mapping, Sequence

from skygravity.core.contracts import (
    EXECUTION_MODES,
    Command,
    DecisionAnswer,
    DecisionQuestion,
    Frame,
    IntuitionAssessment,
    SceneDelta,
    SceneNode,
    TaskTriage,
    VerifyVerdict,
)
from skygravity.perception.page_profiles import sanitize_page_url
from skygravity.providers.decider import assess_plan_intuition


class _OrchestratorDecisionMixin:
    """Decision-model integration for autonomous triage, questions, and post-action verification."""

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



__all__ = [
    "_OrchestratorDecisionMixin",
]

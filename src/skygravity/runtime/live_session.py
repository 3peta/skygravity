"""Gemini Live voice/duplex event handling and speculative utterance execution mixin."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from typing import Any, Sequence

from skygravity.core.commands import CommandParseError, parse_command_batch
from skygravity.core.contracts import (
    ActionEnvelope,
    ActionMode,
    ExecOutcome,
    LiveEvent,
    SessionState,
)


class _OrchestratorLiveMixin:
    """Real-time Live/Duplex voice event bridge (tool calls, barge-in interrupts, speculative buffering)."""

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
            outcomes: list[ExecOutcome] = []
            if ev.final:
                ready = self.utterance_buffer.flush_ready()
                if ready:
                    outcomes = await self._run_buffered_commands(ready)
                # Real-time interrupt routing when supervised background tasks are active
                sup = getattr(self, "supervisor", None)
                if sup is not None and sup.active_ledgers() and str(ev.text or "").strip():
                    int_res = await sup.handle_voice_utterance(str(ev.text), background=True)
                    outcomes.append(
                        ExecOutcome(
                            ok=bool(int_res.get("ok", True)),
                            command_id=f"voice_{uuid.uuid4().hex[:8]}",
                            status="ok",
                            detail=f"voice_interrupt:{int_res.get('handled_as', 'chatter')}",
                            tier_used="tier0_bypass",
                            new_scene_revision=self.scene_graph.rev,
                        )
                    )
            return outcomes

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
                task_desc = str(args.get("task", "") or "").strip()
                forced_track = str(args.get("track") or "auto").strip().lower()
                raw_urls = args.get("urls")
                urls = [str(u) for u in raw_urls] if isinstance(raw_urls, list) else []
                raw_subtasks = args.get("subtasks")
                subtasks = [str(s) for s in raw_subtasks] if isinstance(raw_subtasks, list) else []
                sup = getattr(self, "supervisor", None)
                if sup is not None and task_desc:
                    dispatched = await sup.dispatch_task(
                        task_desc,
                        forced_track=forced_track,
                        urls=urls,
                        subtasks=subtasks,
                        background=bool(args.get("background", True)),
                        run_immediately=bool(args.get("run_immediately", False)),
                    )
                    tid = str(dispatched.get("task_id") or "")
                    route_info = dispatched.get("route") if isinstance(dispatched.get("route"), dict) else {}
                    outcome = ExecOutcome(
                        ok=bool(dispatched.get("ok", True)),
                        command_id=call_id or f"del_{uuid.uuid4().hex[:8]}",
                        status="ok" if dispatched.get("ok", True) else "error",
                        detail=f"delegated:{task_desc} (task_id={tid}, track={route_info.get('track', '')})",
                        tier_used="tier0_bypass",
                        new_scene_revision=self.scene_graph.rev,
                    )
                    await self._send_live_tool_response(
                        call_id,
                        name,
                        {
                            "accepted": bool(dispatched.get("ok", True)),
                            "task_id": tid,
                            "state": dispatched.get("state", ""),
                            "route": route_info,
                        },
                    )
                    return [outcome]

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


__all__ = [
    "_OrchestratorLiveMixin",
]

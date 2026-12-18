"""Full-duplex Gemini Live session runner (mic + speaker + barge-in + 4Hz SceneDelta + goAway rotation)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable

from skygravity.core.contracts import LiveEvent, SessionState
from skygravity.providers.gemini_live import GeminiLiveClient, LocalVADGate
from skygravity.runtime.audio_io import AudioBackend, parse_pcm_sample_rate
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


@dataclass(slots=True)
class LiveRunnerConfig:
    """Runtime tuning knobs for LiveSessionRunner."""

    delta_hz: float = 4.0
    half_duplex: bool = False
    barge_in_rms_multiplier: float = 1.8
    push_to_talk: bool = False
    send_initial_frame: bool = True
    initial_prompt: str = "Session started. Observe UI Scene Graph and assist the user."


class LiveSessionRunner:
    """Coordinates full-duplex AudioBackend, GeminiLiveClient, and SkyGravityOrchestrator."""

    def __init__(
        self,
        orch: SkyGravityOrchestrator,
        client: GeminiLiveClient,
        audio: AudioBackend,
        cfg: LiveRunnerConfig | None = None,
        on_event: Callable[[LiveEvent], Any] | None = None,
    ) -> None:
        self.orch = orch
        self.client = client
        self.audio = audio
        self.cfg = cfg or LiveRunnerConfig()
        self.on_event = on_event

    async def _emit_event(self, ev: LiveEvent) -> None:
        if self.on_event is None:
            return
        res = self.on_event(ev)
        if inspect.isawaitable(res):
            await res

    async def run(self, stop_event: asyncio.Event | None = None) -> dict[str, Any]:
        """Run full-duplex live session until stop_event, transport close, or TERMINATED."""
        telemetry: dict[str, Any] = {
            "deltas_sent": 0,
            "canvas_crops_sent": 0,
            "audio_in_sent": 0,
            "audio_out_chunks": 0,
            "barge_ins": 0,
            "rotations": 0,
            "supervisor_events": 0,
        }
        if stop_event is not None and stop_event.is_set():
            return telemetry
        internal_stop = asyncio.Event()

        self.orch.live_client = self.client
        if self.cfg.push_to_talk:
            self.client.vad.push_to_talk_active = True

        await self.audio.start()
        try:
            if not self.client.connected:
                await self.client.connect()

            obs, _ = await self.orch.observe(include_frame=self.cfg.send_initial_frame)
            initial_scene_json = json.dumps(
                {
                    "rev": obs.scene_revision,
                    "app": obs.app_name,
                    "window": obs.window_title,
                    "focused": obs.focused_id,
                    "nodes": obs.nodes,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            await self.client.send_text_command(
                self.cfg.initial_prompt,
                scene_json=initial_scene_json,
                frame=obs.frame if self.cfg.send_initial_frame else None,
            )

            async def _watch_stop() -> None:
                if stop_event is None:
                    return
                await stop_event.wait()
                internal_stop.set()

            async def _mic_pump() -> None:
                while not internal_stop.is_set() and self.orch.state != SessionState.TERMINATED:
                    chunk = await self.audio.read_mic_chunk()
                    if chunk is None:
                        return
                    if internal_stop.is_set() or self.orch.state == SessionState.TERMINATED:
                        return
                    if self.orch.state == SessionState.PAUSED:
                        continue
                    if not self.client.connected:
                        await asyncio.sleep(0.01)
                        continue

                    if self.audio.is_playing:
                        if self.cfg.half_duplex:
                            self.client.audio_chunks_skipped_vad += 1
                            continue
                        if not self.client.vad.push_to_talk_active:
                            rms = LocalVADGate.compute_rms(chunk)
                            req = self.client.vad.rms_threshold * float(self.cfg.barge_in_rms_multiplier)
                            if rms < req:
                                self.client.audio_chunks_skipped_vad += 1
                                continue

                    try:
                        sent = await self.client.send_audio(chunk, sample_rate=self.audio.input_rate)
                    except (RuntimeError, ConnectionError):
                        if internal_stop.is_set():
                            return
                        await asyncio.sleep(0.01)
                        continue
                    if sent:
                        telemetry["audio_in_sent"] += 1

            async def _scene_pump() -> None:
                interval = 1.0 / max(0.1, float(self.cfg.delta_hz))
                while not internal_stop.is_set() and self.orch.state != SessionState.TERMINATED:
                    try:
                        await asyncio.wait_for(internal_stop.wait(), timeout=interval)
                        return
                    except asyncio.TimeoutError:
                        pass

                    interrupt = self.orch.check_interrupts()
                    if interrupt == "terminated" or self.orch.state == SessionState.TERMINATED:
                        await self.audio.clear_playback()
                        internal_stop.set()
                        return
                    if interrupt == "paused" or self.orch.state == SessionState.PAUSED:
                        await self.audio.clear_playback()
                        continue

                    _, delta = await self.orch.observe(include_frame=True)
                    if not delta.is_empty() and self.client.connected:
                        try:
                            if await self.client.send_scene_delta(delta):
                                telemetry["deltas_sent"] += 1
                        except (RuntimeError, ConnectionError):
                            if internal_stop.is_set():
                                return

                    if (
                        delta.transition == "canvas_updated"
                        and self.orch.last_canvas_crop is not None
                        and self.client.connected
                    ):
                        try:
                            if await self.client.send_frame(self.orch.last_canvas_crop):
                                telemetry["canvas_crops_sent"] += 1
                        except (RuntimeError, ConnectionError):
                            if internal_stop.is_set():
                                return

            async def _supervisor_pump() -> None:
                sup = getattr(self.orch, "supervisor", None)
                if sup is None:
                    return
                queue = sup.events.subscribe()
                notify_kinds = {
                    "topology_changed",
                    "confirm_requested",
                    "external_handoff",
                    "task_completed",
                    "task_failed",
                    "task_aborted",
                }
                try:
                    while not internal_stop.is_set() and self.orch.state != SessionState.TERMINATED:
                        try:
                            ev = await asyncio.wait_for(queue.get(), timeout=0.25)
                        except asyncio.TimeoutError:
                            continue
                        telemetry["supervisor_events"] += 1
                        if ev.kind not in notify_kinds or not self.client.connected:
                            continue
                        notice = (
                            f"[TaskUpdate kind={ev.kind} task_id={ev.task_id}] {ev.message}"
                        )
                        try:
                            await self.client.send_text_command(notice)
                        except (RuntimeError, ConnectionError):
                            if internal_stop.is_set():
                                return
                finally:
                    sup.events.unsubscribe(queue)

            async def _event_pump() -> None:
                try:
                    while not internal_stop.is_set() and self.orch.state != SessionState.TERMINATED:
                        if not self.client.connected:
                            break
                        rotated = False
                        async for ev in self.client.events():
                            if internal_stop.is_set() or self.orch.state == SessionState.TERMINATED:
                                break
                            if ev.kind == "go_away":
                                await self.orch.handle_live_event(ev)
                                telemetry["rotations"] += 1
                                await self._emit_event(ev)
                                if self.client.connected:
                                    rotated = True
                                break
                            if ev.kind == "audio_out":
                                mime = str(ev.meta.get("mimeType", "") or "")
                                rate = parse_pcm_sample_rate(mime, default=24000)
                                await self.audio.write_speaker_chunk(ev.audio, sample_rate=rate)
                                telemetry["audio_out_chunks"] += 1
                                await self._emit_event(ev)
                                continue
                            if ev.kind == "interrupted":
                                await self.audio.clear_playback()
                                telemetry["barge_ins"] += 1
                                await self.orch.handle_live_event(ev)
                                await self._emit_event(ev)
                                continue
                            if ev.kind == "closed":
                                await self.orch.handle_live_event(ev)
                                await self._emit_event(ev)
                                break

                            await self.orch.handle_live_event(ev)
                            await self._emit_event(ev)

                        if rotated and self.client.connected:
                            continue
                        if not self.client.connected or not rotated:
                            break
                finally:
                    internal_stop.set()

            tasks: list[asyncio.Task[Any]] = [
                asyncio.create_task(_mic_pump(), name="skygravity_mic_pump"),
                asyncio.create_task(_scene_pump(), name="skygravity_scene_pump"),
                asyncio.create_task(_supervisor_pump(), name="skygravity_supervisor_pump"),
                asyncio.create_task(_event_pump(), name="skygravity_event_pump"),
            ]
            if stop_event is not None:
                tasks.append(asyncio.create_task(_watch_stop(), name="skygravity_stop_watch"))

            def _stop_on_pump_error(task: asyncio.Task[Any]) -> None:
                if not task.cancelled() and task.exception() is not None:
                    internal_stop.set()

            for task in tasks:
                task.add_done_callback(_stop_on_pump_error)
            try:
                await internal_stop.wait()
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                # Surface unexpected non-cancellation errors from event/scene pumps
                for res in results:
                    if isinstance(res, Exception) and not isinstance(res, (asyncio.CancelledError, ConnectionError)):
                        raise res
        finally:
            with contextlib.suppress(Exception):
                await self.audio.stop()
            with contextlib.suppress(Exception):
                await self.client.close()

        return telemetry


__all__ = [
    "LiveRunnerConfig",
    "LiveSessionRunner",
]

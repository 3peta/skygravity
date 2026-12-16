"""OpenAI Realtime WebSocket API client drop-in compatible with GeminiLiveClient."""

from __future__ import annotations

import asyncio
import base64
import json
import time
import urllib.parse
from typing import Any, AsyncIterator, Callable, Sequence

from ..core.contracts import Frame, LiveEvent, SceneDelta, ToolSpec
from .gemini_live import (
    DEFAULT_LIVE_TOOLS,
    AsyncWSTransport,
    LiveSessionConfig,
    LocalVADGate,
    WsProtoAsyncTransport,
    _resample_pcm16le,
)

DEFAULT_OPENAI_REALTIME_BASE = "https://api.openai.com/v1"
DEFAULT_OPENAI_REALTIME_MODEL = "gpt-4o-realtime-preview"


def _lower_schema_types(schema: Any) -> Any:
    """Recursively normalize uppercase Gemini JSON Schema `type` strings to lowercase JSON Schema."""
    if isinstance(schema, dict):
        out: dict[str, Any] = {}
        for k, v in schema.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.lower()
            else:
                out[k] = _lower_schema_types(v)
        return out
    if isinstance(schema, list):
        return [_lower_schema_types(item) for item in schema]
    return schema


def build_openai_realtime_url(
    base_url: str = DEFAULT_OPENAI_REALTIME_BASE,
    model: str = DEFAULT_OPENAI_REALTIME_MODEL,
) -> str:
    """Build the OpenAI Realtime WebSocket URL (`wss://<host>/v1/realtime?model=...`)."""
    parsed = urllib.parse.urlparse((base_url or DEFAULT_OPENAI_REALTIME_BASE).strip())
    scheme = "ws" if parsed.scheme in {"http", "ws"} else "wss"
    netloc = parsed.netloc or "api.openai.com"
    path = parsed.path.rstrip("/")
    if path.endswith("/realtime"):
        ws_path = path
    elif path:
        ws_path = f"{path}/realtime"
    else:
        ws_path = "/v1/realtime"
    query = f"model={urllib.parse.quote((model or DEFAULT_OPENAI_REALTIME_MODEL).strip(), safe='')}"
    return urllib.parse.urlunparse((scheme, netloc, ws_path, "", query, ""))


def build_openai_session_update(
    cfg: LiveSessionConfig,
    system_instruction: str = "",
    tools: Sequence[ToolSpec] = DEFAULT_LIVE_TOOLS,
) -> dict[str, Any]:
    """Construct the OpenAI Realtime `session.update` payload."""
    session: dict[str, Any] = {
        "modalities": ["text", "audio"],
        "input_audio_format": "pcm16",
        "output_audio_format": "pcm16",
        "input_audio_transcription": {"model": "whisper-1"},
        "turn_detection": {
            "type": "server_vad",
            "silence_duration_ms": int(cfg.silence_duration_ms),
        },
        "tools": [
            {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": _lower_schema_types(tool.parameters),
            }
            for tool in tools
        ],
    }
    if system_instruction:
        session["instructions"] = system_instruction
    if cfg.voice_name:
        session["voice"] = cfg.voice_name
    return {"type": "session.update", "session": session}


class OpenAIRealtimeLiveClient:
    """Real-time multimodal WebSocket client for OpenAI Realtime API."""

    def __init__(
        self,
        cfg: LiveSessionConfig | None = None,
        system_instruction: str = "",
        tools: Sequence[ToolSpec] = DEFAULT_LIVE_TOOLS,
        api_key: str = "",
        base_url: str = DEFAULT_OPENAI_REALTIME_BASE,
        transport: AsyncWSTransport | None = None,
        transport_factory: Callable[[], AsyncWSTransport] | None = None,
        vad: LocalVADGate | None = None,
        extra_headers: dict[str, str] | None = None,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg or LiveSessionConfig(model=DEFAULT_OPENAI_REALTIME_MODEL)
        self.system_instruction = system_instruction
        self.tools = tuple(tools)
        self._api_key = api_key
        self.base_url = base_url or DEFAULT_OPENAI_REALTIME_BASE
        self._transport: AsyncWSTransport | None = transport
        self._transport_factory = transport_factory
        self.vad = vad or LocalVADGate()
        self.extra_headers = dict(extra_headers or {})
        self._time_fn = time_fn

        self._last_frame_sent_ts: float | None = None
        self._connected = False

        self.frames_sent: int = 0
        self.frames_dropped_rate_limit: int = 0
        self.audio_chunks_sent: int = 0
        self.audio_chunks_skipped_vad: int = 0

    @property
    def connected(self) -> bool:
        return self._connected and self._transport is not None

    async def _create_transport(self) -> AsyncWSTransport:
        if self._transport_factory is not None:
            tr = self._transport_factory()
            connect_fn = getattr(tr, "connect", None)
            if callable(connect_fn):
                res = connect_fn()
                if asyncio.iscoroutine(res):
                    await res
            return tr
        if self._transport is not None:
            connect_fn = getattr(self._transport, "connect", None)
            if callable(connect_fn):
                res = connect_fn()
                if asyncio.iscoroutine(res):
                    await res
            return self._transport
        headers: dict[str, str] = {"OpenAI-Beta": "realtime=v1", **self.extra_headers}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        url = build_openai_realtime_url(self.base_url, self.cfg.model)
        tr = WsProtoAsyncTransport(url=url, headers=headers)
        await tr.connect()
        return tr

    async def connect(self) -> None:
        self._transport = await self._create_transport()
        payload = build_openai_session_update(
            self.cfg,
            system_instruction=self.system_instruction,
            tools=self.tools,
        )
        await self._transport.send_json(payload)
        self._connected = True

    async def rotate_session(self) -> None:
        old_transport = self._transport
        self._connected = False
        if old_transport is not None:
            await old_transport.close()
        if self._transport_factory is not None or self._transport is None:
            self._transport = None
        await self.connect()

    async def close(self) -> None:
        self._connected = False
        if self._transport is not None:
            await self._transport.close()

    def _require_transport(self) -> AsyncWSTransport:
        if self._transport is None or not self._connected:
            raise RuntimeError("OpenAIRealtimeLiveClient is not connected")
        return self._transport

    async def send_scene_delta(self, delta: SceneDelta) -> bool:
        """Stream compact UI SceneDelta without triggering an unsolicited model audio reply."""
        if delta.is_empty():
            return False
        tr = self._require_transport()
        await tr.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": f"[UI_DELTA] {delta.to_wire_json()}",
                        }
                    ],
                },
            }
        )
        return True

    async def send_frame(self, frame: Frame, force: bool = False) -> bool:
        """Enforce <= cfg.max_fps rate limit and send lightweight frame context note."""
        tr = self._require_transport()
        now = self._time_fn()
        min_interval = 1.0 / max(1e-6, float(self.cfg.max_fps))
        if (
            not force
            and self._last_frame_sent_ts is not None
            and (now - self._last_frame_sent_ts) < min_interval
        ):
            self.frames_dropped_rate_limit += 1
            return False
        self._last_frame_sent_ts = now
        self.frames_sent += 1
        crop_info = (
            f" crop=({frame.crop_box.x},{frame.crop_box.y},{frame.crop_box.w},{frame.crop_box.h})"
            if frame.crop_box is not None
            else ""
        )
        await tr.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": f"[UI_FRAME] {frame.width}x{frame.height} seq={frame.seq}{crop_info}",
                        }
                    ],
                },
            }
        )
        return True

    async def send_audio(self, pcm16_le: bytes, sample_rate: int = 16000) -> bool:
        """Gate audio with LocalVADGate at 16kHz, resample to 24kHz PCM16, and append to buffer."""
        tr = self._require_transport()
        pcm_16k = _resample_pcm16le(pcm16_le, sample_rate, 16000) if sample_rate != 16000 else pcm16_le
        now = self._time_fn()
        if not self.vad.should_stream(pcm_16k, now=now):
            self.audio_chunks_skipped_vad += 1
            return False
        pcm_24k = _resample_pcm16le(pcm16_le, sample_rate, 24000) if sample_rate != 24000 else pcm16_le
        self.audio_chunks_sent += 1
        await tr.send_json(
            {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm_24k).decode("ascii"),
            }
        )
        return True

    async def send_text_command(
        self,
        text: str,
        scene_json: str = "",
        frame: Frame | None = None,
    ) -> None:
        """Send a user turn combining optional scene_json + text and request a response."""
        tr = self._require_transport()
        content: list[dict[str, Any]] = []
        if frame is not None:
            content.append(
                {
                    "type": "input_text",
                    "text": f"[UI_FRAME] {frame.width}x{frame.height} seq={frame.seq}",
                }
            )
        if scene_json:
            content.append({"type": "input_text", "text": f"[UI_SCENE] {scene_json}"})
        content.append({"type": "input_text", "text": text})
        await tr.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": content,
                },
            }
        )
        await tr.send_json({"type": "response.create"})

    async def send_tool_response(
        self,
        call_id: str,
        name: str,
        result: dict[str, Any],
        silent: bool = False,
    ) -> None:
        """Return function_call_output to OpenAI Realtime and trigger response unless silent=True."""
        _ = name
        tr = self._require_transport()
        await tr.send_json(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(result, ensure_ascii=False),
                },
            }
        )
        if not silent:
            await tr.send_json({"type": "response.create"})

    def _parse_message(self, msg: dict[str, Any]) -> list[LiveEvent]:
        out: list[LiveEvent] = []
        ev_type = str(msg.get("type", "") or "")

        if ev_type in {"session.created", "session.updated"}:
            out.append(LiveEvent(kind="ready", meta=dict(msg)))
        elif ev_type == "input_audio_buffer.speech_started":
            out.append(LiveEvent(kind="activity", active=True, meta=dict(msg)))
            out.append(LiveEvent(kind="interrupted", meta=dict(msg)))
        elif ev_type == "input_audio_buffer.speech_stopped":
            out.append(LiveEvent(kind="activity", active=False, meta=dict(msg)))
        elif ev_type == "conversation.item.input_audio_transcription.completed":
            out.append(
                LiveEvent(
                    kind="transcript_in",
                    text=str(msg.get("transcript", "") or ""),
                    final=True,
                )
            )
        elif ev_type in {"response.audio.delta", "response.output_audio.delta"}:
            delta_b64 = msg.get("delta")
            if isinstance(delta_b64, str) and delta_b64:
                out.append(
                    LiveEvent(
                        kind="audio_out",
                        audio=base64.b64decode(delta_b64),
                        meta={"mimeType": "audio/pcm;rate=24000"},
                    )
                )
        elif ev_type in {
            "response.audio_transcript.delta",
            "response.output_audio_transcript.delta",
            "response.text.delta",
        }:
            delta_txt = msg.get("delta")
            if isinstance(delta_txt, str) and delta_txt:
                out.append(LiveEvent(kind="transcript_out", text=delta_txt, final=False))
        elif ev_type in {
            "response.audio_transcript.done",
            "response.output_audio_transcript.done",
            "response.text.done",
        }:
            txt = str(msg.get("transcript") or msg.get("text") or "")
            if txt:
                out.append(LiveEvent(kind="transcript_out", text=txt, final=True))
        elif ev_type == "response.function_call_arguments.done":
            raw_args = msg.get("arguments")
            parsed_args: dict[str, Any] = {}
            if isinstance(raw_args, dict):
                parsed_args = dict(raw_args)
            elif isinstance(raw_args, str) and raw_args.strip():
                try:
                    loaded = json.loads(raw_args)
                    if isinstance(loaded, dict):
                        parsed_args = loaded
                except json.JSONDecodeError:
                    parsed_args = {}
            out.append(
                LiveEvent(
                    kind="tool_call",
                    call_id=str(msg.get("call_id", "") or ""),
                    name=str(msg.get("name", "") or ""),
                    args=parsed_args,
                )
            )
        elif ev_type == "response.done":
            out.append(LiveEvent(kind="turn_complete", final=True, meta=dict(msg)))
        elif ev_type == "error":
            err = msg.get("error")
            if isinstance(err, dict):
                out.append(
                    LiveEvent(
                        kind="error",
                        text=str(err.get("message", err)),
                        meta=dict(err),
                    )
                )
            else:
                out.append(LiveEvent(kind="error", text=str(err or msg)))

        return out

    async def events(self) -> AsyncIterator[LiveEvent]:
        """Yield parsed LiveEvents until the transport closes."""
        tr = self._require_transport()
        while True:
            msg = await tr.recv_json()
            if msg is None:
                self._connected = False
                yield LiveEvent(kind="closed")
                return
            for ev in self._parse_message(msg):
                yield ev

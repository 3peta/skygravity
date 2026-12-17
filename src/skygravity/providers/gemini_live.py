"""Gemini Live API (BidiGenerateContent) client, LocalVADGate, and native wsproto WSS transport."""

from __future__ import annotations

import array
import asyncio
import base64
import json
import math
import ssl
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Protocol, Sequence, runtime_checkable

import wsproto
import wsproto.events

from ..core.contracts import Frame, LiveEvent, SceneDelta, ToolSpec

DEFAULT_LIVE_MODEL = "gemini-4-live"
DEFAULT_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


def build_live_ws_url(base_url: str = DEFAULT_GEMINI_BASE, api_key: str = "") -> str:
    """Build the Gemini BidiGenerateContent WebSocket URL without ever logging the API key."""
    parsed = urllib.parse.urlparse((base_url or DEFAULT_GEMINI_BASE).strip())
    scheme = "ws" if parsed.scheme in {"http", "ws"} else "wss"
    netloc = parsed.netloc or "generativelanguage.googleapis.com"
    path_parts = [p for p in parsed.path.split("/") if p]
    version = path_parts[-1] if path_parts and path_parts[-1].startswith("v") else "v1beta"
    ws_path = f"/ws/google.ai.generativelanguage.{version}.GenerativeService.BidiGenerateContent"
    url = urllib.parse.urlunparse((scheme, netloc, ws_path, "", "", ""))
    if api_key:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}key={urllib.parse.quote(api_key, safe='')}"
    return url


def _compute_pcm16le_rms(pcm16_le: bytes) -> float:
    """Compute normalized [0.0, 1.0] RMS energy of PCM16LE audio in <0.2ms."""
    usable = len(pcm16_le) & ~1
    if usable <= 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm16_le[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    n = len(samples)
    if n == 0:
        return 0.0
    sum_sq = sum(s * s for s in samples)
    return min(1.0, math.sqrt(sum_sq / n) / 32768.0)


def _resample_pcm16le(pcm16_le: bytes, src_rate: int, dst_rate: int = 16000) -> bytes:
    """Lightweight linear-interpolation resampler for PCM16LE mono audio."""
    if src_rate <= 0 or src_rate == dst_rate:
        return pcm16_le
    usable = len(pcm16_le) & ~1
    if usable <= 0:
        return b""
    src = array.array("h")
    src.frombytes(pcm16_le[:usable])
    if sys.byteorder != "little":
        src.byteswap()
    n_src = len(src)
    if n_src == 0:
        return b""
    if n_src == 1:
        out_count = max(1, int(round(dst_rate / src_rate)))
        out = array.array("h", [src[0]] * out_count)
        if sys.byteorder != "little":
            out.byteswap()
        return out.tobytes()

    n_dst = max(1, int(round(n_src * dst_rate / src_rate)))
    ratio = (n_src - 1) / max(1, n_dst - 1) if n_dst > 1 else 0.0
    out = array.array("h")
    for i in range(n_dst):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        if idx + 1 < n_src:
            val = int(round(src[idx] * (1.0 - frac) + src[idx + 1] * frac))
        else:
            val = src[-1]
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        out.append(val)
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


class LocalVADGate:
    """Fast local RMS voice-activity gate with hangover window and PTT override."""

    def __init__(
        self,
        rms_threshold: float = 0.012,
        hangover_s: float = 0.40,
        push_to_talk_active: bool = False,
    ) -> None:
        self.rms_threshold = float(rms_threshold)
        self.hangover_s = max(0.0, float(hangover_s))
        self.push_to_talk_active = bool(push_to_talk_active)
        self._last_speech_ts: float | None = None
        self.last_rms: float = 0.0

    def reset(self) -> None:
        self._last_speech_ts = None
        self.last_rms = 0.0

    @staticmethod
    def compute_rms(pcm16_le: bytes) -> float:
        return _compute_pcm16le_rms(pcm16_le)

    def should_stream(self, pcm16_le: bytes, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else float(now)
        rms = _compute_pcm16le_rms(pcm16_le)
        self.last_rms = rms
        if self.push_to_talk_active:
            if rms >= self.rms_threshold:
                self._last_speech_ts = t
            return len(pcm16_le) >= 2
        if len(pcm16_le) < 2:
            return False
        if rms >= self.rms_threshold:
            self._last_speech_ts = t
            return True
        if self._last_speech_ts is not None and (t - self._last_speech_ts) <= self.hangover_s:
            return True
        return False


@dataclass(slots=True)
class LiveSessionConfig:
    """Configuration for a Gemini Live BidiGenerateContent session."""

    model: str = DEFAULT_LIVE_MODEL
    max_fps: float = 1.0
    silence_duration_ms: int = 280
    activity_handling: str = "START_OF_ACTIVITY_INTERRUPTS"
    enable_context_compression: bool = True
    enable_session_resumption: bool = True
    thinking_level: str | None = None
    proactive_video: bool = False
    media_resolution: str = "MEDIA_RESOLUTION_LOW"
    response_modalities: tuple[str, ...] = ("AUDIO",)
    voice_name: str | None = None
    input_audio_transcription: bool = True
    output_audio_transcription: bool = True


DEFAULT_LIVE_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="act",
        description="Execute SkyGravity UI command lines (click, fill, type, press, scroll, focus, open_app, wait).",
        parameters={
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered SkyGravity DSL lines referencing #id or @\"label\".",
                }
            },
            "required": ["lines"],
        },
        non_blocking=True,
    ),
    ToolSpec(
        name="find",
        description="Visually locate a UI element when absent from the Accessibility Scene Graph.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Semantic description of the UI target."}
            },
            "required": ["query"],
        },
        non_blocking=True,
    ),
    ToolSpec(
        name="check",
        description="Ask a fast verification or safety check question against the current screen state.",
        parameters={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Yes/no or state verification question."}
            },
            "required": ["question"],
        },
        non_blocking=True,
    ),
    ToolSpec(
        name="draw",
        description="Render non-destructive visual guidance overlays (circle, box, label, step, clear).",
        parameters={
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Overlay draw DSL lines.",
                }
            },
            "required": ["lines"],
        },
        non_blocking=True,
    ),
    ToolSpec(
        name="say",
        description="Speak or display a concise status update to the user.",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Short message for the user."}
            },
            "required": ["text"],
        },
        non_blocking=True,
    ),
    ToolSpec(
        name="delegate",
        description="Delegate a multi-step or parallel background workflow to TaskSupervisor (Decider-routed across reflex_live, solo_worker, leader_workers, or external_agent).",
        parameters={
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Self-contained background task description."},
                "track": {
                    "type": "string",
                    "description": "Optional execution track override: auto, reflex_live, solo_worker, leader_workers, or external_agent.",
                },
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional target URLs for parallel tabs.",
                },
                "subtasks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional explicit subtasks for worker fan-out.",
                },
            },
            "required": ["task"],
        },
        non_blocking=True,
    ),
)


def build_setup_payload(
    cfg: LiveSessionConfig,
    system_instruction: str,
    tools: Sequence[ToolSpec] = DEFAULT_LIVE_TOOLS,
    resumption_handle: str | None = None,
) -> dict[str, Any]:
    """Construct the exact `{"setup": ...}` handshake message for BidiGenerateContent."""
    model_name = cfg.model if cfg.model.startswith("models/") else f"models/{cfg.model}"

    generation_config: dict[str, Any] = {
        "responseModalities": list(cfg.response_modalities),
        "mediaResolution": cfg.media_resolution,
    }
    if cfg.thinking_level:
        generation_config["thinkingConfig"] = {"thinkingLevel": cfg.thinking_level}
    if cfg.voice_name:
        generation_config["speechConfig"] = {
            "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": cfg.voice_name}}
        }

    function_declarations: list[dict[str, Any]] = []
    for tool in tools:
        decl: dict[str, Any] = {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        }
        if tool.non_blocking:
            decl["behavior"] = "NON_BLOCKING"
        function_declarations.append(decl)

    setup: dict[str, Any] = {
        "model": model_name,
        "generationConfig": generation_config,
        "realtimeInputConfig": {
            "automaticActivityDetection": {
                "disabled": False,
                "silenceDurationMs": int(cfg.silence_duration_ms),
            },
            "activityHandling": cfg.activity_handling,
        },
    }

    if system_instruction:
        setup["systemInstruction"] = {"parts": [{"text": system_instruction}]}

    if function_declarations:
        setup["tools"] = [{"functionDeclarations": function_declarations}]

    if cfg.input_audio_transcription:
        setup["inputAudioTranscription"] = {}
    if cfg.output_audio_transcription:
        setup["outputAudioTranscription"] = {}
    if cfg.enable_context_compression:
        setup["contextWindowCompression"] = {"slidingWindow": {}}
    if cfg.enable_session_resumption:
        setup["sessionResumption"] = {"handle": resumption_handle} if resumption_handle else {}
    if cfg.proactive_video:
        setup["proactivity"] = {"proactiveVideo": True}

    return {"setup": setup}


@runtime_checkable
class AsyncWSTransport(Protocol):
    """Abstract async JSON WebSocket transport for real WSS and deterministic tests."""

    async def send_json(self, payload: dict[str, Any]) -> None: ...

    async def recv_json(self) -> dict[str, Any] | None: ...

    async def close(self) -> None: ...


class WsProtoAsyncTransport:
    """Native stdlib asyncio + ssl + wsproto WebSocket client transport (zero extra packages)."""

    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        ssl_context: ssl.SSLContext | None = None,
        connect_timeout_s: float = 10.0,
    ) -> None:
        self._url = url
        self._headers = dict(headers or {})
        self._ssl_context = ssl_context
        self._connect_timeout_s = connect_timeout_s
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ws: wsproto.WSConnection | None = None
        self._write_lock = asyncio.Lock()
        self._closed = False
        self._pending_events: list[wsproto.events.Event] = []
        self._text_chunks: list[str] = []
        self._bytes_chunks: list[bytes] = []

    async def _open_proxied_streams(
        self,
        host: str,
        port: int,
        *,
        use_tls: bool,
        ctx: ssl.SSLContext | None,
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        from ..drivers.proxy import (
            host_matches_no_proxy,
            is_loopback_host,
            open_proxied_socket,
            resolve_proxy_config,
        )

        proxy_cfg = resolve_proxy_config()
        use_proxy = (
            proxy_cfg is not None
            and not (not proxy_cfg.proxy_loopback and is_loopback_host(host))
            and not host_matches_no_proxy(host, proxy_cfg.no_proxy)
        )
        if not use_proxy or proxy_cfg is None:
            return await asyncio.open_connection(host, port, ssl=ctx)

        if proxy_cfg.scheme in {"socks5", "socks5h"}:
            sock = await asyncio.to_thread(
                open_proxied_socket,
                host,
                port,
                proxy=proxy_cfg,
                timeout_s=self._connect_timeout_s,
            )
            try:
                if use_tls:
                    return await asyncio.open_connection(sock=sock, ssl=ctx, server_hostname=host)
                return await asyncio.open_connection(sock=sock)
            except Exception:
                try:
                    sock.close()
                except OSError:
                    pass
                raise

        # HTTP or HTTPS proxy: perform CONNECT handshake over asyncio streams, then upgrade to TLS if wss://
        proxy_ssl = ssl.create_default_context() if proxy_cfg.scheme == "https" else None
        reader, writer = await asyncio.open_connection(
            proxy_cfg.host,
            proxy_cfg.port,
            ssl=proxy_ssl,
            server_hostname=(proxy_cfg.host if proxy_ssl is not None else None),
        )
        try:
            host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
            authority = f"{host_fmt}:{int(port)}"
            req_lines = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
            if proxy_cfg.has_auth:
                req_lines.append(f"Proxy-Authorization: {proxy_cfg.basic_auth_header()}")
            req_lines.append("Proxy-Connection: keep-alive")
            writer.write(("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1"))
            await writer.drain()

            resp_head = await reader.readuntil(b"\r\n\r\n")
            status_line = resp_head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            parts = status_line.split(" ", 2)
            code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 502
            if code == 407:
                raise PermissionError(f"Proxy authentication required: {status_line}")
            if not (200 <= code < 300):
                raise ConnectionError(f"Proxy CONNECT rejected with HTTP {code}: {status_line}")

            if use_tls:
                assert ctx is not None
                loop = asyncio.get_running_loop()
                new_transport = await loop.start_tls(
                    writer.transport,
                    writer._protocol,  # type: ignore[attr-defined]
                    ctx,
                    server_hostname=host,
                )
                writer._transport = new_transport  # type: ignore[attr-defined]
            return (reader, writer)
        except Exception:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            raise

    async def connect(self) -> None:
        parsed = urllib.parse.urlparse(self._url)
        use_tls = parsed.scheme in {"wss", "https"}
        host = parsed.hostname or ""
        if not host:
            raise ValueError("WebSocket URL must include a hostname")
        port = parsed.port or (443 if use_tls else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        host_header = f"{host}:{port}" if parsed.port else host

        ctx = self._ssl_context
        if use_tls and ctx is None:
            ctx = ssl.create_default_context()

        self._reader, self._writer = await asyncio.wait_for(
            self._open_proxied_streams(host, port, use_tls=use_tls, ctx=ctx),
            timeout=self._connect_timeout_s,
        )
        self._ws = wsproto.WSConnection(wsproto.ConnectionType.CLIENT)
        extra_headers = [
            (k.encode("ascii"), v.encode("utf-8"))
            for k, v in self._headers.items()
        ]
        req = wsproto.events.Request(
            host=host_header,
            target=target,
            extra_headers=extra_headers,
        )
        self._writer.write(self._ws.send(req))
        await self._writer.drain()

        while True:
            event = await self._next_ws_event()
            if event is None:
                raise ConnectionError("WebSocket closed during upgrade handshake")
            if isinstance(event, wsproto.events.AcceptConnection):
                return
            if isinstance(event, wsproto.events.RejectConnection):
                raise ConnectionError(f"WebSocket upgrade rejected with HTTP {event.status_code}")

    async def _next_ws_event(self) -> wsproto.events.Event | None:
        assert self._ws is not None and self._reader is not None
        while not self._pending_events:
            if self._closed:
                return None
            chunk = await self._reader.read(65536)
            if not chunk:
                self._ws.receive_data(None)
                self._pending_events.extend(self._ws.events())
                if not self._pending_events:
                    return None
                break
            self._ws.receive_data(chunk)
            self._pending_events.extend(self._ws.events())
        return self._pending_events.pop(0)

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self._closed or self._ws is None or self._writer is None:
            raise ConnectionError("WebSocket transport is not connected")
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        async with self._write_lock:
            wire = self._ws.send(wsproto.events.TextMessage(data=data))
            self._writer.write(wire)
            await self._writer.drain()

    async def recv_json(self) -> dict[str, Any] | None:
        if self._closed or self._ws is None or self._writer is None:
            return None
        while True:
            event = await self._next_ws_event()
            if event is None:
                return None
            if isinstance(event, wsproto.events.TextMessage):
                self._text_chunks.append(event.data)
                if event.message_finished:
                    raw = "".join(self._text_chunks)
                    self._text_chunks.clear()
                    return json.loads(raw)
            elif isinstance(event, wsproto.events.BytesMessage):
                self._bytes_chunks.append(event.data)
                if event.message_finished:
                    raw_bytes = b"".join(self._bytes_chunks)
                    self._bytes_chunks.clear()
                    return json.loads(raw_bytes.decode("utf-8"))
            elif isinstance(event, wsproto.events.Ping):
                async with self._write_lock:
                    if not self._closed and self._ws is not None and self._writer is not None:
                        self._writer.write(self._ws.send(event.response()))
                        await self._writer.drain()
            elif isinstance(event, wsproto.events.CloseConnection):
                async with self._write_lock:
                    if not self._closed and self._ws is not None and self._writer is not None:
                        try:
                            self._writer.write(self._ws.send(event.response()))
                            await self._writer.drain()
                        except Exception:
                            pass
                await self.close()
                return None

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        writer = self._writer
        ws = self._ws
        if writer is not None and ws is not None:
            try:
                async with self._write_lock:
                    try:
                        writer.write(ws.send(wsproto.events.CloseConnection(code=1000)))
                        await writer.drain()
                    except Exception:
                        pass
            finally:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass
        self._reader = None
        self._writer = None
        self._ws = None


class GeminiLiveClient:
    """Real-time multimodal client for Gemini Live API with VAD, 1fps cap, and session rotation."""

    def __init__(
        self,
        cfg: LiveSessionConfig | None = None,
        system_instruction: str = "",
        tools: Sequence[ToolSpec] = DEFAULT_LIVE_TOOLS,
        api_key: str = "",
        base_url: str = DEFAULT_GEMINI_BASE,
        transport: AsyncWSTransport | None = None,
        transport_factory: Callable[[], AsyncWSTransport] | None = None,
        vad: LocalVADGate | None = None,
        resumption_ttl_s: float = 7200.0,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cfg = cfg or LiveSessionConfig()
        self.system_instruction = system_instruction
        self.tools = tuple(tools)
        self._api_key = api_key
        self.base_url = base_url
        self._transport: AsyncWSTransport | None = transport
        self._transport_factory = transport_factory
        self.vad = vad or LocalVADGate()
        self._resumption_ttl_s = float(resumption_ttl_s)
        self._time_fn = time_fn

        self._resumption_handle: str | None = None
        self._resumption_updated_at: float | None = None
        self._last_frame_sent_ts: float | None = None
        self._connected = False

        self.frames_sent: int = 0
        self.frames_dropped_rate_limit: int = 0
        self.audio_chunks_sent: int = 0
        self.audio_chunks_skipped_vad: int = 0

    @property
    def connected(self) -> bool:
        return self._connected and self._transport is not None

    @property
    def resumption_handle(self) -> str | None:
        if self._resumption_handle is None or self._resumption_updated_at is None:
            return None
        if (self._time_fn() - self._resumption_updated_at) > self._resumption_ttl_s:
            return None
        return self._resumption_handle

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
        headers = {"x-goog-api-key": self._api_key} if self._api_key else {}
        url = build_live_ws_url(self.base_url)
        tr = WsProtoAsyncTransport(url=url, headers=headers)
        await tr.connect()
        return tr

    async def connect(self) -> None:
        self._transport = await self._create_transport()
        payload = build_setup_payload(
            self.cfg,
            self.system_instruction,
            tools=self.tools,
            resumption_handle=self.resumption_handle,
        )
        await self._transport.send_json(payload)
        self._connected = True

    async def rotate_session(self) -> None:
        """Close the current WebSocket and seamlessly reconnect using the latest resumption_handle."""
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
            raise RuntimeError("GeminiLiveClient is not connected")
        return self._transport

    async def send_scene_delta(self, delta: SceneDelta) -> bool:
        """Stream compact UI SceneDelta immediately via realtimeInput.text (bypasses 1fps cap)."""
        if delta.is_empty():
            return False
        tr = self._require_transport()
        await tr.send_json({"realtimeInput": {"text": f"[UI_DELTA] {delta.to_wire_json()}"}})
        return True

    async def send_frame(self, frame: Frame, force: bool = False) -> bool:
        """Stream a video frame strictly enforcing <= cfg.max_fps unless force=True."""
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
        await tr.send_json(
            {
                "realtimeInput": {
                    "video": {
                        "mimeType": frame.mime_type,
                        "data": frame.b64(),
                    }
                }
            }
        )
        return True

    async def send_audio(self, pcm16_le: bytes, sample_rate: int = 16000) -> bool:
        """Gate audio with LocalVADGate, resample to 16kHz if needed, and stream voiced chunks."""
        tr = self._require_transport()
        pcm_16k = _resample_pcm16le(pcm16_le, sample_rate, 16000) if sample_rate != 16000 else pcm16_le
        now = self._time_fn()
        if not self.vad.should_stream(pcm_16k, now=now):
            self.audio_chunks_skipped_vad += 1
            return False
        self.audio_chunks_sent += 1
        await tr.send_json(
            {
                "realtimeInput": {
                    "audio": {
                        "mimeType": "audio/pcm;rate=16000",
                        "data": base64.b64encode(pcm_16k).decode("ascii"),
                    }
                }
            }
        )
        return True

    async def send_text_command(
        self,
        text: str,
        scene_json: str = "",
        frame: Frame | None = None,
    ) -> None:
        """Send an ordered clientContent user turn combining frame + scene_json + text."""
        tr = self._require_transport()
        parts: list[dict[str, Any]] = []
        if frame is not None:
            parts.append({"inlineData": {"mimeType": frame.mime_type, "data": frame.b64()}})
        if scene_json:
            parts.append({"text": f"[UI_SCENE] {scene_json}"})
        parts.append({"text": text})
        await tr.send_json(
            {
                "clientContent": {
                    "turns": [{"role": "user", "parts": parts}],
                    "turnComplete": True,
                }
            }
        )

    async def send_tool_response(
        self,
        call_id: str,
        name: str,
        result: dict[str, Any],
        silent: bool = False,
    ) -> None:
        """Send functionResponses back to Gemini Live, supporting SILENT scheduling."""
        tr = self._require_transport()
        fn_resp: dict[str, Any] = {
            "id": call_id,
            "name": name,
            "response": result,
        }
        if silent:
            fn_resp["scheduling"] = "SILENT"
        await tr.send_json({"toolResponse": {"functionResponses": [fn_resp]}})

    def _parse_message(self, msg: dict[str, Any]) -> list[LiveEvent]:
        out: list[LiveEvent] = []

        if "setupComplete" in msg:
            sc_meta = msg["setupComplete"]
            out.append(
                LiveEvent(
                    kind="ready",
                    meta=dict(sc_meta) if isinstance(sc_meta, dict) else {},
                )
            )

        if "sessionResumptionUpdate" in msg:
            upd = msg["sessionResumptionUpdate"]
            if isinstance(upd, dict):
                handle = upd.get("newHandle")
                resumable = upd.get("resumable", True)
                if isinstance(handle, str) and handle and resumable is not False:
                    self._resumption_handle = handle
                    self._resumption_updated_at = self._time_fn()

        if "goAway" in msg:
            ga = msg["goAway"]
            out.append(
                LiveEvent(
                    kind="go_away",
                    meta=dict(ga) if isinstance(ga, dict) else {},
                )
            )

        if "voiceActivity" in msg:
            va = msg["voiceActivity"]
            if isinstance(va, dict):
                va_type = str(va.get("voiceActivityType", ""))
                out.append(
                    LiveEvent(
                        kind="activity",
                        active=(va_type == "ACTIVITY_START"),
                        meta=dict(va),
                    )
                )

        if "toolCall" in msg:
            tc = msg["toolCall"]
            if isinstance(tc, dict):
                for fc in tc.get("functionCalls", ()) or ():
                    if isinstance(fc, dict):
                        args = fc.get("args")
                        out.append(
                            LiveEvent(
                                kind="tool_call",
                                call_id=str(fc.get("id", "")),
                                name=str(fc.get("name", "")),
                                args=dict(args) if isinstance(args, dict) else {},
                            )
                        )

        if "toolCallCancellation" in msg:
            tcc = msg["toolCallCancellation"]
            if isinstance(tcc, dict):
                for cid in tcc.get("ids", ()) or ():
                    out.append(LiveEvent(kind="tool_cancel", call_id=str(cid)))

        if "serverContent" in msg:
            sc = msg["serverContent"]
            if isinstance(sc, dict):
                in_tr = sc.get("inputTranscription")
                if isinstance(in_tr, dict):
                    txt = str(in_tr.get("text", ""))
                    if txt or in_tr.get("finished"):
                        out.append(
                            LiveEvent(
                                kind="transcript_in",
                                text=txt,
                                final=bool(in_tr.get("finished", False)),
                            )
                        )

                out_tr = sc.get("outputTranscription")
                if isinstance(out_tr, dict):
                    txt = str(out_tr.get("text", ""))
                    if txt or out_tr.get("finished"):
                        out.append(
                            LiveEvent(
                                kind="transcript_out",
                                text=txt,
                                final=bool(out_tr.get("finished", False)),
                            )
                        )

                model_turn = sc.get("modelTurn")
                if isinstance(model_turn, dict):
                    for part in model_turn.get("parts", ()) or ():
                        if not isinstance(part, dict):
                            continue
                        if part.get("thought") is True:
                            continue
                        if "text" in part and isinstance(part["text"], str) and part["text"]:
                            out.append(
                                LiveEvent(
                                    kind="transcript_out",
                                    text=part["text"],
                                    final=False,
                                    meta={"source": "model_turn"},
                                )
                            )
                        inline = part.get("inlineData")
                        if isinstance(inline, dict) and inline.get("data"):
                            raw_audio = base64.b64decode(inline["data"])
                            out.append(
                                LiveEvent(
                                    kind="audio_out",
                                    audio=raw_audio,
                                    meta={"mimeType": str(inline.get("mimeType", ""))},
                                )
                            )

                if sc.get("interrupted"):
                    out.append(LiveEvent(kind="interrupted"))

                if sc.get("turnComplete"):
                    out.append(LiveEvent(kind="turn_complete", final=True))

        if "usageMetadata" in msg:
            um = msg["usageMetadata"]
            out.append(
                LiveEvent(
                    kind="usage",
                    meta=dict(um) if isinstance(um, dict) else {},
                )
            )

        if "error" in msg:
            err = msg["error"]
            if isinstance(err, dict):
                out.append(
                    LiveEvent(
                        kind="error",
                        text=str(err.get("message", err)),
                        meta=dict(err),
                    )
                )
            else:
                out.append(LiveEvent(kind="error", text=str(err)))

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

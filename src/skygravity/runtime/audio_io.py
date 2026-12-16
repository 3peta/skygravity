"""Cross-platform physical microphone/speaker Audio I/O backends for SkyGravity."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import re
import shutil
import sys
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Callable

from skygravity.providers.gemini_live import _resample_pcm16le

_RATE_RE = re.compile(r"(?:^|[;\s,])rate\s*=\s*(\d+)", re.IGNORECASE)


def parse_pcm_sample_rate(mime_type: str, default: int = 24000) -> int:
    """Parse sample rate from MIME types like 'audio/pcm;rate=24000'."""
    if not mime_type:
        return default
    match = _RATE_RE.search(mime_type)
    if not match:
        return default
    try:
        rate = int(match.group(1))
    except ValueError:
        return default
    return rate if rate > 0 else default


class AudioBackend(ABC):
    """Abstract async full-duplex PCM16LE audio I/O backend."""

    name: str = "audio"
    input_rate: int = 16000
    output_rate: int = 24000

    @property
    @abstractmethod
    def is_playing(self) -> bool:
        """True while queued speaker audio is actively playing or within ~120ms tail."""

    @abstractmethod
    async def start(self) -> None:
        """Start audio capture and playback resources."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop audio streams and release resources."""

    @abstractmethod
    async def read_mic_chunk(self) -> bytes | None:
        """Return ~20-40ms mono PCM16LE bytes, or None on EOF/stop."""

    @abstractmethod
    async def write_speaker_chunk(self, pcm16_le: bytes, sample_rate: int = 24000) -> None:
        """Enqueue mono PCM16LE audio for speaker playback, resampling if needed."""

    @abstractmethod
    async def clear_playback(self) -> None:
        """Immediately flush pending speaker audio on barge-in or stop."""


class SoundDeviceAudioBackend(AudioBackend):
    """Low-latency PortAudio backend via sounddevice RawInputStream/RawOutputStream (no numpy)."""

    name = "sounddevice"

    def __init__(
        self,
        input_rate: int = 16000,
        output_rate: int = 24000,
        chunk_ms: int = 40,
        tail_ms: int = 120,
        queue_maxsize: int = 64,
    ) -> None:
        self.input_rate = int(input_rate)
        self.output_rate = int(output_rate)
        self._chunk_ms = max(10, int(chunk_ms))
        self._tail_s = max(0.0, float(tail_ms) / 1000.0)
        self._queue_maxsize = max(4, int(queue_maxsize))

        self._play_lock = threading.Lock()
        self._play_buf = bytearray()
        self._last_play_ts: float = 0.0

        self._loop: asyncio.AbstractEventLoop | None = None
        self._mic_queue: asyncio.Queue[bytes | None] | None = None
        self._stopped = True
        self._in_stream: Any = None
        self._out_stream: Any = None

    @property
    def is_playing(self) -> bool:
        with self._play_lock:
            if len(self._play_buf) > 0:
                return True
            last_ts = self._last_play_ts
        return last_ts > 0.0 and (time.monotonic() - last_ts) <= self._tail_s

    def _enqueue_mic_chunk(self, chunk: bytes | None) -> None:
        q = self._mic_queue
        if q is None:
            return
        if chunk is not None and self._stopped:
            return
        if q.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            q.put_nowait(chunk)

    def _audio_in_callback(self, indata: Any, frames: int, time_info: Any, status: Any) -> None:
        _ = (frames, time_info, status)
        if self._stopped:
            return
        chunk = bytes(indata)
        if not chunk:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._enqueue_mic_chunk, chunk)

    def _audio_out_callback(self, outdata: Any, frames: int, time_info: Any, status: Any) -> None:
        _ = (frames, time_info, status)
        nbytes = len(outdata)
        with self._play_lock:
            avail = len(self._play_buf)
            if avail >= nbytes:
                outdata[:] = self._play_buf[:nbytes]
                del self._play_buf[:nbytes]
                self._last_play_ts = time.monotonic()
            elif avail > 0:
                outdata[:avail] = self._play_buf
                outdata[avail:] = b"\x00" * (nbytes - avail)
                self._play_buf.clear()
                self._last_play_ts = time.monotonic()
            else:
                outdata[:] = b"\x00" * nbytes

    async def start(self) -> None:
        if not self._stopped:
            return
        import sounddevice as sd  # Lazy import so headless systems never require PortAudio

        self._loop = asyncio.get_running_loop()
        self._mic_queue = asyncio.Queue(maxsize=self._queue_maxsize)
        self._stopped = False

        in_blocksize = max(1, int(round(self.input_rate * self._chunk_ms / 1000.0)))
        out_blocksize = max(1, int(round(self.output_rate * self._chunk_ms / 1000.0)))

        self._in_stream = sd.RawInputStream(
            samplerate=self.input_rate,
            blocksize=in_blocksize,
            channels=1,
            dtype="int16",
            callback=self._audio_in_callback,
        )
        self._out_stream = sd.RawOutputStream(
            samplerate=self.output_rate,
            blocksize=out_blocksize,
            channels=1,
            dtype="int16",
            callback=self._audio_out_callback,
        )
        self._in_stream.start()
        self._out_stream.start()

    async def stop(self) -> None:
        self._stopped = True
        for stream in (self._in_stream, self._out_stream):
            if stream is not None:
                with contextlib.suppress(Exception):
                    stream.stop()
                with contextlib.suppress(Exception):
                    stream.close()
        self._in_stream = None
        self._out_stream = None
        await self.clear_playback()
        self._enqueue_mic_chunk(None)

    async def read_mic_chunk(self) -> bytes | None:
        if self._mic_queue is None:
            return None
        if self._stopped and self._mic_queue.empty():
            return None
        return await self._mic_queue.get()

    async def write_speaker_chunk(self, pcm16_le: bytes, sample_rate: int = 24000) -> None:
        if self._stopped or not pcm16_le:
            return
        data = (
            _resample_pcm16le(pcm16_le, sample_rate, self.output_rate)
            if sample_rate != self.output_rate
            else pcm16_le
        )
        usable = len(data) & ~1
        if usable <= 0:
            return
        with self._play_lock:
            self._play_buf.extend(data[:usable])
            self._last_play_ts = time.monotonic()

    async def clear_playback(self) -> None:
        with self._play_lock:
            self._play_buf.clear()
            self._last_play_ts = 0.0


def _select_subprocess_commands(
    sys_platform: str,
    which_fn: Callable[[str], str | None],
    input_rate: int,
    output_rate: int,
) -> tuple[list[str] | None, list[str] | None, str, str]:
    """Select native OS audio capture & playback CLI commands without opening devices."""
    plat = (sys_platform or sys.platform).lower()

    if plat.startswith("linux"):
        if which_fn("pw-record") and which_fn("pw-play"):
            return (
                ["pw-record", "--rate", str(input_rate), "--channels", "1", "--format", "s16", "-"],
                ["pw-play", "--rate", str(output_rate), "--channels", "1", "--format", "s16", "-"],
                "pw-record",
                "pw-play",
            )
        if which_fn("parec") and which_fn("pacat"):
            return (
                ["parec", "--format=s16le", f"--rate={input_rate}", "--channels=1", "--raw"],
                ["pacat", "--playback", "--format=s16le", f"--rate={output_rate}", "--channels=1", "--raw"],
                "parec",
                "pacat",
            )
        if which_fn("arecord") and which_fn("aplay"):
            return (
                ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(input_rate), "-c", "1", "-"],
                ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(output_rate), "-c", "1", "-"],
                "arecord",
                "aplay",
            )
        if which_fn("ffmpeg") and which_fn("ffplay"):
            in_fmt = "pulse" if (which_fn("pactl") or which_fn("parec")) else "alsa"
            return (
                ["ffmpeg", "-loglevel", "quiet", "-f", in_fmt, "-i", "default", "-ac", "1", "-ar", str(input_rate), "-f", "s16le", "-"],
                ["ffplay", "-loglevel", "quiet", "-nodisp", "-fflags", "nobuffer", "-f", "s16le", "-ar", str(output_rate), "-ac", "1", "-"],
                "ffmpeg",
                "ffplay",
            )
        in_cmd = None
        out_cmd = None
        in_name = ""
        out_name = ""
        if which_fn("pw-record"):
            in_cmd = ["pw-record", "--rate", str(input_rate), "--channels", "1", "--format", "s16", "-"]
            in_name = "pw-record"
        elif which_fn("parec"):
            in_cmd = ["parec", "--format=s16le", f"--rate={input_rate}", "--channels=1", "--raw"]
            in_name = "parec"
        elif which_fn("arecord"):
            in_cmd = ["arecord", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(input_rate), "-c", "1", "-"]
            in_name = "arecord"
        elif which_fn("ffmpeg"):
            in_fmt = "pulse" if (which_fn("pactl") or which_fn("parec")) else "alsa"
            in_cmd = ["ffmpeg", "-loglevel", "quiet", "-f", in_fmt, "-i", "default", "-ac", "1", "-ar", str(input_rate), "-f", "s16le", "-"]
            in_name = "ffmpeg"

        if which_fn("pw-play"):
            out_cmd = ["pw-play", "--rate", str(output_rate), "--channels", "1", "--format", "s16", "-"]
            out_name = "pw-play"
        elif which_fn("pacat"):
            out_cmd = ["pacat", "--playback", "--format=s16le", f"--rate={output_rate}", "--channels=1", "--raw"]
            out_name = "pacat"
        elif which_fn("aplay"):
            out_cmd = ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(output_rate), "-c", "1", "-"]
            out_name = "aplay"
        elif which_fn("ffplay"):
            out_cmd = ["ffplay", "-loglevel", "quiet", "-nodisp", "-fflags", "nobuffer", "-f", "s16le", "-ar", str(output_rate), "-ac", "1", "-"]
            out_name = "ffplay"
        return (in_cmd, out_cmd, in_name, out_name)

    if plat == "darwin":
        in_cmd = None
        out_cmd = None
        in_name = ""
        out_name = ""
        if which_fn("ffmpeg"):
            in_cmd = [
                "ffmpeg", "-loglevel", "quiet", "-f", "avfoundation", "-i", ":0",
                "-ac", "1", "-ar", str(input_rate), "-f", "s16le", "-",
            ]
            in_name = "ffmpeg"
        elif which_fn("rec"):
            in_cmd = [
                "rec", "-q", "-t", "raw", "-r", str(input_rate),
                "-e", "signed-integer", "-b", "16", "-c", "1", "-",
            ]
            in_name = "rec"

        if which_fn("ffplay"):
            out_cmd = [
                "ffplay", "-loglevel", "quiet", "-nodisp", "-fflags", "nobuffer",
                "-f", "s16le", "-ar", str(output_rate), "-ac", "1", "-",
            ]
            out_name = "ffplay"
        elif which_fn("play"):
            out_cmd = [
                "play", "-q", "-t", "raw", "-r", str(output_rate),
                "-e", "signed-integer", "-b", "16", "-c", "1", "-",
            ]
            out_name = "play"
        return (in_cmd, out_cmd, in_name, out_name)

    if plat == "win32":
        in_cmd = None
        out_cmd = None
        in_name = ""
        out_name = ""
        if which_fn("ffmpeg"):
            in_cmd = [
                "ffmpeg", "-loglevel", "quiet", "-f", "dshow", "-i", "audio=default",
                "-ac", "1", "-ar", str(input_rate), "-f", "s16le", "-",
            ]
            in_name = "ffmpeg"
        if which_fn("ffplay"):
            out_cmd = [
                "ffplay", "-loglevel", "quiet", "-nodisp", "-fflags", "nobuffer",
                "-f", "s16le", "-ar", str(output_rate), "-ac", "1", "-",
            ]
            out_name = "ffplay"
        return (in_cmd, out_cmd, in_name, out_name)

    return (None, None, "", "")


class SubprocessAudioBackend(AudioBackend):
    """Zero-pip fallback AudioBackend backed by native OS audio CLIs."""

    name = "subprocess"

    def __init__(
        self,
        input_rate: int = 16000,
        output_rate: int = 24000,
        chunk_ms: int = 40,
        tail_ms: int = 120,
        sys_platform: str | None = None,
    ) -> None:
        self.input_rate = int(input_rate)
        self.output_rate = int(output_rate)
        self._chunk_bytes = max(320, int(round(self.input_rate * max(10, chunk_ms) / 1000.0)) * 2)
        self._tail_s = max(0.0, float(tail_ms) / 1000.0)
        self._sys_platform = sys_platform or sys.platform

        self._in_cmd: list[str] | None = None
        self._out_cmd: list[str] | None = None
        self._rec_proc: asyncio.subprocess.Process | None = None
        self._play_proc: asyncio.subprocess.Process | None = None
        self._play_lock = asyncio.Lock()
        self._playing_until: float = 0.0
        self._stopped = True
        self._stop_event = asyncio.Event()

    @property
    def is_playing(self) -> bool:
        return self._playing_until > 0.0 and time.monotonic() <= self._playing_until

    async def start(self) -> None:
        if not self._stopped:
            return
        self._stopped = False
        self._stop_event.clear()
        self._in_cmd, self._out_cmd, _, _ = _select_subprocess_commands(
            self._sys_platform,
            shutil.which,
            self.input_rate,
            self.output_rate,
        )
        if self._in_cmd is not None:
            with contextlib.suppress(OSError):
                self._rec_proc = await asyncio.create_subprocess_exec(
                    *self._in_cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )

    async def _ensure_play_proc(self) -> asyncio.subprocess.Process | None:
        if self._stopped or self._out_cmd is None:
            return None
        if self._play_proc is not None and self._play_proc.returncode is None:
            return self._play_proc
        try:
            self._play_proc = await asyncio.create_subprocess_exec(
                *self._out_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            return self._play_proc
        except OSError:
            self._play_proc = None
            return None

    async def _terminate_proc(self, proc: asyncio.subprocess.Process | None) -> None:
        if proc is None:
            return
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()

    async def stop(self) -> None:
        self._stopped = True
        self._stop_event.set()
        rec_proc = self._rec_proc
        self._rec_proc = None
        await self._terminate_proc(rec_proc)
        await self.clear_playback()

    async def read_mic_chunk(self) -> bytes | None:
        if self._stopped:
            return None
        proc = self._rec_proc
        if proc is None or proc.stdout is None:
            await self._stop_event.wait()
            return None
        try:
            data = await proc.stdout.readexactly(self._chunk_bytes)
            return data
        except asyncio.IncompleteReadError as exc:
            if exc.partial and not self._stopped:
                usable = len(exc.partial) & ~1
                if usable > 0:
                    return exc.partial[:usable]
            return None
        except (OSError, ValueError):
            return None

    async def write_speaker_chunk(self, pcm16_le: bytes, sample_rate: int = 24000) -> None:
        if self._stopped or not pcm16_le:
            return
        data = (
            _resample_pcm16le(pcm16_le, sample_rate, self.output_rate)
            if sample_rate != self.output_rate
            else pcm16_le
        )
        usable = len(data) & ~1
        if usable <= 0:
            return
        payload = data[:usable]

        async with self._play_lock:
            if self._stopped:
                return
            proc = await self._ensure_play_proc()
            if proc is None or proc.stdin is None:
                return
            try:
                proc.stdin.write(payload)
                await proc.stdin.drain()
                dur_s = len(payload) / float(max(1, self.output_rate * 2))
                now = time.monotonic()
                self._playing_until = max(self._playing_until, now) + dur_s + self._tail_s
            except (BrokenPipeError, ConnectionResetError, OSError):
                await self._terminate_proc(self._play_proc)
                self._play_proc = None
                self._playing_until = 0.0

    async def clear_playback(self) -> None:
        self._playing_until = 0.0
        proc = self._play_proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
        async with self._play_lock:
            proc = self._play_proc
            self._play_proc = None
            self._playing_until = 0.0
            await self._terminate_proc(proc)


class NullAudioBackend(AudioBackend):
    """No-op audio backend when physical microphone/speaker I/O is disabled or unavailable."""

    name = "null"

    def __init__(self, input_rate: int = 16000, output_rate: int = 24000) -> None:
        self.input_rate = int(input_rate)
        self.output_rate = int(output_rate)
        self._stop_event = asyncio.Event()

    @property
    def is_playing(self) -> bool:
        return False

    async def start(self) -> None:
        self._stop_event.clear()

    async def stop(self) -> None:
        self._stop_event.set()

    async def read_mic_chunk(self) -> bytes | None:
        await self._stop_event.wait()
        return None

    async def write_speaker_chunk(self, pcm16_le: bytes, sample_rate: int = 24000) -> None:
        _ = (pcm16_le, sample_rate)

    async def clear_playback(self) -> None:
        return


class MemoryAudioBackend(AudioBackend):
    """Deterministic in-memory AudioBackend for unit and E2E tests."""

    name = "memory"

    def __init__(self, input_rate: int = 16000, output_rate: int = 24000) -> None:
        self.input_rate = int(input_rate)
        self.output_rate = int(output_rate)
        self._mic_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.speaker_chunks: list[bytes] = []
        self.clear_count: int = 0
        self._playing: bool = False
        self._started: bool = False
        self._stopped: bool = False

    @property
    def is_playing(self) -> bool:
        return self._playing

    @is_playing.setter
    def is_playing(self, value: bool) -> None:
        self._playing = bool(value)

    def set_playing(self, value: bool) -> None:
        self._playing = bool(value)

    def push_mic_pcm(self, pcm16_le: bytes) -> None:
        self._mic_queue.put_nowait(pcm16_le)

    def close_mic(self) -> None:
        self._mic_queue.put_nowait(None)

    async def start(self) -> None:
        self._started = True
        self._stopped = False

    async def stop(self) -> None:
        self._stopped = True
        self._playing = False
        self._mic_queue.put_nowait(None)

    async def read_mic_chunk(self) -> bytes | None:
        if self._stopped and self._mic_queue.empty():
            return None
        return await self._mic_queue.get()

    async def write_speaker_chunk(self, pcm16_le: bytes, sample_rate: int = 24000) -> None:
        if not pcm16_le:
            return
        data = (
            _resample_pcm16le(pcm16_le, sample_rate, self.output_rate)
            if sample_rate != self.output_rate
            else pcm16_le
        )
        if data:
            self.speaker_chunks.append(data)

    async def clear_playback(self) -> None:
        self.clear_count += 1
        self._playing = False


def _has_sounddevice() -> bool:
    return importlib.util.find_spec("sounddevice") is not None


def _sounddevice_fix(plat: str) -> str:
    if plat == "darwin":
        return "pip install 'skygravity[audio]' (and 'brew install portaudio' if PortAudio is missing)"
    if plat.startswith("linux"):
        return "pip install 'skygravity[audio]' (or install portaudio via your package manager)"
    return "pip install 'skygravity[audio]'"


def _subprocess_fix(plat: str) -> str:
    if plat == "darwin":
        return "Install ffmpeg (ffplay) or sox (rec/play) via 'brew install ffmpeg'."
    if plat == "win32":
        return "Install ffmpeg and ffplay and ensure both are on PATH."
    return "Install PipeWire (pw-record/pw-play), PulseAudio (parec/pacat), ALSA (arecord/aplay), or ffmpeg."


def detect_audio_backend(
    preferred: str = "auto",
    sys_platform: str | None = None,
) -> dict[str, Any]:
    """Detect available audio backend without opening hardware streams."""
    plat = (sys_platform or sys.platform).lower()
    pref = (preferred or "auto").strip().lower()

    if pref == "null":
        return {
            "ok": True,
            "backend": "null",
            "detail": "null backend selected (audio disabled)",
            "fix": "",
        }

    has_sd = _has_sounddevice()
    in_cmd, out_cmd, in_name, out_name = _select_subprocess_commands(plat, shutil.which, 16000, 24000)
    has_sub = bool(in_cmd and out_cmd)

    if pref == "sounddevice":
        if has_sd:
            return {
                "ok": True,
                "backend": "sounddevice",
                "detail": "sounddevice available (RawInputStream/RawOutputStream)",
                "fix": "",
            }
        return {
            "ok": False,
            "backend": "sounddevice",
            "detail": "sounddevice package is not installed",
            "fix": _sounddevice_fix(plat),
        }

    if pref == "subprocess":
        if has_sub:
            return {
                "ok": True,
                "backend": "subprocess",
                "detail": f"native CLI tools ready (input={in_name}, output={out_name})",
                "fix": "",
            }
        missing = []
        if not in_cmd:
            missing.append("input")
        if not out_cmd:
            missing.append("output")
        return {
            "ok": False,
            "backend": "subprocess",
            "detail": f"missing native CLI audio tools ({', '.join(missing)})",
            "fix": _subprocess_fix(plat),
        }

    # preferred == "auto"
    if has_sd:
        return {
            "ok": True,
            "backend": "sounddevice",
            "detail": "sounddevice available (RawInputStream/RawOutputStream)",
            "fix": "",
        }
    if has_sub:
        return {
            "ok": True,
            "backend": "subprocess",
            "detail": f"native CLI fallback ready (input={in_name}, output={out_name})",
            "fix": "",
        }
    return {
        "ok": False,
        "backend": "null",
        "detail": "neither sounddevice nor native CLI audio pair found",
        "fix": f"{_sounddevice_fix(plat)}; or {_subprocess_fix(plat)}",
    }


def create_audio_backend(
    preferred: str = "auto",
    input_rate: int = 16000,
    output_rate: int = 24000,
) -> AudioBackend:
    """Create the selected or auto-detected AudioBackend instance."""
    pref = (preferred or "auto").strip().lower()
    if pref == "null":
        return NullAudioBackend(input_rate=input_rate, output_rate=output_rate)
    if pref == "memory":
        return MemoryAudioBackend(input_rate=input_rate, output_rate=output_rate)
    if pref == "sounddevice":
        return SoundDeviceAudioBackend(input_rate=input_rate, output_rate=output_rate)
    if pref == "subprocess":
        return SubprocessAudioBackend(input_rate=input_rate, output_rate=output_rate)

    diag = detect_audio_backend("auto")
    chosen = diag.get("backend", "null")
    if chosen == "sounddevice":
        return SoundDeviceAudioBackend(input_rate=input_rate, output_rate=output_rate)
    if chosen == "subprocess":
        return SubprocessAudioBackend(input_rate=input_rate, output_rate=output_rate)
    return NullAudioBackend(input_rate=input_rate, output_rate=output_rate)


__all__ = [
    "AudioBackend",
    "MemoryAudioBackend",
    "NullAudioBackend",
    "SoundDeviceAudioBackend",
    "SubprocessAudioBackend",
    "create_audio_backend",
    "detect_audio_backend",
    "parse_pcm_sample_rate",
]

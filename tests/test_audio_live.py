"""Unit and E2E tests for skygravity.runtime.audio_io and skygravity.runtime.live_runner."""

from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import io
import json
import math
import sys
import types
import unittest
from typing import Any
from unittest import mock

from skygravity.cli import main as cli_main
from skygravity.core.contracts import LiveEvent
from skygravity.drivers.mock import MockOSDriver
from skygravity.providers.gemini_live import GeminiLiveClient, LiveSessionConfig, LocalVADGate
from skygravity.runtime.audio_io import (
    MemoryAudioBackend,
    NullAudioBackend,
    SoundDeviceAudioBackend,
    SubprocessAudioBackend,
    create_audio_backend,
    detect_audio_backend,
    parse_pcm_sample_rate,
)
from skygravity.runtime.live_runner import LiveRunnerConfig, LiveSessionRunner
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


def _make_pcm16_sine(
    freq_hz: float = 440.0,
    amplitude: int = 8000,
    samples: int = 640,
    rate: int = 16000,
) -> bytes:
    arr = array.array(
        "h",
        [int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / rate)) for i in range(samples)],
    )
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def _make_pcm16_silence(samples: int = 640) -> bytes:
    return b"\x00\x00" * samples


class ScriptedWSTransport:
    """Async queue-backed AsyncWSTransport for deterministic full-duplex tests."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.sent_event = asyncio.Event()
        self.incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.closed = False

    def push_server_msg(self, msg: dict[str, Any] | None) -> None:
        self.incoming.put_nowait(msg)

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("transport closed")
        self.sent.append(payload)
        self.sent_event.set()

    async def recv_json(self) -> dict[str, Any] | None:
        if self.closed and self.incoming.empty():
            return None
        return await self.incoming.get()

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(None)


async def _wait_until(predicate: Any, timeout: float = 2.0, step: float = 0.01) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Condition was not met before timeout")
        await asyncio.sleep(step)


class AudioHelpersAndDetectionTests(unittest.TestCase):
    def test_parse_pcm_sample_rate(self) -> None:
        self.assertEqual(parse_pcm_sample_rate("audio/pcm;rate=24000"), 24000)
        self.assertEqual(parse_pcm_sample_rate("audio/pcm; rate=16000; channels=1"), 16000)
        self.assertEqual(parse_pcm_sample_rate("audio/L16;RATE=48000"), 48000)
        self.assertEqual(parse_pcm_sample_rate("audio/pcm", default=24000), 24000)
        self.assertEqual(parse_pcm_sample_rate("", default=16000), 16000)
        self.assertEqual(parse_pcm_sample_rate("audio/pcm;rate=notanint", default=22050), 22050)
        self.assertEqual(parse_pcm_sample_rate("audio/pcm;rate=0", default=24000), 24000)

    def test_detect_audio_backend_across_platforms(self) -> None:
        with mock.patch("skygravity.runtime.audio_io._has_sounddevice", return_value=True):
            res = detect_audio_backend("auto", sys_platform="linux")
            self.assertTrue(res["ok"])
            self.assertEqual(res["backend"], "sounddevice")

        def _which_map(tools: set[str]):
            return lambda name: f"/usr/bin/{name}" if name in tools else None

        with mock.patch("skygravity.runtime.audio_io._has_sounddevice", return_value=False):
            with mock.patch("shutil.which", side_effect=_which_map({"pw-record", "pw-play"})):
                res = detect_audio_backend("auto", sys_platform="linux")
                self.assertTrue(res["ok"])
                self.assertEqual(res["backend"], "subprocess")
                self.assertIn("pw-record", res["detail"])
                self.assertIn("pw-play", res["detail"])

            with mock.patch("shutil.which", side_effect=_which_map({"arecord", "aplay"})):
                res = detect_audio_backend("auto", sys_platform="linux")
                self.assertTrue(res["ok"])
                self.assertEqual(res["backend"], "subprocess")
                self.assertIn("arecord", res["detail"])

            with mock.patch("shutil.which", side_effect=_which_map({"ffmpeg", "ffplay"})):
                res_mac = detect_audio_backend("auto", sys_platform="darwin")
                self.assertTrue(res_mac["ok"])
                self.assertEqual(res_mac["backend"], "subprocess")

                res_win = detect_audio_backend("auto", sys_platform="win32")
                self.assertTrue(res_win["ok"])
                self.assertEqual(res_win["backend"], "subprocess")

            with mock.patch("shutil.which", side_effect=_which_map({"rec", "play"})):
                res_sox = detect_audio_backend("auto", sys_platform="darwin")
                self.assertTrue(res_sox["ok"])
                self.assertEqual(res_sox["backend"], "subprocess")
                self.assertIn("rec", res_sox["detail"])

            with mock.patch("shutil.which", return_value=None):
                res_none = detect_audio_backend("auto", sys_platform="darwin")
                self.assertFalse(res_none["ok"])
                self.assertEqual(res_none["backend"], "null")
                self.assertIn("portaudio", res_none["fix"].lower())

        res_null = detect_audio_backend("null")
        self.assertTrue(res_null["ok"])
        self.assertEqual(res_null["backend"], "null")

        self.assertIsInstance(create_audio_backend("null"), NullAudioBackend)
        self.assertIsInstance(create_audio_backend("memory"), MemoryAudioBackend)
        self.assertIsInstance(create_audio_backend("sounddevice"), SoundDeviceAudioBackend)
        self.assertIsInstance(create_audio_backend("subprocess"), SubprocessAudioBackend)

    def test_doctor_includes_audio_io_check(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["doctor", "--json", "--platform", "mock"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["ok"])
        check_names = {c["name"] for c in report["checks"]}
        self.assertIn("audio_io", check_names)


class AudioBackendUnitTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_audio_backend_read_write_resample_clear(self) -> None:
        audio = MemoryAudioBackend(input_rate=16000, output_rate=24000)
        await audio.start()

        mic_pcm = _make_pcm16_sine(amplitude=5000, samples=320, rate=16000)
        audio.push_mic_pcm(mic_pcm)
        audio.close_mic()

        self.assertEqual(await audio.read_mic_chunk(), mic_pcm)
        self.assertIsNone(await audio.read_mic_chunk())

        # Matching output rate (24kHz -> 24kHz): stored unchanged
        spk_24k = _make_pcm16_sine(amplitude=4000, samples=480, rate=24000)
        await audio.write_speaker_chunk(spk_24k, sample_rate=24000)
        self.assertEqual(audio.speaker_chunks[-1], spk_24k)

        # Resampling (16kHz -> 24kHz): 320 samples -> 480 samples (960 bytes)
        spk_16k = _make_pcm16_sine(amplitude=4000, samples=320, rate=16000)
        await audio.write_speaker_chunk(spk_16k, sample_rate=16000)
        self.assertEqual(len(audio.speaker_chunks[-1]), 480 * 2)

        # Simulate is_playing & clear_playback
        self.assertFalse(audio.is_playing)
        audio.set_playing(True)
        self.assertTrue(audio.is_playing)
        await audio.clear_playback()
        self.assertFalse(audio.is_playing)
        self.assertEqual(audio.clear_count, 1)

        await audio.stop()

    async def test_null_audio_backend_unblocks_on_stop(self) -> None:
        audio = NullAudioBackend()
        await audio.start()
        self.assertFalse(audio.is_playing)
        await audio.write_speaker_chunk(b"\x01\x02" * 100, sample_rate=24000)
        await audio.clear_playback()

        read_task = asyncio.create_task(audio.read_mic_chunk())
        await asyncio.sleep(0.01)
        await audio.stop()
        self.assertIsNone(await asyncio.wait_for(read_task, timeout=1.0))

    async def test_sounddevice_backend_ring_buffer_clear_and_queue_overflow(self) -> None:
        created_streams: list[Any] = []

        class FakeRawStream:
            def __init__(self, **kwargs: Any) -> None:
                self.kwargs = kwargs
                self.callback = kwargs["callback"]
                self.started = False
                self.stopped = False
                self.closed = False
                created_streams.append(self)

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stopped = True

            def close(self) -> None:
                self.closed = True

        fake_sd = types.SimpleNamespace(
            RawInputStream=FakeRawStream,
            RawOutputStream=FakeRawStream,
        )

        with mock.patch.dict(sys.modules, {"sounddevice": fake_sd}):
            backend = SoundDeviceAudioBackend(input_rate=16000, output_rate=24000, queue_maxsize=4)
            await backend.start()
            in_stream, out_stream = created_streams

            self.assertEqual(in_stream.kwargs["dtype"], "int16")
            self.assertEqual(in_stream.kwargs["channels"], 1)
            self.assertEqual(out_stream.kwargs["dtype"], "int16")
            self.assertEqual(out_stream.kwargs["channels"], 1)

            # Speaker write + output callback underrun silence fill
            pcm = b"\x11\x22" * 100  # 200 bytes
            await backend.write_speaker_chunk(pcm, sample_rate=24000)
            self.assertTrue(backend.is_playing)

            out_buf = bytearray(300)
            out_stream.callback(memoryview(out_buf), 150, None, None)
            self.assertEqual(bytes(out_buf[:200]), pcm)
            self.assertEqual(bytes(out_buf[200:]), b"\x00" * 100)

            # Barge-in clear_playback clears buffer in O(1) and stops is_playing
            await backend.write_speaker_chunk(pcm, sample_rate=24000)
            await backend.clear_playback()
            self.assertFalse(backend.is_playing)
            out_buf2 = bytearray(100)
            out_stream.callback(memoryview(out_buf2), 50, None, None)
            self.assertEqual(bytes(out_buf2), b"\x00" * 100)

            # Mic overflow drops oldest without blocking
            for idx in range(6):
                in_stream.callback(bytes([idx]) * 16, 8, None, None)
            await asyncio.sleep(0.01)
            chunks = [await backend.read_mic_chunk() for _ in range(4)]
            self.assertEqual([c[0] for c in chunks if c is not None], [2, 3, 4, 5])

            await backend.stop()
            self.assertTrue(in_stream.closed)
            self.assertTrue(out_stream.closed)
            self.assertIsNone(await backend.read_mic_chunk())


class LiveSessionRunnerE2ETests(unittest.IsolatedAsyncioTestCase):
    async def test_pre_stopped_session_does_not_start_io(self) -> None:
        audio = mock.Mock(start=mock.AsyncMock())
        client = mock.Mock(connect=mock.AsyncMock())
        orch = mock.Mock(observe=mock.AsyncMock())
        stopped = asyncio.Event()
        stopped.set()

        result = await LiveSessionRunner(orch, client, audio).run(stopped)

        self.assertEqual(result["deltas_sent"], 0)
        audio.start.assert_not_awaited()
        client.connect.assert_not_awaited()
        orch.observe.assert_not_awaited()

    async def test_scene_pump_error_stops_session_and_closes_resources(self) -> None:
        async def parked():
            await asyncio.Event().wait()

        async def events():
            await parked()
            if False:
                yield None

        ob = types.SimpleNamespace(
            scene_revision=0, app_name="Demo", window_title="Window",
            focused_id=None, nodes=[], frame=None,
        )
        orch = mock.Mock(
            state="running",
            check_interrupts=mock.Mock(return_value=None),
            observe=mock.AsyncMock(side_effect=[(ob, None), RuntimeError("capture failed")]),
        )
        client = mock.Mock(
            connected=True, events=events, close=mock.AsyncMock(),
            send_text_command=mock.AsyncMock(),
        )
        audio = mock.Mock(
            start=mock.AsyncMock(), stop=mock.AsyncMock(), read_mic_chunk=parked,
        )
        runner = LiveSessionRunner(orch, client, audio, LiveRunnerConfig(delta_hz=100))
        task = asyncio.create_task(runner.run())
        try:
            # A timeout must not cancel run() and thereby manufacture the error we expect.
            done, _ = await asyncio.wait({task}, timeout=1.0)
            self.assertIn(task, done)
            with self.assertRaisesRegex(RuntimeError, "capture failed"):
                task.result()
            audio.stop.assert_awaited_once()
            client.close.assert_awaited_once()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_full_duplex_vad_barge_in_4hz_delta_tool_call_and_go_away_rotation(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver)
        audio = MemoryAudioBackend(input_rate=16000, output_rate=24000)

        tr1 = ScriptedWSTransport()
        tr2 = ScriptedWSTransport()
        transports = [tr1, tr2]

        # hangover_s=0.0 keeps VAD transitions deterministic in fast unit tests
        vad = LocalVADGate(rms_threshold=0.012, hangover_s=0.0)
        client = GeminiLiveClient(
            cfg=LiveSessionConfig(max_fps=10.0),
            transport_factory=lambda: transports.pop(0),
            vad=vad,
        )
        seen_events: list[LiveEvent] = []
        runner = LiveSessionRunner(
            orch=orch,
            client=client,
            audio=audio,
            cfg=LiveRunnerConfig(
                delta_hz=25.0,
                half_duplex=False,
                barge_in_rms_multiplier=1.8,
                send_initial_frame=True,
            ),
            on_event=seen_events.append,
        )

        stop_event = asyncio.Event()
        run_task = asyncio.create_task(runner.run(stop_event=stop_event))

        # Wait for setup + initial clientContent
        await _wait_until(lambda: len(tr1.sent) >= 2)
        self.assertIn("setup", tr1.sent[0])
        self.assertIn("clientContent", tr1.sent[1])

        # 1. Silent PCM16 is gated by VAD; voiced PCM16 streams to WSS
        silence = _make_pcm16_silence(640)
        audio.push_mic_pcm(silence)
        await _wait_until(lambda: client.audio_chunks_skipped_vad >= 1)

        voiced = _make_pcm16_sine(amplitude=4000, samples=640, rate=16000)  # RMS ~ 0.086
        audio.push_mic_pcm(voiced)
        await _wait_until(
            lambda: any("realtimeInput" in m and "audio" in m["realtimeInput"] for m in tr1.sent)
        )
        audio_msgs = [m for m in tr1.sent if "realtimeInput" in m and "audio" in m["realtimeInput"]]
        self.assertEqual(len(audio_msgs), 1)
        self.assertEqual(audio_msgs[0]["realtimeInput"]["audio"]["mimeType"], "audio/pcm;rate=16000")

        # 2. Server audio_out -> speaker; echo guard drops quiet bleed while playing, allows loud barge-in
        spk_pcm = _make_pcm16_sine(amplitude=3000, samples=480, rate=24000)
        tr1.push_server_msg(
            {
                "serverContent": {
                    "modelTurn": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "audio/pcm;rate=24000",
                                    "data": base64.b64encode(spk_pcm).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            }
        )
        await _wait_until(lambda: len(audio.speaker_chunks) == 1)
        self.assertEqual(audio.speaker_chunks[0], spk_pcm)

        audio.set_playing(True)
        # Quiet speaker bleed: amplitude=650 -> RMS ~ 0.014 (above 0.012, below 0.012*1.8=0.0216)
        bleed = _make_pcm16_sine(amplitude=650, samples=640, rate=16000)
        prev_skipped = client.audio_chunks_skipped_vad
        audio.push_mic_pcm(bleed)
        await _wait_until(lambda: client.audio_chunks_skipped_vad > prev_skipped)
        self.assertEqual(len([m for m in tr1.sent if "realtimeInput" in m and "audio" in m["realtimeInput"]]), 1)

        # Loud human barge-in: amplitude=5000 -> RMS ~ 0.108 (>= 0.0216)
        barge_in = _make_pcm16_sine(amplitude=5000, samples=640, rate=16000)
        audio.push_mic_pcm(barge_in)
        await _wait_until(
            lambda: len([m for m in tr1.sent if "realtimeInput" in m and "audio" in m["realtimeInput"]]) == 2
        )

        # Server interrupted flushes playback immediately
        tr1.push_server_msg({"serverContent": {"interrupted": True}})
        await _wait_until(lambda: audio.clear_count >= 1)
        self.assertFalse(audio.is_playing)

        # 3. Modifying MockOSDriver widget causes 4Hz pump to send [UI_DELTA]
        driver._widgets[0].value = "Observed Change"
        await _wait_until(
            lambda: any(
                "realtimeInput" in m and str(m["realtimeInput"].get("text", "")).startswith("[UI_DELTA] ")
                for m in tr1.sent
            )
        )

        # 4. Server toolCall (act -> fill #<title_id> "Voice Dictated Title") updates MockOSDriver and sends toolResponse
        title_id = next(n.id for n in orch.scene_graph.nodes.values() if n.label == "タイトル")
        tr1.push_server_msg(
            {
                "toolCall": {
                    "functionCalls": [
                        {
                            "id": "call_fill_1",
                            "name": "act",
                            "args": {"lines": [f'fill #{title_id} "Voice Dictated Title"']},
                        }
                    ]
                }
            }
        )
        await _wait_until(lambda: any("toolResponse" in m for m in tr1.sent))
        self.assertEqual(driver._widgets[1].value, "Voice Dictated Title")
        tool_resp = next(m["toolResponse"]["functionResponses"][0] for m in tr1.sent if "toolResponse" in m)
        self.assertEqual(tool_resp["id"], "call_fill_1")
        self.assertTrue(tool_resp["response"]["ok"])

        # 5. Server goAway triggers rotate_session() and event pump continues on tr2 seamlessly
        tr1.push_server_msg({"sessionResumptionUpdate": {"newHandle": "handle_rot_1", "resumable": True}})
        tr1.push_server_msg({"goAway": {"timeLeft": "5s"}})

        await _wait_until(lambda: len(tr2.sent) >= 1 and tr1.closed)
        self.assertEqual(tr2.sent[0]["setup"]["sessionResumption"], {"handle": "handle_rot_1"})

        spk_pcm_2 = _make_pcm16_sine(amplitude=2500, samples=480, rate=24000)
        tr2.push_server_msg(
            {
                "serverContent": {
                    "outputTranscription": {"text": "Resumed seamlessly", "finished": True},
                    "modelTurn": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "audio/pcm;rate=24000",
                                    "data": base64.b64encode(spk_pcm_2).decode("ascii"),
                                }
                            }
                        ]
                    },
                }
            }
        )
        await _wait_until(lambda: len(audio.speaker_chunks) == 2)
        self.assertIn("Resumed seamlessly", [e.text for e in seen_events if e.kind == "transcript_out"])

        # Close tr2 so runner exits cleanly
        tr2.push_server_msg(None)
        telemetry = await asyncio.wait_for(run_task, timeout=2.0)

        self.assertGreaterEqual(telemetry["deltas_sent"], 1)
        self.assertEqual(telemetry["audio_in_sent"], 2)
        self.assertEqual(telemetry["audio_out_chunks"], 2)
        self.assertEqual(telemetry["barge_ins"], 1)
        self.assertEqual(telemetry["rotations"], 1)

    async def test_half_duplex_skips_mic_while_playing(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver)
        audio = MemoryAudioBackend()
        tr = ScriptedWSTransport()
        client = GeminiLiveClient(
            transport=tr,
            vad=LocalVADGate(rms_threshold=0.012, hangover_s=0.0),
        )
        runner = LiveSessionRunner(
            orch=orch,
            client=client,
            audio=audio,
            cfg=LiveRunnerConfig(delta_hz=20.0, half_duplex=True, send_initial_frame=False),
        )
        run_task = asyncio.create_task(runner.run())
        await _wait_until(lambda: len(tr.sent) >= 2)

        audio.set_playing(True)
        loud = _make_pcm16_sine(amplitude=8000, samples=640, rate=16000)
        audio.push_mic_pcm(loud)
        await _wait_until(lambda: client.audio_chunks_skipped_vad >= 1)
        self.assertEqual(client.audio_chunks_sent, 0)

        audio.set_playing(False)
        audio.push_mic_pcm(loud)
        await _wait_until(lambda: client.audio_chunks_sent == 1)

        tr.push_server_msg(None)
        telemetry = await asyncio.wait_for(run_task, timeout=2.0)
        self.assertEqual(telemetry["audio_in_sent"], 1)


if __name__ == "__main__":
    unittest.main()

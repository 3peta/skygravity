"""Unit tests for skygravity.providers (Gemini Live, Decisions API, Vision Grounder)."""

from __future__ import annotations

import array
import asyncio
import base64
import json
import math
import time
import unittest
import urllib.error
from typing import Any

import wsproto
import wsproto.events

from skygravity.core.contracts import (
    BBoxPx,
    DecisionQuestion,
    Frame,
    SceneDelta,
    SceneNode,
)
from skygravity.providers import (
    DEFAULT_DECIDER_MODEL,
    DEFAULT_GROUNDER_MODEL,
    DEFAULT_LIVE_MODEL,
    DEFAULT_LIVE_TOOLS,
    GeminiDecisionClient,
    GeminiLiveClient,
    GeminiVisionGrounder,
    LiveSessionConfig,
    LocalVADGate,
    OfflineHeuristicDecider,
    WsProtoAsyncTransport,
    build_live_ws_url,
    build_setup_payload,
)


def _make_pcm16_sine(freq_hz: float = 440.0, amplitude: int = 8000, samples: int = 320, rate: int = 16000) -> bytes:
    arr = array.array(
        "h",
        [int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / rate)) for i in range(samples)],
    )
    return arr.tobytes()


def _make_pcm16_silence(samples: int = 320) -> bytes:
    return b"\x00\x00" * samples


class MockWSTransport:
    """In-memory AsyncWSTransport for deterministic GeminiLiveClient tests."""

    def __init__(self, incoming: list[dict[str, Any] | None] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: list[dict[str, Any] | None] = list(incoming or [])
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(payload)

    async def recv_json(self) -> dict[str, Any] | None:
        if not self.incoming:
            return None
        return self.incoming.pop(0)

    async def close(self) -> None:
        self.closed = True


class SetupAndURLTests(unittest.TestCase):
    def test_build_live_ws_url(self) -> None:
        self.assertEqual(
            build_live_ws_url(),
            "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent",
        )
        self.assertEqual(
            build_live_ws_url("http://localhost:8080/v1alpha", api_key="secret_k"),
            "ws://localhost:8080/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContent?key=secret_k",
        )

    def test_build_setup_payload_contains_non_blocking_compression_resumption(self) -> None:
        cfg = LiveSessionConfig(
            thinking_level="LOW",
            proactive_video=True,
        )
        payload = build_setup_payload(
            cfg,
            system_instruction="Guide safely.",
            tools=DEFAULT_LIVE_TOOLS,
            resumption_handle="resume_tok_123",
        )
        setup = payload["setup"]
        self.assertEqual(setup["model"], f"models/{DEFAULT_LIVE_MODEL}")
        self.assertEqual(setup["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")
        self.assertEqual(setup["generationConfig"]["mediaResolution"], "MEDIA_RESOLUTION_LOW")
        self.assertEqual(setup["contextWindowCompression"], {"slidingWindow": {}})
        self.assertEqual(setup["sessionResumption"], {"handle": "resume_tok_123"})
        self.assertEqual(setup["proactivity"], {"proactiveVideo": True})

        decls = setup["tools"][0]["functionDeclarations"]
        names = [d["name"] for d in decls]
        self.assertEqual(names, ["act", "find", "check", "draw", "say", "delegate"])
        for decl in decls:
            self.assertEqual(decl["behavior"], "NON_BLOCKING")


class LocalVADGateTests(unittest.TestCase):
    def test_silence_suppression_hangover_and_ptt(self) -> None:
        vad = LocalVADGate(rms_threshold=0.012, hangover_s=0.40)
        silence = _make_pcm16_silence(320)
        voice = _make_pcm16_sine(amplitude=6000, samples=320)

        self.assertFalse(vad.should_stream(silence, now=1.0))
        self.assertTrue(vad.should_stream(voice, now=2.0))
        # Within 0.40s hangover: still streams silence
        self.assertTrue(vad.should_stream(silence, now=2.35))
        # Past 0.40s hangover: drops silence
        self.assertFalse(vad.should_stream(silence, now=2.45))

        # PTT override streams silence
        vad.push_to_talk_active = True
        self.assertTrue(vad.should_stream(silence, now=5.0))
        vad.push_to_talk_active = False
        self.assertFalse(vad.should_stream(silence, now=5.1))

    def test_rms_speed(self) -> None:
        chunk = _make_pcm16_sine(samples=320)
        t0 = time.perf_counter()
        for _ in range(100):
            LocalVADGate.compute_rms(chunk)
        elapsed_per_call_ms = ((time.perf_counter() - t0) / 100.0) * 1000.0
        self.assertLess(elapsed_per_call_ms, 0.5)


class GeminiLiveClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_hybrid_streaming_rate_limit_vad_and_text_turn(self) -> None:
        clock = [100.0]
        tr = MockWSTransport()
        client = GeminiLiveClient(
            api_key="test-key",
            transport=tr,
            time_fn=lambda: clock[0],
        )
        await client.connect()
        self.assertEqual(len(tr.sent), 1)
        self.assertIn("setup", tr.sent[0])

        # Empty delta is skipped
        empty_delta = SceneDelta(rev=1, prev_rev=1, transition="none")
        self.assertFalse(await client.send_scene_delta(empty_delta))

        # Non-empty SceneDelta streams immediately without 1fps throttle
        node = SceneNode(
            id="e_btn",
            role="button",
            label="Save",
            norm_box=(100, 100, 80, 40),
            bbox_px=BBoxPx(100, 100, 80, 40),
        )
        delta = SceneDelta(rev=2, prev_rev=1, transition="elements_mutated", added=[node.to_wire_dict()])
        self.assertTrue(await client.send_scene_delta(delta))
        self.assertTrue(tr.sent[-1]["realtimeInput"]["text"].startswith("[UI_DELTA] "))

        # Frame 1fps cap
        frame = Frame(jpeg_bytes=b"jpg1", width=640, height=360, timestamp=100.0, seq=1)
        self.assertTrue(await client.send_frame(frame))
        clock[0] = 100.4
        self.assertFalse(await client.send_frame(frame))
        self.assertEqual(client.frames_sent, 1)
        self.assertEqual(client.frames_dropped_rate_limit, 1)

        # Force bypasses 1fps cap; advancing >=1.0s also allows frame
        self.assertTrue(await client.send_frame(frame, force=True))
        clock[0] = 101.5
        self.assertTrue(await client.send_frame(frame))
        self.assertEqual(client.frames_sent, 3)

        # Audio VAD gating + 48kHz -> 16kHz resampling
        self.assertFalse(await client.send_audio(_make_pcm16_silence(320), sample_rate=16000))
        self.assertEqual(client.audio_chunks_skipped_vad, 1)
        voiced_48k = _make_pcm16_sine(amplitude=8000, samples=960, rate=48000)
        self.assertTrue(await client.send_audio(voiced_48k, sample_rate=48000))
        self.assertEqual(client.audio_chunks_sent, 1)
        audio_msg = tr.sent[-1]["realtimeInput"]["audio"]
        self.assertEqual(audio_msg["mimeType"], "audio/pcm;rate=16000")
        decoded_pcm = base64.b64decode(audio_msg["data"])
        self.assertEqual(len(decoded_pcm), 320 * 2)

        # Ordered clientContent text command
        await client.send_text_command("Click Save", scene_json='{"rev":2}', frame=frame)
        cc = tr.sent[-1]["clientContent"]
        self.assertTrue(cc["turnComplete"])
        parts = cc["turns"][0]["parts"]
        self.assertEqual(len(parts), 3)
        self.assertIn("inlineData", parts[0])
        self.assertTrue(parts[1]["text"].startswith("[UI_SCENE] "))
        self.assertEqual(parts[2]["text"], "Click Save")

        # Tool response with SILENT scheduling
        await client.send_tool_response("c1", "act", {"ok": True}, silent=True)
        fr = tr.sent[-1]["toolResponse"]["functionResponses"][0]
        self.assertEqual(fr["scheduling"], "SILENT")
        self.assertEqual(fr["id"], "c1")

    async def test_events_tool_cancel_thought_skip_and_go_away_rotation(self) -> None:
        clock = [50.0]
        tr1 = MockWSTransport(
            incoming=[
                {"setupComplete": {}},
                {"sessionResumptionUpdate": {"newHandle": "handle_v1", "resumable": True}},
                {"voiceActivity": {"voiceActivityType": "ACTIVITY_START"}},
                {
                    "serverContent": {
                        "inputTranscription": {"text": "open notes", "finished": True},
                        "outputTranscription": {"text": "Opening", "finished": False},
                        "modelTurn": {
                            "parts": [
                                {"text": "internal reasoning", "thought": True},
                                {"text": "Sure."},
                                {"inlineData": {"mimeType": "audio/pcm", "data": base64.b64encode(b"\x01\x02").decode()}},
                            ]
                        },
                        "interrupted": True,
                        "turnComplete": True,
                    }
                },
                {"toolCall": {"functionCalls": [{"id": "tc_1", "name": "act", "args": {"lines": ["click #e_1"]}}]}},
                {"toolCallCancellation": {"ids": ["tc_1"]}},
                {"goAway": {"timeLeft": "30s"}},
                {"usageMetadata": {"totalTokenCount": 42}},
            ]
        )
        tr2 = MockWSTransport(incoming=[{"setupComplete": {}}])
        transports = [tr1, tr2]

        client = GeminiLiveClient(
            transport_factory=lambda: transports.pop(0),
            time_fn=lambda: clock[0],
        )
        await client.connect()

        events = [ev async for ev in client.events()]
        kinds = [e.kind for e in events]
        self.assertEqual(
            kinds,
            [
                "ready",
                "activity",
                "transcript_in",
                "transcript_out",
                "transcript_out",
                "audio_out",
                "interrupted",
                "turn_complete",
                "tool_call",
                "tool_cancel",
                "go_away",
                "usage",
                "closed",
            ],
        )
        # Ensure thought=True part was skipped
        self.assertNotIn("internal reasoning", [e.text for e in events])
        self.assertEqual(events[8].name, "act")
        self.assertEqual(events[9].call_id, "tc_1")
        self.assertEqual(client.resumption_handle, "handle_v1")

        # Rotate session on goAway: uses handle_v1 in new setup payload
        await client.rotate_session()
        self.assertTrue(tr1.closed)
        self.assertEqual(tr2.sent[0]["setup"]["sessionResumption"], {"handle": "handle_v1"})

        # Verify 2-hour TTL expiry
        clock[0] += 7201.0
        self.assertIsNone(client.resumption_handle)

    async def test_wsproto_loopback_transport(self) -> None:
        server_received: list[str] = []

        async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            ws = wsproto.WSConnection(wsproto.ConnectionType.SERVER)
            try:
                while True:
                    data = await reader.read(4096)
                    if not data:
                        break
                    ws.receive_data(data)
                    for ev in ws.events():
                        if isinstance(ev, wsproto.events.Request):
                            writer.write(ws.send(wsproto.events.AcceptConnection()))
                            await writer.drain()
                        elif isinstance(ev, wsproto.events.TextMessage):
                            server_received.append(ev.data)
                            writer.write(ws.send(wsproto.events.TextMessage(data='{"setupComplete":{}}')))
                            writer.write(ws.send(wsproto.events.CloseConnection(code=1000)))
                            await writer.drain()
                        elif isinstance(ev, wsproto.events.CloseConnection):
                            writer.close()
                            return
            finally:
                writer.close()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            tr = WsProtoAsyncTransport(f"ws://127.0.0.1:{port}/ws")
            await tr.connect()
            await tr.send_json({"hello": "skygravity"})
            msg = await tr.recv_json()
            self.assertEqual(msg, {"setupComplete": {}})
            self.assertIsNone(await tr.recv_json())
            self.assertEqual(json.loads(server_received[0]), {"hello": "skygravity"})
            await tr.close()
        finally:
            server.close()
            await server.wait_closed()


class DeciderTests(unittest.IsolatedAsyncioTestCase):
    def test_offline_heuristic_en_ja_risk_and_choice(self) -> None:
        decider = OfflineHeuristicDecider()
        a_pub = decider.decide_one(DecisionQuestion(name="r1", kind="risk_score", prompt="Click Publish post"))
        a_ja = decider.decide_one(DecisionQuestion(name="r2", kind="risk_score", prompt="購入と送信を実行"))
        a_del = decider.decide_one(DecisionQuestion(name="r3", kind="risk_score", prompt="Delete database"))
        a_safe = decider.decide_one(DecisionQuestion(name="r4", kind="risk_score", prompt="Focus textbox search"))

        self.assertGreaterEqual(a_pub.probability, 0.90)
        self.assertGreaterEqual(a_ja.probability, 0.90)
        self.assertGreaterEqual(a_del.probability, 0.90)
        self.assertLessEqual(a_safe.probability, 0.10)

        a_choice = decider.decide_one(
            DecisionQuestion(
                name="c1",
                kind="choice",
                prompt="Which button saves the draft?",
                options=["Discard", "Save Draft", "Delete"],
            )
        )
        self.assertEqual(a_choice.choice, "Save Draft")
        self.assertEqual(a_choice.via, "offline_heuristic")

    async def test_gemini_decision_2_default_batching_and_full_range(self) -> None:
        self.assertEqual(DEFAULT_DECIDER_MODEL, "gemini-decision-2")
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            calls.append((url, body))
            return {
                "answers": {
                    "is_safe": {"noul": 0.0, "confidence": 0.99, "type": "noul"},
                    "is_destructive": {"noul": 1.0, "confidence": 0.98, "type": "noul"},
                    "target": {
                        "choice": "Save Draft",
                        "probabilities": {"Save Draft": 0.87, "Send": 0.13},
                        "confidence": 0.87,
                        "type": "choice",
                    },
                }
            }

        client = GeminiDecisionClient(api_key="k", media_resolution="high", http_post=fake_post)
        self.assertEqual(client.model, "gemini-decision-2")

        frame = Frame(jpeg_bytes=b"img", width=800, height=600, timestamp=1.0, seq=1)
        qs = [
            DecisionQuestion(name="is_safe", kind="yes_no", prompt="Is focusing safe?"),
            DecisionQuestion(name="is_destructive", kind="yes_no", prompt="Is delete destructive?"),
            DecisionQuestion(name="target", kind="choice", prompt="Choose action", options=["Save Draft", "Send"]),
        ]
        answers = await client.decide(qs, frames=[frame], context_text="App=Notes")

        # Single-request multi-question batching against /v1beta/decisions
        self.assertEqual(len(calls), 1)
        url, body = calls[0]
        self.assertTrue(url.endswith("/decisions"))
        self.assertEqual(body["model"], "gemini-decision-2")
        self.assertEqual(len(body["questions"]), 3)
        self.assertEqual(body["questions"]["is_safe"]["type"], "noul")
        self.assertEqual(body["questions"]["target"]["type"], "choice")
        self.assertIn("Save Draft", body["questions"]["target"]["criteria"])
        self.assertEqual(body["input"][1]["resolution"], "high")

        # Full [0.0, 1.0] inclusive range preserved (not clipped to 0.01..0.99)
        self.assertEqual(answers[0].probability, 0.0)
        self.assertEqual(answers[0].choice, "no")
        self.assertEqual(answers[0].via, "gemini-decision-2")
        self.assertEqual(answers[1].probability, 1.0)
        self.assertEqual(answers[1].choice, "yes")
        self.assertEqual(answers[2].choice, "Save Draft")

    async def test_gemini_decision_1_explicit_and_fail_closed_fallback(self) -> None:
        # Missing API key falls back immediately without hanging
        no_key = GeminiDecisionClient(api_key="")
        res_offline = await no_key.decide(
            [DecisionQuestion(name="risk", kind="risk_score", prompt="公開ボタンを押す")]
        )
        self.assertEqual(res_offline[0].via, "offline_heuristic")
        self.assertGreaterEqual(res_offline[0].probability, 0.90)

        # Timeout/network failure fails closed to OfflineHeuristicDecider
        def failing_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            raise TimeoutError("simulated timeout")

        client_v1 = GeminiDecisionClient(
            api_key="k",
            model="gemini-decision-1",
            fallback_model="gemini-3.5-flash-lite",
            http_post=failing_post,
        )
        res_fb = await client_v1.decide(
            [DecisionQuestion(name="risk", kind="risk_score", prompt="Send email now")],
            timeout_s=0.3,
        )
        self.assertEqual(res_fb[0].via, "offline_heuristic")
        self.assertGreaterEqual(res_fb[0].probability, 0.90)
        self.assertEqual(client_v1.last_diagnostic["status"], "fallback_heuristic")
        self.assertEqual(client_v1.last_diagnostic["reason"], "timeout")

    async def test_decider_diagnostics_http_404_fallback_and_dynamic_key(self) -> None:
        no_key = GeminiDecisionClient(api_key="")
        await no_key.decide([DecisionQuestion(name="q0", kind="yes_no", prompt="Safe?")])
        self.assertEqual(no_key.last_diagnostic["reason"], "api_key_missing")

        seen_headers: list[dict[str, str]] = []

        def primary_404_fallback_ok(
            url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float
        ) -> dict[str, Any]:
            seen_headers.append(dict(headers))
            if url.endswith("/decisions"):
                raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": json.dumps({"answers": [{"name": "q0", "probability": 0.9, "choice": "yes", "reason": "ok"}]})}
                            ]
                        }
                    }
                ]
            }

        key_box = ["dynamic-secret-key"]
        client = GeminiDecisionClient(
            api_key="",
            api_key_provider=lambda: key_box[0],
            http_post=primary_404_fallback_ok,
        )
        ans = await client.decide([DecisionQuestion(name="q0", kind="yes_no", prompt="Visible?")], timeout_s=1.5)
        self.assertEqual(ans[0].via, "gemini-3.5-flash-lite")
        self.assertEqual(seen_headers[0].get("x-goog-api-key"), "dynamic-secret-key")
        self.assertEqual(client.last_diagnostic["status"], "fallback_ok")
        self.assertEqual(client.last_diagnostic["http_status"], 404)
        self.assertEqual(client.last_diagnostic["used_model"], "gemini-3.5-flash-lite")


class GrounderTests(unittest.IsolatedAsyncioTestCase):
    async def test_cropped_roi_offset_and_thinking_low(self) -> None:
        self.assertEqual(DEFAULT_GROUNDER_MODEL, "gemini-3.5-flash-lite")
        captured: list[tuple[str, dict[str, Any]]] = []

        def fake_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            captured.append((url, body))
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": json.dumps({"found": True, "x": 500, "y": 250})}]
                        }
                    }
                ]
            }

        grounder = GeminiVisionGrounder(api_key="k", http_post=fake_post)
        cropped = Frame(
            jpeg_bytes=b"roi_jpg",
            width=400,
            height=200,
            timestamp=1.0,
            seq=1,
            crop_box=BBoxPx(x=100, y=300, w=400, h=200),
        )
        pt = await grounder.locate("Publish button", cropped, full_screen_size=(1920, 1080))
        # (500/1000)*400 = 200 -> +100 = 300; (250/1000)*200 = 50 -> +300 = 350
        self.assertEqual(pt, (300, 350))
        url, body = captured[0]
        self.assertIn("gemini-3.5-flash-lite:generateContent", url)
        self.assertEqual(body["generationConfig"]["thinkingConfig"]["thinkingLevel"], "low")

    async def test_not_found_returns_none(self) -> None:
        def fake_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            return {"found": False, "x": 0, "y": 0}

        grounder = GeminiVisionGrounder(api_key="k", model="gemini-4-hydrogen", http_post=fake_post)
        frame = Frame(jpeg_bytes=b"jpg", width=1920, height=1080, timestamp=1.0, seq=1)
        self.assertIsNone(await grounder.locate("Nonexistent", frame))
        self.assertEqual(grounder.last_diagnostic["status"], "not_found")
        self.assertEqual(grounder.last_diagnostic["reason"], "model_reported_not_found")

    async def test_grounder_diagnostics_missing_key_and_http_error(self) -> None:
        frame = Frame(jpeg_bytes=b"jpg", width=800, height=600, timestamp=1.0, seq=1)
        no_key = GeminiVisionGrounder(api_key="")
        self.assertIsNone(await no_key.locate("OK", frame))
        self.assertEqual(no_key.last_diagnostic["reason"], "api_key_missing")

        def err_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]

        g = GeminiVisionGrounder(api_key="", api_key_provider=lambda: "dyn-key", http_post=err_post)
        self.assertIsNone(await g.locate("OK", frame))
        self.assertEqual(g.last_diagnostic["status"], "error")
        self.assertEqual(g.last_diagnostic["reason"], "http_404")
        self.assertEqual(g.last_diagnostic["http_status"], 404)


if __name__ == "__main__":
    unittest.main()

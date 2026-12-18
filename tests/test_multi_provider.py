"""Comprehensive tests for multi-provider routing, OpenAI-compatible/Anthropic/Ollama clients, OpenAI Realtime, and --goal ChatPlanner."""

from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import http.server
import io
import json
import math
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock

from skygravity.cli import main as cli_main, run_doctor
from skygravity.config import SkyGravityConfig, load_config, parse_model_spec
from skygravity.core.contracts import (
    ActionMode,
    BBoxPx,
    DecisionQuestion,
    Frame,
    SceneDelta,
    ToolSpec,
)
from skygravity.drivers.mock import MockOSDriver
from skygravity.providers import (
    AnthropicDecisionClient,
    AnthropicVisionGrounder,
    ChatPlannerClient,
    LiveSessionConfig,
    OfflineHeuristicDecider,
    OpenAICompatibleDecisionClient,
    OpenAICompatibleVisionGrounder,
    OpenAIRealtimeLiveClient,
    build_openai_realtime_url,
    create_decider,
    create_grounder,
    create_live_client,
    create_planner,
)
from skygravity.runtime.audio_io import MemoryAudioBackend
from skygravity.runtime.live_runner import LiveRunnerConfig, LiveSessionRunner
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


def _make_pcm16_sine(freq_hz: float = 440.0, amplitude: int = 8000, samples: int = 320, rate: int = 16000) -> bytes:
    arr = array.array(
        "h",
        [int(amplitude * math.sin(2.0 * math.pi * freq_hz * i / rate)) for i in range(samples)],
    )
    return arr.tobytes()


class FakeWSTransport:
    """In-memory AsyncWSTransport for OpenAIRealtimeLiveClient + LiveSessionRunner tests."""

    def __init__(self, incoming: list[dict[str, Any] | None] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        for item in incoming or ():
            self.incoming.put_nowait(item)
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.sent.append(payload)

    async def recv_json(self) -> dict[str, Any] | None:
        if self.closed and self.incoming.empty():
            return None
        return await self.incoming.get()

    async def close(self) -> None:
        self.closed = True
        self.incoming.put_nowait(None)


class MultiProviderConfigTests(unittest.TestCase):
    def test_provider_spec_parsing_preserves_ollama_tags(self) -> None:
        self.assertEqual(parse_model_spec("openai:gpt-4o-mini"), ("openai", "gpt-4o-mini"))
        self.assertEqual(
            parse_model_spec("openrouter:google/gemini-2.5-flash-lite"),
            ("openrouter", "google/gemini-2.5-flash-lite"),
        )
        self.assertEqual(
            parse_model_spec("groq:llama-3.3-70b-versatile"),
            ("groq", "llama-3.3-70b-versatile"),
        )
        # Critical: split ONLY on first colon for Ollama tags
        self.assertEqual(parse_model_spec("ollama:qwen2.5:7b"), ("ollama", "qwen2.5:7b"))
        self.assertEqual(parse_model_spec("qwen2.5:7b", configured_provider="ollama"), ("ollama", "qwen2.5:7b"))
        self.assertEqual(parse_model_spec("vllm:Qwen/Qwen2.5-7B-Instruct"), ("vllm", "Qwen/Qwen2.5-7B-Instruct"))
        self.assertEqual(parse_model_spec("lmstudio:qwen2.5-7b"), ("lmstudio", "qwen2.5-7b"))
        self.assertEqual(parse_model_spec("anthropic:claude-haiku-4-5"), ("anthropic", "claude-haiku-4-5"))
        self.assertEqual(parse_model_spec("claude-sonnet-4-6"), ("anthropic", "claude-sonnet-4-6"))
        self.assertEqual(parse_model_spec("gpt-4.1-mini"), ("openai", "gpt-4.1-mini"))
        self.assertEqual(parse_model_spec("gemini:gemini-decision-2"), ("gemini", "gemini-decision-2"))
        self.assertEqual(parse_model_spec("offline"), ("offline", "heuristic"))
        self.assertEqual(parse_model_spec("offline:heuristic"), ("offline", "heuristic"))

    def test_resolve_role_endpoint_toml_env_file_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            xdg_dir = Path(tmpdir) / "xdg"
            sg_dir = xdg_dir / "skygravity"
            sg_dir.mkdir(parents=True)

            toml_path = sg_dir / "config.toml"
            toml_path.write_text(
                """
[models]
live_model = "openai:gpt-4o-realtime-preview"
decider_model = "qwen2.5:7b"
grounder_model = "anthropic:claude-haiku-4-5"
fallback_planner_model = "openrouter:anthropic/claude-sonnet-4-6"

[endpoints.decider]
provider = "ollama"
base_url = "http://127.0.0.1:11434/v1"
use_logprobs = false
extra_headers = { "X-Custom" = "local" }
""",
                encoding="utf-8",
            )

            env_file = sg_dir / "env"
            env_file.write_text(
                'OPENAI_API_KEY="test_key_openai_secret"\n'
                "ANTHROPIC_API_KEY='test_key_ant_secret'\n"
                "OPENROUTER_API_KEY=test_key_or_secret\n",
                encoding="utf-8",
            )

            appdata = Path(tmpdir) / "appdata"
            win_dir = appdata / "SkyGravity"
            win_dir.mkdir(parents=True)
            (win_dir / "env").write_bytes(env_file.read_bytes())
            env = {"XDG_CONFIG_HOME": str(xdg_dir), "APPDATA": str(appdata)}
            for platform in ("linux", "win32"):
                with (
                    self.subTest(platform=platform),
                    mock.patch("skygravity.config.sys", mock.Mock(wraps=sys, platform=platform)),
                    mock.patch.dict("os.environ", env, clear=True),
                ):
                    cfg = load_config(toml_path, env=env)

                    live_ep = cfg.resolve_role_endpoint("live", env=env)
                    self.assertEqual(live_ep.provider, "openai")
                    self.assertEqual(live_ep.protocol, "openai_compat")
                    self.assertEqual(live_ep.model, "gpt-4o-realtime-preview")
                    self.assertEqual(live_ep.base_url, "https://api.openai.com/v1")
                    self.assertTrue(live_ep.has_api_key)
                    self.assertFalse(live_ep.keyless_allowed)
                    self.assertEqual(live_ep.api_key(env), "test_key_openai_secret")

                    dec_ep = cfg.resolve_role_endpoint("decider", env=env)
                    self.assertEqual(dec_ep.provider, "ollama")
                    self.assertEqual(dec_ep.protocol, "openai_compat")
                    self.assertEqual(dec_ep.model, "qwen2.5:7b")
                    self.assertEqual(dec_ep.base_url, "http://127.0.0.1:11434/v1")
                    self.assertTrue(dec_ep.keyless_allowed)
                    self.assertFalse(dec_ep.use_logprobs)
                    self.assertEqual(dec_ep.extra_headers, {"X-Custom": "local"})

                    grd_ep = cfg.resolve_role_endpoint("grounder", env=env)
                    self.assertEqual(grd_ep.provider, "anthropic")
                    self.assertEqual(grd_ep.protocol, "anthropic")
                    self.assertEqual(grd_ep.model, "claude-haiku-4-5")
                    self.assertEqual(grd_ep.api_key(env), "test_key_ant_secret")

                    pln_ep = cfg.resolve_role_endpoint("planner", env=env)
                    self.assertEqual(pln_ep.provider, "openrouter")
                    self.assertEqual(pln_ep.model, "anthropic/claude-sonnet-4-6")
                    self.assertEqual(pln_ep.api_key(env), "test_key_or_secret")

                    # Verify ZERO raw secrets leak in to_public_dict() or repr(cfg)
                    pub = cfg.to_public_dict(env=env)
                    pub_text = json.dumps(pub)
                    for secret in ("test_key_openai_secret", "test_key_ant_secret", "test_key_or_secret"):
                        self.assertNotIn(secret, pub_text)
                        self.assertNotIn(secret, repr(cfg))
                    self.assertIn("resolved_endpoints", pub)
                    self.assertTrue(pub["resolved_endpoints"]["decider"]["ready"])
                    self.assertTrue(pub["resolved_endpoints"]["planner"]["ready"])

    def test_role_env_overrides_and_factory_routing(self) -> None:
        env = {
            "SKYGRAVITY_DECIDER_MODEL": "groq:llama-3.3-70b-versatile",
            "GROQ_API_KEY": "test_key_groq_secret",
            "SKYGRAVITY_GROUNDER_MODEL": "offline",
            "SKYGRAVITY_PLANNER_MODEL": "anthropic:claude-sonnet-4-6",
            "ANTHROPIC_API_KEY": "test_key_ant_secret",
        }
        cfg = load_config(Path("/nonexistent/skygravity/config.toml"), env=env)
        dec = create_decider(cfg, env=env)
        self.assertIsInstance(dec, OpenAICompatibleDecisionClient)
        self.assertEqual(dec.provider, "groq")
        self.assertEqual(dec.model, "llama-3.3-70b-versatile")

        grd = create_grounder(cfg, env=env)
        self.assertIsNone(grd)

        pln = create_planner(cfg, env=env)
        self.assertIsInstance(pln, ChatPlannerClient)
        self.assertEqual(pln.protocol, "anthropic")
        self.assertEqual(pln.model, "claude-sonnet-4-6")

        cfg.models.live_model = "openai:gpt-4o-realtime-preview"
        live = create_live_client(cfg, env={"OPENAI_API_KEY": "oa-secret"})
        self.assertIsInstance(live, OpenAIRealtimeLiveClient)
        self.assertEqual(live.cfg.model, "gpt-4o-realtime-preview")


class OpenAICompatibleDecisionTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_question_logprobs_softmax_calibration(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            calls.append({"url": url, "body": body, "headers": headers})
            return {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "YES"},
                        "logprobs": {
                            "content": [
                                {
                                    "token": "YES",
                                    "logprob": -0.05,
                                    "top_logprobs": [
                                        {"token": "YES", "logprob": -0.05},
                                        {"token": "NO", "logprob": -3.0},
                                    ],
                                }
                            ]
                        },
                    }
                ]
            }

        client = OpenAICompatibleDecisionClient(
            api_key="oa-key",
            model="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            provider="openai",
            http_post=fake_post,
        )
        frame = Frame(jpeg_bytes=b"img", width=640, height=360, timestamp=1.0, seq=1)
        ans = await client.decide(
            [DecisionQuestion(name="risk", kind="risk_score", prompt="Is clicking Publish risky?")],
            frames=[frame],
            context_text="App=Notes",
        )
        self.assertEqual(len(calls), 1)
        req_body = calls[0]["body"]
        self.assertLessEqual(req_body["max_tokens"], 2)
        self.assertTrue(req_body["logprobs"])
        self.assertEqual(req_body["top_logprobs"], 5)
        self.assertEqual(calls[0]["headers"]["Authorization"], "Bearer oa-key")

        expected_p = math.exp(-0.05) / (math.exp(-0.05) + math.exp(-3.0))
        self.assertAlmostEqual(ans[0].probability, expected_p, places=4)
        self.assertGreater(ans[0].probability, 0.94)
        self.assertEqual(client.last_diagnostic["status"], "ok")
        self.assertEqual(client.last_diagnostic["provider"], "openai")

    async def test_logprobs_http_400_and_omitted_logprobs_fallback(self) -> None:
        # Case 1: HTTP 400 complaining about logprobs -> retries once via JSON batching
        seen_bodies: list[dict[str, Any]] = []

        def http_400_then_json(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            seen_bodies.append(dict(body))
            if body.get("logprobs"):
                exc = urllib.error.HTTPError(url, 400, "Bad Request", hdrs=None, fp=None)  # type: ignore[arg-type]
                exc._sky_error_body = '{"error":"logprobs and top_logprobs are not supported"}'  # type: ignore[attr-defined]
                raise exc
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"answers": [{"name": "q1", "probability": 0.12, "choice": "no", "reason": "safe"}]}
                            )
                        }
                    }
                ]
            }

        client = OpenAICompatibleDecisionClient(
            api_key="k",
            model="llama-3.3-70b-versatile",
            base_url="https://api.groq.com/openai/v1",
            provider="groq",
            http_post=http_400_then_json,
        )
        ans = await client.decide([DecisionQuestion(name="q1", kind="yes_no", prompt="Is focus risky?")])
        self.assertEqual(len(seen_bodies), 2)
        self.assertFalse(client._logprobs_supported)
        self.assertAlmostEqual(ans[0].probability, 0.12)
        self.assertEqual(ans[0].choice, "no")

        # Case 2: Endpoint omits logprobs and replies "YES" -> maps to 0.92 and remembers _logprobs_supported=False
        def no_logprobs_text(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            return {"choices": [{"message": {"content": "YES"}}]}

        client2 = OpenAICompatibleDecisionClient(
            api_key="",
            model="qwen2.5:7b",
            base_url="http://127.0.0.1:11434/v1",
            provider="ollama",
            http_post=no_logprobs_text,
        )
        ans2 = await client2.decide([DecisionQuestion(name="q1", kind="yes_no", prompt="Confirm?")])
        self.assertFalse(client2._logprobs_supported)
        self.assertAlmostEqual(ans2[0].probability, 0.92)
        self.assertEqual(ans2[0].choice, "yes")

    async def test_multi_question_choice_json_and_fence_stripping_without_response_format(self) -> None:
        calls: list[dict[str, Any]] = []

        def fake_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            calls.append(dict(body))
            if "response_format" in body:
                exc = urllib.error.HTTPError(url, 400, "Bad Request", hdrs=None, fp=None)  # type: ignore[arg-type]
                exc._sky_error_body = '{"error":"response_format json_object unsupported"}'  # type: ignore[attr-defined]
                raise exc
            return {
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"answers":[{"name":"safe","probability":0.05,"choice":"no","reason":"read-only"},{"name":"pick","probability":0.88,"choice":"Save Draft","reason":"best match"}]}\n```'
                        }
                    }
                ]
            }

        client = OpenAICompatibleDecisionClient(
            api_key="",
            model="qwen2.5:7b",
            base_url="http://127.0.0.1:11434/v1",
            provider="ollama",
            http_post=fake_post,
        )
        qs = [
            DecisionQuestion(name="safe", kind="yes_no", prompt="Risky?"),
            DecisionQuestion(name="pick", kind="choice", prompt="Pick", options=["Discard", "Save Draft"]),
        ]
        ans = await client.decide(qs)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("response_format", calls[1])
        self.assertAlmostEqual(ans[0].probability, 0.05)
        self.assertEqual(ans[1].choice, "Save Draft")

    async def test_keyless_loopback_vs_remote_missing_key_fail_closed(self) -> None:
        # Remote cloud host without API key skips cleanly and fails closed
        remote = OpenAICompatibleDecisionClient(
            api_key="",
            model="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            provider="openai",
        )
        ans_remote = await remote.decide(
            [DecisionQuestion(name="risk", kind="risk_score", prompt="Click Publish")]
        )
        self.assertEqual(remote.last_diagnostic["status"], "skipped")
        self.assertEqual(remote.last_diagnostic["reason"], "api_key_missing")
        self.assertEqual(ans_remote[0].via, "offline_heuristic")
        self.assertGreaterEqual(ans_remote[0].probability, 0.90)

        # Real local loopback HTTP server without API key succeeds!
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                payload = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {"content": "NO"},
                                "logprobs": {
                                    "content": [
                                        {
                                            "token": "NO",
                                            "logprob": -0.02,
                                            "top_logprobs": [
                                                {"token": "NO", "logprob": -0.02},
                                                {"token": "YES", "logprob": -4.0},
                                            ],
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            local_ollama = OpenAICompatibleDecisionClient(
                api_key="",
                model="qwen2.5:7b",
                base_url=f"http://127.0.0.1:{port}/v1",
                provider="ollama",
            )
            ans_local = await local_ollama.decide(
                [DecisionQuestion(name="risk", kind="yes_no", prompt="Is typing in notes safe?")]
            )
            self.assertEqual(local_ollama.last_diagnostic["status"], "ok")
            self.assertLess(ans_local[0].probability, 0.05)
            self.assertEqual(ans_local[0].choice, "no")
        finally:
            srv.shutdown()
            srv.server_close()


class AnthropicAndGrounderTests(unittest.IsolatedAsyncioTestCase):
    async def test_anthropic_decision_client_headers_images_and_fallback(self) -> None:
        captured: list[dict[str, Any]] = []

        def fake_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            captured.append({"url": url, "body": body, "headers": headers})
            return {
                "content": [
                    {
                        "type": "text",
                        "text": '```json\n{"answers":[{"name":"r","probability":0.87,"choice":"yes","reason":"mutates prod"}]}\n```',
                    }
                ]
            }

        client = AnthropicDecisionClient(api_key="ant-key", model="claude-haiku-4-5", http_post=fake_post)
        frame = Frame(jpeg_bytes=b"imgbytes", width=800, height=600, timestamp=1.0, seq=1)
        ans = await client.decide(
            [DecisionQuestion(name="r", kind="yes_no", prompt="Deploy?")],
            frames=[frame],
        )
        self.assertEqual(captured[0]["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(captured[0]["headers"]["x-api-key"], "ant-key")
        self.assertEqual(captured[0]["headers"]["anthropic-version"], "2023-06-01")
        user_content = captured[0]["body"]["messages"][0]["content"]
        self.assertEqual(user_content[0]["type"], "image")
        self.assertEqual(user_content[0]["source"]["type"], "base64")
        self.assertAlmostEqual(ans[0].probability, 0.87)
        self.assertEqual(ans[0].choice, "yes")

        # Missing key fails closed
        no_key = AnthropicDecisionClient(api_key="")
        fb = await no_key.decide([DecisionQuestion(name="r", kind="risk_score", prompt="Delete file")])
        self.assertEqual(no_key.last_diagnostic["status"], "skipped")
        self.assertEqual(no_key.last_diagnostic["reason"], "api_key_missing")
        self.assertEqual(fb[0].via, "offline_heuristic")
        self.assertGreaterEqual(fb[0].probability, 0.90)

    async def test_openai_and_anthropic_vision_grounders(self) -> None:
        cropped = Frame(
            jpeg_bytes=b"roi",
            width=400,
            height=200,
            timestamp=1.0,
            seq=1,
            crop_box=BBoxPx(x=100, y=300, w=400, h=200),
        )

        def oa_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            return {"choices": [{"message": {"content": json.dumps({"found": True, "x": 500, "y": 250})}}]}

        oa_grounder = OpenAICompatibleVisionGrounder(api_key="oa", http_post=oa_post)
        pt1 = await oa_grounder.locate("Canvas button", cropped, full_screen_size=(1920, 1080))
        self.assertEqual(pt1, (300, 350))
        self.assertEqual(oa_grounder.last_diagnostic["status"], "ok")
        self.assertEqual(oa_grounder.last_diagnostic["provider"], "openai")

        # Float 0..1 safety net on AnthropicVisionGrounder
        def ant_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            return {"content": [{"type": "text", "text": json.dumps({"found": True, "x": 0.5, "y": 0.25})}]}

        ant_grounder = AnthropicVisionGrounder(api_key="ant", http_post=ant_post)
        pt2 = await ant_grounder.locate("Canvas button", cropped, full_screen_size=(1920, 1080))
        self.assertEqual(pt2, (300, 350))
        self.assertEqual(ant_grounder.last_diagnostic["status"], "ok")
        self.assertEqual(ant_grounder.last_diagnostic["provider"], "anthropic")


class OpenAIRealtimeLiveTests(unittest.IsolatedAsyncioTestCase):
    def test_realtime_url_builder(self) -> None:
        self.assertEqual(
            build_openai_realtime_url("https://api.openai.com/v1", "gpt-4o-realtime-preview"),
            "wss://api.openai.com/v1/realtime?model=gpt-4o-realtime-preview",
        )
        self.assertEqual(
            build_openai_realtime_url("http://127.0.0.1:8080/v1", "gpt-4o-realtime"),
            "ws://127.0.0.1:8080/v1/realtime?model=gpt-4o-realtime",
        )

    async def test_openai_realtime_runner_barge_in_resample_and_tool_call(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver, decider=OfflineHeuristicDecider())
        obs, _ = await orch.observe()
        title_id = next(n["id"] for n in obs.nodes if n["label"] == "タイトル")

        # Uppercase Gemini-style schema tool to verify recursive lowercasing
        tools = (
            ToolSpec(
                name="act",
                description="Execute SkyGravity DSL",
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "lines": {"type": "ARRAY", "items": {"type": "STRING"}},
                    },
                    "required": ["lines"],
                },
            ),
        )

        tr = FakeWSTransport(
            incoming=[
                {"type": "session.created"},
                {"type": "response.audio.delta", "delta": base64.b64encode(b"\x01\x02\x03\x04").decode()},
                {"type": "input_audio_buffer.speech_started"},
                {"type": "conversation.item.input_audio_transcription.completed", "transcript": "Fill title"},
                {
                    "type": "response.function_call_arguments.done",
                    "call_id": "call_oa_1",
                    "name": "act",
                    "arguments": json.dumps({"lines": [f'fill #{title_id} "Realtime Title"']}),
                },
                {"type": "response.audio_transcript.done", "transcript": "Done."},
            ]
        )

        client = OpenAIRealtimeLiveClient(
            cfg=LiveSessionConfig(model="gpt-4o-realtime-preview", silence_duration_ms=250),
            tools=tools,
            api_key="oa-live-key",
            transport=tr,
        )
        audio = MemoryAudioBackend(input_rate=16000, output_rate=24000)
        voiced_16k = _make_pcm16_sine(amplitude=8000, samples=320, rate=16000)
        audio.push_mic_pcm(voiced_16k)

        stop_event = asyncio.Event()
        seen_events: list[str] = []

        def on_ev(ev: Any) -> None:
            seen_events.append(ev.kind)
            if ev.kind == "turn_complete":
                stop_event.set()

        runner = LiveSessionRunner(
            orch=orch,
            client=client,
            audio=audio,
            cfg=LiveRunnerConfig(delta_hz=20.0, send_initial_frame=False),
            on_event=on_ev,
        )
        runner_task = asyncio.create_task(runner.run(stop_event=stop_event))
        title_widget = next(w for w in driver._widgets if w.automation_id == "note_title")
        for _ in range(100):
            if client.audio_chunks_sent >= 1 and title_widget.value == "Realtime Title":
                break
            await asyncio.sleep(0.01)
        tr.incoming.put_nowait({"type": "response.done"})
        telemetry = await asyncio.wait_for(runner_task, timeout=3.0)

        # Verify lowercased JSON schema in session.update
        session_upd = tr.sent[0]
        self.assertEqual(session_upd["type"], "session.update")
        tool_params = session_upd["session"]["tools"][0]["parameters"]
        self.assertEqual(tool_params["type"], "object")
        self.assertEqual(tool_params["properties"]["lines"]["type"], "array")
        self.assertEqual(tool_params["properties"]["lines"]["items"]["type"], "string")

        # Verify 16kHz -> 24kHz resampling in input_audio_buffer.append (320 samples -> 480 samples = 960 bytes)
        audio_appends = [m for m in tr.sent if m.get("type") == "input_audio_buffer.append"]
        self.assertGreaterEqual(len(audio_appends), 1)
        pcm_24k = base64.b64decode(audio_appends[0]["audio"])
        self.assertEqual(len(pcm_24k), 480 * 2)

        # Verify speech_started triggered speaker clear_playback() barge-in
        self.assertGreaterEqual(telemetry["barge_ins"], 1)
        self.assertGreaterEqual(audio.clear_count, 1)

        # Verify cursorless MockOSDriver execution + function_call_output
        self.assertEqual(title_widget.value, "Realtime Title")
        fn_outputs = [
            m for m in tr.sent
            if m.get("type") == "conversation.item.create"
            and m.get("item", {}).get("type") == "function_call_output"
        ]
        self.assertEqual(len(fn_outputs), 1)
        self.assertEqual(fn_outputs[0]["item"]["call_id"], "call_oa_1")
        self.assertTrue(json.loads(fn_outputs[0]["item"]["output"])["ok"])


class ChatPlannerAndRunGoalTests(unittest.IsolatedAsyncioTestCase):
    async def test_gpt_6_terra_planner_uses_completion_tokens(self) -> None:
        def planner_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            self.assertEqual(body["model"], "gpt-6.1-terra")
            self.assertNotIn("max_tokens", body)
            self.assertNotIn("temperature", body)
            self.assertEqual(body["max_completion_tokens"], 2048)
            self.assertEqual(body["reasoning_effort"], "low")
            return {"choices": [{"message": {"content": '{"done":true,"summary":"Ready","lines":[]}'}}]}

        planner = ChatPlannerClient(
            protocol="openai_compat",
            provider="openai",
            model="gpt-6.1-terra",
            http_post=planner_post,
        )
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
        )
        result = await orch.run_goal("Report readiness", max_steps=1, planner=planner)
        self.assertTrue(result["ok"])
        self.assertTrue(result["done"])

    async def test_run_goal_e2e_zero_image_step2_and_safety_gate_publish_block(self) -> None:
        driver = MockOSDriver()
        decider_calls: list[dict[str, Any]] = []
        planner_calls: list[dict[str, Any]] = []

        def fake_decider_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            decider_calls.append(body)
            return {
                "choices": [
                    {
                        "message": {"content": "NO"},
                        "logprobs": {
                            "content": [
                                {
                                    "token": "NO",
                                    "logprob": -0.02,
                                    "top_logprobs": [
                                        {"token": "NO", "logprob": -0.02},
                                        {"token": "YES", "logprob": -4.0},
                                    ],
                                }
                            ]
                        },
                    }
                ]
            }

        def fake_planner_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            planner_calls.append(body)
            step = len(planner_calls)
            user_content = body["messages"][1]["content"]
            if step == 1:
                # Step 1 receives image_url + SceneGraph JSON
                self.assertIsInstance(user_content, list)
                scene_text = next(b["text"] for b in user_content if b.get("type") == "text")
                scene_line = next(ln for ln in scene_text.splitlines() if ln.startswith("SceneGraph:"))
                scene_obj = json.loads(scene_line[len("SceneGraph:") :].strip())
                title_id = next(n["id"] for n in scene_obj["nodes"] if n["label"] == "タイトル")
                return {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "done": False,
                                        "summary": "Fill title field",
                                        "lines": [f'fill #{title_id} "Multi-Provider Goal"'],
                                        "need_image": False,
                                    }
                                )
                            }
                        }
                    ]
                }
            # Step 2 must have NO image bytes (string user content only!)
            self.assertIsInstance(user_content, str)
            scene_line = next(ln for ln in user_content.splitlines() if ln.startswith("SceneGraph:"))
            scene_obj = json.loads(scene_line[len("SceneGraph:") :].strip())
            save_id = next(n["id"] for n in scene_obj["nodes"] if n["label"] == "下書き保存")
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "done": True,
                                    "summary": "Saved draft",
                                    "lines": [f"click #{save_id}"],
                                    "need_image": False,
                                }
                            )
                        }
                    }
                ]
            }

        decider = OpenAICompatibleDecisionClient(
            api_key="oa-key",
            model="gpt-4o-mini",
            http_post=fake_decider_post,
        )
        planner = ChatPlannerClient(
            protocol="openai_compat",
            api_key="oa-key",
            model="gpt-4.1-mini",
            http_post=fake_planner_post,
        )
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=driver,
            decider=decider,
        )
        res = await orch.run_goal("Fill title and save draft", max_steps=4, planner=planner)
        self.assertTrue(res["ok"])
        self.assertTrue(res["done"])
        self.assertEqual(len(res["steps"]), 2)
        self.assertGreater(res["image_bytes_by_step"][0], 0)
        self.assertEqual(res["image_bytes_by_step"][1], 0)
        self.assertEqual(next(w for w in driver._widgets if w.automation_id == "note_title").value, "Multi-Provider Goal")
        self.assertEqual(driver.draft_saved_count, 1)
        self.assertGreaterEqual(len(decider_calls), 1)

        # Now verify SafetyGate still blocks an unconfirmed Publish planned by ChatPlannerClient!
        def publish_planner_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "done": True,
                                    "summary": "Attempt publish",
                                    "lines": ['click @"公開 (Publish)"'],
                                    "need_image": False,
                                }
                            )
                        }
                    }
                ]
            }

        unsafe_planner = ChatPlannerClient(
            protocol="openai_compat",
            api_key="oa-key",
            model="gpt-4.1-mini",
            http_post=publish_planner_post,
        )
        blocked_res = await orch.run_goal("Publish post", max_steps=2, planner=unsafe_planner)
        self.assertFalse(blocked_res["ok"])
        self.assertEqual(blocked_res["status"], "denied")
        self.assertFalse(driver.published)

    def test_doctor_model_routing_and_cli_goal_flag(self) -> None:
        doc = run_doctor(platform="mock")
        names = [c["name"] for c in doc["checks"]]
        self.assertIn("gemini_api_key", names)
        self.assertIn("model_routing", names)

        # CLI --goal with offline planner returns clean JSON failure (status non-zero) without crashing
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "run",
                    "--platform",
                    "mock",
                    "--goal",
                    "Test offline planner",
                    "--planner",
                    "offline",
                    "--decider",
                    "offline",
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        out = json.loads(buf.getvalue())
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "offline_planner_unsupported")


if __name__ == "__main__":
    unittest.main()

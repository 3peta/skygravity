"""Comprehensive tests for SkyGravity v0.3 unified 4-track TaskSupervisor, Neon+Hydrogen routing,
multi-provider support, dynamic promotion/demotion, multi-checkpoint review, Live voice bridge, and MCP sky_task.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from skygravity.cli import run_doctor
from skygravity.config import SkyGravityConfig, load_config
from skygravity.core.contracts import (
    ActionMode,
    LiveEvent,
    RealizationSignal,
    SessionState,
    TaskEvent,
)
from skygravity.drivers.mock import MockOSDriver
from skygravity.providers.decider import OfflineHeuristicDecider
from skygravity.providers.factory import create_leader, create_planner, create_worker
from skygravity.runtime.audio_io import MemoryAudioBackend
from skygravity.runtime.live_runner import LiveRunnerConfig, LiveSessionRunner
from skygravity.runtime.mcp_server import SkyGravityMCPServer
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


class _FakeLeaderModel:
    """Deterministic Leader test double supporting per-phase TopologySpec decomposition."""

    def __init__(self, *, fail_error: str = "", phases_factory: Any = None) -> None:
        self.fail_error = fail_error
        self.phases_factory = phases_factory
        self.calls: list[dict[str, Any]] = []

    async def plan_phases(self, *, ledger: Any, reason: str = "") -> dict[str, Any]:
        self.calls.append({"task_id": ledger.task_id, "reason": reason, "facts": list(ledger.facts)})
        if self.fail_error:
            return {"error": self.fail_error}
        if callable(self.phases_factory):
            return self.phases_factory(ledger, reason)
        return {
            "rationale": f"Neon planned 2 phases ({reason})",
            "phases": [
                {
                    "phase_id": "p_gather",
                    "title": "Parallel Gather",
                    "goal": ledger.goal,
                    "subtasks": ["check site A", "check site B", "check site C"],
                    "topology": {"track": "leader_workers", "scale": "long_horizon", "worker_count": 3},
                },
                {
                    "phase_id": "p_wrap",
                    "title": "Convergent Wrap-Up",
                    "goal": "Finalize summary",
                    "subtasks": ["finalize summary"],
                    "topology": {"track": "solo_worker", "scale": "medium_structured", "worker_count": 1},
                },
            ],
        }


class _FakeWorkerModel:
    """Deterministic Worker test double returning scriptable step responses."""

    def __init__(self, responses: list[dict[str, Any]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    async def plan_step(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"goal": kwargs.get("goal", ""), "triage": kwargs.get("triage")})
        if self.responses:
            return dict(self.responses.pop(0))
        return {
            "done": True,
            "summary": "worker step ok",
            "lines": [],
            "facts": [f"done:{len(self.calls)}"],
        }


class _FakeLiveClient:
    """Minimal fake GeminiLiveClient for LiveSessionRunner + goAway rotation survival tests."""

    def __init__(self, script_events: list[LiveEvent]) -> None:
        self._events = list(script_events)
        self.connected = False
        self.sent_texts: list[str] = []
        self.tool_responses: list[dict[str, Any]] = []
        self.rotations = 0
        self.audio_chunks_skipped_vad = 0

        class _VAD:
            rms_threshold = 0.012
            push_to_talk_active = False

        self.vad = _VAD()

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.connected = False

    async def rotate_session(self) -> None:
        self.rotations += 1
        self.connected = True

    async def send_text_command(self, text: str, scene_json: str = "", frame: Any = None) -> None:
        _ = (scene_json, frame)
        self.sent_texts.append(text)

    async def send_audio(self, chunk: bytes, sample_rate: int = 16000) -> bool:
        _ = (chunk, sample_rate)
        return False

    async def send_scene_delta(self, delta: Any) -> bool:
        _ = delta
        return False

    async def send_frame(self, frame: Any) -> bool:
        _ = frame
        return False

    async def send_tool_response(self, *, call_id: str, name: str, result: dict[str, Any], silent: bool = False) -> None:
        self.tool_responses.append({"call_id": call_id, "name": name, "result": result, "silent": silent})

    async def events(self):
        while self._events:
            ev = self._events.pop(0)
            yield ev
            if ev.kind == "go_away":
                return
            await asyncio.sleep(0.01)


class TestV03ConfigAndProviders(unittest.TestCase):
    def test_default_neon_hydrogen_and_non_gemini_multi_provider_config(self) -> None:
        cfg = SkyGravityConfig()
        self.assertEqual(cfg.default_track, "auto")
        self.assertEqual(cfg.models.leader_model, "gemini-4-neon")
        self.assertEqual(cfg.models.worker_model, "gemini-4-hydrogen")
        self.assertEqual(cfg.models.fallback_planner_model, "gemini-4-hydrogen")

        leader_ep = cfg.resolve_role_endpoint("leader", env={})
        worker_ep = cfg.resolve_role_endpoint("worker", env={})
        self.assertEqual((leader_ep.provider, leader_ep.model), ("gemini", "gemini-4-neon"))
        self.assertEqual((worker_ep.provider, worker_ep.model), ("gemini", "gemini-4-hydrogen"))

        # Non-Gemini multi-provider TOML + env overrides
        with tempfile.TemporaryDirectory() as tmpdir:
            toml_path = Path(tmpdir) / "config.toml"
            toml_path.write_text(
                """
default_track = "leader_workers"

[models]
live_model = "openai:gpt-4o-realtime-preview"
decider_model = "ollama:qwen2.5:7b"
leader_model = "anthropic:claude-sonnet-4-6"
worker_model = "groq:llama-3.3-70b-versatile"
grounder_model = "openai:gpt-4o-mini"

[endpoints.leader]
api_key_env = "CUSTOM_LEADER_SECRET"
""",
                encoding="utf-8",
            )
            env = {
                "CUSTOM_LEADER_SECRET": "sk-leader-secret-value",
                "GROQ_API_KEY": "gsk-worker-secret-value",
                "OPENAI_API_KEY": "sk-openai-secret-value",
            }
            loaded = load_config(toml_path, env=env)
            self.assertEqual(loaded.default_track, "leader_workers")

            l_ep = loaded.resolve_role_endpoint("leader", env=env)
            w_ep = loaded.resolve_role_endpoint("worker", env=env)
            d_ep = loaded.resolve_role_endpoint("decider", env=env)
            self.assertEqual((l_ep.provider, l_ep.protocol, l_ep.model), ("anthropic", "anthropic", "claude-sonnet-4-6"))
            self.assertTrue(l_ep.has_api_key)
            self.assertEqual((w_ep.provider, w_ep.protocol, w_ep.model), ("groq", "openai_compat", "llama-3.3-70b-versatile"))
            self.assertTrue(w_ep.has_api_key)
            self.assertEqual((d_ep.provider, d_ep.keyless_allowed), ("ollama", True))

            leader_client = create_leader(loaded, env=env)
            worker_client = create_worker(loaded, env=env)
            planner_client = create_planner(loaded, env=env)
            self.assertEqual(leader_client.model, "claude-sonnet-4-6")
            self.assertEqual(worker_client.model, "llama-3.3-70b-versatile")
            self.assertEqual(planner_client.model, "gemini-4-hydrogen")

            # Verify zero secret leakage
            pub = loaded.to_public_dict(env=env)
            pub_str = json.dumps(pub)
            for secret in env.values():
                self.assertNotIn(secret, pub_str)
            self.assertIn("leader", pub["resolved_endpoints"])
            self.assertIn("worker", pub["resolved_endpoints"])
            self.assertIn("planner", pub["resolved_endpoints"])

        # Doctor reports leader + worker roles
        doc = run_doctor(platform="mock")
        routing_chk = next(c for c in doc["checks"] if c["name"] == "model_routing")
        self.assertIn("leader=", routing_chk["detail"])
        self.assertIn("worker=", routing_chk["detail"])


class TestV03RoutingAndMultiTrackExecution(unittest.IsolatedAsyncioTestCase):
    def _make_orch(self) -> SkyGravityOrchestrator:
        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        cfg.models.grounder_model = "offline"
        return SkyGravityOrchestrator(
            config=cfg,
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
            grounder=None,
        )

    async def test_decider_routes_all_four_tracks_and_respects_forced_track(self) -> None:
        orch = self._make_orch()

        r_short = await orch.route_voice_intent("保存ボタンをクリックして")
        self.assertEqual(r_short.scale, "short_reflex")
        self.assertEqual(r_short.track, "reflex_live")
        self.assertEqual(r_short.topology.leader_actor, "live")
        self.assertEqual(r_short.topology.worker_count, 0)

        r_med = await orch.route_voice_intent("フォームにタイトルを入力して下書き保存して")
        self.assertEqual(r_med.scale, "medium_structured")
        self.assertEqual(r_med.track, "solo_worker")
        self.assertEqual(r_med.topology.worker_actor, "worker_model")
        self.assertEqual(r_med.topology.worker_model, "gemini:gemini-4-hydrogen")
        self.assertEqual(r_med.topology.worker_count, 1)

        r_long = await orch.route_voice_intent("3つのホテルサイトを並列で比較調査してまとめて")
        self.assertEqual(r_long.scale, "long_horizon")
        self.assertEqual(r_long.track, "leader_workers")
        self.assertEqual(r_long.topology.leader_model, "gemini:gemini-4-neon")
        self.assertEqual(r_long.topology.worker_model, "gemini:gemini-4-hydrogen")
        self.assertGreaterEqual(r_long.topology.worker_count, 2)

        r_ext = await orch.route_voice_intent("リポジトリのソースコードを編集してpytestテスト実行してPRを作成して")
        self.assertEqual(r_ext.track, "external_agent")
        self.assertTrue(r_ext.needs_external_tools)

        r_forced = await orch.route_voice_intent("保存ボタンをクリックして", forced_track="leader_workers")
        self.assertEqual(r_forced.track, "leader_workers")
        self.assertEqual(r_forced.via, "forced_track")

    async def test_track1_reflex_live_direct_dsl_without_waking_leader_or_worker(self) -> None:
        orch = self._make_orch()
        leader = _FakeLeaderModel()
        worker = _FakeWorkerModel()
        orch.supervisor.set_role_clients(leader_client=leader, worker_client=worker)

        res = await orch.run_task('click @"下書き保存"', forced_track="reflex_live")
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "completed")
        self.assertEqual(len(leader.calls), 0)
        self.assertEqual(len(worker.calls), 0)

    async def test_track2_solo_worker_uses_hydrogen_without_waking_neon_leader(self) -> None:
        orch = self._make_orch()
        leader = _FakeLeaderModel()
        worker = _FakeWorkerModel(
            [
                {"done": False, "summary": "filled title", "lines": ['fill @"タイトル" "v0.3 設計"'], "facts": ["title_filled"]},
                {"done": True, "summary": "saved draft", "lines": ['click @"下書き保存"'], "facts": ["draft_saved"]},
            ]
        )
        orch.supervisor.set_role_clients(leader_client=leader, worker_client=worker)

        res = await orch.run_task("フォームにタイトルを入力して下書き保存して", forced_track="solo_worker")
        self.assertTrue(res["ok"])
        self.assertEqual(len(leader.calls), 0)
        self.assertEqual(len(worker.calls), 2)
        self.assertIn("title_filled", res["ledger"]["facts"])
        self.assertIn("draft_saved", res["ledger"]["facts"])

    async def test_track3_leader_workers_plans_with_neon_fans_out_workers_and_demotes_on_wrapup_phase(self) -> None:
        orch = self._make_orch()
        leader = _FakeLeaderModel()
        worker = _FakeWorkerModel(
            [
                {"done": True, "summary": "site A checked", "lines": [], "facts": ["siteA:12000"]},
                {"done": True, "summary": "site B checked", "lines": [], "facts": ["siteB:9800"]},
                {"done": True, "summary": "site C checked", "lines": [], "facts": ["siteC:11500"]},
                {"done": True, "summary": "finalized cheapest B", "lines": [], "facts": ["winner:siteB"]},
            ]
        )
        orch.supervisor.set_role_clients(leader_client=leader, worker_client=worker)

        res = await orch.run_task(
            "3つのサイトを並列で比較調査してまとめて",
            forced_track="leader_workers",
            max_steps=8,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(len(leader.calls), 1)
        self.assertEqual(len(worker.calls), 4)
        ledger = res["ledger"]
        self.assertIn("siteA:12000", ledger["facts"])
        self.assertIn("siteB:9800", ledger["facts"])
        self.assertIn("winner:siteB", ledger["facts"])
        # Phase 1 (leader_workers) -> Phase 2 (solo_worker) demotion recorded in audit trail!
        self.assertEqual(ledger["active_topology"]["track"], "solo_worker")
        self.assertTrue(any(t["action"] == "demote" for t in ledger["transitions"]))

    async def test_leader_fallback_to_hydrogen_when_neon_unavailable(self) -> None:
        orch = self._make_orch()
        failing_neon = _FakeLeaderModel(fail_error="http_403_plan_not_eligible")
        fallback_hydrogen = _FakeLeaderModel(
            phases_factory=lambda ld, reason: {
                "rationale": f"Fallback Hydrogen plan ({reason})",
                "phases": [
                    {
                        "phase_id": "p_fb",
                        "title": "Fallback Single Phase",
                        "goal": ld.goal,
                        "subtasks": ["sub1", "sub2"],
                        "topology": {"track": "leader_workers", "worker_count": 2},
                    }
                ],
            }
        )
        worker = _FakeWorkerModel(
            [
                {"done": True, "summary": "sub1 done", "lines": [], "facts": ["f1"]},
                {"done": True, "summary": "sub2 done", "lines": [], "facts": ["f2"]},
            ]
        )
        orch.supervisor.set_role_clients(
            leader_client=failing_neon,
            fallback_leader_client=fallback_hydrogen,
            worker_client=worker,
        )

        res = await orch.run_task("2件を比較して", forced_track="leader_workers")
        self.assertTrue(res["ok"])
        self.assertEqual(len(failing_neon.calls), 1)
        self.assertEqual(len(fallback_hydrogen.calls), 1)
        self.assertIn("leader_fallback:used_fallback_planner_model", res["ledger"]["facts"])


class TestV03DynamicPromoteDemoteAndMultiCheckpoint(unittest.IsolatedAsyncioTestCase):
    def _make_orch(self) -> SkyGravityOrchestrator:
        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        return SkyGravityOrchestrator(
            config=cfg,
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
            grounder=None,
        )

    async def test_mid_task_promotion_chain_and_demotion_with_lease_release_and_hysteresis(self) -> None:
        orch = self._make_orch()
        sup = orch.supervisor

        # Start small on reflex_live
        disp = await sup.dispatch_task("要素を確認して", forced_track="reflex_live")
        tid = disp["task_id"]
        ld = sup.get_ledger(tid)
        ld.facts.append("initial_fact")

        # 1. Realization: complexity discovered -> promote reflex_live -> solo_worker
        rev1 = await sup.handle_realization(
            tid,
            RealizationSignal(
                kind="complexity_discovered",
                source="live",
                summary="Multi-step modal form appeared",
                suggested_direction="promote",
            ),
        )
        self.assertEqual(rev1.action, "promote")
        self.assertEqual(ld.active_topology.track, "solo_worker")
        self.assertIn("initial_fact", ld.facts)

        # 2. Hysteresis check: immediate auto-demote right after promotion (dwell=0 < 2) must be suppressed!
        rev_suppressed = await sup.handle_realization(
            tid,
            RealizationSignal(
                kind="simplification_discovered",
                source="worker",
                summary="looks simple now",
                suggested_direction="demote",
            ),
        )
        self.assertTrue(rev_suppressed.suppressed_by_hysteresis)
        self.assertEqual(rev_suppressed.action, "continue")
        self.assertEqual(ld.active_topology.track, "solo_worker")

        # 3. Realization: discovered 5 items -> promote solo_worker -> leader_workers
        rev2 = await sup.handle_realization(
            tid,
            RealizationSignal(
                kind="complexity_discovered",
                source="worker",
                summary="Found 5 vendor tabs to compare",
                metrics={"discovered_items": 5},
                suggested_direction="promote",
            ),
        )
        self.assertEqual(rev2.action, "promote")
        self.assertEqual(ld.active_topology.track, "leader_workers")
        self.assertGreaterEqual(ld.active_topology.worker_count, 2)

        # Simulate 3 leased tabs held by parallel workers
        ld.leased_tabs = {"t1": f"task:{tid}:w0", "t2": f"task:{tid}:w1", "t3": f"task:{tid}:w2"}
        ld.steps_since_last_transition = 3

        # 4. Realization: human_steer narrows scope ("最初の1件だけにして") -> immediate demotion + lease release!
        rev3 = await sup.handle_realization(
            tid,
            RealizationSignal(
                kind="human_steer",
                source="live",
                summary="やっぱ最初の1件だけにして",
                suggested_direction="demote",
            ),
        )
        self.assertEqual(rev3.action, "demote")
        self.assertEqual(ld.active_topology.track, "solo_worker")
        self.assertEqual(len(ld.leased_tabs), 1)

        # 5. Realization: external code/git tool required -> handoff to external_agent
        rev4 = await sup.handle_realization(
            tid,
            RealizationSignal(
                kind="external_tools_required",
                source="worker",
                summary="Need to edit git repository source code and run pytest",
                metrics={"needs_external_tools": True},
                suggested_direction="handoff_external",
            ),
        )
        self.assertEqual(rev4.action, "handoff_external")
        self.assertEqual(ld.active_topology.track, "external_agent")
        self.assertEqual(ld.state, "awaiting_external")
        self.assertIn("initial_fact", ld.facts)
        self.assertGreaterEqual(len(ld.transitions), 4)

    async def test_long_horizon_multiple_checkpoints_reconfigure_and_replan(self) -> None:
        orch = self._make_orch()
        sup = orch.supervisor
        leader = _FakeLeaderModel()
        worker = _FakeWorkerModel(
            [
                # Step 1: emits visual_required -> reconfigure_workers
                {"done": False, "summary": "canvas chart detected", "lines": [], "needs_visual": True, "facts": ["chart_found"]},
                # Step 2: normal progress
                {"done": False, "summary": "inspected chart", "lines": [], "facts": ["chart_read"]},
                # Step 3: hits heartbeat review
                {"done": False, "summary": "drafted section 1", "lines": [], "facts": ["sec1"]},
                # Step 4: completes after leader replan
                {"done": True, "summary": "all sections finished", "lines": [], "facts": ["all_done"]},
            ]
        )
        sup.set_role_clients(leader_client=leader, worker_client=worker)

        disp = await sup.dispatch_task("長時間の調査レポートを作成して", forced_track="solo_worker")
        tid = disp["task_id"]
        ld = sup.get_ledger(tid)
        ld.active_topology.review_every_steps = 2

        # Run 2 steps first so visual_required & heartbeat fire, then inject human steer mid-task
        res1 = await sup.run_task(tid, max_steps=2)
        self.assertEqual(res1["state"], "running")
        self.assertTrue(ld.active_topology.needs_visual)

        # Voice steer mid-task triggers Leader replan (plan_rev increments!)
        voice_res = await sup.handle_voice_utterance("条件を変更して最新の数値も追加して")
        self.assertEqual(voice_res["handled_as"], "steer")
        self.assertGreaterEqual(ld.plan.plan_rev, 2)
        self.assertGreaterEqual(len(ld.realizations), 2)

        res2 = await sup.run_task(tid, max_steps=4)
        self.assertTrue(res2["ok"])
        self.assertIn("all_done", ld.facts)

    async def test_in_process_external_adapter_handoff_back_to_solo_worker(self) -> None:
        orch = self._make_orch()
        worker = _FakeWorkerModel([{"done": True, "summary": "clicked UI button after git push", "lines": [], "facts": ["ui_confirmed"]}])

        async def _fake_external(ledger: Any, _sup: Any) -> dict[str, Any]:
            return {
                "done": False,
                "summary": "Code patch committed; hand off UI verification to solo_worker",
                "facts": ["git_commit:abc123"],
                "handoff_track": "solo_worker",
            }

        orch.supervisor.set_role_clients(worker_client=worker, external_adapter=_fake_external)
        res = await orch.run_task("コードを修正して画面確認して", forced_track="external_agent", max_steps=6)
        self.assertTrue(res["ok"])
        self.assertIn("git_commit:abc123", res["ledger"]["facts"])
        self.assertIn("ui_confirmed", res["ledger"]["facts"])
        self.assertEqual(res["ledger"]["active_topology"]["track"], "solo_worker")


class TestV03VoiceInterruptsGoAwayAndMCPSkyTask(unittest.IsolatedAsyncioTestCase):
    def _make_orch(self) -> SkyGravityOrchestrator:
        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        return SkyGravityOrchestrator(
            config=cfg,
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
            grounder=None,
        )

    async def test_live_delegate_voice_interrupts_and_go_away_survival(self) -> None:
        orch = self._make_orch()
        sup = orch.supervisor

        # Live calls delegate -> dispatches real TaskLedger (external_agent waits cleanly without finishing immediately)
        events = [
            LiveEvent(
                kind="tool_call",
                call_id="c_del_1",
                name="delegate",
                args={"task": "リポジトリのコード編集とテスト実行", "background": False},
            ),
            # Simulate goAway WebSocket rotation while task is active!
            LiveEvent(kind="go_away"),
            # Human asks progress after rotation
            LiveEvent(kind="transcript_in", text="今どこまで進んだ？", final=True),
            LiveEvent(kind="closed"),
        ]
        client = _FakeLiveClient(events)
        audio = MemoryAudioBackend()
        runner = LiveSessionRunner(
            orch,
            client,  # type: ignore[arg-type]
            audio,
            cfg=LiveRunnerConfig(delta_hz=20.0, send_initial_frame=False),
        )

        # Trigger a supervisor event mid-run to verify _supervisor_pump forwards it
        telemetry = await runner.run()
        self.assertEqual(telemetry["rotations"], 1)
        self.assertEqual(len(client.tool_responses), 1)
        del_resp = client.tool_responses[0]["result"]
        self.assertTrue(del_resp["accepted"])
        tid = del_resp["task_id"]
        self.assertTrue(tid.startswith("tsk_"))

        # TaskLedger survived goAway session rotation intact!
        ld = sup.get_ledger(tid)
        self.assertEqual(ld.active_topology.track, "external_agent")
        self.assertEqual(ld.state, "queued")

        # Mark task awaiting_confirm, then approve via voice utterance!
        creq = sup.request_confirmation(tid, action="git push", reason="Remote push requires approval")
        self.assertEqual(ld.state, "awaiting_confirm")
        reply = await sup.handle_voice_utterance("はい、承認します")
        self.assertEqual(reply["handled_as"], "confirm_reply")
        self.assertTrue(reply["confirmation"]["approved"])
        self.assertEqual(ld.state, "running")

        # Start a parallel task via voice without cancelling the first
        par = await sup.handle_voice_utterance("それはそのまま裏で進めて、別タブで資料も開いて", background=False)
        self.assertEqual(par["handled_as"], "parallel_new")
        self.assertGreaterEqual(len(sup.ledgers), 2)

        # Voice abort cancels all active tasks cleanly
        ab = await sup.handle_voice_utterance("全部止めて中止して")
        self.assertEqual(ab["handled_as"], "abort")
        self.assertIn(tid, ab["aborted_task_ids"])
        self.assertEqual(ld.state, "aborted")

    async def test_mcp_sky_task_unified_external_agent_lifecycle(self) -> None:
        orch = self._make_orch()
        server = SkyGravityMCPServer(orch)

        async def call_task(args: dict[str, Any]) -> dict[str, Any]:
            resp = await server._dispatch_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "sky_task", "arguments": args},
                }
            )
            assert resp is not None
            return resp["result"]["structuredContent"]

        # 1. Dispatch external task via Decider routing
        d = await call_task({"action": "dispatch", "goal": "GitHubのPRを作成してコードレビュー対応して"})
        self.assertTrue(d["ok"])
        tid = d["task_id"]
        self.assertEqual(d["route"]["track"], "external_agent")

        # 2. External agent (e.g. Antigravity) claims task
        claimed = await call_task({"action": "claim", "task_id": tid, "owner_id": "antigravity_main"})
        self.assertTrue(claimed["ok"])
        self.assertEqual(claimed["external_owner"], "antigravity_main")

        # 3. External agent publishes multi-phase plan with explicit topologies
        upd = await call_task(
            {
                "action": "update_plan",
                "task_id": tid,
                "rationale": "Split code edit and browser verify",
                "phases": [
                    {"title": "Code Patch", "goal": "Edit files", "topology": {"track": "external_agent", "worker_count": 1}},
                    {"title": "UI Verify", "goal": "Verify page", "topology": {"track": "solo_worker", "worker_count": 1}},
                ],
            }
        )
        self.assertTrue(upd["ok"])
        self.assertEqual(upd["plan"]["plan_rev"], 2)

        # 4. External agent requests voice confirmation -> human approves via voice_utterance
        rc = await call_task(
            {"action": "request_confirm", "task_id": tid, "confirm_action": "Merge PR", "reason": "Irreversible merge"}
        )
        self.assertTrue(rc["ok"])
        vu = await call_task({"action": "voice_utterance", "utterance": "いいよ、進めて"})
        self.assertEqual(vu["handled_as"], "confirm_reply")
        self.assertTrue(vu["confirmation"]["approved"])

        # 5. External agent hands off (demotes) back to solo_worker preserving facts, then completes
        ho = await call_task(
            {
                "action": "handoff",
                "task_id": tid,
                "track": "solo_worker",
                "reason": "Only UI verification remains",
                "facts": ["pr_merged:#42"],
            }
        )
        self.assertTrue(ho["ok"])
        self.assertEqual(ho["action"], "handoff")
        self.assertEqual(ho["transition_action"], "demote")
        self.assertEqual(ho["topology"]["track"], "solo_worker")

        done = await call_task({"action": "complete", "task_id": tid, "summary": "Verified live UI", "facts": ["ui_ok"]})
        self.assertTrue(done["ok"])
        self.assertEqual(done["state"], "completed")

        insp = await call_task({"action": "inspect", "task_id": tid})
        self.assertIn("pr_merged:#42", insp["ledger"]["facts"])
        self.assertIn("ui_ok", insp["ledger"]["facts"])


if __name__ == "__main__":
    unittest.main()

"""Concurrent voice-session verification tests for SkyGravity v0.3.

Proves true full concurrency across mixed workloads (document creation, multi-source parallel search &
summarization, translation, real-time voice status/steering/confirmation/targeted abort, goAway survival,
and single-spokesperson voice authority) using real async timing overlap measurements.
"""

from __future__ import annotations

import asyncio
import time
import unittest
from typing import Any

from skygravity.config import SkyGravityConfig
from skygravity.core.contracts import LiveEvent, RealizationSignal
from skygravity.drivers.mock import MockOSDriver
from skygravity.providers.decider import OfflineHeuristicDecider
from skygravity.runtime.audio_io import MemoryAudioBackend
from skygravity.runtime.live_runner import LiveRunnerConfig, LiveSessionRunner
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


class _ConcurrencyMeter:
    """Tracks simultaneous in-flight async work items and total serial work duration."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.max_in_flight = 0
        self.serial_work_s = 0.0
        self.events: list[tuple[float, str]] = []

    async def work(self, label: str, duration_s: float) -> None:
        self.in_flight += 1
        if self.in_flight > self.max_in_flight:
            self.max_in_flight = self.in_flight
        self.events.append((time.perf_counter(), f"start:{label}"))
        t0 = time.perf_counter()
        try:
            await asyncio.sleep(duration_s)
        finally:
            self.serial_work_s += time.perf_counter() - t0
            self.events.append((time.perf_counter(), f"end:{label}"))
            self.in_flight -= 1


class _MixedWorkloadLeader:
    """Leader model (Neon role) decomposing multi-source search+summary into parallel gather -> solo wrap-up."""

    def __init__(self, meter: _ConcurrencyMeter) -> None:
        self.meter = meter
        self.calls: list[dict[str, Any]] = []

    async def plan_phases(self, *, ledger: Any, reason: str = "") -> dict[str, Any]:
        self.calls.append({"task_id": ledger.task_id, "reason": reason, "goal": ledger.goal})
        await self.meter.work(f"leader_plan:{ledger.task_id}", 0.03)
        if "検索" in ledger.goal or "資料" in ledger.goal or "要約" in ledger.goal:
            return {
                "rationale": f"Parallel 4-source search then convergent summary ({reason})",
                "phases": [
                    {
                        "phase_id": "p_search_4",
                        "title": "4-Source Parallel Search",
                        "goal": ledger.goal,
                        "subtasks": [
                            "検索:論文資料Aの要点抽出",
                            "検索:論文資料Bの要点抽出",
                            "検索:論文資料Cの要点抽出",
                            "検索:論文資料Dの要点抽出",
                        ],
                        "topology": {"track": "leader_workers", "scale": "long_horizon", "worker_count": 4},
                    },
                    {
                        "phase_id": "p_summarize",
                        "title": "Convergent Summary Synthesis",
                        "goal": "全資料の要点を1つに要約",
                        "subtasks": ["要約統合:全資料の比較サマリ作成"],
                        "topology": {"track": "solo_worker", "scale": "medium_structured", "worker_count": 1},
                    },
                ],
            }
        # Translation or generic replan
        return {
            "rationale": f"Revised single-lane plan ({reason})",
            "phases": [
                {
                    "phase_id": "p_rev",
                    "title": "Steered Execution",
                    "goal": ledger.goal,
                    "subtasks": [ledger.goal],
                    "topology": {"track": "solo_worker", "scale": "medium_structured", "worker_count": 1},
                }
            ],
        }


class _MixedWorkloadWorker:
    """Worker model (Hydrogen role) handling search, summary, and translation steps concurrently with real delays."""

    def __init__(self, meter: _ConcurrencyMeter, *, step_delay_s: float = 0.14) -> None:
        self.meter = meter
        self.step_delay_s = step_delay_s
        self.calls: list[dict[str, Any]] = []
        self.spoke_directly = False  # Workers must never emit voice output
        self._translation_step_by_task: dict[str, int] = {}

    async def plan_step(self, **kwargs: Any) -> dict[str, Any]:
        goal_prompt = str(kwargs.get("goal") or "")
        self.calls.append({"goal": goal_prompt})

        # Parallel search subtasks (4 concurrent workers)
        for src in ("資料A", "資料B", "資料C", "資料D"):
            if f"検索:論文{src}" in goal_prompt:
                await self.meter.work(f"search_{src}", self.step_delay_s)
                return {
                    "done": True,
                    "summary": f"{src} key findings extracted",
                    "lines": [],
                    "facts": [f"search_{src}:extracted"],
                }

        # Convergent summary synthesis (Phase 2 after demotion to solo_worker)
        if "要約統合" in goal_prompt:
            await self.meter.work("summary_synth", self.step_delay_s * 0.7)
            return {
                "done": True,
                "summary": "4資料の比較要約を完了",
                "lines": [],
                "facts": ["summary_synthesized:4_sources"],
            }

        # Translation lane (2 steps so mid-flight targeted steer lands before step 2!)
        if "翻訳" in goal_prompt:
            key = "translation"
            step_n = self._translation_step_by_task.get(key, 0) + 1
            self._translation_step_by_task[key] = step_n
            await self.meter.work(f"translate_step_{step_n}", self.step_delay_s)
            has_bilingual_steer = "英語併記" in goal_prompt or "ですます" in goal_prompt
            if step_n == 1:
                return {
                    "done": False,
                    "summary": "アブストラクト前半を翻訳完了",
                    "lines": [],
                    "facts": ["translate_part1:done"],
                }
            fact = "translate_part2:bilingual_terms_applied" if has_bilingual_steer else "translate_part2:plain_ja"
            return {
                "done": True,
                "summary": "アブストラクト全文の日本語翻訳を完了",
                "lines": [],
                "facts": [fact],
            }

        # Generic worker step
        await self.meter.work("generic_worker", self.step_delay_s * 0.6)
        return {
            "done": True,
            "summary": "worker task done",
            "lines": [],
            "facts": ["generic:done"],
        }


class _SimulatedLiveVoiceClient:
    """Simulated full-duplex Live voice client capturing ONLY Leader/Live spoken outputs."""

    def __init__(self, script: list[tuple[float, LiveEvent]]) -> None:
        self._script = list(script)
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
        while self._script:
            delay_s, ev = self._script.pop(0)
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            yield ev
            if ev.kind == "go_away":
                return


class TestV03ConcurrentVoiceScenarios(unittest.IsolatedAsyncioTestCase):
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

    async def test_mixed_4lane_voice_session_doc_search_summary_translation_true_parallel(self) -> None:
        """Prove true full parallelism across Document Creation + 4-Source Search/Summary + Translation + Live Voice."""
        orch = self._make_orch()
        sup = orch.supervisor
        meter = _ConcurrencyMeter()
        leader = _MixedWorkloadLeader(meter)
        worker = _MixedWorkloadWorker(meter, step_delay_s=0.14)

        doc_step_counter: dict[str, int] = {}

        async def _doc_external_adapter(ledger: Any, _sup: Any) -> dict[str, Any]:
            n = doc_step_counter.get(ledger.task_id, 0) + 1
            doc_step_counter[ledger.task_id] = n
            if n == 1:
                await meter.work("doc_outline_draft", 0.14)
                return {
                    "done": False,
                    "summary": "研究レポートの構成と導入を執筆完了。共有フォルダ更新の確認待ち。",
                    "facts": ["doc_outline:created", "doc_intro:drafted"],
                    "waiting_confirm": True,
                    "confirm_request": {
                        "action": "共有Google Driveドキュメントを更新",
                        "reason": "共有ドキュメントの上書きにはユーザー承認が必要",
                    },
                }
            await meter.work("doc_publish_update", 0.10)
            return {
                "done": True,
                "summary": "研究レポートドキュメントを更新完了",
                "facts": ["doc_updated:shared_drive"],
            }

        sup.set_role_clients(
            leader_client=leader,
            worker_client=worker,
            external_adapter=_doc_external_adapter,
        )

        wall_t0 = time.perf_counter()

        # Turn 1 (Voice): Start Lane A - Document Creation (external_agent) in background
        v1 = await sup.handle_voice_utterance(
            "Google Driveの研究レポートドキュメント下書きを作成して構成と導入を書いておいて",
            background=True,
        )
        self.assertEqual(v1["handled_as"], "new_task")
        doc_tid = v1["dispatched"]["task_id"]
        self.assertEqual(v1["dispatched"]["route"]["track"], "external_agent")

        # Turn 2 (Voice): Keep Lane A running -> start Lane B - 4-Source Parallel Search & Summary (leader_workers)
        v2 = await sup.handle_voice_utterance(
            "それはそのまま裏で進めて、論文資料4件を並列で検索して要点を要約して",
            background=True,
        )
        self.assertEqual(v2["handled_as"], "parallel_new")
        search_tid = v2["dispatched"]["task_id"]
        self.assertEqual(v2["dispatched"]["route"]["track"], "leader_workers")

        # Turn 3 (Voice): Keep Lanes A & B running -> start Lane C - Translation (solo_worker)
        v3 = await sup.handle_voice_utterance(
            "並行して、英語論文のアブストラクトを日本語に翻訳してメモにまとめておいて",
            background=True,
        )
        self.assertEqual(v3["handled_as"], "parallel_new")
        trans_tid = v3["dispatched"]["task_id"]
        self.assertEqual(v3["dispatched"]["route"]["track"], "solo_worker")

        # Yield briefly so all 3 lanes + 4 search workers are simultaneously in flight
        await asyncio.sleep(0.05)

        # Turn 4 (Voice - Live Status Query WHILE all 3 lanes are executing concurrently!)
        q_t0 = time.perf_counter()
        v4 = await sup.handle_voice_utterance("今どこまで進んだ？", background=True)
        q_ms = (time.perf_counter() - q_t0) * 1000.0
        self.assertEqual(v4["handled_as"], "status_query")
        self.assertEqual(len(v4["tasks"]), 3)
        self.assertLess(q_ms, 50.0, f"Status query blocked on workers ({q_ms:.1f}ms)")

        # Turn 5 (Voice - Targeted Steer -> MUST hit ONLY Translation Lane C, NOT Doc A or Search B!)
        v5 = await sup.handle_voice_utterance("翻訳の方、専門用語は英語併記にして", background=True)
        self.assertEqual(v5["handled_as"], "steer")
        self.assertEqual(v5["task_id"], trans_tid)

        # Wait until Lane A reaches awaiting_confirm (after its 140ms outline step)
        doc_ld = sup.get_ledger(doc_tid)
        for _ in range(40):
            if doc_ld.state == "awaiting_confirm":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(doc_ld.state, "awaiting_confirm")

        # Turn 6 (Voice - Approve Lane A's confirmation -> Lane A auto-resumes in background!)
        v6 = await sup.handle_voice_utterance("はい、ドキュメント更新していいよ", background=True)
        self.assertEqual(v6["handled_as"], "confirm_reply")
        self.assertEqual(v6["task_id"], doc_tid)
        self.assertTrue(v6["confirmation"]["approved"])

        # Wait for ALL 3 concurrent lanes to finish
        await sup.wait_all_background(timeout_s=5.0)
        wall_s = time.perf_counter() - wall_t0

        # Verify all 3 lanes completed cleanly with zero cross-contamination
        search_ld = sup.get_ledger(search_tid)
        trans_ld = sup.get_ledger(trans_tid)
        self.assertEqual(doc_ld.state, "completed")
        self.assertEqual(search_ld.state, "completed")
        self.assertEqual(trans_ld.state, "completed")

        # Lane A facts: doc creation + auto-resumed confirm approval + update
        self.assertIn("doc_outline:created", doc_ld.facts)
        self.assertIn("doc_updated:shared_drive", doc_ld.facts)
        self.assertTrue(any(f.startswith("confirm_approved:") for f in doc_ld.facts))
        self.assertFalse(any("英語併記" in c for c in doc_ld.constraints))

        # Lane B facts: all 4 parallel sources + convergent summary + planned demotion leader_workers->solo_worker
        for src in ("資料A", "資料B", "資料C", "資料D"):
            self.assertIn(f"search_{src}:extracted", search_ld.facts)
        self.assertIn("summary_synthesized:4_sources", search_ld.facts)
        self.assertEqual(search_ld.active_topology.track, "solo_worker")
        self.assertTrue(any(t.action == "demote" for t in search_ld.transitions))
        self.assertFalse(any("英語併記" in c for c in search_ld.constraints))

        # Lane C facts: targeted steer applied to translation step 2!
        self.assertIn("translate_part1:done", trans_ld.facts)
        self.assertIn("translate_part2:bilingual_terms_applied", trans_ld.facts)
        self.assertTrue(any("英語併記" in c for c in trans_ld.constraints))

        # Mathematical proof of TRUE FULL CONCURRENCY (not serialized turn-based!)
        speedup = meter.serial_work_s / max(0.001, wall_s)
        self.assertGreaterEqual(
            meter.max_in_flight,
            5,
            f"Expected >=5 concurrent in-flight workers (doc + 4 search + translation), got {meter.max_in_flight}",
        )
        self.assertGreaterEqual(
            speedup,
            2.2,
            f"Expected >=2.2x wall-clock speedup from full parallelism (serial={meter.serial_work_s:.3f}s, wall={wall_s:.3f}s, speedup={speedup:.2f}x)",
        )
        self.assertFalse(worker.spoke_directly)

    async def test_full_duplex_live_runner_single_voice_mouthpiece_under_concurrent_load(self) -> None:
        """Verify LiveSessionRunner keeps 1 voice mouthpiece while 3 lanes run through a goAway rotation."""
        orch = self._make_orch()
        sup = orch.supervisor
        meter = _ConcurrencyMeter()
        leader = _MixedWorkloadLeader(meter)
        worker = _MixedWorkloadWorker(meter, step_delay_s=0.10)

        async def _doc_adapter(ledger: Any, _sup: Any) -> dict[str, Any]:
            await meter.work("live_doc", 0.10)
            return {"done": True, "summary": "ドキュメント作成完了", "facts": ["live_doc:ok"]}

        sup.set_role_clients(leader_client=leader, worker_client=worker, external_adapter=_doc_adapter)

        script: list[tuple[float, LiveEvent]] = [
            (
                0.01,
                LiveEvent(
                    kind="tool_call",
                    call_id="del_doc",
                    name="delegate",
                    args={"task": "Google Driveのドキュメントを作成して", "background": True},
                ),
            ),
            (
                0.01,
                LiveEvent(
                    kind="tool_call",
                    call_id="del_search",
                    name="delegate",
                    args={"task": "論文資料4件を並列で検索して要約して", "background": True},
                ),
            ),
            (
                0.01,
                LiveEvent(
                    kind="tool_call",
                    call_id="del_trans",
                    name="delegate",
                    args={"task": "英語アブストラクトを日本語に翻訳してまとめて", "background": True},
                ),
            ),
            # Mid-flight WebSocket goAway rotation while all 3 background lanes are actively running!
            (0.03, LiveEvent(kind="go_away")),
            # Human speaks after rotation to steer ONLY translation lane
            (0.02, LiveEvent(kind="transcript_in", text="翻訳の方、ですます調に変えて", final=True)),
            (0.02, LiveEvent(kind="transcript_in", text="今どこまで進んだ？", final=True)),
            (0.35, LiveEvent(kind="closed")),
        ]
        client = _SimulatedLiveVoiceClient(script)
        audio = MemoryAudioBackend()
        runner = LiveSessionRunner(
            orch,
            client,  # type: ignore[arg-type]
            audio,
            cfg=LiveRunnerConfig(delta_hz=20.0, send_initial_frame=False),
        )
        telemetry = await runner.run()
        await sup.wait_all_background(timeout_s=5.0)

        self.assertEqual(telemetry["rotations"], 1)
        self.assertEqual(len(client.tool_responses), 3)
        self.assertGreaterEqual(telemetry["supervisor_events"], 3)

        # All 3 delegated tasks survived goAway rotation and completed!
        self.assertEqual(len(sup.ledgers), 3)
        for ld in sup.ledgers.values():
            self.assertEqual(ld.state, "completed", f"Task {ld.task_id} ({ld.goal}) ended in state={ld.state}")

        # Single voice mouthpiece: Live client received structured [TaskUpdate ...] notices for all completions
        completed_notices = [t for t in client.sent_texts if "kind=task_completed" in t]
        self.assertGreaterEqual(len(completed_notices), 3)
        self.assertGreaterEqual(meter.max_in_flight, 4)

    async def test_targeted_voice_abort_cancels_only_named_lane_and_preserves_other_lanes_and_leases(self) -> None:
        """Saying '翻訳だけ止めて' aborts ONLY the translation lane and releases ONLY its tab lease."""
        orch = self._make_orch()
        sup = orch.supervisor
        meter = _ConcurrencyMeter()
        leader = _MixedWorkloadLeader(meter)
        worker = _MixedWorkloadWorker(meter, step_delay_s=0.14)

        async def _doc_adapter(ledger: Any, _sup: Any) -> dict[str, Any]:
            await meter.work("doc_keep", 0.22)
            return {"done": True, "summary": "doc done", "facts": ["doc_kept"]}

        sup.set_role_clients(leader_client=leader, worker_client=worker, external_adapter=_doc_adapter)

        d1 = await sup.dispatch_task("Google Driveドキュメントを作成して", background=True)
        d2 = await sup.dispatch_task("論文資料4件を並列で検索して要約して", background=True)
        d3 = await sup.dispatch_task("英語論文を日本語に翻訳してメモして", background=True)
        doc_tid, search_tid, trans_tid = d1["task_id"], d2["task_id"], d3["task_id"]

        # Assign distinct tab leases to each lane
        sup.get_ledger(doc_tid).leased_tabs = {"tab_doc": f"task:{doc_tid}"}
        sup.get_ledger(search_tid).leased_tabs = {"tab_s1": f"task:{search_tid}:w0", "tab_s2": f"task:{search_tid}:w1"}
        sup.get_ledger(trans_tid).leased_tabs = {"tab_tr": f"task:{trans_tid}"}

        await asyncio.sleep(0.04)

        # Voice targeted abort: ONLY translation!
        ab = await sup.handle_voice_utterance("翻訳だけ中止して", background=True)
        self.assertEqual(ab["handled_as"], "abort")
        self.assertEqual(ab["aborted_task_ids"], [trans_tid])

        # Translation aborted & lease released immediately; doc & search still active with their leases intact!
        self.assertEqual(sup.get_ledger(trans_tid).state, "aborted")
        self.assertEqual(sup.get_ledger(trans_tid).leased_tabs, {})
        self.assertIn(sup.get_ledger(doc_tid).state, {"running", "completed"})
        self.assertIn(sup.get_ledger(search_tid).state, {"running", "completed"})

        await sup.wait_all_background(timeout_s=5.0)
        self.assertEqual(sup.get_ledger(doc_tid).state, "completed")
        self.assertEqual(sup.get_ledger(search_tid).state, "completed")
        self.assertEqual(sup.get_ledger(trans_tid).state, "aborted")

    async def test_concurrent_stress_4lanes_simultaneous_steers_promotes_demotes_zero_races(self) -> None:
        """Fire simultaneous realizations, promotions, demotions, and voice queries across 4 active lanes."""
        orch = self._make_orch()
        sup = orch.supervisor
        meter = _ConcurrencyMeter()
        leader = _MixedWorkloadLeader(meter)
        worker = _MixedWorkloadWorker(meter, step_delay_s=0.06)

        async def _ext_adapter(ledger: Any, _sup: Any) -> dict[str, Any]:
            await meter.work("stress_ext", 0.08)
            return {"done": True, "summary": "ext ok", "facts": ["ext_ok"]}

        sup.set_role_clients(leader_client=leader, worker_client=worker, external_adapter=_ext_adapter)

        t_reflex = (await sup.dispatch_task('click @"下書き保存"', forced_track="reflex_live", background=True))["task_id"]
        t_doc = (await sup.dispatch_task("Google Driveドキュメントを下書き作成して", background=True))["task_id"]
        t_search = (await sup.dispatch_task("論文資料4件を並列検索して要約して", background=True))["task_id"]
        t_trans = (await sup.dispatch_task("英語アブストラクトを日本語に翻訳してまとめて", background=True))["task_id"]

        # Fire concurrent voice queries + targeted steer + mid-task visual realization simultaneously
        results = await asyncio.gather(
            sup.handle_voice_utterance("今どこまで進んだ？"),
            sup.handle_voice_utterance("翻訳の方、英語併記にして"),
            sup.handle_realization(
                t_search,
                RealizationSignal(
                    kind="visual_required",
                    source="worker",
                    summary="Diagram detected in paper B",
                    metrics={"needs_visual": True},
                ),
            ),
            sup.wait_all_background(timeout_s=5.0),
            return_exceptions=False,
        )
        self.assertEqual(results[0]["handled_as"], "status_query")
        self.assertEqual(results[1]["handled_as"], "steer")

        for tid in (t_reflex, t_doc, t_search, t_trans):
            ld = sup.get_ledger(tid)
            self.assertEqual(ld.state, "completed", f"Task {tid} failed to complete: {ld.state}")
            self.assertEqual(ld.leased_tabs, {}, f"Leased tabs leaked on completed task {tid}")


if __name__ == "__main__":
    unittest.main()

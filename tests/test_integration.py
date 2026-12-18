"""End-to-end integration tests for SkyGravityOrchestrator, SkyGravityMCPServer, and CLI."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import unittest
from typing import Any

from skygravity.cli import main as cli_main
from skygravity.config import SkyGravityConfig
from skygravity.core.commands import parse_command_line
from skygravity.core.contracts import (
    ActionEnvelope,
    ActionMode,
    BBoxPx,
    LiveEvent,
    SessionState,
)
from skygravity.drivers.mock import MockOSDriver
from skygravity.providers.decider import GeminiDecisionClient
from skygravity.providers.grounder import GeminiVisionGrounder
from skygravity.runtime import SkyGravityMCPServer, SkyGravityOrchestrator


class SkyGravityIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_goal_reports_stale_action_without_replaying_it(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver)
        self.addCleanup(orch.close)
        orch.config.scroll_debounce_s = 0

        class Planner:
            calls = 0

            async def plan_step(self, *, observation, **kwargs):
                self.calls += 1
                node = observation.nodes[0]
                widget = driver._widgets[0]
                box = widget.bbox_px
                widget.bbox_px = BBoxPx(box.x + 46, box.y, box.w, box.h)
                await orch.observe()
                return {"lines": [f'click #{node["id"]}'], "summary": "Click control"}

        planner = Planner()
        result = await orch.run_goal("Read mock page", planner=planner, preflight_triage=False)
        self.assertEqual(result["status"], "stale_scene")
        self.assertIn("moved 46.0px (>16px)", result["detail"])
        self.assertEqual(result["recovery"], {
            "action": "refresh_and_replan",
            "failed_command_executed": False,
            "observed_scene_revision": result["final_rev"],
        })
        self.assertIn("do not replay earlier commands", result["summary"])
        self.assertEqual(planner.calls, 1)

    async def test_throttled_ax_does_not_show_controls_from_previous_window(self) -> None:
        driver = MockOSDriver()
        driver.pid = 123
        orch = SkyGravityOrchestrator(driver=driver)
        self.addCleanup(orch.close)
        orch.pid_limiter.max_hz = 0.01

        original, _ = await orch.observe()
        self.assertTrue(original.nodes)
        same, _ = await orch.observe()
        self.assertEqual(same.nodes, original.nodes)

        # A second document can have the same title and process but a different window.
        driver.window_id = "other-document"
        driver._widgets[0].label = "Chapter Two"
        throttled, _ = await orch.observe()
        self.assertEqual(throttled.nodes, [])

        # The next allowed AX capture repopulates the scene normally.
        orch.pid_limiter.max_hz = 0
        refreshed, _ = await orch.observe()
        self.assertIn("Chapter Two", [node["label"] for node in refreshed.nodes])

    async def test_1_orchestrator_workflow_ax_fast_path_and_cropped_canvas_grounder(self) -> None:
        decider_calls: list[dict[str, Any]] = []
        grounder_calls: list[dict[str, Any]] = []

        async def fake_decider_post(
            url: str,
            body: dict[str, Any],
            headers: dict[str, str],
            timeout_s: float,
        ) -> dict[str, Any]:
            decider_calls.append({"url": url, "body": body})
            qs = body.get("questions", {})
            q_names = list(qs.keys()) if isinstance(qs, dict) else [q.get("name", "risk") for q in qs]
            answers = {}
            for name in q_names:
                if name == "pick":
                    answers[name] = {"noul": 0.0, "choice": "", "reason": "canvas element"}
                else:
                    answers[name] = {"noul": 0.1, "choice": "yes", "reason": "safe"}
            return {"answers": answers}

        async def fake_grounder_post(
            url: str,
            body: dict[str, Any],
            headers: dict[str, str],
            timeout_s: float,
        ) -> dict[str, Any]:
            grounder_calls.append({"url": url, "body": body})
            return {"found": True, "x": 500, "y": 500}

        driver = MockOSDriver()
        decider = GeminiDecisionClient(api_key="test-key", http_post=fake_decider_post)
        grounder = GeminiVisionGrounder(api_key="test-key", http_post=fake_grounder_post)
        orch = SkyGravityOrchestrator(driver=driver, decider=decider, grounder=grounder)

        # 1) Initial SceneGraph observation
        obs1, delta1 = await orch.observe()
        self.assertEqual(delta1.transition, "initial")
        self.assertEqual(obs1.scene_revision, 1)
        title_node = next(n for n in obs1.nodes if n["label"] == "タイトル")
        title_id = title_node["id"]

        # 2) Cursorless Background fill via 0ms editable fast-path (0 decider calls!)
        cursor_before = driver.cursor_pos
        outcomes = await orch.execute_lines(
            [f'fill #{title_id} "Quarterly Roadmap"'],
            scene_revision=obs1.scene_revision,
            mode=ActionMode.BACKGROUND,
        )
        self.assertEqual(len(outcomes), 1)
        fill_out = outcomes[0]
        self.assertTrue(fill_out.ok)
        self.assertEqual(fill_out.tier_used, "tier1_ax_bg")
        self.assertEqual(driver.cursor_pos, cursor_before)
        self.assertEqual(len(decider_calls), 0)
        self.assertIsNotNone(fill_out.verification)
        self.assertEqual(fill_out.verification.status, "confirmed")
        self.assertEqual(fill_out.verification.via, "json_delta")

        diff_info = orch.diff_since(obs1.scene_revision)
        self.assertEqual(diff_info["count"], 1)
        self.assertEqual(diff_info["deltas"][0]["transition"], "value_changed")

        # 3) Canvas pixel change with empty AX diff -> canvas_updated + cropped grounder fallback
        driver.draw_on_canvas(x=1300, y=240, w=200, h=200, color=(220, 38, 38))
        obs2, delta2 = await orch.observe()
        self.assertEqual(delta2.transition, "canvas_updated")
        self.assertIsNotNone(delta2.canvas_dirty_rect)
        self.assertIsNotNone(orch.last_canvas_crop)
        self.assertIsNotNone(orch.last_canvas_crop.crop_box)
        self.assertLess(orch.last_canvas_crop.width, driver.width)

        # Click visual-only canvas element in drive mode -> triggers cropped GeminiVisionGrounder
        orch.mode = ActionMode.DRIVE
        decider_calls_before = len(decider_calls)
        canvas_outcomes = await orch.execute_lines(
            ['click @"red canvas card"'],
            scene_revision=obs2.scene_revision,
            mode=ActionMode.DRIVE,
        )
        self.assertEqual(len(canvas_outcomes), 1)
        self.assertTrue(canvas_outcomes[0].ok)
        self.assertEqual(canvas_outcomes[0].tier_used, "tier3_drive")
        self.assertEqual(len(grounder_calls), 1)
        self.assertEqual(orch.metrics["grounder_fallback_count"], 1)
        # Grounded center of the red rectangle (~1400, 340) inside crop box
        cx, cy = driver.cursor_pos
        self.assertGreaterEqual(cx, 1270)
        self.assertLessEqual(cx, 1530)
        self.assertGreaterEqual(cy, 210)
        self.assertLessEqual(cy, 470)
        self.assertGreaterEqual(len(decider_calls), decider_calls_before)

    async def test_2_stale_scene_protection(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(scroll_debounce_s=0.0),
            driver=driver,
        )
        obs1, _ = await orch.observe()
        save_node = next(n for n in obs1.nodes if n["label"] == "下書き保存")
        save_id = save_node["id"]

        # Move the widget by 10px (<= 16px) and advance scene revision -> should still succeed
        save_widget = next(w for w in driver._widgets if w.automation_id == "btn_save_draft")
        save_widget.bbox_px = BBoxPx(150, 750, 200, 52)
        obs2, _ = await orch.observe()
        self.assertEqual(obs2.scene_revision, 2)

        ok_env = ActionEnvelope(
            command_id="c_ok",
            scene_revision=obs1.scene_revision,
            command=parse_command_line(f"click #{save_id}"),
            mode=ActionMode.BACKGROUND,
        )
        res_ok = await orch.execute_envelope(ok_env)
        self.assertTrue(res_ok.ok)

        # Move the widget by 40px (> 16px) and re-observe -> stale_scene must abort!
        save_widget.bbox_px = BBoxPx(195, 750, 200, 52)
        obs3, _ = await orch.observe()
        self.assertGreater(obs3.scene_revision, obs2.scene_revision)

        stale_env = ActionEnvelope(
            command_id="c_stale",
            scene_revision=obs1.scene_revision,
            command=parse_command_line(f"click #{save_id}"),
            mode=ActionMode.BACKGROUND,
        )
        res_stale = await orch.execute_envelope(stale_env)
        self.assertFalse(res_stale.ok)
        self.assertEqual(res_stale.status, "stale_scene")

    async def test_3_safety_gate_publish_blocking_vs_human_confirm_and_mcp_no_auto_confirm(self) -> None:
        # Unconfirmed orchestrator blocks "公開 (Publish)"
        driver1 = MockOSDriver()
        orch_headless = SkyGravityOrchestrator(driver=driver1, confirm_responder=None)
        obs1, _ = await orch_headless.observe()

        denied = await orch_headless.execute_lines(
            ['click @"公開 (Publish)"'],
            scene_revision=obs1.scene_revision,
        )
        self.assertFalse(denied[0].ok)
        self.assertEqual(denied[0].status, "denied")
        self.assertFalse(driver1.modal_open)
        self.assertFalse(driver1.published)

        # MCP server on headless orchestrator MUST NOT allow auto_confirm
        mcp = SkyGravityMCPServer(orch_headless)
        auto_confirm_resp = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "lines": ['click @"公開 (Publish)"'],
                    "scene_revision": obs1.scene_revision,
                    "auto_confirm": True,
                },
            }
        )
        self.assertTrue(auto_confirm_resp["isError"])
        self.assertFalse(auto_confirm_resp["structuredContent"]["ok"])
        self.assertFalse(driver1.modal_open)

        mcp_no_responder_resp = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "lines": ['click @"公開 (Publish)"'],
                    "scene_revision": obs1.scene_revision,
                },
            }
        )
        self.assertTrue(mcp_no_responder_resp["isError"])
        self.assertEqual(mcp_no_responder_resp["structuredContent"]["outcomes"][0]["status"], "denied")
        self.assertFalse(driver1.modal_open)

        # Local human confirm_responder approves -> succeeds!
        seen_prompts: list[tuple[str, str, str]] = []

        async def local_human_approve(cmd_id: str, summary: str, reason: str) -> bool:
            seen_prompts.append((cmd_id, summary, reason))
            return True

        driver2 = MockOSDriver()
        orch_human = SkyGravityOrchestrator(driver=driver2, confirm_responder=local_human_approve)
        obs2, _ = await orch_human.observe()
        approved = await orch_human.execute_lines(
            ['click @"公開 (Publish)"'],
            scene_revision=obs2.scene_revision,
        )
        self.assertTrue(approved[0].ok)
        self.assertEqual(len(seen_prompts), 1)
        self.assertTrue(driver2.modal_open)

    async def test_4_utterance_speculative_buffer_live_events(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver)
        obs, _ = await orch.observe()
        search_id = next(n["id"] for n in obs.nodes if n["label"] == "検索 (Search)")
        save_id = next(n["id"] for n in obs.nodes if n["label"] == "下書き保存")

        # User starts speaking -> focus runs immediately mid-sentence, click is deferred
        await orch.handle_live_event(LiveEvent(kind="activity", active=True))
        mid_outcomes = await orch.handle_live_event(
            LiveEvent(
                kind="tool_call",
                call_id="call_1",
                name="act",
                args={"lines": [f"focus #{search_id}", f"click #{save_id}"]},
            )
        )
        self.assertEqual(len(mid_outcomes), 1)
        self.assertEqual(mid_outcomes[0].detail, "Focused search_box")
        self.assertEqual(driver.draft_saved_count, 0)
        self.assertEqual(len(orch.utterance_buffer.deferred_queue), 1)

        # User self-corrects with "やっぱりやめて" -> deferred click must be aborted
        await orch.handle_live_event(
            LiveEvent(kind="transcript_in", text="やっぱりやめて", final=False)
        )
        self.assertEqual(len(orch.utterance_buffer.deferred_queue), 0)
        flushed_after_abort = await orch.handle_live_event(
            LiveEvent(kind="transcript_in", text="やっぱりやめて", final=True)
        )
        self.assertEqual(flushed_after_abort, [])
        self.assertEqual(driver.draft_saved_count, 0)

        # New turn without abort -> finalization executes deferred click
        await orch.handle_live_event(LiveEvent(kind="turn_complete", final=True))
        await orch.handle_live_event(LiveEvent(kind="activity", active=True))
        await orch.handle_live_event(
            LiveEvent(
                kind="tool_call",
                call_id="call_2",
                name="act",
                args={"lines": [f"click #{save_id}"]},
            )
        )
        self.assertEqual(driver.draft_saved_count, 0)
        await orch.handle_live_event(LiveEvent(kind="activity", active=False))
        final_outcomes = await orch.handle_live_event(
            LiveEvent(kind="transcript_in", text="下書き保存して", final=True)
        )
        self.assertEqual(len(final_outcomes), 1)
        self.assertTrue(final_outcomes[0].ok)
        self.assertEqual(driver.draft_saved_count, 1)

    async def test_5_mcp_server_streams_batch_check_and_priority_stop_preemption(self) -> None:
        decider_posts: list[dict[str, Any]] = []

        async def fake_decider_post(
            url: str,
            body: dict[str, Any],
            headers: dict[str, str],
            timeout_s: float,
        ) -> dict[str, Any]:
            decider_posts.append({"url": url, "body": body})
            qs = body.get("questions", {})
            q_names = list(qs.keys()) if isinstance(qs, dict) else [q["name"] for q in qs]
            return {
                "answers": {
                    q_name: {
                        "noul": 0.92 if idx == 0 else 0.12,
                        "choice": "yes" if idx == 0 else "no",
                        "reason": f"evaluated {q_name}",
                    }
                    for idx, q_name in enumerate(q_names)
                }
            }

        confirm_entered = asyncio.Event()
        release_confirm = asyncio.Event()

        async def slow_human_confirm(cmd_id: str, summary: str, reason: str) -> bool:
            confirm_entered.set()
            await release_confirm.wait()
            return True

        driver = MockOSDriver()
        decider = GeminiDecisionClient(
            api_key="test-key",
            model="gemini-decision-2",
            http_post=fake_decider_post,
        )
        orch = SkyGravityOrchestrator(
            driver=driver,
            decider=decider,
            confirm_responder=slow_human_confirm,
        )
        mcp = SkyGravityMCPServer(orch)

        server = await asyncio.start_server(mcp.serve_streams, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

        async def rpc(req_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            msg: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                msg["params"] = params
            writer.write((json.dumps(msg) + "\n").encode("utf-8"))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=3.0)
            return json.loads(raw.decode("utf-8"))

        try:
            init_res = await rpc(1, "initialize", {})
            self.assertEqual(init_res["result"]["serverInfo"]["name"], "skygravity")

            tools_res = await rpc(2, "tools/list", {})
            tool_names = {t["name"] for t in tools_res["result"]["tools"]}
            self.assertEqual(
                tool_names,
                {
                    "sky_observe",
                    "sky_tabs",
                    "sky_diff",
                    "sky_act",
                    "sky_guide",
                    "sky_check",
                    "sky_triage",
                    "sky_stop",
                    "sky_status",
                },
            )

            obs_res = await rpc(3, "tools/call", {"name": "sky_observe", "arguments": {"include_image": False}})
            obs_payload = obs_res["result"]["structuredContent"]
            self.assertEqual(obs_payload["scene_revision"], 1)
            title_id = next(n["id"] for n in obs_payload["nodes"] if n["label"] == "タイトル")

            act_res = await rpc(
                4,
                "tools/call",
                {
                    "name": "sky_act",
                    "arguments": {
                        "lines": [f'fill #{title_id} "MCP Draft"'],
                        "scene_revision": 1,
                    },
                },
            )
            self.assertTrue(act_res["result"]["structuredContent"]["ok"])

            diff_res = await rpc(5, "tools/call", {"name": "sky_diff", "arguments": {"since_rev": 1}})
            self.assertEqual(diff_res["result"]["structuredContent"]["count"], 1)
            self.assertEqual(
                diff_res["result"]["structuredContent"]["deltas"][0]["transition"],
                "value_changed",
            )

            # sky_check batches multiple questions in ONE gemini-decision-2 call
            check_res = await rpc(
                6,
                "tools/call",
                {
                    "name": "sky_check",
                    "arguments": {
                        "questions": [
                            "Is the title field filled?",
                            "Is the publish modal currently open?",
                        ]
                    },
                },
            )
            self.assertEqual(len(decider_posts), 1)
            self.assertTrue(decider_posts[0]["url"].endswith("/decisions"))
            self.assertEqual(decider_posts[0]["body"]["model"], "gemini-decision-2")
            self.assertEqual(len(decider_posts[0]["body"]["questions"]), 2)
            answers = check_res["result"]["structuredContent"]["answers"]
            self.assertEqual(len(answers), 2)
            self.assertEqual(answers[0]["choice"], "yes")
            self.assertEqual(answers[1]["choice"], "no")

            # Priority sky_stop preemption while sky_act is blocked in REVIEWING
            current_rev = act_res["result"]["structuredContent"]["scene_revision"]
            blocked_req = {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "sky_act",
                    "arguments": {
                        "lines": ['click @"公開 (Publish)"'],
                        "scene_revision": current_rev,
                    },
                },
            }
            writer.write((json.dumps(blocked_req) + "\n").encode("utf-8"))
            await writer.drain()

            await asyncio.wait_for(confirm_entered.wait(), timeout=2.0)
            self.assertEqual(orch.state, SessionState.REVIEWING)

            # Send sky_stop out-of-band while id=7 is still blocked in REVIEWING
            stop_req = {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "sky_stop", "arguments": {}},
            }
            writer.write((json.dumps(stop_req) + "\n").encode("utf-8"))
            await writer.drain()

            # Read both responses (id=8 sky_stop and id=7 preempted sky_act)
            resps: dict[int, dict[str, Any]] = {}
            for _ in range(2):
                line = await asyncio.wait_for(reader.readline(), timeout=2.0)
                parsed = json.loads(line.decode("utf-8"))
                resps[parsed["id"]] = parsed

            self.assertEqual(resps[8]["result"]["structuredContent"]["state"], SessionState.TERMINATED)
            self.assertEqual(resps[7]["result"]["structuredContent"]["status"], "paused")
            self.assertEqual(orch.state, SessionState.TERMINATED)
            self.assertFalse(driver.modal_open)
            self.assertFalse(driver.published)
        finally:
            release_confirm.set()
            writer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            server.close()
            if hasattr(server, "close_clients"):
                server.close_clients()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), timeout=1.0)

    def test_6_cli_subcommands(self) -> None:
        # doctor --json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["doctor", "--json", "--platform", "mock"])
        self.assertEqual(rc, 0)
        doc_data = json.loads(buf.getvalue())
        self.assertTrue(doc_data["ok"])
        self.assertEqual(doc_data["platform"], "mock")

        # mcp --print-config
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["mcp", "--print-config"])
        self.assertEqual(rc, 0)
        mcp_cfg = json.loads(buf.getvalue())
        self.assertEqual(mcp_cfg["mcpServers"]["skygravity"]["command"], "skygravity")
        self.assertEqual(mcp_cfg["mcpServers"]["skygravity"]["args"], ["mcp"])

        # demo --json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["demo", "--json"])
        self.assertEqual(rc, 0)
        demo_data = json.loads(buf.getvalue())
        self.assertTrue(demo_data["ok"])
        self.assertTrue(demo_data["steps"]["cursorless_fill"]["cursor_unchanged"])
        self.assertTrue(demo_data["steps"]["toast_stability"]["stable_ids_preserved"])
        self.assertEqual(demo_data["steps"]["safety_gate_block"]["status"], "denied")

        # bench --iterations 5 --json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["bench", "--iterations", "5", "--json"])
        self.assertEqual(rc, 0)
        bench_data = json.loads(buf.getvalue())
        self.assertTrue(bench_data["ok"])
        self.assertEqual(bench_data["iterations"], 5)
        self.assertGreaterEqual(bench_data["p95_ms"], bench_data["p50_ms"])

        # run --platform mock --text ... --json
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["run", "--platform", "mock", "--mode", "dry_run", "--text", 'click @"タイトル"', "--json"])
        self.assertEqual(rc, 0)
        run_data = json.loads(buf.getvalue())
        self.assertTrue(run_data["ok"])
        self.assertEqual(run_data["outcomes"][0]["status"], "dry_run")


if __name__ == "__main__":
    unittest.main()

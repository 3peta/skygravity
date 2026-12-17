"""Tests for working-agent decision routes (upgraded sky_check/decide_questions & pre-flight sky_triage)."""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import io
import json
import threading
import time
import unittest
from typing import Any

from skygravity.cli import main as cli_main
from skygravity.config import SkyGravityConfig
from skygravity.core.contracts import ActionMode, BBoxPx, BrowserTab, DecisionQuestion, RawAXNode
from skygravity.drivers import MockOSDriver
from skygravity.drivers.browser import CDPBrowserDriver, find_chromium_executable
from skygravity.drivers.cdp_bridge import CDPBrowserBridge
from skygravity.providers.decider import GeminiDecisionClient, OfflineHeuristicDecider
from skygravity.providers.openai_compat import ChatPlannerClient, OpenAICompatibleDecisionClient
from skygravity.runtime.mcp_server import SkyGravityMCPServer
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


class _FakeTabCDP(CDPBrowserBridge):
    """Lightweight CDP fake with two tabs for testing tab-isolated decisions and URL sanitization."""

    def __init__(self, *, max_tabs: int = 20) -> None:
        super().__init__(endpoint_url="http://127.0.0.1:9222", max_tabs=max_tabs)
        self._fake_tabs = [
            BrowserTab(
                tab_id="tab-alpha",
                title="Alpha Search",
                url="https://alpha.example.com/search?token=SECRET_ALPHA",
                active=True,
                index=0,
            ),
            BrowserTab(
                tab_id="tab-beta",
                title="Beta Checkout",
                url="https://beta.example.com/cart?api_key=SECRET_BETA",
                active=False,
                index=1,
            ),
        ]
        self.active_tab_id = "tab-alpha"

    def probe(self, *, force: bool = False) -> tuple[bool, str, list[dict[str, Any]]]:
        return (True, "fake-cdp", [{"id": t.tab_id, "type": "page", "title": t.title, "url": t.url} for t in self._fake_tabs])

    def list_tabs(self, *, force: bool = False) -> list[BrowserTab]:
        return list(self._fake_tabs)

    def resolve_tab(
        self,
        tab_ref: str | int | None = None,
        *,
        active_window: dict[str, Any] | None = None,
        force: bool = False,
    ) -> BrowserTab | None:
        if tab_ref is None:
            return self._fake_tabs[0] if self._fake_tabs else None
        raw = str(tab_ref).strip()
        if raw.startswith("#"):
            raw = raw[1:]
        if raw.isdigit():
            idx = int(raw)
            if 0 <= idx < len(self._fake_tabs):
                return self._fake_tabs[idx]
        for t in self._fake_tabs:
            if t.tab_id == raw:
                return t
        for t in self._fake_tabs:
            if t.tab_id.startswith(raw):
                return t
        needle = raw[1:].strip().lower() if raw.startswith("@") else raw.lower()
        for t in self._fake_tabs:
            if needle in t.title.lower() or needle in t.url.lower():
                return t
        return None

    def read_dom_nodes(
        self,
        *,
        active_window: dict[str, Any] | None = None,
        max_nodes: int = 250,
        tab_id: str | None = None,
    ) -> list[RawAXNode]:
        tab = self.resolve_tab(tab_id) or (self._fake_tabs[0] if self._fake_tabs else None)
        if tab is None:
            return []
        return [
            RawAXNode(
                window_id=tab.tab_id,
                role="button",
                raw_role="button",
                bbox_px=BBoxPx(10, 10, 120, 32),
                label=f"Action on {tab.title}",
                automation_id=f"btn_{tab.tab_id}",
                window_title=tab.title,
                app_name="Chrome",
                page_url=tab.url,
            )
        ]

    def capture_tab_screenshot(
        self,
        tab_id: str | None = None,
        *,
        active_window: dict[str, Any] | None = None,
        quality: int = 75,
        region: BBoxPx | None = None,
    ) -> Any:
        from skygravity.core.contracts import Frame

        tab = self.resolve_tab(tab_id)
        if tab is None:
            return None
        # Embed tab_id marker bytes inside fake JPEG payload for frame-identity assertions
        return Frame(
            jpeg_bytes=f"FAKEJPEG:{tab.tab_id}".encode("ascii"),
            width=800,
            height=600,
            timestamp=time.time(),
            seq=1,
            dhash=12345,
        )

    def new_tab(
        self,
        url: str = "about:blank",
        *,
        background: bool = False,
        wait_until: str = "none",
        wait_timeout_s: float = 8.0,
    ) -> tuple[bool, BrowserTab | None, str]:
        idx = len(self._fake_tabs)
        tid = f"tab-ephemeral-{idx + 1}"
        tab = BrowserTab(tab_id=tid, title=f"Worker Tab {idx + 1}", url=url, active=not background, index=idx)
        if not background:
            for existing in self._fake_tabs:
                existing.active = False
            self.active_tab_id = tid
        self._fake_tabs.append(tab)
        return (True, tab, f"Opened {tid}")

    def activate_tab(self, tab_ref: str | int) -> tuple[bool, BrowserTab | None, str]:
        tab = self.resolve_tab(tab_ref)
        if tab is None:
            return (False, None, f"Not found: {tab_ref}")
        for t in self._fake_tabs:
            t.active = t.tab_id == tab.tab_id
        self.active_tab_id = tab.tab_id
        return (True, tab, f"Activated {tab.tab_id}")

    def close_tab(self, tab_ref: str | int | None = None) -> tuple[bool, str, str]:
        tab = self.resolve_tab(tab_ref)
        if tab is None:
            return (False, "", f"Not found: {tab_ref}")
        self._fake_tabs = [t for t in self._fake_tabs if t.tab_id != tab.tab_id]
        if self.active_tab_id == tab.tab_id:
            self.active_tab_id = self._fake_tabs[0].tab_id if self._fake_tabs else ""
        return (True, tab.tab_id, f"Closed {tab.tab_id}")


class WorkingAgentDecisionRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_decide_questions_typed_choice_tab_isolation_zero_frame_and_url_sanitization(self) -> None:
        cdp = _FakeTabCDP()
        driver = CDPBrowserDriver(cdp_bridge=cdp, auto_launch=False)
        captured_bodies: list[dict[str, Any]] = []

        def fake_gemini_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            captured_bodies.append(body)
            return {
                "answers": {
                    "q_0": {"choice": "yes", "probability": 0.91, "reason": "Modal visible"},
                    "page_state": {"choice": "Popup_Blocking", "probability": 0.87, "reason": "Survey overlay"},
                    "risk": {"probability": 0.14, "reason": "Dismissing survey is safe"},
                }
            }

        decider = GeminiDecisionClient(api_key="test-key", http_post=fake_gemini_post)
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=driver,
            decider=decider,
        )

        # Populate two isolated tab sessions
        sess_a = orch._get_or_create_tab_session("tab-alpha")
        sess_a.scene_graph.app_name = "Chromium"
        sess_a.scene_graph.window_title = "Alpha Search"
        sess_b = orch._get_or_create_tab_session("tab-beta")
        sess_b.scene_graph.app_name = "Chromium"
        sess_b.scene_graph.window_title = "Beta Checkout"

        answers = await orch.decide_questions(
            [
                "Is a popup currently blocking the page?",
                {
                    "name": "page_state",
                    "kind": "choice",
                    "prompt": "Classify the current tab state.",
                    "options": ["ready", "loading", "popup_blocking", "login_wall"],
                },
                {
                    "name": "risk",
                    "kind": "risk_score",
                    "prompt": "Risk of closing the survey dialog?",
                },
            ],
            tab_id="tab-beta",
            context="Working agent is inspecting checkout tab before clicking.",
            include_frame=False,
            include_scene=True,
            include_tabs=True,
        )

        # Single batched call with zero images and tab-beta context only
        self.assertEqual(len(captured_bodies), 1)
        body = captured_bodies[0]
        input_items = body["input"]
        self.assertFalse(any(item.get("type") == "image" for item in input_items))
        ctx_text = "\n".join(item.get("text", "") for item in input_items if item.get("type") == "text")
        self.assertIn("TabId='tab-beta'", ctx_text)
        self.assertIn("Beta Checkout", ctx_text)
        self.assertNotIn("SECRET_ALPHA", ctx_text)
        self.assertNotIn("SECRET_BETA", ctx_text)

        # Choice snapped to canonical lowercase option
        by_name = {a.name: a for a in answers}
        self.assertEqual(by_name["q_0"].choice, "yes")
        self.assertEqual(by_name["page_state"].choice, "popup_blocking")
        self.assertAlmostEqual(by_name["risk"].probability, 0.14, places=2)
        self.assertEqual(orch.metrics["decider_call_count"], 1)

        # Invalid choice question (< 2 options) raises ValueError
        with self.assertRaises(ValueError):
            await orch.decide_questions([{"name": "bad", "kind": "choice", "prompt": "Pick one", "options": ["only_one"]}])

    async def test_triage_task_heuristic_scenarios_guardrails_and_side_effects(self) -> None:
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
        )

        # Scenario A: Visual map/PDF layout tuning -> single_tab (1 agent)
        t_visual = await orch.triage_task("Google マップの縮尺調整と PDF レイアウト確認をして")
        self.assertEqual(t_visual.execution_mode, "single_tab")
        self.assertEqual(t_visual.recommended_agents, 1)
        self.assertTrue(t_visual.needs_visual_check)
        self.assertFalse(t_visual.has_side_effects)

        # Scenario B: Multi-URL read-only comparison -> batch_tabs (1 agent)
        t_batch = await orch.triage_task(
            "これら4ページの料金を比較して表にまとめて",
            urls=[
                "https://a.example.com/pricing?token=SECRET1",
                "https://b.example.com/pricing?token=SECRET2",
                "https://c.example.com/pricing?token=SECRET3",
                "https://d.example.com/pricing?token=SECRET4",
            ],
        )
        self.assertEqual(t_batch.execution_mode, "batch_tabs")
        self.assertEqual(t_batch.recommended_agents, 1)
        self.assertEqual(t_batch.side_effect_policy, "read_only_ok")

        # Scenario C: Multi-site interactive search/filter -> multi_agent (5 agents, capped by max_workers)
        t_multi = await orch.triage_task(
            "5社の競合サイトをそれぞれ検索・絞り込みしてプラン詳細を調査して",
            max_workers=4,
        )
        self.assertEqual(t_multi.execution_mode, "multi_agent")
        self.assertEqual(t_multi.recommended_agents, 4)
        self.assertEqual(t_multi.side_effect_policy, "read_only_ok")

        # Scenario D: Multi-site interactive research + booking confirmation -> collect_parallel_confirm_parent
        t_side = await orch.triage_task(
            "3つのホテルサイトを検索・絞り込みして最安プランを予約確定して",
            max_workers=5,
        )
        self.assertEqual(t_side.execution_mode, "multi_agent")
        self.assertEqual(t_side.recommended_agents, 3)
        self.assertTrue(t_side.has_side_effects)
        self.assertEqual(t_side.side_effect_policy, "collect_parallel_confirm_parent")

        # Scenario H: Sequential cart/wizard flow -> single_tab + serial_confirm_required
        t_seq = await orch.triage_task("カートに順番に3商品を追加してウィザードで決済する")
        self.assertEqual(t_seq.execution_mode, "single_tab")
        self.assertEqual(t_seq.recommended_agents, 1)
        self.assertTrue(t_seq.has_side_effects)
        self.assertEqual(t_seq.side_effect_policy, "serial_confirm_required")

    async def test_triage_fail_closed_low_confidence_visual_guardrail_and_subtask_cap(self) -> None:
        seen_payloads: list[dict[str, Any]] = []

        # Case 1: Low-confidence multi_agent -> fail-closed downgrade to batch_tabs (when multi-URL) or single_tab
        def low_conf_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            seen_payloads.append(body)
            return {
                "answers": {
                    "triage_execution_mode": {"choice": "MULTI_AGENT", "probability": 0.42, "reason": "Uncertain"},
                    "triage_recommended_agents": {"choice": "4", "probability": 0.40, "reason": "Uncertain"},
                    "triage_has_side_effects": {"choice": "no", "probability": 0.10},
                    "triage_needs_visual_check": {"choice": "no", "probability": 0.10},
                }
            }

        orch_low = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=GeminiDecisionClient(api_key="test-key", http_post=low_conf_post),
        )
        t_down = await orch_low.triage_task(
            "Check these pages",
            urls=["https://a.example.com?token=TOPSECRET", "https://b.example.com?key=TOPSECRET2"],
            min_confidence=0.60,
        )
        self.assertEqual(t_down.execution_mode, "batch_tabs")
        self.assertEqual(t_down.recommended_agents, 1)
        self.assertEqual(t_down.downgraded_from, "multi_agent")
        sent_text = json.dumps(seen_payloads[-1], ensure_ascii=False)
        self.assertNotIn("TOPSECRET", sent_text)

        # Case 2: Visual-check guardrail downgrades moderate-confidence multi_agent to single_tab
        def visual_mod_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            return {
                "answers": {
                    "triage_execution_mode": {"choice": "multi_agent", "probability": 0.68},
                    "triage_recommended_agents": {"choice": "3", "probability": 0.70},
                    "triage_has_side_effects": {"choice": "no", "probability": 0.10},
                    "triage_needs_visual_check": {"choice": "yes", "probability": 0.85},
                }
            }

        orch_vis = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=GeminiDecisionClient(api_key="test-key", http_post=visual_mod_post),
        )
        t_vis = await orch_vis.triage_task("Adjust map view and PDF", min_confidence=0.60)
        self.assertEqual(t_vis.execution_mode, "single_tab")
        self.assertEqual(t_vis.recommended_agents, 1)
        self.assertEqual(t_vis.downgraded_from, "multi_agent")

        # Case 3: High-confidence multi_agent capped by explicit subtasks count (2 subtasks -> max 2 agents)
        def high_conf_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "answers": [
                                        {"name": "triage_execution_mode", "choice": "Multi_Agent", "probability": 0.92},
                                        {"name": "triage_recommended_agents", "choice": "5", "probability": 0.88},
                                        {"name": "triage_has_side_effects", "choice": "no", "probability": 0.05},
                                        {"name": "triage_needs_visual_check", "choice": "no", "probability": 0.08},
                                    ]
                                }
                            )
                        }
                    }
                ]
            }

        orch_cap = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=OpenAICompatibleDecisionClient(api_key="oa-key", model="gpt-4o-mini", http_post=high_conf_post),
        )
        t_cap = await orch_cap.triage_task(
            "Search and compare both vendors",
            subtasks=["Search vendor A pricing", "Search vendor B pricing"],
            max_workers=5,
        )
        self.assertEqual(t_cap.execution_mode, "multi_agent")
        self.assertEqual(t_cap.recommended_agents, 2)

    async def test_mcp_sky_check_upgrade_sky_triage_cli_and_run_goal_triage_hint(self) -> None:
        cdp = _FakeTabCDP(max_tabs=3)
        driver = CDPBrowserDriver(cdp_bridge=cdp, auto_launch=False, max_tabs=3)
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=driver,
            decider=OfflineHeuristicDecider(),
        )
        server = SkyGravityMCPServer(orch)

        async def call_mcp(req_id: int, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            resp = await server._dispatch_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
            )
            assert resp is not None
            return json.loads(resp["result"]["content"][0]["text"])

        # 1. MCP sky_check with typed choice + yes_no + include_frame=False
        chk = await call_mcp(
            1,
            "sky_check",
            {
                "questions": [
                    "Should we delete the account?",
                    {
                        "name": "next_action",
                        "kind": "choice",
                        "prompt": "Pick best tab strategy: single_tab or batch_tabs",
                        "options": ["single_tab", "batch_tabs"],
                    },
                ],
                "context": "We want batch_tabs to read 3 pages.",
                "include_frame": False,
                "include_scene": False,
                "include_tabs": True,
            },
        )
        self.assertTrue(chk["ok"])
        self.assertEqual(len(chk["answers"]), 2)
        self.assertEqual(chk["answers"][1]["choice"], "batch_tabs")

        # 2. MCP sky_triage capped by driver.max_tabs=3
        tri = await call_mcp(
            2,
            "sky_triage",
            {
                "goal": "5社のサイトをそれぞれ検索・絞り込みして調査して",
                "urls": ["https://a.example.com?token=SECRET_X", "https://b.example.com?token=SECRET_Y"],
                "max_workers": 5,
            },
        )
        self.assertTrue(tri["ok"])
        self.assertEqual(tri["execution_mode"], "multi_agent")
        self.assertEqual(tri["max_workers"], 3)
        self.assertEqual(tri["recommended_agents"], 3)

        # 3. MCP sky_status reflects decider call/triage telemetry
        st = await call_mcp(3, "sky_status", {})
        self.assertGreaterEqual(st["metrics"]["decider_call_count"], 2)
        self.assertEqual(st["metrics"]["decider_triage_count"], 1)

        # 4. run_goal runs pre-flight triage and injects TriageHint into ChatPlannerClient
        seen_prompts: list[str] = []

        def fake_planner_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            content = body["messages"][1]["content"]
            prompt_text = content if isinstance(content, str) else next(b["text"] for b in content if b.get("type") == "text")
            seen_prompts.append(prompt_text)
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "done": True,
                                    "summary": "Triaged and done",
                                    "lines": [],
                                    "need_image": False,
                                }
                            )
                        }
                    }
                ]
            }

        mock_orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
        )
        planner = ChatPlannerClient(
            protocol="openai_compat",
            api_key="oa-key",
            model="gpt-4.1-mini",
            http_post=fake_planner_post,
        )
        goal_res = await mock_orch.run_goal(
            "3社サイトを検索・比較して調査して",
            max_steps=2,
            planner=planner,
            max_workers=4,
        )
        self.assertTrue(goal_res["ok"])
        self.assertIn("triage", goal_res)
        self.assertEqual(goal_res["triage"]["execution_mode"], "multi_agent")
        self.assertEqual(goal_res["triage"]["recommended_agents"], 3)
        self.assertTrue(any("TriageHint:" in p for p in seen_prompts))

    def test_cli_triage_command(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "triage",
                    "4つの製品サイトを検索・比較して価格を調査して",
                    "--decider",
                    "offline",
                    "--max-workers",
                    "4",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertTrue(cli_out["ok"])
        self.assertEqual(cli_out["execution_mode"], "multi_agent")
        self.assertEqual(cli_out["recommended_agents"], 4)

    async def test_intuition_gate_zero_latency_fast_path_and_mid_task_escalation(self) -> None:
        decider_calls = 0

        def counting_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            nonlocal decider_calls
            decider_calls += 1
            return {
                "answers": {
                    "triage_execution_mode": {"choice": "multi_agent", "probability": 0.90, "reason": "Heavy task"},
                    "triage_recommended_agents": {"choice": "3", "probability": 0.85, "reason": "3 workers"},
                    "triage_has_side_effects": {"choice": "no", "probability": 0.10},
                    "triage_needs_visual_check": {"choice": "no", "probability": 0.10},
                }
            }

        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=GeminiDecisionClient(api_key="test-key", http_post=counting_post),
        )

        # 1. Small/focused task (< 120s solo) -> act_now in 0ms, ZERO remote decider calls!
        t_small = await orch.triage_task("下書き保存ボタンを押して", respect_intuition=True)
        self.assertTrue(t_small.skipped_decider)
        self.assertEqual(t_small.via, "intuition_fast_path")
        self.assertEqual(t_small.execution_mode, "single_tab")
        self.assertEqual(t_small.recommended_agents, 1)
        self.assertEqual(t_small.intuition["decision"], "act_now")
        self.assertLess(t_small.intuition["estimated_solo_seconds"], 120.0)
        self.assertEqual(decider_calls, 0)

        # 2. Visual tuning (~70s < 120s) also acts immediately without wasting a decider call
        t_map = await orch.triage_task("Google マップの縮尺調整と PDF レイアウト確認をして", respect_intuition=True)
        self.assertTrue(t_map.skipped_decider)
        self.assertEqual(decider_calls, 0)

        # 3. Heavy multi-site task (>= 120s solo) -> triggers needs_plan and invokes decider ONCE
        t_heavy = await orch.triage_task(
            "3社の競合サイトを検索・絞り込みして料金プランを調査して",
            respect_intuition=True,
        )
        self.assertFalse(t_heavy.skipped_decider)
        self.assertEqual(t_heavy.intuition["decision"], "needs_plan")
        self.assertEqual(t_heavy.execution_mode, "multi_agent")
        self.assertEqual(t_heavy.recommended_agents, 3)
        self.assertEqual(decider_calls, 1)

        # 4. Mid-task escalation: small goal suddenly discovers 6 candidate items -> escalates & calls decider
        t_esc_items = await orch.triage_task(
            "価格を調べて",
            respect_intuition=True,
            steps_taken=1,
            discovered_items=6,
        )
        self.assertFalse(t_esc_items.skipped_decider)
        self.assertTrue(t_esc_items.intuition["escalated_mid_task"])
        self.assertEqual(decider_calls, 2)

        # 5. Mid-task escalation: small goal takes 55s and 5 steps -> escalates & calls decider
        t_esc_time = await orch.triage_task(
            "申請フォームを探して記入",
            respect_intuition=True,
            elapsed_s=55.0,
            steps_taken=5,
        )
        self.assertFalse(t_esc_time.skipped_decider)
        self.assertTrue(t_esc_time.intuition["escalated_mid_task"])
        self.assertEqual(decider_calls, 3)

        # 6. run_goal dynamic mid-task escalation on a page that reveals 6 clickable links
        class _ManyLinksMockDriver(MockOSDriver):
            def read_ax_tree(self, exclude_apps=(), max_nodes=250):
                base = list(super().read_ax_tree(exclude_apps=exclude_apps, max_nodes=max_nodes))
                for idx in range(6):
                    base.append(
                        RawAXNode(
                            window_id="win_mock",
                            raw_role="AXLink",
                            role="link",
                            label=f"Vendor Plan {idx + 1}",
                            automation_id=f"vendor_link_{idx + 1}",
                            bbox_px=BBoxPx(100, 120 + idx * 30, 260, 24),
                            enabled=True,
                        )
                    )
                return base

        seen_hints: list[str] = []

        def esc_planner_post(url: str, body: dict[str, Any], headers: dict[str, str], timeout_s: float) -> dict[str, Any]:
            content = body["messages"][1]["content"]
            prompt = content if isinstance(content, str) else next(b["text"] for b in content if b.get("type") == "text")
            seen_hints.append(prompt)
            return {
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"done": True, "summary": "Escalated OK", "lines": [], "need_image": False})
                        }
                    }
                ]
            }

        esc_orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=_ManyLinksMockDriver(),
            decider=GeminiDecisionClient(api_key="test-key", http_post=counting_post),
        )
        esc_planner = ChatPlannerClient(
            protocol="openai_compat",
            api_key="oa-key",
            model="gpt-4.1-mini",
            http_post=esc_planner_post,
        )
        esc_res = await esc_orch.run_goal("価格を調べて", max_steps=2, planner=esc_planner)
        self.assertTrue(esc_res["ok"])
        self.assertFalse(esc_res["triage"]["skipped_decider"])
        self.assertTrue(esc_res["triage"]["intuition"]["escalated_mid_task"])
        self.assertEqual(esc_res["triage"]["execution_mode"], "multi_agent")
        self.assertTrue(any('"execution_mode":"multi_agent"' in h for h in seen_hints))

    async def test_tab_lease_exclusivity_owner_cleanup_user_tab_preservation_and_ttl_reaping(self) -> None:
        cdp = _FakeTabCDP()
        driver = CDPBrowserDriver(cdp_bridge=cdp, auto_launch=False)
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=driver,
            decider=OfflineHeuristicDecider(),
        )
        server = SkyGravityMCPServer(orch)

        async def call_mcp(req_id: int, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            resp = await server._dispatch_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
            )
            assert resp is not None
            return json.loads(resp["result"]["content"][0]["text"])

        # 1. Worker-1 leases a new ephemeral tab
        acq = await call_mcp(
            1,
            "sky_tabs",
            {
                "action": "lease",
                "owner_id": "worker-1",
                "url": "https://site-a.example.com",
                "ttl_s": 120.0,
                "label": "research-site-a",
            },
        )
        self.assertTrue(acq["ok"])
        w1_tid = acq["tab_id"]
        self.assertTrue(acq["lease"]["ephemeral"])

        # 2. Worker-2 cannot steal lease, close, switch, or act on worker-1's leased tab!
        steal = await call_mcp(2, "sky_tabs", {"action": "lease", "owner_id": "worker-2", "tab_id": w1_tid})
        self.assertFalse(steal["ok"])
        self.assertEqual(steal["status"], "lease_conflict")

        bad_close = await call_mcp(3, "sky_tabs", {"action": "close", "owner_id": "worker-2", "tab_id": w1_tid})
        self.assertFalse(bad_close["ok"])
        self.assertEqual(bad_close["status"], "lease_conflict")

        bad_switch = await call_mcp(4, "sky_tabs", {"action": "switch", "owner_id": "worker-2", "tab_id": w1_tid})
        self.assertFalse(bad_switch["ok"])
        self.assertEqual(bad_switch["status"], "lease_conflict")

        bad_act = await call_mcp(
            5,
            "sky_act",
            {"tab_id": w1_tid, "owner_id": "worker-2", "lines": ["wait 10"]},
        )
        self.assertFalse(bad_act["ok"])
        self.assertEqual(bad_act["outcomes"][0]["status"], "lease_conflict")

        # 3. Worker-1 acting on its own tab succeeds and renews TTL
        good_act = await call_mcp(
            6,
            "sky_act",
            {"tab_id": w1_tid, "owner_id": "worker-1", "lines": ["wait 10"]},
        )
        self.assertTrue(good_act["ok"])

        # 4. Worker-1 ALSO leases pre-existing user tab 'tab-alpha' (ephemeral defaults to False!)
        user_lease = await call_mcp(
            7,
            "sky_tabs",
            {"action": "lease", "owner_id": "worker-1", "tab_id": "tab-alpha"},
        )
        self.assertTrue(user_lease["ok"])
        self.assertFalse(user_lease["lease"]["ephemeral"])

        # 5. Worker-1 finishes -> release_owner closes ephemeral tab but PRESERVES user tab!
        cleanup = await call_mcp(8, "sky_tabs", {"action": "release_owner", "owner_id": "worker-1"})
        self.assertTrue(cleanup["ok"])
        self.assertEqual(cleanup["released_count"], 2)
        self.assertEqual(cleanup["closed_count"], 1)
        remaining_ids = {t.tab_id for t in cdp.list_tabs()}
        self.assertNotIn(w1_tid, remaining_ids)
        self.assertIn("tab-alpha", remaining_ids)

        # 6. TTL Reaper: expired ephemeral tab is auto-closed when reaped
        orphan = await call_mcp(
            9,
            "sky_tabs",
            {"action": "lease", "owner_id": "crashed-worker", "url": "https://orphan.example.com", "ttl_s": 1.0},
        )
        orphan_tid = orphan["tab_id"]
        orch._tab_leases[orphan_tid].expires_at = time.time() - 5.0
        reap_res = await call_mcp(10, "sky_tabs", {"action": "reap"})
        self.assertTrue(reap_res["ok"])
        self.assertEqual(reap_res["reaped_count"], 1)
        self.assertTrue(reap_res["reaped"][0]["closed_tab"])
        self.assertNotIn(orphan_tid, {t.tab_id for t in cdp.list_tabs()})

        # 7. MCP sky_triage 0ms fast path for small task
        fast_tri = await call_mcp(11, "sky_triage", {"goal": "保存ボタンをクリックして"})
        self.assertTrue(fast_tri["ok"])
        self.assertTrue(fast_tri["skipped_decider"])
        self.assertEqual(fast_tri["intuition"]["decision"], "act_now")

    async def test_phase_a_h1_lease_canonical_resolution_owner_dsl_and_mcp_force_default(self) -> None:
        from skygravity.core.contracts import ActionEnvelope, Command

        cdp = _FakeTabCDP()
        driver = CDPBrowserDriver(cdp_bridge=cdp, auto_launch=False)
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=driver,
            decider=OfflineHeuristicDecider(),
        )
        server = SkyGravityMCPServer(orch)

        # 1. MCP sky_tabs schema must default force=False and refresh=True
        tools_resp = await server._dispatch_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert tools_resp is not None
        sky_tabs_schema = next(
            t for t in tools_resp["result"]["tools"] if t["name"] == "sky_tabs"
        )["inputSchema"]["properties"]
        self.assertIs(sky_tabs_schema["force"]["default"], False)
        self.assertIs(sky_tabs_schema["refresh"]["default"], True)

        # Lease 'tab-beta' (index 1, title "Beta Checkout") exclusively for worker-1
        acq = await orch.acquire_tab_lease("worker-1", tab_id="tab-beta", ttl_s=120.0)
        self.assertTrue(acq["ok"])

        # 2. Non-owner cannot bypass lease via index ("1"), short prefix ("tab-be"), or @query ("@Beta")
        for alias in ("1", "tab-be", "@Beta"):
            outs = await orch.execute_lines(["wait 10"], tab_id=alias, owner_id="worker-2")
            self.assertFalse(outs[0].ok, f"Alias {alias!r} bypassed execute_lines lease check!")
            self.assertEqual(outs[0].status, "lease_conflict")

            env = ActionEnvelope(
                command_id="cmd_alias",
                scene_revision=0,
                command=Command(verb="wait", ttl_ms=10),
                tab_id=alias,
                owner_id="worker-2",
            )
            out_env = await orch.execute_envelope(env)
            self.assertFalse(out_env.ok, f"Alias {alias!r} bypassed execute_envelope lease check!")
            self.assertEqual(out_env.status, "lease_conflict")

            outs_sw = await orch.execute_lines([f"switch_tab {alias}"], owner_id="worker-2")
            self.assertFalse(outs_sw[0].ok, f"switch_tab {alias!r} bypassed lease check!")
            self.assertEqual(outs_sw[0].status, "lease_conflict")

            outs_cl = await orch.execute_lines([f"close_tab {alias}"], owner_id="worker-2")
            self.assertFalse(outs_cl[0].ok, f"close_tab {alias!r} bypassed lease check!")
            self.assertEqual(outs_cl[0].status, "lease_conflict")

        # 3. Legitimate lease owner CAN run DSL switch_tab and close_tab on their leased tab
        owner_sw = await orch.execute_lines(["switch_tab tab-be"], owner_id="worker-1")
        self.assertTrue(owner_sw[0].ok, f"Owner DSL switch_tab rejected: {owner_sw[0]}")
        self.assertEqual(owner_sw[0].tab_id, "tab-beta")

        owner_cl = await orch.execute_lines(["close_tab tab-be"], owner_id="worker-1")
        self.assertTrue(owner_cl[0].ok, f"Owner DSL close_tab rejected: {owner_cl[0]}")
        self.assertNotIn("tab-beta", {t.tab_id for t in cdp.list_tabs()})

    async def test_phase_a_h2_decide_questions_strict_tab_resolution_and_verify_target_frame(self) -> None:
        from skygravity.core.contracts import ActionEnvelope, Command, DecisionAnswer, Frame

        cdp = _FakeTabCDP()
        driver = CDPBrowserDriver(cdp_bridge=cdp, auto_launch=False)
        captured_calls: list[dict[str, Any]] = []

        class _RecordingDecider:
            def decide(self, questions, *, frames=(), context_text="", timeout_s=5.0):
                captured_calls.append(
                    {
                        "context_text": context_text,
                        "frames": [f.jpeg_bytes for f in frames],
                        "questions": [q.name for q in questions],
                    }
                )
                return [DecisionAnswer(name=q.name, choice="yes", probability=0.95, reason="ok") for q in questions]

        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=driver,
            decider=_RecordingDecider(),
            confirm_responder=lambda *_args: True,
        )
        server = SkyGravityMCPServer(orch)

        # Observe default active tab (tab-alpha); tab-beta has NOT been observed yet
        await orch.observe(include_frame=True)
        self.assertEqual(orch.active_tab_id, "tab-alpha")
        self.assertNotIn("tab-beta", orch._tab_sessions)

        # 1. decide_questions on unobserved tab via prefix "tab-be" auto-observes tab-beta (no fallback to tab-alpha!)
        ans = await orch.decide_questions(["Is checkout ready?"], tab_id="tab-be", include_frame=True)
        self.assertEqual(len(ans), 1)
        self.assertEqual(orch.active_tab_id, "tab-alpha")  # active tab untouched!
        self.assertEqual(captured_calls[-1]["frames"], [b"FAKEJPEG:tab-beta"])
        self.assertIn("Beta Checkout", captured_calls[-1]["context_text"])
        self.assertNotIn("Alpha Search", captured_calls[-1]["context_text"])

        # 2. Invalid tab_id raises KeyError (and MCP sky_check returns is_error=True)
        with self.assertRaises(KeyError):
            await orch.decide_questions(["Is it ready?"], tab_id="tab-nonexistent")

        resp_err = await server._dispatch_message(
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {"name": "sky_check", "arguments": {"questions": ["Ready?"], "tab_id": "tab-nonexistent"}},
            }
        )
        assert resp_err is not None
        self.assertTrue(resp_err["result"]["isError"])

        # 3. _verify_with_decider during execute_envelope(tab_id="tab-beta") must pass tab-beta's frame, not active tab's
        beta_sess = orch._tab_sessions["tab-beta"]
        beta_sess.ring.push(Frame(jpeg_bytes=b"BETA_CUSTOM_FRAME", width=800, height=600, timestamp=time.time(), seq=99))
        orch.ring.push(Frame(jpeg_bytes=b"ALPHA_ACTIVE_FRAME", width=800, height=600, timestamp=time.time(), seq=100))

        # Mock act_background to succeed without mutating DOM so local verification returns None -> triggers decider verify
        orig_act_bg = driver.act_background
        driver.act_background = lambda node, cmd: (True, "ok_noop")  # type: ignore[assignment]
        try:
            env = ActionEnvelope(
                command_id="cmd_verify_beta",
                scene_revision=beta_sess.scene_graph.rev,
                command=Command(verb="click", target_query="Action on Beta Checkout"),
                mode=ActionMode.BACKGROUND,
                expected_effect="checkout updated",
                tab_id="tab-beta",
            )
            out = await orch.execute_envelope(env)
            self.assertTrue(out.ok, f"Expected ok, got {out}")
            self.assertEqual(out.tab_id, "tab-beta")
            self.assertEqual(captured_calls[-1]["questions"], ["verify_effect"])
            self.assertEqual(captured_calls[-1]["frames"], [b"BETA_CUSTOM_FRAME"])
        finally:
            driver.act_background = orig_act_bg  # type: ignore[assignment]


class _LeaseTestHTTPHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        worker = self.path.lstrip("/") or "home"
        html = f"""<!doctype html>
<html><head><title>Worker Page {worker}</title></head>
<body>
  <h1>Page {worker}</h1>
  <input id="note" aria-label="Worker Note" type="text" value="" />
  <button id="save" type="button" onclick="var v='DONE:' + document.getElementById('note').value; document.getElementById('out').textContent=v; document.title=v;">Save</button>
  <div id="out">IDLE</div>
</body></html>""".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def log_message(self, format: str, *args: Any) -> None:
        return


@unittest.skipUnless(find_chromium_executable(), "Headless Chromium/Chrome not installed in environment")
class RealHeadlessChromeLeaseAndIntuitionE2ETests(unittest.IsolatedAsyncioTestCase):
    async def test_live_vm_chrome_concurrent_leased_workers_crash_cleanup_and_orphan_reaping(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LeaseTestHTTPHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        driver = CDPBrowserDriver(headless=True, width=1024, height=700, startup_timeout_s=15.0)
        try:
            ok, detail = await asyncio.to_thread(driver.start)
            self.assertTrue(ok, f"Headless Chromium failed to start: {detail}")
            orch = SkyGravityOrchestrator(
                config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
                driver=driver,
                decider=OfflineHeuristicDecider(),
            )
            initial_tabs = await orch.list_tabs_async(force=True)
            self.assertEqual(len(initial_tabs), 1)
            user_tab_id = initial_tabs[0]["tab_id"]

            # Run 3 concurrent leased workers: 2 succeed + 1 simulates a mid-task crash.
            # Also verify cross-worker lease conflict protection on live Chrome!
            acquired_tids: dict[str, str] = {}
            worker1_ready = asyncio.Event()
            conflict_tested = asyncio.Event()
            conflict_status = ""

            async def run_worker(worker_id: str, crash: bool = False) -> str:
                nonlocal conflict_status
                url = f"http://127.0.0.1:{port}/{worker_id}"
                async with orch.leased_tab(
                    worker_id,
                    url=url,
                    background=True,
                    wait_until="load",
                    label=f"task-{worker_id}",
                ) as (tab_wire, lease):
                    tid = tab_wire["tab_id"]
                    self.assertTrue(lease.ephemeral)
                    acquired_tids[worker_id] = tid
                    if worker_id == "worker-1":
                        worker1_ready.set()

                    obs, _ = await orch.observe(tab_id=tid, include_frame=False)
                    self.assertIn(worker_id, obs.window_title)

                    if worker_id == "worker-2":
                        await asyncio.wait_for(worker1_ready.wait(), timeout=5.0)
                        other_tid = acquired_tids["worker-1"]
                        # Attempt to act on worker-1's leased tab -> must fail with lease_conflict
                        bad = await orch.execute_lines(
                            ['fill @"Worker Note" "INTRUDER"'],
                            tab_id=other_tid,
                            owner_id="worker-2",
                        )
                        conflict_status = bad[0].status
                        conflict_tested.set()

                    if crash:
                        raise RuntimeError("Simulated worker crash mid-task")

                    res = await orch.execute_lines(
                        [
                            f'fill @"Worker Note" "ok-{worker_id}"',
                            'click @"Save"',
                        ],
                        scene_revision=obs.scene_revision,
                        tab_id=tid,
                        owner_id=worker_id,
                    )
                    self.assertTrue(all(o.ok for o in res), f"{worker_id} failed: {res}")
                    if worker_id == "worker-1":
                        await asyncio.wait_for(conflict_tested.wait(), timeout=5.0)
                    post_obs, _ = await orch.observe(tab_id=tid, include_frame=False)
                    return post_obs.window_title

            results = await asyncio.gather(
                run_worker("worker-1", crash=False),
                run_worker("worker-2", crash=False),
                run_worker("worker-3-crash", crash=True),
                return_exceptions=True,
            )

            self.assertEqual(results[0], "DONE:ok-worker-1")
            self.assertEqual(results[1], "DONE:ok-worker-2")
            self.assertIsInstance(results[2], RuntimeError)
            self.assertEqual(conflict_status, "lease_conflict")

            # ALL 3 ephemeral worker tabs (including the crashed worker!) must be auto-closed,
            # leaving ONLY the original user tab and zero active leases!
            after_tabs = await orch.list_tabs_async(force=True)
            self.assertEqual(len(after_tabs), 1)
            self.assertEqual(after_tabs[0]["tab_id"], user_tab_id)
            self.assertEqual(orch.list_tab_leases(), [])

            # Also verify live orphan TTL reaping in real Chrome
            orphan = await orch.acquire_tab_lease(
                "orphan-agent",
                url=f"http://127.0.0.1:{port}/orphan",
                background=True,
                wait_until="load",
                ttl_s=1.0,
            )
            self.assertTrue(orphan["ok"])
            orphan_tid = orphan["tab_id"]
            self.assertEqual(len(await orch.list_tabs_async(force=True)), 2)

            # Force expiry and reap -> real Chrome tab closes automatically
            orch._tab_leases[orphan_tid].expires_at = time.time() - 2.0
            reaped = await orch.reap_expired_leases(close_ephemeral=True)
            self.assertEqual(len(reaped), 1)
            self.assertTrue(reaped[0]["closed_tab"])
            final_tabs = await orch.list_tabs_async(force=True)
            self.assertEqual([t["tab_id"] for t in final_tabs], [user_tab_id])
        finally:
            driver.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

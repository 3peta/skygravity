"""Tests for SkyGravity 0.2 concurrent multi-tab browser support and VM headless Chrome runtime."""

from __future__ import annotations

import asyncio
import http.server
import json
import socketserver
import threading
import time
import unittest
from typing import Any
from unittest.mock import patch

from skygravity.cli import run_doctor
from skygravity.config import SkyGravityConfig
from skygravity.core.commands import CommandParseError, parse_command_line
from skygravity.core.contracts import ActionMode, BBoxPx, Command, SceneNode
from skygravity.drivers import CDPBrowserBridge, CDPBrowserDriver, CDPNodeHandle, create_os_driver, find_chromium_executable
from skygravity.runtime.mcp_server import SkyGravityMCPServer
from skygravity.runtime.orchestrator import SkyGravityOrchestrator
from skygravity.safety.gate import SafetyGate


class _MultiTabMockBackend:
    """In-memory multi-tab CDP backend for deterministic unit tests."""

    def __init__(self) -> None:
        self.tabs: list[dict[str, Any]] = [
            {
                "id": "TAB_ALPHA_0001",
                "type": "page",
                "title": "Alpha Portal",
                "url": "https://alpha.example.test/home",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_ALPHA_0001",
            },
            {
                "id": "TAB_BETA_0002",
                "type": "page",
                "title": "Beta Search",
                "url": "https://beta.example.test/search",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/TAB_BETA_0002",
            },
        ]
        self.dom_state: dict[str, dict[str, Any]] = {
            "TAB_ALPHA_0001": {
                "title": "Alpha Portal",
                "url": "https://alpha.example.test/home",
                "input_val": "",
                "clicks": 0,
            },
            "TAB_BETA_0002": {
                "title": "Beta Search",
                "url": "https://beta.example.test/search",
                "input_val": "",
                "clicks": 0,
            },
        }
        self.activated: list[str] = []
        self.closed: list[str] = []
        self._seq = 2

    def _id_from_ws(self, ws_url: str) -> str:
        return ws_url.rsplit("/", 1)[-1]

    def http_get_json(self, url: str, timeout: float) -> Any:
        _ = timeout
        if url.endswith("/json/list"):
            return [dict(t) for t in self.tabs]
        if url.endswith("/json/version"):
            return {"Browser": "Chrome/Mock", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/1"}
        return {}

    def http_request(self, url: str, method: str, timeout: float) -> tuple[int, str]:
        _ = timeout
        if "/json/new?" in url and method == "PUT":
            target_url = url.split("/json/new?", 1)[1]
            self._seq += 1
            tid = f"TAB_NEW_{self._seq:04d}"
            entry = {
                "id": tid,
                "type": "page",
                "title": f"Page {self._seq}",
                "url": target_url,
                "webSocketDebuggerUrl": f"ws://127.0.0.1:9222/devtools/page/{tid}",
            }
            self.tabs.append(entry)
            self.dom_state[tid] = {
                "title": entry["title"],
                "url": target_url,
                "input_val": "",
                "clicks": 0,
            }
            return (200, json.dumps(entry))
        if "/json/activate/" in url:
            tid = url.rsplit("/", 1)[-1]
            self.activated.append(tid)
            return (200, "Target activated")
        if "/json/close/" in url:
            tid = url.rsplit("/", 1)[-1]
            self.closed.append(tid)
            self.tabs = [t for t in self.tabs if t["id"] != tid]
            self.dom_state.pop(tid, None)
            return (200, "Target is closing")
        return (404, "not found")

    def ws_eval(self, ws_url: str, expr: str, timeout: float) -> Any:
        _ = timeout
        tid = self._id_from_ws(ws_url)
        st = self.dom_state.get(tid)
        if st is None:
            return {"ok": False, "detail": "tab_gone"}
        if "querySelectorAll" in expr:
            return {
                "title": st["title"],
                "url": st["url"],
                "viewport": [1280, 800],
                "screen_origin": [0, 0],
                "nodes": [
                    {
                        "ref": f"sky_input_{tid}",
                        "raw_role": "textbox",
                        "label": f"Input {st['title']}",
                        "value": st["input_val"],
                        "editable": True,
                        "enabled": True,
                        "focused": False,
                        "dialog_context": "",
                        "automation_id": "main_input",
                        "rect": [40, 60, 320, 40],
                        "path": "cdp/input[0]",
                    },
                    {
                        "ref": f"sky_btn_{tid}",
                        "raw_role": "button",
                        "label": f"Apply ({st['clicks']})",
                        "value": "",
                        "editable": False,
                        "enabled": True,
                        "focused": False,
                        "dialog_context": "",
                        "automation_id": "btn_apply",
                        "rect": [40, 120, 160, 40],
                        "path": "cdp/button[1]",
                    },
                ],
            }
        if "window.location.assign(" in expr:
            raw_arg = expr.split("window.location.assign(", 1)[1].split(");", 1)[0]
            new_url = json.loads(raw_arg)
            st["url"] = new_url
            for t in self.tabs:
                if t["id"] == tid:
                    t["url"] = new_url
            return {"ok": True, "detail": "cdp_navigate"}
        if "const verb = \"fill\"" in expr:
            raw_text = expr.split("const text = ", 1)[1].split(";", 1)[0]
            st["input_val"] = json.loads(raw_text)
            return {"ok": True, "detail": "cdp_fill"}
        if "const verb = \"click\"" in expr:
            st["clicks"] += 1
            return {"ok": True, "detail": "cdp_click"}
        if "window.scrollBy" in expr:
            return {"ok": True, "detail": "cdp_scroll"}
        return {"ok": True, "detail": "cdp_ok"}

    def make_bridge(self) -> CDPBrowserBridge:
        return CDPBrowserBridge(
            endpoint_url="http://127.0.0.1:9222",
            target_cache_ttl_s=0.0,
            http_get_json=self.http_get_json,
            http_request=self.http_request,
            ws_eval=self.ws_eval,
        )


class MultiTabDSLAndSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_tab_dsl_parsing_and_safety_gate(self) -> None:
        c_list = parse_command_line("list_tabs")
        self.assertEqual(c_list.verb, "list_tabs")
        self.assertEqual(parse_command_line("tabs").verb, "list_tabs")

        c_new = parse_command_line('new_tab "https://example.com"')
        self.assertEqual(c_new.verb, "new_tab")
        self.assertEqual(c_new.text, "https://example.com")
        self.assertFalse(bool(c_new.meta.get("background")))

        c_bg = parse_command_line('open_tab --bg "https://example.org/docs"')
        self.assertEqual(c_bg.verb, "new_tab")
        self.assertEqual(c_bg.text, "https://example.org/docs")
        self.assertTrue(bool(c_bg.meta.get("background")))

        c_blank = parse_command_line("new_tab")
        self.assertEqual(c_blank.verb, "new_tab")
        self.assertIsNone(c_blank.text)

        c_sw_id = parse_command_line("switch_tab TAB_ALPHA_0001")
        self.assertEqual(c_sw_id.verb, "switch_tab")
        self.assertEqual(c_sw_id.text, "TAB_ALPHA_0001")

        c_sw_q = parse_command_line('tab @"Beta Search"')
        self.assertEqual(c_sw_q.verb, "switch_tab")
        self.assertEqual(c_sw_q.target_query, "Beta Search")

        c_close_cur = parse_command_line("close_tab")
        self.assertEqual(c_close_cur.verb, "close_tab")
        self.assertIsNone(c_close_cur.text)

        with self.assertRaises(CommandParseError):
            parse_command_line("switch_tab")

        # SafetyGate: Layer 1 Hard Deny on unsafe new_tab schemes even with require_confirmations=False
        gate = SafetyGate(require_confirmations=False)
        for bad_url in (
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,<h1>x</h1>",
            "vbscript:msgbox(1)",
            "https://example.com\nrm -rf /",
        ):
            v = await gate.evaluate(Command(verb="new_tab", text=bad_url))
            self.assertEqual(v.decision, "deny", f"Expected deny for {bad_url!r}")
            self.assertEqual(v.matched_rule, "hard_deny_uri_scheme")

        v_ok = await gate.evaluate(Command(verb="new_tab", text="https://example.com"))
        self.assertEqual(v_ok.decision, "allow")
        v_blank = await gate.evaluate(Command(verb="new_tab", text=None))
        self.assertEqual(v_blank.decision, "allow")
        v_sw = await gate.evaluate(Command(verb="switch_tab", text="TAB_1"))
        self.assertEqual(v_sw.decision, "allow")


class MultiTabCDPConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_tab_evaluations_overlap_and_reuse_each_connection(self) -> None:
        # Adapt #4's concurrency test without its wall-clock performance threshold.
        tab_ids = ("alpha", "beta", "gamma", "delta")
        ws_urls = [f"ws://127.0.0.1:9222/devtools/page/{tab_id}" for tab_id in tab_ids]
        rendezvous = threading.Barrier(len(ws_urls), timeout=5)
        created = []

        class TestConnection:
            def __init__(self, url, **_options):
                self.url = url
                self.expressions = []
                self.closed = False
                created.append(self)

            def evaluate(self, expression, *, timeout):
                self.expressions.append(expression)
                if expression == "1 + 1":
                    # If the first evaluation holds the pool lock, the other tabs cannot arrive.
                    rendezvous.wait()
                return self.url.rsplit("/", 1)[-1]

            def close(self):
                self.closed = True

        bridge = CDPBrowserBridge(endpoint_url="http://127.0.0.1:9222")
        self.addCleanup(bridge.close)
        with patch("skygravity.drivers.cdp_bridge._CDPWebSocketConnection", TestConnection):
            for expression in ("1 + 1", "2 + 2"):
                results = await asyncio.gather(*(
                    asyncio.to_thread(bridge._eval_js, url, expression, 5.0)
                    for url in ws_urls
                ))
                self.assertEqual(results, list(tab_ids))
                self.assertEqual(bridge.pooled_connection_count, len(ws_urls))
        self.assertCountEqual([conn.url for conn in created], ws_urls)
        for conn in created:
            self.assertEqual(conn.expressions, ["1 + 1", "2 + 2"])
            self.assertFalse(conn.closed)
        bridge.close()
        self.assertEqual(bridge.pooled_connection_count, 0)
        self.assertTrue(all(conn.closed for conn in created))


class MultiTabOrchestratorAndMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_isolated_per_tab_scene_graphs_parallel_actions_and_mcp(self) -> None:
        backend = _MultiTabMockBackend()
        bridge = backend.make_bridge()
        drv = CDPBrowserDriver(auto_launch=False, cdp_bridge=bridge)
        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        orch = SkyGravityOrchestrator(config=cfg, driver=drv)
        mcp = SkyGravityMCPServer(orch)

        # 1. List tabs via MCP sky_tabs
        res_list = await mcp._handle_tool_call({"name": "sky_tabs", "arguments": {"action": "list"}})
        self.assertFalse(res_list["isError"])
        tabs_payload = res_list["structuredContent"]
        self.assertEqual(tabs_payload["count"], 2)
        tab_a = tabs_payload["tabs"][0]["tab_id"]
        tab_b = tabs_payload["tabs"][1]["tab_id"]
        self.assertEqual(tab_a, "TAB_ALPHA_0001")
        self.assertEqual(tab_b, "TAB_BETA_0002")

        # 2. Concurrently observe ALL tabs via MCP sky_observe(all_tabs=True)
        res_obs_all = await mcp._handle_tool_call(
            {"name": "sky_observe", "arguments": {"all_tabs": True, "interactive_only": True}}
        )
        self.assertFalse(res_obs_all["isError"])
        obs_all = res_obs_all["structuredContent"]
        self.assertTrue(obs_all["all_tabs"])
        self.assertEqual(obs_all["tab_count"], 2)
        nodes_a = obs_all["tabs"][0]["nodes"]
        nodes_b = obs_all["tabs"][1]["nodes"]
        # Stable IDs must NOT collide across tabs even though both have automation_id="main_input"
        ids_a = {n["id"] for n in nodes_a}
        ids_b = {n["id"] for n in nodes_b}
        self.assertTrue(ids_a.isdisjoint(ids_b), f"Expected disjoint IDs across tabs: {ids_a} vs {ids_b}")

        rev_a_before = obs_all["tabs"][0]["scene_revision"]
        rev_b_before = obs_all["tabs"][1]["scene_revision"]
        self.assertEqual(rev_a_before, 1)
        self.assertEqual(rev_b_before, 1)

        # 3. Act on tab B in the background via MCP sky_act(tab_id=tab_b) without switching active tab A
        self.assertEqual(orch.active_tab_id, tab_a)
        res_act_b = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "tab_id": tab_b,
                    "scene_revision": rev_b_before,
                    "lines": ['fill @"Input Beta Search" "quantum"'],
                },
            }
        )
        self.assertFalse(res_act_b["isError"], res_act_b)
        self.assertEqual(orch.active_tab_id, tab_a)  # Active tab untouched!
        self.assertEqual(backend.dom_state[tab_b]["input_val"], "quantum")
        self.assertEqual(backend.dom_state[tab_a]["input_val"], "")

        # Tab A's SceneGraph revision must remain unaffected by tab B's mutation
        diff_a = orch.diff_since(0, tab_id=tab_a)
        diff_b = orch.diff_since(0, tab_id=tab_b)
        self.assertEqual(diff_a["current_rev"], 1)
        self.assertGreater(diff_b["current_rev"], 1)

        # 4. Execute parallel batch across both tabs in one MCP sky_act(tab_actions=[...]) call
        res_par = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "tab_actions": [
                        {"tab_id": tab_a, "lines": ['fill @"Input Alpha Portal" "hello-a"', 'click @"Apply"']},
                        {"tab_id": tab_b, "lines": ['fill @"Input Beta Search" "hello-b"', 'click @"Apply"']},
                    ]
                },
            }
        )
        self.assertFalse(res_par["isError"], res_par)
        par_data = res_par["structuredContent"]
        self.assertTrue(par_data["parallel"])
        self.assertEqual(len(par_data["results"]), 2)
        self.assertEqual(backend.dom_state[tab_a]["input_val"], "hello-a")
        self.assertEqual(backend.dom_state[tab_a]["clicks"], 1)
        self.assertEqual(backend.dom_state[tab_b]["input_val"], "hello-b")
        self.assertEqual(backend.dom_state[tab_b]["clicks"], 1)

        # 5. Security invariant: auto_confirm inside tab_actions is strictly denied
        res_bad = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "tab_actions": [{"tab_id": tab_a, "lines": ['click @"Apply"'], "auto_confirm": True}]
                },
            }
        )
        self.assertTrue(res_bad["isError"])
        self.assertEqual(res_bad["structuredContent"]["status"], "denied")

        # 6. Open multiple tabs via MCP sky_tabs(action="open", urls=[...], background=True)
        res_open = await mcp._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {
                    "action": "open",
                    "urls": ["https://gamma.example.test", "https://delta.example.test"],
                    "background": True,
                },
            }
        )
        self.assertFalse(res_open["isError"], res_open)
        self.assertEqual(res_open["structuredContent"]["count"], 2)
        self.assertEqual(orch.active_tab_id, tab_a)  # Still on tab A

        # Unsafe URL rejected inside open_tabs
        res_unsafe = await mcp._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {"action": "open", "url": "javascript:alert(1)"},
            }
        )
        self.assertTrue(res_unsafe["isError"])
        self.assertEqual(res_unsafe["structuredContent"]["status"], "denied")

        # 7. Switch and close via DSL lines
        sw_outcomes = await orch.execute_lines(['switch_tab @"Beta Search"', "close_tab"])
        self.assertTrue(all(o.ok for o in sw_outcomes), sw_outcomes)
        self.assertIn(tab_b, backend.activated)
        self.assertIn(tab_b, backend.closed)
        self.assertNotIn(tab_b, orch._tab_sessions)

        # 8. Driver factory and doctor diagnostics for platform="browser"
        drv2 = create_os_driver("browser", auto_launch=False, endpoint_url="")
        self.assertIsInstance(drv2, CDPBrowserDriver)
        doc = run_doctor(platform="browser")
        chk_names = {c["name"] for c in doc["checks"]}
        self.assertIn("browser_driver", chk_names)

    async def test_stale_scene_isolation_url_sanitization_and_ws_pool_eviction(self) -> None:
        backend = _MultiTabMockBackend()
        backend.tabs[0]["url"] = "https://alpha.example.test/home?token=TOP_SECRET"
        backend.dom_state["TAB_ALPHA_0001"]["url"] = "https://alpha.example.test/home?token=TOP_SECRET"
        bridge = backend.make_bridge()
        drv = CDPBrowserDriver(auto_launch=False, cdp_bridge=bridge)
        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        orch = SkyGravityOrchestrator(config=cfg, driver=drv)

        # URL query params must be stripped in list_tabs and status_summary
        tabs = orch.list_tabs(force=True)
        self.assertNotIn("TOP_SECRET", json.dumps(tabs))
        self.assertNotIn("TOP_SECRET", json.dumps(orch.status_summary()))

        # Observe both tabs -> both start at rev 1
        obs_a, _ = await orch.observe(tab_id="TAB_ALPHA_0001")
        obs_b, _ = await orch.observe(tab_id="TAB_BETA_0002")
        self.assertEqual(obs_a.scene_revision, 1)
        self.assertEqual(obs_b.scene_revision, 1)

        # Mutate tab B so tab B advances to rev 2 while tab A stays at rev 1
        out_b1 = await orch.execute_lines(
            ['fill @"Input Beta Search" "first"'],
            scene_revision=1,
            tab_id="TAB_BETA_0002",
        )
        self.assertTrue(out_b1[0].ok)
        self.assertGreater(out_b1[0].new_scene_revision or 0, 1)

        # Tab A's rev=1 is still fresh and succeeds even though tab B mutated
        out_a = await orch.execute_lines(
            ['fill @"Input Alpha Portal" "fresh"'],
            scene_revision=1,
            tab_id="TAB_ALPHA_0001",
        )
        self.assertTrue(out_a[0].ok, out_a)

        # Stale rev=1 on tab B (without target_id baseline match) is rejected as stale_scene
        out_b_stale = await orch.execute_lines(
            ['fill @"Input Beta Search" "stale"'],
            scene_revision=1,
            tab_id="TAB_BETA_0002",
        )
        self.assertFalse(out_b_stale[0].ok)
        self.assertEqual(out_b_stale[0].status, "stale_scene")

        # WebSocket pool LRU eviction respects max_ws_connections
        pool_bridge = CDPBrowserBridge(endpoint_url="http://127.0.0.1:9222", max_ws_connections=2)
        self.addCleanup(pool_bridge.close)
        c1 = pool_bridge._get_or_create_conn("ws://127.0.0.1:9222/devtools/page/1", 1.0)
        c2 = pool_bridge._get_or_create_conn("ws://127.0.0.1:9222/devtools/page/2", 1.0)
        self.assertEqual(pool_bridge.pooled_connection_count, 2)
        # Touch c1 so c2 becomes LRU, then insert c3 -> c2 evicted
        self.assertIs(pool_bridge._get_or_create_conn("ws://127.0.0.1:9222/devtools/page/1", 1.0), c1)
        _c3 = pool_bridge._get_or_create_conn("ws://127.0.0.1:9222/devtools/page/3", 1.0)
        self.assertEqual(pool_bridge.pooled_connection_count, 2)
        self.assertIn("ws://127.0.0.1:9222/devtools/page/1", pool_bridge._ws_pool)
        self.assertIn("ws://127.0.0.1:9222/devtools/page/3", pool_bridge._ws_pool)
        self.assertNotIn("ws://127.0.0.1:9222/devtools/page/2", pool_bridge._ws_pool)
        _ = c2

    async def test_max_tabs_cap_browser_doctor_and_multitab_goal_planner(self) -> None:
        backend = _MultiTabMockBackend()
        bridge = CDPBrowserBridge(
            endpoint_url="http://127.0.0.1:9222",
            target_cache_ttl_s=0.0,
            max_tabs=3,
            http_get_json=backend.http_get_json,
            http_request=backend.http_request,
            ws_eval=backend.ws_eval,
        )
        drv = CDPBrowserDriver(auto_launch=False, cdp_bridge=bridge)
        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        orch = SkyGravityOrchestrator(config=cfg, driver=drv)

        # Already 2 tabs open -> opening 2 more via open_tabs hits max_tabs=3 on the 2nd
        res_batch = await orch.open_tabs(
            ["https://one.example.test", "https://two.example.test"],
            background=True,
            wait_until="none",
        )
        self.assertTrue(res_batch[0]["ok"], res_batch)
        self.assertFalse(res_batch[1]["ok"], res_batch)
        self.assertIn("max_tabs", res_batch[1]["error"])

        # Doctor for platform="browser" reports managed cdp_bridge and optional audio_io as ok=True
        doc = run_doctor(platform="browser")
        by_name = {c["name"]: c for c in doc["checks"]}
        self.assertTrue(by_name["cdp_bridge"]["ok"])
        self.assertTrue(by_name["audio_io"]["ok"])
        if find_chromium_executable():
            self.assertTrue(by_name["browser_driver"]["ok"])

        # Autonomous --goal planner receives OpenTabs and can execute switch_tab + fill
        seen_tabs_args: list[list[dict[str, Any]]] = []

        class _FakeMultiTabPlanner:
            def __init__(self) -> None:
                self.calls = 0

            async def plan_step(
                self,
                goal: str,
                observation: Any,
                recent_deltas: Any = (),
                step_history: Any = (),
                tabs: Any = (),
            ) -> dict[str, Any]:
                _ = (goal, observation, recent_deltas, step_history)
                self.calls += 1
                seen_tabs_args.append(list(tabs))
                if self.calls == 1:
                    return {
                        "done": False,
                        "summary": "Switch to Beta tab",
                        "lines": ['switch_tab @"Beta Search"'],
                        "need_image": False,
                    }
                return {
                    "done": True,
                    "summary": "Switched to Beta tab successfully",
                    "lines": [],
                    "need_image": False,
                }

        goal_res = await orch.run_goal(
            "Switch to Beta Search tab",
            max_steps=3,
            planner=_FakeMultiTabPlanner(),
        )
        self.assertTrue(goal_res["ok"], goal_res)
        self.assertTrue(goal_res["done"])
        self.assertGreaterEqual(len(seen_tabs_args), 2)
        self.assertGreaterEqual(len(seen_tabs_args[0]), 2)
        self.assertEqual(orch.active_tab_id, "TAB_BETA_0002")


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        _ = (format, args)

    def do_GET(self) -> None:
        path = self.path.strip("/") or "index"
        if path == "slow":
            time.sleep(0.15)
            html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Slow Page</title></head>
<body><h1>Loaded After Delay</h1><button id="slow_btn">Slow Ready</button></body>
</html>"""
        elif path == "child_frame":
            html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Child Frame</title></head>
<body style="margin:0;padding:8px;">
  <button id="iframe_btn" type="button" onclick="
    document.getElementById('iframe_out').textContent = 'FrameClicked:' + event.isTrusted;
  ">Iframe Action</button>
  <h3 id="iframe_out">FrameInit</h3>
</body>
</html>"""
        elif path == "advanced":
            html = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Advanced Lab</title></head>
<body style="font-family: sans-serif; padding: 20px;">
  <h1>Advanced Controls</h1>
  <select id="plan_select" aria-label="Plan">
    <option value="free">Free</option>
    <option value="pro">Pro</option>
    <option value="enterprise">Enterprise</option>
  </select>
  <button id="dialog_btn" type="button" onclick="
    alert('Info alert');
    const ans = confirm('Confirm risky?');
    document.getElementById('dialog_status').textContent = 'DialogHandled:' + ans;
  ">Trigger Dialog</button>
  <h2 id="dialog_status">NoDialog</h2>
  <div id="shadow_host"></div>
  <iframe id="child_iframe" src="/child_frame" style="width:320px;height:120px;border:1px solid #ccc;"></iframe>
  <script>
    const host = document.getElementById('shadow_host');
    const root = host.attachShadow({mode: 'open'});
    root.innerHTML = '<button id="shadow_btn" type="button">Shadow Click</button><h3 id="shadow_out">ShadowInit</h3>';
    root.getElementById('shadow_btn').addEventListener('click', (e) => {
      root.getElementById('shadow_out').textContent = 'ShadowTrusted:' + e.isTrusted;
    });
  </script>
</body>
</html>"""
        else:
            html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Tab-{path}</title></head>
<body style="font-family: sans-serif; padding: 20px;">
  <h1>Workspace {path}</h1>
  <input id="note_input" type="text" aria-label="Note {path}" value="" />
  <button id="save_btn" type="button" onclick="
    const v = document.getElementById('note_input').value;
    window.__count = (window.__count || 0) + 1;
    document.getElementById('status_heading').textContent = 'Saved:' + v + ':' + window.__count;
  ">Save {path}</button>
  <h2 id="status_heading">Ready-{path}</h2>
</body>
</html>"""
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class RealHeadlessChromeMultiTabE2ETests(unittest.IsolatedAsyncioTestCase):
    """Live E2E tests exercising real headless Google Chrome with concurrent multi-tab CDP in this VM."""

    async def test_live_vm_headless_chrome_concurrent_three_tabs(self) -> None:
        chrome_bin = find_chromium_executable()
        if not chrome_bin:
            self.skipTest("No Chromium/Google Chrome executable available in environment")

        httpd = _ThreadedHTTPServer(("127.0.0.1", 0), _QuietHandler)
        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        driver = CDPBrowserDriver(headless=True, width=1280, height=800, auto_launch=True)
        self.addCleanup(driver.close)

        ok, detail = await asyncio.to_thread(driver.start)
        self.assertTrue(ok, f"Headless Chrome failed to start: {detail}")

        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        orch = SkyGravityOrchestrator(config=cfg, driver=driver)
        mcp = SkyGravityMCPServer(orch)

        # Open 3 tabs concurrently with wait_until="load" (no manual polling loop required!)
        urls = [
            f"http://127.0.0.1:{port}/alpha",
            f"http://127.0.0.1:{port}/beta",
            f"http://127.0.0.1:{port}/gamma",
        ]
        open_res = await orch.open_tabs(urls, background=True, wait_until="load")
        self.assertEqual(len(open_res), 3)
        self.assertTrue(all(r["ok"] for r in open_res), open_res)
        tab_ids = [r["tab"]["tab_id"] for r in open_res]
        self.assertEqual(len(set(tab_ids)), 3)

        snaps = await orch.observe_tabs(tab_ids=tab_ids, include_frame=False)
        self.assertEqual(len(snaps), 3)
        for name, (_, obs, _) in zip(("alpha", "beta", "gamma"), snaps):
            labels = [n["label"] for n in obs.nodes]
            self.assertTrue(any(f"Note {name}" in lbl for lbl in labels), f"Missing input in {name}: {labels}")
            self.assertTrue(any(f"Save {name}" in lbl for lbl in labels), f"Missing button in {name}: {labels}")

        # Verify WebSocket connection pool holds persistent connections for all 3 tabs
        self.assertGreaterEqual(driver.cdp.pooled_connection_count, 3)

        # Execute independent fill + click on ALL 3 TABS CONCURRENTLY without switching active tab!
        active_before = orch.active_tab_id
        t_par0 = time.perf_counter()
        par_res = await mcp._handle_tool_call(
            {
                "name": "sky_act",
                "arguments": {
                    "tab_actions": [
                        {
                            "tab_id": tab_ids[0],
                            "lines": ['fill @"Note alpha" "A-100"', 'click @"Save alpha"'],
                        },
                        {
                            "tab_id": tab_ids[1],
                            "lines": ['fill @"Note beta" "B-200"', 'click @"Save beta"'],
                        },
                        {
                            "tab_id": tab_ids[2],
                            "lines": ['fill @"Note gamma" "C-300"', 'click @"Save gamma"'],
                        },
                    ]
                },
            }
        )
        par_ms = (time.perf_counter() - t_par0) * 1000.0
        self.assertFalse(par_res["isError"], par_res)
        self.assertEqual(orch.active_tab_id, active_before)
        self.assertLess(par_ms, 5000.0, f"Concurrent 3-tab act unexpectedly slow: {par_ms:.1f}ms")

        # Re-observe all 3 tabs concurrently and verify every tab's DOM mutated independently
        snaps_after = await orch.observe_tabs(tab_ids=tab_ids, include_frame=False)
        expected_statuses = ("Saved:A-100:1", "Saved:B-200:1", "Saved:C-300:1")
        for expected, (_, obs, _) in zip(expected_statuses, snaps_after):
            labels = [n["label"] for n in obs.nodes]
            self.assertTrue(
                any(expected in lbl for lbl in labels),
                f"Expected {expected!r} in tab {obs.tab_id} labels: {labels}",
            )

        # Capture a full-res screenshot from a background tab without activating it
        bg_obs, _ = await orch.observe(tab_id=tab_ids[1], include_frame=True)
        self.assertIsNotNone(bg_obs.frame)
        assert bg_obs.frame is not None
        self.assertGreater(len(bg_obs.frame.jpeg_bytes), 500)
        # Windows --headless=new subtracts OS window frame borders (~22px -> 1258px for --window-size=1280,800)
        self.assertGreaterEqual(bg_obs.frame.width, 1200)
        self.assertLessEqual(bg_obs.frame.width, 1280)
        self.assertEqual(orch.active_tab_id, active_before)

        # MCP sky_observe(all_tabs=True, include_image=True) automatically downscales thumbnails to 640px
        all_img_res = await mcp._handle_tool_call(
            {"name": "sky_observe", "arguments": {"all_tabs": True, "include_image": True}}
        )
        self.assertFalse(all_img_res["isError"])
        for t_entry in all_img_res["structuredContent"]["tabs"]:
            if "image" in t_entry:
                self.assertLessEqual(t_entry["image"]["width"], 640)

        # Switch to tab 2, then close tab 0 and tab 2
        sw = await orch.switch_tab(tab_ids[2])
        self.assertTrue(sw["ok"], sw)
        self.assertEqual(orch.active_tab_id, tab_ids[2])

        cl0 = await orch.close_tab(tab_ids[0])
        self.assertTrue(cl0["ok"], cl0)
        cl2 = await orch.close_tab(tab_ids[2])
        self.assertTrue(cl2["ok"], cl2)
        remaining_ids = {t["tab_id"] for t in await orch.list_tabs_async(force=True)}
        self.assertNotIn(tab_ids[0], remaining_ids)
        self.assertNotIn(tab_ids[2], remaining_ids)
        self.assertIn(tab_ids[1], remaining_ids)

        # Clean shutdown terminates managed Chromium process
        proc = driver._proc
        await asyncio.to_thread(driver.close)
        if proc is not None:
            self.assertIsNotNone(proc.poll())

    async def test_live_vm_wait_until_js_dialogs_shadow_dom_iframe_select_and_trusted_click(self) -> None:
        chrome_bin = find_chromium_executable()
        if not chrome_bin:
            self.skipTest("No Chromium/Google Chrome executable available in environment")

        httpd = _ThreadedHTTPServer(("127.0.0.1", 0), _QuietHandler)
        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        driver = CDPBrowserDriver(headless=True, width=1280, height=800, auto_launch=True)
        self.addCleanup(driver.close)

        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        orch = SkyGravityOrchestrator(config=cfg, driver=driver)

        # 1. Open slow-loading tab & advanced lab tab concurrently with wait_until="load"
        opened = await orch.open_tabs(
            [f"http://127.0.0.1:{port}/slow", f"http://127.0.0.1:{port}/advanced"],
            background=False,
            wait_until="load",
        )
        self.assertTrue(all(r["ok"] for r in opened), opened)
        slow_tid = opened[0]["tab"]["tab_id"]
        adv_tid = opened[1]["tab"]["tab_id"]
        # Deterministic active tab when background=False -> last opened tab
        self.assertEqual(orch.active_tab_id, adv_tid)

        # Slow tab DOM is already loaded immediately with zero polling
        slow_obs, _ = await orch.observe(tab_id=slow_tid)
        self.assertTrue(any("Slow Ready" in n["label"] for n in slow_obs.nodes), slow_obs.nodes)

        # 2. Observe advanced lab: must detect <select>, Shadow DOM button, and same-origin iframe button
        adv_obs, _ = await orch.observe(tab_id=adv_tid)
        adv_labels = [n["label"] for n in adv_obs.nodes]
        self.assertTrue(any("Plan" in lbl for lbl in adv_labels), f"Missing <select>: {adv_labels}")
        self.assertTrue(any("Shadow Click" in lbl for lbl in adv_labels), f"Missing Shadow DOM button: {adv_labels}")
        self.assertTrue(any("Iframe Action" in lbl for lbl in adv_labels), f"Missing iframe button: {adv_labels}")

        # 3. <select> fill selects matching option text ("Pro")
        sel_out = await orch.execute_lines(['fill @"Plan" "Pro"'], tab_id=adv_tid)
        self.assertTrue(sel_out[0].ok, sel_out)
        adv_after_sel, _ = await orch.observe(tab_id=adv_tid)
        plan_node = next(n for n in adv_after_sel.nodes if "Plan" in n["label"])
        self.assertEqual(plan_node.get("value"), "Pro")

        # 4. Shadow DOM button click fires with isTrusted=true via CDP Input.dispatchMouseEvent
        sh_out = await orch.execute_lines(['click @"Shadow Click"'], tab_id=adv_tid)
        self.assertTrue(sh_out[0].ok, sh_out)
        adv_after_sh, _ = await orch.observe(tab_id=adv_tid)
        self.assertTrue(
            any("ShadowTrusted:true" in n["label"] for n in adv_after_sh.nodes),
            f"Expected ShadowTrusted:true in {[n['label'] for n in adv_after_sh.nodes]}",
        )

        # 5. Same-origin iframe button click fires with isTrusted=true using composed iframe offsets
        if_out = await orch.execute_lines(['click @"Iframe Action"'], tab_id=adv_tid)
        self.assertTrue(if_out[0].ok, if_out)
        adv_after_if, _ = await orch.observe(tab_id=adv_tid)
        self.assertTrue(
            any("FrameClicked:true" in n["label"] for n in adv_after_if.nodes),
            f"Expected FrameClicked:true in {[n['label'] for n in adv_after_if.nodes]}",
        )

        # 6. JS alert() + confirm() dialogs are auto-handled without hanging (confirm safely dismissed as false)
        dlg_out = await orch.execute_lines(['click @"Trigger Dialog"'], tab_id=adv_tid)
        self.assertTrue(dlg_out[0].ok, dlg_out)
        adv_after_dlg, _ = await orch.observe(tab_id=adv_tid)
        self.assertTrue(
            any("DialogHandled:false" in n["label"] for n in adv_after_dlg.nodes),
            f"Expected DialogHandled:false in {[n['label'] for n in adv_after_dlg.nodes]}",
        )
        dialogs = driver.cdp.recent_dialogs()
        self.assertGreaterEqual(len(dialogs), 2, f"Expected recorded alert+confirm dialogs, got {dialogs}")
        self.assertEqual([d["type"] for d in dialogs[:2]], ["alert", "confirm"])

    async def test_live_vm_mcp_stdin_eof_and_sigterm_terminate_managed_chromium(self) -> None:
        chrome_bin = find_chromium_executable()
        if not chrome_bin:
            self.skipTest("No Chromium/Google Chrome executable available in environment")

        import os
        import signal
        import subprocess
        import sys
        import time

        src_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
        env = {**os.environ, "PYTHONPATH": src_dir}

        def _list_sky_chrome_procs() -> list[str]:
            if sys.platform == "win32":
                return []
            out = subprocess.check_output(["ps", "-eo", "pid,ppid,pgid,args"], text=True)
            return [
                ln.strip()
                for ln in out.splitlines()
                if "skygravity_chrome_" in ln and "python" not in ln.lower()
            ]

        def _run_mcp_case(cmd: list[str], shutdown_mode: str) -> None:
            before = set(_list_sky_chrome_procs())
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            assert proc.stdin is not None and proc.stdout is not None
            try:
                for req in (
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "sky_tabs",
                            "arguments": {"action": "open", "url": "about:blank", "wait_until": "none"},
                        },
                    },
                ):
                    proc.stdin.write(json.dumps(req) + "\n")
                    proc.stdin.flush()
                    resp_line = proc.stdout.readline()
                    self.assertTrue(resp_line.strip(), f"Empty response for {req['method']}")
                    parsed = json.loads(resp_line)
                    self.assertIn("result", parsed, parsed)

                if shutdown_mode == "eof":
                    proc.stdin.close()
                elif shutdown_mode == "sigterm" and sys.platform != "win32":
                    proc.send_signal(signal.SIGTERM)
                else:
                    proc.stdin.close()

                proc.wait(timeout=10.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
                if proc.stderr is not None:
                    proc.stderr.close()
                if proc.stdout is not None:
                    proc.stdout.close()

            deadline = time.monotonic() + 2.0
            leaked: list[str] = []
            while time.monotonic() < deadline:
                leaked = [ln for ln in _list_sky_chrome_procs() if ln not in before]
                if not leaked:
                    break
                time.sleep(0.1)
            self.assertEqual(leaked, [], f"Orphan Chromium processes leaked after {shutdown_mode}: {leaked}")

        # Case 1: CLI `skygravity mcp --platform browser` closed via stdin EOF
        await asyncio.to_thread(
            _run_mcp_case,
            [sys.executable, "-m", "skygravity.cli", "mcp", "--platform", "browser"],
            "eof",
        )

        # Case 2: Direct `SkyGravityMCPServer(orch).serve_stdio()` closed via stdin EOF (without CLI finally)
        direct_code = (
            "import asyncio; "
            "from skygravity.config import SkyGravityConfig; "
            "from skygravity.drivers import create_os_driver; "
            "from skygravity.runtime.orchestrator import SkyGravityOrchestrator; "
            "from skygravity.runtime.mcp_server import SkyGravityMCPServer; "
            "orch = SkyGravityOrchestrator(config=SkyGravityConfig(), driver=create_os_driver('browser')); "
            "asyncio.run(SkyGravityMCPServer(orch).serve_stdio())"
        )
        await asyncio.to_thread(_run_mcp_case, [sys.executable, "-c", direct_code], "eof")

        # Case 3: CLI `skygravity mcp --platform browser` terminated via SIGTERM (POSIX)
        if sys.platform != "win32":
            await asyncio.to_thread(
                _run_mcp_case,
                [sys.executable, "-m", "skygravity.cli", "mcp", "--platform", "browser"],
                "sigterm",
            )


class PhaseCReviewHardeningTests(unittest.IsolatedAsyncioTestCase):
    """Regression tests for Phase C review fixes (M1–M5, L1–L2)."""

    async def test_m1_canvas_tab_preserves_visual_nodes_and_updates_page_url(self) -> None:
        from skygravity.core.contracts import SceneNode
        from skygravity.perception.scene_graph import SceneGraph

        sg = SceneGraph()
        # Initial 0-DOM-node canvas observe with explicit page_url
        sg.ingest_ax(
            [],
            screen_size=(1280, 720),
            app_name="chromium",
            window_title="WebGL Canvas",
            page_url="https://canvas.example.com/map?z=12",
            dhash=0x1111,
        )
        self.assertEqual(sg.page_url, "https://canvas.example.com/map?z=12")
        sg.merge_visual_nodes(
            [
                SceneNode(
                    id="v_zoom_in",
                    role="button",
                    label="Zoom In",
                    norm_box=(80, 140, 30, 55),
                    bbox_px=BBoxPx(100, 100, 40, 40),
                    source="visual",
                )
            ],
            dhash=0x1111,
        )
        self.assertTrue(any(n.source == "visual" for n in sg.nodes.values()))

        # Subsequent 0-DOM-node observe on SAME URL + same dhash must PRESERVE visual node
        sg.ingest_ax(
            [],
            screen_size=(1280, 720),
            app_name="chromium",
            window_title="WebGL Canvas",
            page_url="https://canvas.example.com/map?z=12",
            dhash=0x1111,
        )
        self.assertTrue(any(n.source == "visual" for n in sg.nodes.values()))

        # Navigating to a DIFFERENT URL on 0-DOM-node canvas updates page_url and purges stale visual node
        sg.ingest_ax(
            [],
            screen_size=(1280, 720),
            app_name="chromium",
            window_title="WebGL Canvas",
            page_url="https://canvas.example.com/map?z=18",
            dhash=0x1111,
        )
        self.assertEqual(sg.page_url, "https://canvas.example.com/map?z=18")
        self.assertFalse(any(n.source == "visual" for n in sg.nodes.values()))

    async def test_m3_and_l1_page_enable_retry_and_dialog_url_redaction(self) -> None:
        from skygravity.drivers.cdp_bridge import _CDPWebSocketConnection

        client = _CDPWebSocketConnection(
            "ws://127.0.0.1:9222/devtools/page/TEST1",
            enable_page_events=True,
            auto_handle_dialogs=True,
        )
        client._sock = type("_FakeSock", (), {"settimeout": lambda self, _t: None})()  # type: ignore[assignment]

        calls: list[str] = []

        def fake_call_locked(method: str, params: Any, timeout: float) -> dict[str, Any]:
            calls.append(method)
            if method == "Page.enable" and calls.count("Page.enable") == 1:
                raise RuntimeError("transient Page.enable error")
            return {"ok": True}

        client._call_locked = fake_call_locked  # type: ignore[method-assign]

        # First call: Page.enable fails -> _page_events_enabled MUST remain False!
        res1 = client.call("Runtime.evaluate", {"expression": "1"})
        self.assertEqual(res1, {"ok": True})
        self.assertFalse(client._page_events_enabled)

        # Second call: retries Page.enable, succeeds -> _page_events_enabled becomes True
        res2 = client.call("Runtime.evaluate", {"expression": "2"})
        self.assertEqual(res2, {"ok": True})
        self.assertTrue(client._page_events_enabled)
        self.assertEqual(calls.count("Page.enable"), 2)

        # Third call: Page.enable is NOT called again
        client.call("Runtime.evaluate", {"expression": "3"})
        self.assertEqual(calls.count("Page.enable"), 2)

        # L1: dialog_events sanitizes URL query secrets
        client._send_text_locked = lambda _txt: None  # type: ignore[method-assign]
        client._maybe_handle_event_locked(
            {
                "method": "Page.javascriptDialogOpening",
                "params": {
                    "type": "alert",
                    "message": "Hello",
                    "url": "https://app.example.com/pay?access_token=SUPER_SECRET#frag",
                },
            }
        )
        self.assertEqual(len(client.dialog_events), 1)
        stored_url = client.dialog_events[0]["url"]
        self.assertNotIn("SUPER_SECRET", stored_url)
        self.assertEqual(stored_url, "https://app.example.com/pay")

    async def test_m4_concurrent_acting_and_reviewing_state_restoration_and_tab_action_lock(self) -> None:
        from skygravity.core.contracts import ActionEnvelope, Command, SessionState
        from skygravity.drivers import MockOSDriver
        from skygravity.providers.decider import OfflineHeuristicDecider

        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
        )

        # 1. Interleaved ACTING + REVIEWING in every completion order always restores IDLE
        self.assertEqual(orch.state, SessionState.IDLE)
        orch._enter_transient_state("acting")
        self.assertEqual(orch.state, SessionState.ACTING)
        orch._enter_transient_state("reviewing")
        self.assertEqual(orch.state, SessionState.REVIEWING)
        # Tab A finishes ACTING while Tab B is still REVIEWING -> stays REVIEWING!
        orch._exit_transient_state("acting")
        self.assertEqual(orch.state, SessionState.REVIEWING)
        # Tab B finishes REVIEWING -> restores IDLE!
        orch._exit_transient_state("reviewing")
        self.assertEqual(orch.state, SessionState.IDLE)

        # Reverse order: REVIEWING finishes while ACTING still in flight -> returns to ACTING, then IDLE
        orch._enter_transient_state("reviewing")
        orch._enter_transient_state("acting")
        self.assertEqual(orch.state, SessionState.REVIEWING)
        orch._exit_transient_state("reviewing")
        self.assertEqual(orch.state, SessionState.ACTING)
        orch._exit_transient_state("acting")
        self.assertEqual(orch.state, SessionState.IDLE)

        # 2. Per-tab action_lock serializes concurrent envelopes targeting the SAME tab
        sess = orch._get_or_create_tab_session("tab-serial")
        in_flight = 0
        max_concurrent = 0

        orig_body = orch._execute_envelope_body

        async def traced_body(envelope: ActionEnvelope, **kwargs: Any) -> Any:
            nonlocal in_flight, max_concurrent
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            return await orig_body(envelope, **kwargs)

        orch._execute_envelope_body = traced_body  # type: ignore[method-assign]
        try:
            env1 = ActionEnvelope(command_id="c1", scene_revision=0, command=Command(verb="wait", ttl_ms=1), tab_id="tab-serial")
            env2 = ActionEnvelope(command_id="c2", scene_revision=0, command=Command(verb="wait", ttl_ms=1), tab_id="tab-serial")
            res1, res2 = await asyncio.gather(orch.execute_envelope(env1), orch.execute_envelope(env2))
            self.assertTrue(res1.ok and res2.ok)
            self.assertEqual(max_concurrent, 1)
            self.assertFalse(sess.action_lock.locked())
        finally:
            orch._execute_envelope_body = orig_body  # type: ignore[method-assign]

    async def test_l2_mcp_serve_stdio_closes_orchestrator_once(self) -> None:
        from skygravity.drivers import MockOSDriver
        from skygravity.providers.decider import OfflineHeuristicDecider

        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
        )
        close_calls = 0
        orig_close = orch.close

        def counting_close() -> None:
            nonlocal close_calls
            close_calls += 1
            orig_close()

        orch.close = counting_close  # type: ignore[method-assign]
        mcp = SkyGravityMCPServer(orch)

        # serve_streams called with close_on_exit=False (as serve_stdio now does) does NOT close;
        # serve_streams with close_on_exit=True closes exactly once.
        class _EmptyReader:
            async def readline(self) -> bytes:
                return b""

        class _DummyWriter:
            def write(self, data: bytes) -> None:
                return

            async def drain(self) -> None:
                return

            def close(self) -> None:
                return

        await mcp.serve_streams(_EmptyReader(), _DummyWriter(), close_on_exit=False)
        self.assertEqual(close_calls, 0)
        await mcp.serve_streams(_EmptyReader(), _DummyWriter(), close_on_exit=True)
        self.assertEqual(close_calls, 1)

    async def test_m2_and_m5_real_chrome_scrolled_bordered_iframe_click_and_driver_restart(self) -> None:
        chrome_bin = find_chromium_executable()
        if not chrome_bin:
            self.skipTest("No Chromium/Google Chrome executable available in environment")

        class _ScrolledIframeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/inner":
                    html = (
                        '<!doctype html><html><body style="margin:0;padding:8px;">'
                        '<button id="inner_btn" type="button" '
                        'style="width:160px;height:40px;" '
                        'onclick="document.getElementById(\'inner_out\').textContent=\'ScrolledIframe:\'+event.isTrusted">'
                        "Deep Iframe Button</button>"
                        '<h2 id="inner_out">Init</h2></body></html>'
                    )
                else:
                    # 1000px spacer forces el.scrollIntoView() to scroll the outer document!
                    # 12px border exercises clientLeft/clientTop offset math!
                    html = (
                        '<!doctype html><html><head><title>ScrolledIframeHost</title></head>'
                        '<body style="margin:0;padding:0;">'
                        '<div style="height:1000px;">Spacer</div>'
                        '<iframe id="deep_frame" src="/inner" '
                        'style="width:300px;height:140px;border:12px solid #333;margin-left:40px;"></iframe>'
                        "</body></html>"
                    )
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = _ThreadedHTTPServer(("127.0.0.1", 0), _ScrolledIframeHandler)
        port = httpd.server_address[1]
        thr = threading.Thread(target=httpd.serve_forever, daemon=True)
        thr.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        driver = CDPBrowserDriver(headless=True, width=1024, height=600, auto_launch=True)
        self.addCleanup(driver.close)

        # 1. Start Chrome, close it, then RESTART the SAME driver instance (M5)
        ok1, detail1 = await asyncio.to_thread(driver.start)
        self.assertTrue(ok1, f"Initial start failed: {detail1}")
        await asyncio.to_thread(driver.close)
        self.assertFalse(driver.is_running)

        ok2, detail2 = await asyncio.to_thread(driver.start)
        self.assertTrue(ok2, f"Restart after close() failed (M5): {detail2}")
        self.assertTrue(driver.is_running)

        # 2. Navigate to scrolled + bordered iframe page, scroll down to observe iframe button,
        # then scroll back up to top (y=0) and trusted-click so scrollIntoView() MUST scroll outer page!
        cfg = SkyGravityConfig()
        cfg.models.decider_model = "offline"
        orch = SkyGravityOrchestrator(config=cfg, driver=driver)
        opened = await orch.open_tab(f"http://127.0.0.1:{port}/host", wait_until="load")
        self.assertTrue(opened["ok"], opened)
        tid = opened["tab"]["tab_id"]

        # scroll_tab(0, -8) scrolls DOWN by 960px so iframe enters viewport
        await asyncio.to_thread(driver.cdp.scroll_tab, 0, -8, tab_id=tid)
        obs, _ = await orch.observe(tab_id=tid, include_frame=False)
        btn_node = next((n for n in obs.nodes if "Deep Iframe Button" in n.get("label", "")), None)
        self.assertIsNotNone(btn_node, f"Deep Iframe Button not observed: {obs.nodes}")
        # Scroll BACK UP to y=0 so act_node's scrollIntoView shifts outer iframe bounding rect!
        await asyncio.to_thread(driver.cdp.scroll_tab, 0, 8, tab_id=tid)

        # Now click the iframe button while outer page is at scrollY=0 -> scrollIntoView scrolls outer page AND trusted click must hit!
        out = await orch.execute_lines(
            [f"click #{btn_node['id']}"],
            scene_revision=obs.scene_revision,
            tab_id=tid,
        )
        self.assertTrue(out[0].ok, f"Scrolled bordered iframe trusted click failed: {out[0]}")
        self.assertEqual(out[0].detail, "cdp_click")

        obs_after, _ = await orch.observe(tab_id=tid, include_frame=False)
        labels_after = [n.get("label", "") for n in obs_after.nodes]
        self.assertTrue(
            any("ScrolledIframe:true" in lbl for lbl in labels_after),
            f"Expected ScrolledIframe:true in {labels_after}",
        )

    async def test_os_driver_cdp_auto_fallback_to_managed_chromium_and_opt_out_guidance(self) -> None:
        import os

        from skygravity.drivers import MockOSDriver
        from skygravity.providers.decider import OfflineHeuristicDecider

        class _UnreachableWindowsDriver(MockOSDriver):
            platform_name = "windows"

            def __init__(self) -> None:
                super().__init__()
                # Point CDP at an unreachable loopback port to simulate Chrome launched without --remote-debugging-port
                self._cdp = CDPBrowserBridge(endpoint_url="http://127.0.0.1:1", timeout_s=0.1, backoff_s=0.1)

        # 1. Opt-out via SKYGRAVITY_AUTO_LAUNCH_BROWSER=0 returns actionable Windows Chrome launch guidance
        prev_env = os.environ.get("SKYGRAVITY_AUTO_LAUNCH_BROWSER")
        try:
            os.environ["SKYGRAVITY_AUTO_LAUNCH_BROWSER"] = "0"
            orch_off = SkyGravityOrchestrator(
                config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
                driver=_UnreachableWindowsDriver(),
                decider=OfflineHeuristicDecider(),
            )
            mcp_off = SkyGravityMCPServer(orch_off)
            res_off = await mcp_off._handle_tool_call(
                {"name": "sky_tabs", "arguments": {"action": "open", "url": "about:blank"}}
            )
            self.assertTrue(res_off["isError"])
            err_text = res_off["structuredContent"]["error"]
            self.assertIn("--remote-debugging-port=9222", err_text)
            self.assertIn("chrome.exe", err_text)
            self.assertIn("--platform browser", err_text)
            self.assertFalse(orch_off.using_fallback_browser)
        finally:
            if prev_env is None:
                os.environ.pop("SKYGRAVITY_AUTO_LAUNCH_BROWSER", None)
            else:
                os.environ["SKYGRAVITY_AUTO_LAUNCH_BROWSER"] = prev_env

        # 2. Default behavior auto-launches isolated managed Chromium, serves open/observe/act, and cleans up on close()
        chrome_bin = find_chromium_executable()
        if not chrome_bin:
            self.skipTest("No Chromium/Google Chrome executable available in environment")

        httpd = _ThreadedHTTPServer(("127.0.0.1", 0), _QuietHandler)
        port = httpd.server_address[1]
        thr = threading.Thread(target=httpd.serve_forever, daemon=True)
        thr.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        orch_on = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=_UnreachableWindowsDriver(),
            decider=OfflineHeuristicDecider(),
        )
        self.addCleanup(orch_on.close)
        mcp_on = SkyGravityMCPServer(orch_on)

        open_res = await mcp_on._handle_tool_call(
            {
                "name": "sky_tabs",
                "arguments": {"action": "open", "url": f"http://127.0.0.1:{port}/winfallback", "wait_until": "load"},
            }
        )
        self.assertFalse(open_res["isError"], open_res)
        sc = open_res["structuredContent"]
        self.assertTrue(sc["ok"])
        self.assertTrue(sc.get("managed_browser_fallback"))
        self.assertIn("--remote-debugging-port=9222", sc.get("managed_browser_note", ""))
        self.assertTrue(orch_on.using_fallback_browser)
        tid = sc["tab"]["tab_id"]

        # Observe and act on the fallback Chromium tab directly through the Windows-platform orchestrator!
        obs, _ = await orch_on.observe(tab_id=tid, include_frame=False)
        self.assertTrue(any("Save winfallback" in n["label"] for n in obs.nodes), obs.nodes)

        act_out = await orch_on.execute_lines(
            ['fill @"Note winfallback" "WIN-OK"', 'click @"Save winfallback"'],
            scene_revision=obs.scene_revision,
            tab_id=tid,
        )
        self.assertTrue(all(o.ok for o in act_out), act_out)

        post_obs, _ = await orch_on.observe(tab_id=tid, include_frame=False)
        self.assertTrue(any("Saved:WIN-OK:1" in n["label"] for n in post_obs.nodes), post_obs.nodes)

        status = orch_on.status_summary()
        self.assertTrue(status.get("managed_browser_fallback"))

        # Untargeted OS-side sky_observe / sky_act must NOT leak managed Chromium's tab_id
        os_obs_res = await mcp_on._handle_tool_call({"name": "sky_observe", "arguments": {}})
        self.assertFalse(os_obs_res["isError"])
        self.assertNotIn("tab_id", os_obs_res["structuredContent"])

        os_act_res = await mcp_on._handle_tool_call({"name": "sky_act", "arguments": {"lines": ["wait 10"]}})
        self.assertFalse(os_act_res["isError"])
        self.assertNotIn("tab_id", os_act_res["structuredContent"])
        self.assertEqual(os_act_res["structuredContent"]["outcomes"][0]["tab_id"], "")

        # Closing orchestrator terminates the fallback managed Chromium cleanly
        fb_ref = orch_on._fallback_browser
        self.assertIsNotNone(fb_ref)
        orch_on.close()
        self.assertFalse(orch_on.using_fallback_browser)
        assert fb_ref is not None
        self.assertFalse(fb_ref.is_running)

    async def test_sky_observe_filters_delta_added_and_supports_include_delta_false(self) -> None:
        from skygravity.core.contracts import RawAXNode
        from skygravity.drivers import MockOSDriver
        from skygravity.providers.decider import OfflineHeuristicDecider

        class _DenseMockDriver(MockOSDriver):
            def __init__(self) -> None:
                super().__init__()
                self.extra_batch = False

            def read_ax_tree(self, exclude_apps=(), max_nodes=250):
                nodes = []
                for i in range(60):
                    nodes.append(
                        RawAXNode(
                            window_id="win_dense",
                            raw_role="AXButton",
                            role="button",
                            label=f"Action Button {i}",
                            automation_id=f"btn_{i}",
                            bbox_px=BBoxPx(10, 10 + i * 8, 120, 24),
                            enabled=True,
                        )
                    )
                for i in range(40):
                    nodes.append(
                        RawAXNode(
                            window_id="win_dense",
                            raw_role="AXStaticText",
                            role="static",
                            label=f"Static Label {i}",
                            automation_id=f"txt_{i}",
                            bbox_px=BBoxPx(200, 10 + i * 8, 200, 20),
                            enabled=True,
                        )
                    )
                if self.extra_batch:
                    for i in range(30):
                        nodes.append(
                            RawAXNode(
                                window_id="win_dense",
                                raw_role="AXButton",
                                role="button",
                                label=f"Extra Button {i}",
                                automation_id=f"ebtn_{i}",
                                bbox_px=BBoxPx(420, 10 + i * 8, 120, 24),
                                enabled=True,
                            )
                        )
                    for i in range(20):
                        nodes.append(
                            RawAXNode(
                                window_id="win_dense",
                                raw_role="AXStaticText",
                                role="static",
                                label=f"Extra Static {i}",
                                automation_id=f"etxt_{i}",
                                bbox_px=BBoxPx(560, 10 + i * 8, 120, 20),
                                enabled=True,
                            )
                        )
                return nodes

        drv = _DenseMockDriver()
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=drv,
            decider=OfflineHeuristicDecider(),
        )
        mcp = SkyGravityMCPServer(orch)

        # 1. Initial observe omits redundant delta.added (already in nodes) and keeps added_total
        res1 = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"interactive_only": True, "max_nodes": 20},
            }
        )
        self.assertFalse(res1["isError"])
        p1 = res1["structuredContent"]
        self.assertEqual(p1["total_node_count"], 100)
        self.assertEqual(p1["returned_node_count"], 20)
        self.assertEqual(len(p1["nodes"]), 20)
        self.assertIn("delta", p1)
        delta1 = p1["delta"]
        self.assertEqual(delta1["transition"], "initial")
        self.assertEqual(delta1["added_total"], 100)
        self.assertNotIn("added", delta1)

        # 2. Subsequent elements_mutated observe filters and caps delta.added to interactive nodes
        drv.extra_batch = True
        res_mut = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"interactive_only": True, "max_nodes": 15},
            }
        )
        self.assertFalse(res_mut["isError"])
        p_mut = res_mut["structuredContent"]
        delta_mut = p_mut["delta"]
        self.assertEqual(delta_mut["transition"], "elements_mutated")
        self.assertEqual(len(delta_mut["added"]), 15)
        self.assertGreater(delta_mut["added_total"], 15)
        self.assertTrue(all(n["role"] == "button" for n in delta_mut["added"]))

        # 3. include_delta=False omits delta entirely
        res2 = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"interactive_only": True, "max_nodes": 10, "include_delta": False},
            }
        )
        self.assertFalse(res2["isError"])
        p2 = res2["structuredContent"]
        self.assertEqual(len(p2["nodes"]), 10)
        self.assertNotIn("delta", p2)

    async def test_windows_human_takeover_guard_ignores_self_sendinput_tick_but_detects_real_human(self) -> None:
        import ctypes
        from skygravity.drivers.windows import WindowsDriver

        drv = WindowsDriver(ps_runner=lambda _s, _t: "")
        state = {"tick": 10_000, "last_input": 9_000}

        class _FakeUser32:
            def SendInput(self, count: int, arr: Any, size: int) -> int:
                # Simulate Win32 updating GetLastInputInfo dwTime to current tick on SendInput
                state["last_input"] = state["tick"]
                return count

            def GetLastInputInfo(self, lii_ptr: Any) -> int:
                lii = ctypes.cast(lii_ptr, ctypes.POINTER(type(lii_ptr._obj))).contents
                lii.dwTime = state["last_input"]
                return 1

        class _FakeKernel32:
            def GetTickCount(self) -> int:
                return state["tick"]

        drv._user32 = _FakeUser32()
        drv._kernel32 = _FakeKernel32()

        # 1. SkyGravity sends a synthetic input (e.g. press win+4) at tick=10_000
        drv._send_inputs([drv._make_key_input(vk=0x34, flags=0)])
        self.assertEqual(drv._last_synthetic_input_tick, 10_000)

        # 2. 400ms later (tick=10_400), even if monotonic clock drifted so elapsed_s < since_synth - 0.15,
        # exact dwTime match (10_000 == 10_000) MUST still ignore SkyGravity's own SendInput!
        state["tick"] = 10_400
        drv._last_synthetic_mono = time.monotonic() - 1.5  # simulate clock drift / shell delay
        self.assertIsNone(drv.seconds_since_human_input())

        # 3. Real human presses a key 50ms later (last_input advances to 10_450, tick=10_500) -> MUST detect 0.05s!
        state["last_input"] = 10_450
        state["tick"] = 10_500
        idle_s = drv.seconds_since_human_input()
        self.assertIsNotNone(idle_s)
        assert idle_s is not None
        self.assertAlmostEqual(idle_s, 0.05, places=3)

    async def test_news_headline_link_not_classified_as_confirm_while_action_controls_stay_protected(self) -> None:
        from skygravity.perception.scene_graph import classify_node_risk

        # Long news headline link containing "公開" must NOT trigger confirm
        headline = "Magic KeyboardやMouse、Trackpadに新ファームウェア公開 - iPhone Mania"
        self.assertEqual(classify_node_risk(headline, "link"), "mutating")
        self.assertEqual(classify_node_risk("iPhone新機能公開 - ITmedia", "link"), "mutating")
        self.assertEqual(
            classify_node_risk("Apple publishes new Magic Keyboard firmware update - MacRumors", "link"),
            "mutating",
        )

        # Article-adjacent overflow/menu buttons carrying a headline must NOT trigger confirm
        self.assertEqual(classify_node_risk(f"もっと見る - {headline}", "button"), "mutating")
        self.assertEqual(
            classify_node_risk("More options - Apple publishes new Magic Keyboard firmware update", "button"),
            "mutating",
        )
        # Destructive prefix buttons or menu buttons inside a confirm dialog MUST stay 'confirm'
        self.assertEqual(classify_node_risk(f"削除 - {headline}", "button"), "confirm")
        self.assertEqual(
            classify_node_risk(f"もっと見る - {headline}", "button", dialog_context="公開してよろしいですか？"),
            "confirm",
        )

        # Short action links, buttons, and confirmation-dialog links MUST still be protected as 'confirm'
        self.assertEqual(classify_node_risk("公開", "link"), "confirm")
        self.assertEqual(classify_node_risk("公開する", "link"), "confirm")
        self.assertEqual(classify_node_risk("公開 (Publish)", "button"), "confirm")
        self.assertEqual(classify_node_risk("Delete account", "link"), "confirm")
        self.assertEqual(classify_node_risk(headline, "button"), "confirm")
        self.assertEqual(classify_node_risk(headline, "link", dialog_context="公開してよろしいですか？"), "confirm")

    async def test_sky_tabs_background_default_true_and_new_window_param(self) -> None:
        from skygravity.drivers import MockOSDriver
        from skygravity.providers.decider import OfflineHeuristicDecider

        # 1. MCP schema defaults background=True and exposes new_window=False
        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=MockOSDriver(),
            decider=OfflineHeuristicDecider(),
        )
        mcp = SkyGravityMCPServer(orch)
        tools_resp = await mcp._dispatch_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert tools_resp is not None
        props = next(t for t in tools_resp["result"]["tools"] if t["name"] == "sky_tabs")["inputSchema"]["properties"]
        self.assertIs(props["background"]["default"], True)
        self.assertIs(props["new_window"]["default"], False)

        # 2. CDPBrowserBridge._create_target_raw forwards newWindow=True to Target.createTarget
        bridge = CDPBrowserBridge(endpoint_url="http://127.0.0.1:9222")
        recorded: list[tuple[str, dict[str, Any]]] = []
        bridge._get_browser_ws_url = lambda: "ws://127.0.0.1:9222/devtools/browser/FAKE"  # type: ignore[method-assign]

        def fake_call_cdp(ws_url: str, method: str, params: dict[str, Any], timeout: float = 1.0) -> dict[str, Any]:
            recorded.append((method, dict(params)))
            return {"targetId": "T_NEW_WIN"}

        bridge._call_cdp = fake_call_cdp  # type: ignore[method-assign]
        tid, _, err = bridge._create_target_raw("https://example.com", background=True, new_window=True)
        self.assertEqual(err, "")
        self.assertEqual(tid, "T_NEW_WIN")
        self.assertEqual(
            recorded,
            [("Target.createTarget", {"url": "https://example.com", "background": True, "newWindow": True})],
        )

    async def test_sky_observe_prefer_main_and_compact_unit(self) -> None:
        from skygravity.core.contracts import RawAXNode
        from skygravity.drivers.mock import MockOSDriver
        from skygravity.providers.decider import OfflineHeuristicDecider

        class _LandmarkMockDriver(MockOSDriver):
            def read_ax_tree(self, exclude_apps: tuple[str, ...] = (), max_nodes: int = 250) -> list[RawAXNode]:
                nodes: list[RawAXNode] = []
                # 30 header/nav links first (mimics nav-heavy news sites like TechCrunch)
                for i in range(30):
                    nodes.append(
                        RawAXNode(
                            window_id="win_news",
                            raw_role="cdp:link",
                            role="link",
                            label=f"Nav Menu {i}",
                            automation_id=f"nav_{i}",
                            bbox_px=BBoxPx(10 + (i % 10) * 80, 10 + (i // 10) * 24, 70, 20),
                            enabled=True,
                            landmark="chrome",
                        )
                    )
                # 5 main article headlines + 1 confirm button inside <main>
                for i in range(5):
                    nodes.append(
                        RawAXNode(
                            window_id="win_news",
                            raw_role="cdp:link",
                            role="link",
                            label=f"Breaking AI Headline {i}",
                            automation_id=f"art_{i}",
                            bbox_px=BBoxPx(100, 200 + i * 40, 420, 28),
                            enabled=True,
                            landmark="main",
                        )
                    )
                nodes.append(
                    RawAXNode(
                        window_id="win_news",
                        raw_role="cdp:button",
                        role="button",
                        label="公開 (Publish)",
                        automation_id="btn_pub",
                        bbox_px=BBoxPx(100, 450, 140, 32),
                        enabled=True,
                        landmark="main",
                    )
                )
                return nodes

        orch = SkyGravityOrchestrator(
            config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
            driver=_LandmarkMockDriver(),
            decider=OfflineHeuristicDecider(),
        )
        mcp = SkyGravityMCPServer(orch)

        # Without prefer_main, max_nodes=8 is consumed by the first 8 nav links
        res_plain = await mcp._handle_tool_call(
            {"name": "sky_observe", "arguments": {"max_nodes": 8, "include_delta": False}}
        )
        p_plain = res_plain["structuredContent"]
        self.assertTrue(all(n["label"].startswith("Nav Menu") for n in p_plain["nodes"]))

        # With prefer_main=True + compact=True, all 6 main-landmark nodes come first & payload shrinks sharply
        res_main = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"max_nodes": 8, "prefer_main": True, "compact": True, "include_delta": False},
            }
        )
        p_main = res_main["structuredContent"]
        labels = [n["label"] for n in p_main["nodes"]]
        for i in range(5):
            self.assertIn(f"Breaking AI Headline {i}", labels[:6])
        self.assertIn("公開 (Publish)", labels[:6])
        self.assertNotIn("dhash", p_main)
        self.assertNotIn("screen_size", p_main)
        self.assertTrue(all("norm_box" not in n for n in p_main["nodes"]))
        pub_node = next(n for n in p_main["nodes"] if n["label"] == "公開 (Publish)")
        self.assertEqual(pub_node.get("risk"), "confirm")
        self.assertTrue(str(pub_node.get("id", "")).startswith("e_"))

        # Compact JSON must be substantially smaller than full JSON for the same nodes
        res_full_main = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"max_nodes": 8, "prefer_main": True, "compact": False, "include_delta": False},
            }
        )
        full_len = len(json.dumps(res_full_main["structuredContent"], ensure_ascii=False))
        compact_len = len(json.dumps(p_main, ensure_ascii=False))
        self.assertLess(compact_len, full_len * 0.75)

    async def test_live_chrome_prefer_main_and_compact_all_tabs(self) -> None:
        from skygravity.providers.decider import OfflineHeuristicDecider

        if not find_chromium_executable():
            self.skipTest("No Chromium/Google Chrome executable available")

        nav_items = "".join(f'<a href="#nav{i}">TopNavItem{i}</a> ' for i in range(35))
        page_a = (
            f"<!doctype html><html><head><title>News Site A</title></head><body>"
            f"<header><nav>{nav_items}</nav></header>"
            f"<main><article>"
            f'<a href="#story-a">Main Story Alpha Headline</a>'
            f'<button id="btn-a" onclick="document.title=\'Clicked Alpha\'">Read Alpha</button>'
            f"</article></main></body></html>"
        ).encode("utf-8")
        page_b = (
            f"<!doctype html><html><head><title>News Site B</title></head><body>"
            f"<header><nav>{nav_items}</nav></header>"
            f"<main><article>"
            f'<a href="#story-b">Main Story Beta Headline</a>'
            f"</article></main></body></html>"
        ).encode("utf-8")

        class _NewsHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = page_b if self.path.startswith("/b") else page_a
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NewsHandler)
        port = srv.server_address[1]
        thr = threading.Thread(target=srv.serve_forever, daemon=True)
        thr.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)

        driver = CDPBrowserDriver(headless=True, width=1024, height=700, startup_timeout_s=15.0)
        try:
            ok, detail = await asyncio.to_thread(driver.start)
            self.assertTrue(ok, f"Chrome failed to start: {detail}")
            orch = SkyGravityOrchestrator(
                config=SkyGravityConfig(default_mode=ActionMode.BACKGROUND),
                driver=driver,
                decider=OfflineHeuristicDecider(),
            )
            mcp = SkyGravityMCPServer(orch)
            t_a = await orch.open_tab(f"http://127.0.0.1:{port}/a", wait_until="load")
            t_b = await orch.open_tab(f"http://127.0.0.1:{port}/b", wait_until="load")
            self.assertTrue(t_a["ok"] and t_b["ok"])

            # Observe all tabs with prefer_main=True, compact=True, max_nodes=8
            res_compact = await mcp._handle_tool_call(
                {
                    "name": "sky_observe",
                    "arguments": {
                        "all_tabs": True,
                        "max_nodes": 8,
                        "prefer_main": True,
                        "compact": True,
                        "include_delta": False,
                    },
                }
            )
            self.assertFalse(res_compact["isError"])
            pc = res_compact["structuredContent"]
            tab_a_entry = next(t for t in pc["tabs"] if t["tab_id"] == t_a["tab"]["tab_id"])
            tab_b_entry = next(t for t in pc["tabs"] if t["tab_id"] == t_b["tab"]["tab_id"])
            labels_a = [n["label"] for n in tab_a_entry["nodes"]]
            labels_b = [n["label"] for n in tab_b_entry["nodes"]]
            self.assertIn("Main Story Alpha Headline", labels_a)
            self.assertIn("Read Alpha", labels_a)
            self.assertIn("Main Story Beta Headline", labels_b)
            self.assertTrue(all("norm_box" not in n for n in tab_a_entry["nodes"]))

            # Node ID from compact output remains directly actionable via sky_act
            btn_a = next(n for n in tab_a_entry["nodes"] if n["label"] == "Read Alpha")
            act_res = await mcp._handle_tool_call(
                {
                    "name": "sky_act",
                    "arguments": {
                        "lines": [f"click #{btn_a['id']}"],
                        "tab_id": t_a["tab"]["tab_id"],
                        "scene_revision": tab_a_entry["scene_revision"],
                    },
                }
            )
            self.assertFalse(act_res["isError"], act_res)
            obs_after, _ = await orch.observe(tab_id=t_a["tab"]["tab_id"], include_frame=False)
            self.assertEqual(obs_after.window_title, "Clicked Alpha")
        finally:
            await asyncio.to_thread(driver.close)


if __name__ == "__main__":
    unittest.main()

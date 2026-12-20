"""Regression tests for disposable MCP workers."""

import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from skygravity.core.contracts import BrowserTab, TabLease
from skygravity.drivers.cdp_bridge import CDPBrowserBridge
from skygravity.drivers.mock import MockOSDriver
from skygravity.runtime.feed import Feed
from skygravity.runtime.orchestrator import SkyGravityOrchestrator
from skygravity.runtime.tab_manager import _OrchestratorTabMixin
from skygravity.runtime.tab_workers import TabWorkers


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.job = {"url": "https://example.org/"}
        self.cdp = SimpleNamespace(
            wait_for_load=lambda *a, **kw: (True, ""),
            create_ephemeral_context=Mock(return_value="temporary-context"),
            dispose_ephemeral_context=Mock(),
        )
        self.orch = SimpleNamespace(
            state="idle",
            driver=SimpleNamespace(headless=True, _explicit_endpoint=False, max_tabs=10,
                                   cdp=self.cdp),
            _get_cdp_async=AsyncMock(return_value=self.cdp),
            acquire_tab_lease=AsyncMock(return_value={"ok": True, "tab_id": "temporary"}),
            release_tab_lease=AsyncMock(return_value={"ok": True, "released": True}),
            _forget_disposed_worker_tab=Mock(),
            observe=AsyncMock(return_value=(SimpleNamespace(nodes=[{"label": "Ready"}]), None)),
        )
        async def fixed(tab_id, **kwargs):
            obs, _ = await self.orch.observe(tab_id=tab_id)
            obs.page_url = "https://example.org/final?session=synthetic"
            return obs

        self.orch.observe_fixed_url = AsyncMock(side_effect=fixed)
        self.pool = TabWorkers(self.orch)

    async def test_read_without_planner(self):
        with patch("skygravity.runtime.tab_workers.create_planner") as factory:
            result = await self.pool.run({"jobs": [self.job]})
            factory.assert_not_called()
        self.assertEqual(result["results"][0]["text"], ["Ready"])
        self.assertTrue(result["ok"])
        self.orch.release_tab_lease.assert_awaited_once()
        self.assertEqual(self.orch.acquire_tab_lease.await_args.kwargs["browser_context_id"], "temporary-context")
        self.cdp.dispose_ephemeral_context.assert_called_once_with("temporary-context")
        self.orch._forget_disposed_worker_tab.assert_called_once_with("temporary")

    async def test_desktop_batch_and_feed_use_isolated_fallback(self):
        browser = self.orch.driver
        for platform in ("windows", "macos", "linux"):
            with self.subTest(platform=platform), patch.dict("os.environ", {"SKYGRAVITY_CDP_URL": ""}):
                self.orch.driver = SimpleNamespace(platform_name=platform, _cdp=object())
                self.orch._fallback_browser = browser
                result = await self.pool.run({"jobs": [self.job]})
                self.assertEqual(result, {"ok": True, "results": [{"text": ["Ready"]}]})
                feed = await Feed(self.pool).run({"urls": [self.job["url"]], "target": 5})
                self.assertTrue(feed["ok"])
                self.assertEqual(feed["items"], ["Ready"])
        self.assertEqual(self.cdp.dispose_ephemeral_context.call_count, 6)
        self.assertTrue(all(
            call.kwargs["expected_cdp"] is self.cdp
            for call in self.orch.acquire_tab_lease.await_args_list
        ))

    async def test_desktop_explicit_endpoint_blocks_without_attempting_startup(self):
        self.orch._fallback_browser = self.orch.driver
        self.orch.driver = SimpleNamespace(platform_name="windows", _cdp=object())
        with patch.dict("os.environ", {"SKYGRAVITY_CDP_URL": "http://127.0.0.1:9123"}):
            with self.assertRaisesRegex(ValueError, "without an external CDP endpoint"):
                await self.pool.run({"jobs": [self.job]})
        self.orch._get_cdp_async.assert_not_awaited()
        self.orch.acquire_tab_lease.assert_not_awaited()

    async def test_desktop_implicit_listener_never_used(self):
        self.orch._fallback_browser = self.orch.driver
        desktop_cdp = Mock()
        self.orch.driver = SimpleNamespace(platform_name="windows", _cdp=desktop_cdp)
        self.orch._get_cdp_async.return_value = desktop_cdp
        with patch.dict("os.environ", {"SKYGRAVITY_CDP_URL": ""}):
            with self.assertRaisesRegex(ValueError, "requires managed headless Chromium"):
                await self.pool.run({"jobs": [self.job]})
        self.cdp.create_ephemeral_context.assert_not_called()
        desktop_cdp.create_ephemeral_context.assert_not_called()
        self.orch.acquire_tab_lease.assert_not_awaited()

    async def test_desktop_bridge_switch_during_batch_is_rejected(self):
        self.orch._fallback_browser = self.orch.driver
        desktop_cdp = Mock()
        self.orch.driver = SimpleNamespace(platform_name="linux", _cdp=desktop_cdp)
        self.orch._get_cdp_async.side_effect = [self.cdp, desktop_cdp]
        with patch.dict("os.environ", {"SKYGRAVITY_CDP_URL": ""}):
            result = await self.pool.run({"jobs": [self.job]})
        self.assertFalse(result["ok"])
        self.assertIn("requires managed headless Chromium", result["results"][0]["error"])
        desktop_cdp.create_ephemeral_context.assert_not_called()
        self.orch.acquire_tab_lease.assert_not_awaited()

    async def test_active_bridge_is_rechecked_before_opening_worker_tab(self):
        replacement = SimpleNamespace(new_tab=Mock())
        orch = SimpleNamespace(
            driver=SimpleNamespace(platform_name="macos"),
            safety_gate=SimpleNamespace(evaluate=AsyncMock(return_value=SimpleNamespace(allowed=True))),
            decider=None,
            _get_cdp_async=AsyncMock(return_value=replacement),
        )
        result = await _OrchestratorTabMixin.open_tab(
            orch, self.job["url"], browser_context_id="temporary-context", expected_cdp=self.cdp,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "Managed browser changed")
        self.assertIsNone(result["tab"])
        replacement.new_tab.assert_not_called()

    async def test_response_modes(self):
        with self.assertRaises(ValueError):
            await self.pool.run({"jobs": [self.job], "mode": "unknown"})
        self.orch.acquire_tab_lease.assert_not_awaited()
        lite = await self.pool.run({"jobs": [self.job]})
        self.assertEqual(lite, {"ok": True, "results": [{"text": ["Ready"]}]})
        full = await self.pool.run({"jobs": [self.job], "mode": "full"})
        self.assertTrue(full["results"][0]["closed"])
        self.assertIn("elapsed_ms", full["results"][0])
        self.assertEqual(full["results"][0]["source_url"], "https://example.org/final")
        output = {"text": ["Ready"], "summary": "done", "truncated": True}
        with patch.object(self.pool, "_work", AsyncMock(return_value=output)):
            result = await self.pool.run({"jobs": [dict(self.job, until="Ready")], "mode": "lite"})
        self.assertEqual(result["results"], [output])

    async def test_validate_all_before_opening(self):
        with self.assertRaises(ValueError):
            await self.pool.run({"jobs": [self.job, dict(self.job, lines=["close_tab"])]})
        self.orch.acquire_tab_lease.assert_not_awaited()

    async def test_cancellation_during_open(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def opening(*args, **kwargs):
            started.set()
            await finish.wait()
            return {"ok": True, "tab_id": "temporary"}

        self.orch.acquire_tab_lease.side_effect = opening
        batch = asyncio.create_task(self.pool.run({"jobs": [self.job]}))
        await asyncio.wait_for(started.wait(), 2)
        batch.cancel()
        finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await batch
        self.orch.release_tab_lease.assert_awaited_once()
        self.orch.observe.assert_not_awaited()
        self.cdp.dispose_ephemeral_context.assert_called_once_with("temporary-context")

    async def test_failed_cleanup_reports_tab(self):
        self.cdp.dispose_ephemeral_context.side_effect = RuntimeError("disposal failed")
        result = await self.pool.run({"jobs": [self.job]})
        self.assertFalse(result["ok"])
        self.assertEqual(result["results"][0]["cleanup_tab_id"], "temporary")

    async def test_timeout_releases_tab(self):
        async def stalled(**kwargs):
            await asyncio.Event().wait()

        self.orch.observe.side_effect = stalled
        result = await self.pool.run({"jobs": [self.job], "timeout_s": 1})
        self.assertEqual(result["results"][0]["error"], "timeout")
        self.assertTrue(result["results"][0]["closed"])
        self.orch.release_tab_lease.assert_awaited_once()


    async def test_bulk_jobs_get_distinct_contexts(self):
        self.cdp.create_ephemeral_context.side_effect = ["a", "b"]
        result = await self.pool.run({"jobs": [self.job, self.job]})
        self.assertTrue(result["ok"])
        self.assertEqual({c.kwargs["browser_context_id"] for c in self.orch.acquire_tab_lease.await_args_list}, {"a", "b"})
        self.assertEqual({c.args[0] for c in self.cdp.dispose_ephemeral_context.call_args_list}, {"a", "b"})

    async def test_dispose_even_if_target_open_fails(self):
        self.orch.acquire_tab_lease.return_value = {"ok": False, "error": "target unavailable"}
        result = await self.pool.run({"jobs": [self.job]})
        self.assertFalse(result["ok"])
        self.cdp.dispose_ephemeral_context.assert_called_once_with("temporary-context")
        self.orch.observe.assert_not_awaited()

    async def test_no_tab_when_isolation_fails(self):
        self.cdp.create_ephemeral_context.side_effect = RuntimeError("context unavailable")
        result = await self.pool.run({"jobs": [self.job]})
        self.assertFalse(result["ok"])
        self.orch.acquire_tab_lease.assert_not_awaited()

    async def test_cancel_during_context_creation(self):
        loop = asyncio.get_running_loop()
        started, finish = asyncio.Event(), threading.Event()

        def create():
            loop.call_soon_threadsafe(started.set)
            if not finish.wait(2):
                raise RuntimeError("test context creation was not released")
            return "temporary-context"

        self.cdp.create_ephemeral_context.side_effect = create
        batch = asyncio.create_task(self.pool.run({"jobs": [self.job]}))
        try:
            await asyncio.wait_for(started.wait(), 2)
            batch.cancel()
        finally:
            finish.set()
        with self.assertRaises(asyncio.CancelledError):
            await batch
        self.orch.acquire_tab_lease.assert_not_awaited()
        self.cdp.dispose_ephemeral_context.assert_called_once_with("temporary-context")


class ContextDriverTests(unittest.TestCase):
    def test_browser_context_protocol_and_no_legacy_fallback(self):
        cdp = CDPBrowserBridge()
        with patch.object(cdp, "_get_browser_ws_url", return_value="ws://127.0.0.1/devtools/browser/test"), \
                patch.object(cdp, "_call_cdp", side_effect=[
                    {"browserContextId": "context-1"}, {"targetId": "target-1"}, RuntimeError("target failed"), {}
                ]) as calls, patch.object(cdp, "_http_request") as legacy:
            context = cdp.create_ephemeral_context()
            self.assertEqual(cdp._create_target_raw("https://example.org", background=True, browser_context_id=context)[0],
                             "target-1")
            self.assertEqual(cdp._create_target_raw("https://example.org", background=True, browser_context_id=context)[0], "")
            cdp.dispose_ephemeral_context(context)
            legacy.assert_not_called()
        self.assertEqual([c.args[1] for c in calls.call_args_list],
                         ["Target.createBrowserContext", "Target.createTarget", "Target.createTarget", "Target.disposeBrowserContext"])
        self.assertEqual(calls.call_args_list[1].args[2]["browserContextId"], "context-1")


    def test_fixed_dom_keeps_labels_and_uses_one_evaluation(self):
        ws = "ws://127.0.0.1/devtools/page/test"
        target = BrowserTab(tab_id="test", url="https://example.org/final", title="Example", ws_url=ws)
        page = {"title": "Example", "url": target.url, "nodes": [
            {"label": "Alpha", "raw_role": "link", "rect": [2, 3, 100, 22]},
            {"label": "Beta", "raw_role": "static", "rect": [5, 50, 100, 22]},
        ]}
        cdp = CDPBrowserBridge()
        with patch.object(cdp, "_eval_js", return_value=page) as js, patch.object(cdp, "probe") as probe:
            raw = cdp.read_dom_nodes(tab_id="test", resolved_tab=target, ready_timeout_s=1)
        self.assertEqual([n.label for n in raw], ["Alpha", "Beta"])
        self.assertEqual(js.call_count, 1)
        probe.assert_not_called()

    def test_scope_is_recomputed_after_redirect(self):
        ws = "ws://127.0.0.1/devtools/page/test"
        target = BrowserTab(tab_id="test", url="https://example.org/start", title="Example", ws_url=ws)
        final = "https://example.org/final"
        cdp = CDPBrowserBridge()
        cdp.set_scope_resolver(lambda url: ("#final" if url == final else "#start", []))
        page_info = {}
        with patch.object(cdp, "_eval_js", side_effect=[
            {"scope_changed": True, "url": final}, {"title": "New", "url": final, "nodes": []}
        ]) as evaluate:
            raw = cdp.read_dom_nodes(tab_id="test", resolved_tab=target, ready_timeout_s=1, page_info=page_info)
        self.assertEqual(raw, [])
        self.assertEqual(page_info["url"], final)
        self.assertIn('#start', evaluate.call_args_list[0].args[1])
        self.assertIn('#final', evaluate.call_args_list[1].args[1])


class FixedObservationTests(unittest.IsolatedAsyncioTestCase):
    async def test_dom_only_empty_result_does_not_capture_and_needs_a_lease(self):
        url = "https://example.org/empty"
        tab = BrowserTab(tab_id="worker", url=url, title="Empty", ws_url="ws://127.0.0.1/devtools/page/worker")
        bridge = CDPBrowserBridge(ws_eval=lambda *args: {"nodes": [], "url": url, "title": "Empty"})
        orch = SkyGravityOrchestrator(driver=MockOSDriver())
        self.addCleanup(orch.close)
        with patch.object(bridge, "resolve_tab", return_value=tab) as resolve, patch.object(
                bridge, "capture_tab_screenshot"
        ) as capture:
            with self.assertRaisesRegex(RuntimeError, "matching worker tab lease"):
                await orch.observe_fixed_url("worker", owner_id="owner", cdp=bridge)
            now = time.time()
            orch._tab_leases["worker"] = TabLease(
                lease_id="fake", tab_id="worker", owner_id="owner", ephemeral=True,
                acquired_at=now, expires_at=now + 60,
            )
            obs = await orch.observe_fixed_url("worker", owner_id="owner", cdp=bridge)
            self.assertEqual(obs.nodes, [])
            self.assertEqual(obs.page_url, url)
            resolve.assert_called_once_with("worker")
            capture.assert_not_called()

"""Short feed request owns a private source, never a shared cursor tab."""
import asyncio
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from skygravity.drivers.cdp_bridge import CDPBrowserBridge
from skygravity.core.contracts import BrowserTab
from skygravity.runtime.feed import Feed
from skygravity.runtime.tab_workers import TabWorkers


class WatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.url = "https://example.org/synthetic"
        cdp = self.cdp = SimpleNamespace(
            create_ephemeral_context=Mock(side_effect=["one", "two", "three"]),
            dispose_ephemeral_context=Mock(),
            refresh_fixed_source=Mock(return_value=True),
        )
        self.owners = {}

        async def acquire(owner, **kwargs):
            tab_id = kwargs["browser_context_id"]
            self.owners[tab_id] = SimpleNamespace(owner_id=owner)
            return {"ok": True, "tab_id": tab_id}

        async def release(tab_id, **kwargs):
            self.owners.pop(tab_id)
            return {"ok": True}

        def observe(text):
            return SimpleNamespace(
                page_url=self.url, nodes=[{"label": text}, {"label": "constant"}]
            )

        self.orch = SimpleNamespace(
            state="idle",
            driver=SimpleNamespace(headless=True, _explicit_endpoint=False, max_tabs=10),
            _get_cdp_async=AsyncMock(return_value=cdp),
            acquire_tab_lease=AsyncMock(side_effect=acquire),
            release_tab_lease=AsyncMock(side_effect=release),
            _get_active_lease=lambda tab_id: self.owners.get(tab_id),
            _forget_disposed_worker_tab=Mock(),
            observe_fixed_url=AsyncMock(side_effect=[observe("first"), observe("second"), observe("new-request")]),
        )
        self.pool = TabWorkers(self.orch)
        self.feed = Feed(self.pool)

    async def test_fresh_delta_single_tab_and_no_cross_request_reuse(self):
        emit = AsyncMock()
        first = await self.feed.run({"urls": [self.url], "polls": 2, "interval_s": 1}, emit)
        self.assertTrue(first["ok"])
        self.assertEqual(first["items"], ["second", "constant"])
        self.assertEqual(emit.await_args.args[2]["items"], ["first", "constant"])
        self.assertEqual(self.cdp.create_ephemeral_context.call_count, 1)
        self.cdp.dispose_ephemeral_context.assert_called_once_with("one")
        self.assertEqual(self.cdp.refresh_fixed_source.call_args.args[:2], ("one", self.url))
        nf = await self.feed.run({"urls": [self.url]})
        self.assertEqual(nf["items"], ["new-request", "constant"])
        self.assertEqual(self.cdp.create_ephemeral_context.call_count, 2)

    async def test_desktop_fallback_watch_reuses_only_its_worker(self):
        self.orch._fallback_browser = SimpleNamespace(
            headless=True, _explicit_endpoint=False, max_tabs=10, cdp=self.cdp
        )
        self.orch.driver = SimpleNamespace(platform_name="linux", _cdp=object())
        with patch.dict("os.environ", {"SKYGRAVITY_CDP_URL": ""}):
            result = await self.feed.run({"urls": [self.url], "polls": 2, "interval_s": 1}, AsyncMock())
        self.assertTrue(result["ok"])
        self.assertEqual(result["items"], ["second", "constant"])
        self.cdp.create_ephemeral_context.assert_called_once()
        self.cdp.dispose_ephemeral_context.assert_called_once_with("one")

    async def test_uncertain_refresh_closes_then_creates_a_new_tab(self):
        self.cdp.refresh_fixed_source.return_value = False
        res = await self.feed.run({"urls": [self.url], "polls": 2, "interval_s": 1}, AsyncMock())
        self.assertTrue(res["ok"])
        self.assertEqual(res["items"], ["second", "constant"])
        self.assertEqual([c.args[0] for c in self.cdp.dispose_ephemeral_context.call_args_list], ["one", "two"])
        self.assertEqual([c.args[0] for c in self.orch.observe_fixed_url.await_args_list], ["one", "two"])

    async def test_cancellation_during_interval_disposes(self):
        ready = asyncio.Event()

        async def emit(*args):
            ready.set()

        task = asyncio.create_task(self.feed.run({"urls": [self.url], "polls": 2, "interval_s": 5}, emit))
        await asyncio.wait_for(ready.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.cdp.dispose_ephemeral_context.assert_called_once_with("one")
        self.assertFalse(self.pool.watch_lock.locked())
        self.assertFalse(self.owners)

    async def test_disposal_failure_is_not_success(self):
        self.cdp.dispose_ephemeral_context.side_effect = RuntimeError("fake disposal failed")
        result = await self.feed.run({"urls": [self.url], "polls": 2, "interval_s": 1}, AsyncMock())
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "failed")
        self.assertTrue(self.cdp.dispose_ephemeral_context.called)

    async def test_tight_tab_limit_uses_existing_path_with_same_result(self):
        self.orch.driver.max_tabs = 3
        emit = AsyncMock()
        result = await self.feed.run({"urls": [self.url], "polls": 2, "interval_s": 1}, emit)
        self.assertTrue(result["ok"])
        self.assertEqual(result["items"], ["second", "constant"])
        self.assertEqual(emit.await_args.args[2]["items"], ["first", "constant"])
        self.assertEqual(self.cdp.create_ephemeral_context.call_count, 2)
        self.assertEqual(self.cdp.dispose_ephemeral_context.call_count, 2)
        self.cdp.refresh_fixed_source.assert_not_called()

    async def test_watch_budget_respects_other_work(self):
        jobs = [{"url": self.url}]
        async with self.pool.watch_scope(jobs, 2, 1) as active:
            self.assertIsNot(active, self.pool)
            async with self.pool.watch_scope(jobs, 2, 1) as other:
                self.assertIs(other, self.pool)
        async with self.pool.watch_scope(jobs, 3, 6) as too_long:
            self.assertIs(too_long, self.pool)


class RefreshTests(unittest.TestCase):
    def test_accepts_only_fresh_committed_main_loader(self):
        bridge = CDPBrowserBridge()
        url = "https://example.org/synthetic"
        tab = BrowserTab(tab_id="one", url=url, ws_url="ws://127.0.0.1/devtools/page/one")
        with patch.object(bridge, "resolve_tab", return_value=tab), patch.object(
                bridge, "_call_cdp", side_effect=[
                    {}, {}, {"loaderId": "new"}, {"frameTree": {"frame": {"loaderId": "old"}}},
                    {"frameTree": {"frame": {"loaderId": "new"}}}
                ]) as cdp:
            self.assertTrue(bridge.refresh_fixed_source("one", url, threading.Event()))
        self.assertEqual([c.args[1] for c in cdp.call_args_list], [
            "Network.setCacheDisabled", "Network.setBypassServiceWorker", "Page.navigate",
            "Page.getFrameTree", "Page.getFrameTree",
        ])

"""Regression tests for disposable MCP workers."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skygravity.runtime.tab_workers import TabWorkers


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.job = {"url": "https://example.org/"}
        self.orch = SimpleNamespace(
            state="idle",
            driver=SimpleNamespace(headless=True, _explicit_endpoint=False, max_tabs=10,
                                   cdp=SimpleNamespace(wait_for_load=lambda *a, **kw: (True, ""))),
            acquire_tab_lease=AsyncMock(return_value={"ok": True, "tab_id": "temporary"}),
            release_tab_lease=AsyncMock(return_value={"closed_tab": True}),
            observe=AsyncMock(return_value=(SimpleNamespace(nodes=[{"label": "Ready"}]), None)),
        )
        self.pool = TabWorkers(self.orch)

    async def test_read_without_planner(self):
        with patch("skygravity.runtime.tab_workers.create_planner") as factory:
            result = await self.pool.run({"jobs": [self.job]})
            factory.assert_not_called()
        self.assertEqual(result["results"][0]["text"], ["Ready"])
        self.assertTrue(result["ok"])
        self.orch.release_tab_lease.assert_awaited_once()

    async def test_response_modes(self):
        with self.assertRaises(ValueError):
            await self.pool.run({"jobs": [self.job], "mode": "unknown"})
        self.orch.acquire_tab_lease.assert_not_awaited()
        lite = await self.pool.run({"jobs": [self.job]})
        self.assertEqual(lite, {"ok": True, "results": [{"text": ["Ready"]}]})
        full = await self.pool.run({"jobs": [self.job], "mode": "full"})
        self.assertTrue(full["results"][0]["closed"])
        self.assertIn("elapsed_ms", full["results"][0])
        output = {"text": ["Ready"], "summary": "done", "truncated": True}
        with patch.object(self.pool, "_work", AsyncMock(return_value=output)):
            result = await self.pool.run({"jobs": [self.job], "mode": "lite"})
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

    async def test_failed_cleanup_reports_tab(self):
        self.orch.release_tab_lease.return_value = {"closed_tab": False}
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

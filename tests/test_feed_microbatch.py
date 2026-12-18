import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skygravity.runtime.feed import Feed


class MicroTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.urls = ["https://example.org/a", "https://example.org/b"]
        self.args = dict(urls=self.urls, policy={"dispatch": "microbatch", "window_ms": 500},
                         criterion="match", min_score=.5, audit=True)
        self.pages = [["A", "B"], ["B", "C"]]
        self.wait = None

        async def read(args):
            i = self.urls.index(args["jobs"][0]["url"])
            if i and self.wait:
                await self.wait.wait()
            return {"ok": True, "results": [{"text": self.pages[i]}]}

        self.feed = Feed(SimpleNamespace(run=read, orch=SimpleNamespace(config=None)))
        self.calls = []
        self.sent = asyncio.Event()

        async def evaluate(config, groups, criterion):
            self.calls.append(groups[0])
            self.sent.set()
            return {x: 1 for x in groups[0]}, {"usage": {"total_tokens": 7}}
        mock = patch("skygravity.runtime.feed.rank", side_effect=evaluate)
        mock.start()
        self.addCleanup(mock.stop)

    async def test_last_source_flush_and_cache(self):
        a = await asyncio.wait_for(self.feed.run(self.args), .35)
        self.assertEqual(self.calls, [["A", "B", "C"]])
        b = await self.feed.run(dict(self.args, cursor=a["cursor"]))
        self.assertTrue(b["same"])
        self.assertEqual(len(self.calls), 1)

    async def test_deadline_before_second_page(self):
        self.wait = self.sent
        self.args["policy"]["window_ms"] = 5
        a = await asyncio.wait_for(self.feed.run(self.args), 1)
        self.assertEqual(self.calls, [["A", "B"], ["C"]])
        self.assertEqual(a["usage"]["total_tokens"], 14)
        self.assertEqual(a["audit"]["decision_calls"], 2)

    async def test_size(self):
        self.pages = [[str(i) for i in range(17)], ["X"]]
        await self.feed.run(self.args)
        self.assertEqual(list(map(len, self.calls)), [16, 2])

    async def test_cancel(self):
        self.wait = asyncio.Event()
        self.args["policy"]["window_ms"] = 2
        stopped = asyncio.Event()

        async def blocking(*args):
            self.sent.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        with patch("skygravity.runtime.feed.rank", side_effect=blocking):
            task = asyncio.create_task(self.feed.run(self.args))
            await asyncio.wait_for(self.sent.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(stopped.is_set())

    async def test_window_bounds(self):
        for value in [True, 0, 501]:
            self.args["policy"]["window_ms"] = value
            with self.assertRaises(ValueError):
                await self.feed.run(self.args)


    async def test_auto_fast_and_cached(self):
        self.args["policy"] = {"dispatch": "auto"}
        a = await self.feed.run(self.args)
        self.assertEqual(a["audit"]["dispatch"], "batch")
        self.assertEqual(len(self.calls), 1)
        b = await self.feed.run(dict(self.args, cursor=a["cursor"]))
        self.assertEqual(b["audit"]["dispatch"], "skipped")

    async def test_auto_slow(self):
        self.wait = self.sent
        self.args["policy"] = {"dispatch": "auto", "window_ms": 5}
        a = await asyncio.wait_for(self.feed.run(self.args), 1)
        self.assertEqual(a["audit"]["dispatch"], "microbatch")
        self.assertEqual(len(self.calls), 2)

    async def test_auto_first(self):
        self.args["policy"] = {"dispatch": "auto", "stop": "first"}
        a = await self.feed.run(dict(self.args, limit=1))
        self.assertEqual(a["audit"]["dispatch"], "agents")
        self.assertEqual(a["pages"], 1)

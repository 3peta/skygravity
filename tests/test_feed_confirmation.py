import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skygravity.runtime.feed import Feed


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.opts = dict(urls=["https://example.org/a", "https://example.org/b"],
                         target=4, policy={}, criterion="match", min_score=.5)
        self.pages = [["A", "B"], ["B", "C"]]

        async def read(args):
            return {"ok": True, "results": [{"text": self.pages[self.opts["urls"].index(j["url"])]}
                                             for j in args["jobs"]]}
        self.workers = SimpleNamespace(run=AsyncMock(side_effect=read), orch=SimpleNamespace(config=None))
        self.feed = Feed(self.workers)

    async def test_parallel_single_evaluation_and_choice(self):
        started = asyncio.Event()
        sent = []

        async def evaluate(config, groups, criterion):
            sent.extend(groups[0])
            if len(sent) == 3:
                started.set()
            await asyncio.wait_for(started.wait(), 1)
            return {x: .1 if x == "B" else .9 for x in groups[0]}, {"usage": {"total_tokens": 10}}

        with patch("skygravity.runtime.feed.rank", side_effect=evaluate) as model:
            r = await self.feed.run(self.opts)
            self.assertEqual(r["items"], ["A", "C"])
            self.assertEqual(r["status"], "needs_confirmation")
            self.assertCountEqual(sent, ["A", "B", "C"])
            self.assertEqual(r["usage"]["total_tokens"], 20)
            self.assertEqual(r["options"][0]["count"], 3)
            for choice, n in [("keep", 2), ("lower_score", 3)]:
                picked = await self.feed.run(dict(self.opts, cursor=r["cursor"], choice=choice))
                self.assertEqual(picked["status"], "completed")
                self.assertEqual(len(picked["items"]), n)
            self.assertEqual(model.await_count, 2)
            self.assertEqual(self.workers.run.await_count, 2)
            with self.assertRaises(ValueError):
                await self.feed.run(dict(self.opts, cursor=r["cursor"], choice="similar"))

    async def test_count_cap_and_failure(self):
        args = dict(urls=self.opts["urls"], limit=10)
        self.assertEqual((await self.feed.run(args))["status"], "completed")
        self.workers.run.side_effect = None
        self.workers.run.return_value = {"ok": False, "error": "timeout"}
        self.assertEqual((await self.feed.run(args))["status"], "failed")

    async def test_possible_counts_and_stop(self):
        self.pages = [["新たな安保3文書 政府が閣議決定"], ["政府 新たな安保3文書を閣議決定"]]
        args = dict(urls=self.opts["urls"], policy={"near_titles": True}, target=2)
        emit = AsyncMock()
        a = await self.feed.run(dict(args, polls=3), emit)
        emit.assert_not_called()
        self.assertIn("それらも含めて2件", a["question"])
        b = await self.feed.run(dict(args, choice="similar", cursor=a["cursor"]))
        self.assertEqual(len(b["items"]), 2)
        c = await self.feed.run(dict(args, target=10))
        self.assertNotIn("それらも含めて10件", c["question"])
        self.assertEqual(c["options"][0]["count"], 2)
        self.feed.cache.clear()
        with self.assertRaises(ValueError):
            await self.feed.run(dict(args, choice="similar", cursor=a["cursor"]))
        self.assertEqual(self.workers.run.await_count, 4)

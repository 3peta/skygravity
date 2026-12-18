import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skygravity.runtime.feed import Feed, delta


class FeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.workers = SimpleNamespace(orch=SimpleNamespace(config=None), run=AsyncMock())
        self.feed = Feed(self.workers)
        self.args = {"urls": ["https://example.org", "https://example.com"]}
        self.groups(["A", "B"], ["B", "C"])

    def groups(self, *groups):
        self.workers.run.return_value = {"ok": True, "results": [{"text": g} for g in groups]}

    async def test_no_implicit_ten(self):
        self.groups(list(map(str, range(15))), ["1"])
        result = await self.feed.run(self.args)
        self.assertEqual(len(result["items"]), 15)
        self.groups([], [])
        self.assertEqual((await self.feed.run(self.args))["items"], [])

    async def test_change_and_reset(self):
        a = await self.feed.run(self.args)
        self.groups(["C", "D"], ["A"])
        b = await self.feed.run(dict(self.args, cursor=a["cursor"]))
        self.assertEqual(b["order"], [2, "D", 0])
        c = await self.feed.run(dict(self.args, cursor=b["cursor"], limit=2))
        self.assertEqual(c["items"], ["C", "D"])
        self.assertEqual(delta(["A"], []), {"order": []})
        self.feed.cache.clear()
        self.assertIn("items", await self.feed.run(dict(self.args, cursor=b["cursor"])))

    async def test_rank_and_reuse(self):
        options = dict(self.args, criterion="important", min_score=.6, audit=True, limit=10)
        with patch("skygravity.runtime.feed.rank", AsyncMock(return_value=(
                {"A": .1, "B": .7, "C": .4}, {"model": "test", "usage": {"total_tokens": 3}}))) as rank:
            a = await self.feed.run(options)
            self.assertEqual(a["items"], ["B"])
            self.assertEqual(a["audit"]["below_score"], 2)
            b = await self.feed.run(dict(options, cursor=a["cursor"]))
            self.assertTrue(b["same"])
            self.assertNotIn("usage", b)
            rank.assert_awaited_once()
            self.assertEqual(self.workers.run.await_count, 2)

    async def test_fallback(self):
        with patch("skygravity.runtime.feed.rank", AsyncMock(return_value=({}, {"fallback": "rules"}))):
            a = await self.feed.run(dict(self.args, criterion="important", min_score=.5))
            self.assertFalse(a["ok"])

    async def test_invalid(self):
        for kwargs in (dict(quotas=[2]), dict(limit=True), dict(min_score=.7), dict(polls=2)):
            with self.assertRaises(ValueError):
                await self.feed.run(dict(self.args, **kwargs))
        self.workers.run.assert_not_awaited()

    async def test_quota(self):
        a = await self.feed.run(dict(self.args, quotas=[1, 1], audit=True))
        self.assertEqual(a["items"], ["A", "B"])
        self.assertEqual(a["audit"]["quota_excluded"], 1)

    async def test_notifications(self):
        async def emit(i, total, packet):
            self.assertEqual(packet["items"], ["A", "B", "C"])
            self.groups(["C"], ["D"])
        with patch("skygravity.runtime.feed.asyncio.sleep", AsyncMock()):
            result = await self.feed.run(dict(self.args, polls=2), emit)
        self.assertEqual(result["items"], ["C", "D"])

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from skygravity.runtime.feed import Feed


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pages = {"https://example.org/a": ["A", "B"], "https://example.org/b": ["C", "D"]}
        self.opts = {"urls": list(self.pages), "policy": {}, "audit": True}

        async def read(args):
            return {"ok": True, "results": [{"text": self.pages[j["url"]]} for j in args["jobs"]]}

        self.workers = SimpleNamespace(run=AsyncMock(side_effect=read), orch=SimpleNamespace(config=None))
        self.feed = Feed(self.workers)

    async def test_stop_and_expand(self):
        a = await self.feed.run(dict(self.opts, policy={"stop": "first"}, limit=2))
        self.assertEqual((a["pages"], a["stop"]), (1, "target"))
        b = await self.feed.run(dict(self.opts, policy={"stop": "first", "reject_any": ["B"]}, limit=2))
        self.assertEqual((b["pages"], b["items"]), (2, ["A", "C"]))
        c = await self.feed.run(dict(self.opts, policy={"stop": "first", "require_any": ["Z"]}, limit=2))
        self.assertEqual((c["pages"], c["stop"], c["items"]), (2, "exhausted", []))

    async def test_sort_and_partial(self):
        self.pages[self.opts["urls"][0]] = ["A 3,000円", "B ¥500"]
        self.pages[self.opts["urls"][1]] = ["C 350円", "D 価格未定"]
        a = await self.feed.run(dict(self.opts, policy={"sort": "yen"}, limit=1))
        self.assertEqual((a["items"], a["stop"]), (["C 350円"], "partial"))

    async def test_change_only(self):
        args = dict(self.opts, policy={"accept_any": ["A"], "reject_any": ["B"]},
                    criterion="match", min_score=.5)
        async def evaluate(config, groups, criterion):
            return {x: .8 for x in groups[0]}, {"usage": {"total_tokens": len(groups[0])}}
        with patch("skygravity.runtime.feed.rank", AsyncMock(side_effect=evaluate)) as model:
            a = await self.feed.run(args)
            self.assertEqual(a["usage"]["total_tokens"], 2)
            b = await self.feed.run(dict(args, cursor=a["cursor"]))
            self.assertTrue(b["same"])
            self.assertNotIn("usage", b)
            self.pages[self.opts["urls"][1]][0] = "E"
            c = await self.feed.run(dict(args, cursor=b["cursor"]))
            self.assertEqual(c["order"], [0, "E", 2])
            self.assertEqual(c["usage"]["total_tokens"], 1)
            self.assertEqual(model.await_count, 2)

    async def test_near_titles(self):
        self.pages[self.opts["urls"][0]] = ["新たな安保3文書 政府が閣議決定 12/18(金) 16:52",
                                           "政府 新たな安保3文書を閣議決定 12/18(金) 16:32"]
        a = await self.feed.run(dict(self.opts, policy={"near_titles": True}))
        self.assertEqual(a["audit"]["near"], 1)

    async def test_validate(self):
        for policy in ({"stop": "first", "sort": "yen"}, {"accept_any": ["A"]}, {"reject_any": []}):
            with self.assertRaises(ValueError):
                await self.feed.run(dict(self.opts, policy=policy, limit=2))
        self.workers.run.assert_not_called()

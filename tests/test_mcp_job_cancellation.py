"""Verify one client cancellation cannot interrupt a different request."""
import asyncio
import json
import unittest
from types import SimpleNamespace

from skygravity.runtime.mcp_server import SkyGravityMCPServer


class JobCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_notification_stops_only_its_request_and_waits_for_job_finalizer(self):
        cleanup = asyncio.Event()
        finish_other = asyncio.Event()
        received = asyncio.Event()
        started = []
        responses = []
        server = SkyGravityMCPServer(SimpleNamespace())

        async def run(args):
            label = args["label"]
            started.append(label)
            if len(started) == 2:
                received.set()
            if label == "one":
                try:
                    await asyncio.Event().wait()
                finally:
                    cleanup.set()
            await finish_other.wait()
            return {"ok": True, "label": label}

        server.workers.run = run
        reader = asyncio.StreamReader()
        writer = SimpleNamespace(write=lambda data: responses.append(json.loads(data)))
        serve = asyncio.create_task(server.serve_streams(reader, writer))

        def send(msg):
            reader.feed_data((json.dumps({"jsonrpc": "2.0", **msg}) + "\n").encode())

        try:
            for index, label in enumerate(("one", "two"), 1):
                send({"id": index, "method": "tools/call", "params": {"name": "sky_batch", "arguments": {"label": label}}})
            await asyncio.wait_for(received.wait(), 1)
            send({"method": "notifications/cancelled", "params": {"requestId": 999}})
            send({"method": "notifications/cancelled", "params": {"requestId": 1}})
            send({"method": "notifications/cancelled", "params": {"requestId": 1}})
            await asyncio.wait_for(cleanup.wait(), 1)
            self.assertEqual(responses, [])
        finally:
            finish_other.set()
            reader.feed_eof()
            await asyncio.wait_for(serve, 2)
        self.assertEqual([r["id"] for r in responses], [2])
        self.assertEqual(responses[0]["result"]["structuredContent"]["label"], "two")

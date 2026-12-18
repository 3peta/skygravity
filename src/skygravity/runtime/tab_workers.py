"""Short-lived, tab-scoped workers for the resident MCP server."""

import asyncio
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from skygravity.core.commands import parse_command_batch
from skygravity.core.contracts import SessionState
from skygravity.providers.factory import create_planner
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


def validate_lines(lines: list[str]) -> None:
    commands = parse_command_batch(lines)
    if not commands or any(c.verb not in {"click", "double", "focus", "fill", "scroll", "wait"} for c in commands):
        raise ValueError("Workers support click, double, focus, fill, scroll and wait only")


def validate_job(job: dict[str, Any]) -> None:
    if not isinstance(job, dict) or set(job) - {"url", "goal", "lines", "until", "filter_text"}:
        raise ValueError("Invalid job fields")
    for key in ("url", "goal", "until", "filter_text"):
        if key in job and (not isinstance(job[key], str) or not job[key].strip()):
            raise ValueError(f"Invalid {key}")
    url = urlsplit(job.get("url", ""))
    if url.scheme not in {"https", "http"} or not url.hostname or url.username is not None:
        raise ValueError("Each job requires an HTTP(S) URL without credentials")
    if "lines" in job:
        if "goal" in job or not isinstance(job["lines"], list):
            raise ValueError("Specify either a goal or an array of lines")
        validate_lines(job["lines"])


class TabWorkers:
    def __init__(self, orch: SkyGravityOrchestrator):
        self.orch = orch
        self.slots = asyncio.Semaphore(5)
        self.open_lock = asyncio.Lock()

    async def run(self, args: dict[str, Any]) -> dict[str, Any]:
        if self.orch.state in {SessionState.PAUSED, SessionState.TERMINATED}:
            raise ValueError("Session is paused or stopped")
        if set(args) - {"jobs", "parallel", "timeout_s", "max_steps", "mode"}:
            raise ValueError("Invalid batch fields")
        mode = args.get("mode", "lite")
        if mode not in ("lite", "full"):
            raise ValueError("mode must be lite or full")
        jobs = args.get("jobs")
        if not isinstance(jobs, list) or not 1 <= len(jobs) <= 32:
            raise ValueError("Supply 1 to 32 jobs")
        for name, default, limit in (("parallel", 4, 5), ("timeout_s", 45, 120), ("max_steps", 5, 12)):
            value = args.get(name, default)
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError(f"{name} must be an integer between 1 and {limit}")
        for job in jobs:
            validate_job(job)
        driver = self.orch.driver
        if not getattr(driver, "headless", False) or getattr(driver, "_explicit_endpoint", True):
            raise ValueError("sky_batch requires managed headless Chromium without an external CDP endpoint")
        gate = asyncio.Semaphore(min(args.get("parallel", 4), max(1, driver.max_tabs - 1)))

        async def worker(index, job):
            async with gate, self.slots:
                start = time.monotonic()
                result = {"index": index, "ok": False}
                try:
                    async with asyncio.timeout(args.get("timeout_s", 45)):
                        await self._leased(job, args.get("max_steps", 5), result)
                except TimeoutError:
                    result["error"] = "timeout"
                except Exception as exc:
                    result["error"] = str(exc)
                result["elapsed_ms"] = round((time.monotonic() - start) * 1000)
                return result

        results = await asyncio.gather(*(worker(i, job) for i, job in enumerate(jobs)))
        ok = all(r["ok"] for r in results)
        if mode == "lite" and ok:
            # Only compact complete successes. Failed batches retain all diagnostics.
            results = [
                {key: r[key] for key in ("text", "summary", "truncated") if key == "text" or r[key]}
                for r in results
            ]
        return {"ok": ok, "results": results}

    async def _leased(self, job, steps, result):
        owner = uuid.uuid4().hex
        lease = None
        try:
            # Serialize target creation only. Page loading and work overlap.
            async with self.open_lock:
                opening = asyncio.create_task(self.orch.acquire_tab_lease(
                    owner, url=job["url"], background=True, auto_close=True, wait_until="none"
                ))
                try:
                    lease = await asyncio.shield(opening)
                except asyncio.CancelledError:
                    # A CDP target can still be created by the thread after cancellation.
                    lease = await opening
                    raise
            if not lease["ok"]:
                raise RuntimeError(lease["error"])
            tid = lease["tab_id"]
            ready, _ = await asyncio.to_thread(
                self.orch.driver.cdp.wait_for_load, tid, expected_url=job["url"]
            )
            if not ready:
                raise RuntimeError("Page load timed out")
            output = await self._work(job, steps, tid, owner)
        finally:
            if lease and lease["ok"]:
                closing = asyncio.create_task(self._close(lease["tab_id"], owner, result))
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    await closing
                    raise
        result.update(output)
        result["ok"] = result["closed"]
        if not result["closed"]:
            result["error"] = "Tab cleanup failed"

    async def _close(self, tid, owner, result):
        result["cleanup_tab_id"] = tid
        response = await self.orch.release_tab_lease(tid, owner_id=owner)
        result["closed"] = response.get("closed_tab", False)
        if result["closed"]:
            result.pop("cleanup_tab_id")

    async def _work(self, job, steps, tid, owner):
        obs, _ = await self.orch.observe(tab_id=tid)
        planner = create_planner(self.orch.config) if "goal" in job else None
        history = []
        summary = ""
        for step in range(steps):
            if planner:
                plan = await planner.plan_step(
                    goal=job["goal"], observation=obs, step_history=history
                )
                if plan.get("error"):
                    raise RuntimeError(plan["error"])
                summary = plan["summary"]
                lines = plan["lines"]
                if not lines and not plan["done"] and not plan["need_image"]:
                    raise RuntimeError("Planner made no progress")
            else:
                lines = job.get("lines", [])
            if lines:
                validate_lines(lines)
                outcomes = await self.orch.execute_lines(
                    lines, scene_revision=obs.scene_revision, mode="background",
                    from_mcp=True, tab_id=tid, owner_id=owner,
                )
                for outcome in outcomes:
                    if not outcome.ok:
                        raise RuntimeError(f"{outcome.status}: {outcome.detail}")
                history.extend(lines)
            if lines or (planner and plan["need_image"]):
                obs, _ = await self.orch.observe(
                    tab_id=tid, include_frame=bool(planner and plan["need_image"])
                )
            if not planner or plan["done"]:
                break
        else:
            raise RuntimeError("Planner step limit reached")

        def texts():
            return [str(n.get("label") or "") for n in obs.nodes]

        while "until" in job and not any(job["until"] in text for text in texts()):
            await asyncio.sleep(0.1)
            obs, _ = await self.orch.observe(tab_id=tid)
        needle = job.get("filter_text", "").casefold()
        matches = [text for text in texts() if text and needle in text.casefold()]
        return {"summary": summary, "text": matches[:40], "truncated": len(matches) > 40}

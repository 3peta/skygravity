"""Short-lived, tab-scoped workers for the resident MCP server."""

import asyncio
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from skygravity.core.commands import parse_command_batch
from skygravity.core.contracts import SessionState
from skygravity.perception.page_profiles import sanitize_page_url
from skygravity.providers.factory import create_planner
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


_MANAGED_REQUIRED = "sky_batch requires managed headless Chromium without an external CDP endpoint"
_DESKTOP_PLATFORMS = frozenset({"windows", "macos", "linux"})


def _managed_headless(driver: Any) -> bool:
    return bool(getattr(driver, "headless", False)) and not getattr(driver, "_explicit_endpoint", True)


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
        self.watch_lock = asyncio.Lock()

    def _uses_desktop_driver(self) -> bool:
        return getattr(self.orch.driver, "platform_name", "") in _DESKTOP_PLATFORMS

    def _desktop_worker_driver(self, cdp):
        # The generic tab resolver can also return a desktop browser, including
        # a listener on the implicit default port. Do not treat that as managed.
        fallback = getattr(self.orch, "_fallback_browser", None)
        if (not os.environ.get("SKYGRAVITY_CDP_URL", "").strip() and cdp is not None
                and _managed_headless(fallback) and cdp is fallback.cdp):
            return fallback
        raise ValueError(_MANAGED_REQUIRED)

    async def _worker_driver(self):
        driver = self.orch.driver
        if _managed_headless(driver):
            return driver
        if self._uses_desktop_driver() and not os.environ.get("SKYGRAVITY_CDP_URL", "").strip():
            cdp = await self.orch._get_cdp_async(ensure_started=True)
            return self._desktop_worker_driver(cdp)
        raise ValueError(_MANAGED_REQUIRED)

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
        timeout = args.get("timeout_s", 45)
        started = time.monotonic()
        try:
            async with asyncio.timeout(timeout):
                driver = await self._worker_driver()
        except TimeoutError:
            elapsed = round((time.monotonic() - started) * 1000)
            return {"ok": False, "results": [
                {"index": i, "ok": False, "error": "timeout", "elapsed_ms": elapsed}
                for i in range(len(jobs))
            ]}
        # Count shared desktop browser startup against every job's budget.
        startup_s = time.monotonic() - started if self._uses_desktop_driver() else 0.0
        gate = asyncio.Semaphore(min(args.get("parallel", 4), max(1, driver.max_tabs - 1)))

        async def worker(index, job):
            async with gate, self.slots:
                start = time.monotonic()
                result = {"index": index, "ok": False}
                try:
                    async with asyncio.timeout(timeout - startup_s):
                        await self._leased(job, args.get("max_steps", 5), result)
                except TimeoutError:
                    result["error"] = "timeout"
                except Exception as exc:
                    result["error"] = str(exc)
                result["elapsed_ms"] = round((startup_s + time.monotonic() - start) * 1000)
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

    @asynccontextmanager
    async def watch_scope(self, jobs, polls, interval):
        """Give at most one small, short-lived feed a privately held worker."""
        if not (
            2 <= polls <= 3 and interval <= 5 and len(jobs) == 1
            and isinstance(jobs[0]["url"], str)
            and "#" not in jobs[0]["url"]
            and not self.watch_lock.locked() and not self.slots.locked()
        ):
            yield self
            return
        validate_job(jobs[0])
        started = time.monotonic()
        async with asyncio.timeout(20):
            driver = await self._worker_driver()
        startup_s = time.monotonic() - started if self._uses_desktop_driver() else 0.0
        if driver.max_tabs < 7 or self.watch_lock.locked() or self.slots.locked():
            yield self
            return
        async with self.watch_lock:
            await self.slots.acquire()
            private = _WatchReader(self, jobs[0], startup_s=startup_s)
            try:
                yield private
            finally:
                await private.close()

    @asynccontextmanager
    async def _temporary_lease(self, job, result):
        owner = uuid.uuid4().hex
        lease = None
        context_id = None
        cdp = None
        try:
            # Use the same managed bridge as the tab lease. If isolation is
            # unavailable, fail closed instead of using the default context.
            cdp = await self.orch._get_cdp_async(ensure_started=True)
            if self._uses_desktop_driver():
                self._desktop_worker_driver(cdp)
            if cdp is None or not callable(getattr(cdp, "create_ephemeral_context", None)) or not callable(
                    getattr(cdp, "dispose_ephemeral_context", None)):
                raise RuntimeError("Managed browser context isolation unavailable")
            creating = asyncio.create_task(asyncio.to_thread(cdp.create_ephemeral_context))
            try:
                context_id = await asyncio.shield(creating)
            except asyncio.CancelledError:
                context_id = await creating
                raise
            # Serialize target creation only. Page loading and work overlap.
            async with self.open_lock:
                opening = asyncio.create_task(self.orch.acquire_tab_lease(
                    owner, url=job["url"], background=True, auto_close=True, wait_until="none",
                    browser_context_id=context_id, expected_cdp=cdp,
                ))
                try:
                    lease = await asyncio.shield(opening)
                except asyncio.CancelledError:
                    # A CDP target can still be created by the thread after cancellation.
                    lease = await opening
                    raise
            if not lease["ok"]:
                raise RuntimeError(lease["error"])
            yield cdp, lease["tab_id"], owner
        finally:
            if context_id:
                closing = asyncio.create_task(self._cleanup(cdp, context_id, lease, owner, result))
                try:
                    await asyncio.shield(closing)
                except asyncio.CancelledError:
                    await closing
                    raise

    async def _leased(self, job, steps, result):
        async with self._temporary_lease(job, result) as (cdp, tid, owner):
            if not ({"goal", "lines", "until"} & job.keys()):
                obs = await self.orch.observe_fixed_url(tid, owner_id=owner, cdp=cdp)
                output = self._labels(obs, job, "")
                output["source_url"] = sanitize_page_url(obs.page_url or job["url"])
            else:
                ready, _ = await asyncio.to_thread(
                    cdp.wait_for_load, tid, expected_url=job["url"]
                )
                if not ready:
                    raise RuntimeError("Page load timed out")
                output = await self._work(job, steps, tid, owner)
        result.update(output)
        result["ok"] = result["closed"]
        if not result["closed"]:
            result["error"] = "Tab cleanup failed"

    async def _cleanup(self, cdp, context_id, lease, owner, result):
        tid = lease["tab_id"] if lease and lease["ok"] else None
        if tid:
            try:
                # Failure here must not prevent the browser from cleaning up
                # the entire context, including any additional targets.
                response = await self.orch.release_tab_lease(tid, owner_id=owner, close_tab=False)
                if not response.get("ok"):
                    result["cleanup_lease_failed"] = True
            except Exception:
                result["cleanup_lease_failed"] = True
        try:
            await asyncio.to_thread(cdp.dispose_ephemeral_context, context_id)
        except Exception:
            result["closed"] = False
            result["cleanup_context_failed"] = True
            if tid:
                result["cleanup_tab_id"] = tid
        else:
            if tid:
                self.orch._forget_disposed_worker_tab(tid)
            result["closed"] = not result.get("cleanup_lease_failed", False)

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
        return self._labels(obs, job, summary)

    @staticmethod
    def _labels(obs, job, summary):
        needle = job.get("filter_text", "").casefold()
        labels = [str(n.get("label") or "") for n in obs.nodes]
        matches = [text for text in labels if text and needle in text.casefold()]
        return {"summary": summary, "text": matches[:40], "truncated": len(matches) > 40}


class _WatchReader:
    """Request-local source reuse; never accepts another source or action."""

    def __init__(self, pool, job, *, startup_s=0.0):
        self.pool = pool
        self.orch = pool.orch
        self.job = job
        self.scope = None
        self.resource = None
        self.cleanup = {}
        self.fallback = False
        self.slot_held = True
        self.startup_s = startup_s

    async def close(self):
        scope, self.scope = self.scope, None
        self.resource = None
        try:
            if scope is not None:
                await scope.__aexit__(None, None, None)
        finally:
            if self.slot_held:
                self.slot_held = False
                self.pool.slots.release()

    async def run(self, args):
        if args.get("jobs") != [self.job]:
            raise ValueError("Watch source does not match the isolated worker")
        if self.orch.state in {SessionState.PAUSED, SessionState.TERMINATED}:
            raise ValueError("Session is paused or stopped")
        if self.fallback:
            return await self.pool.run(args)
        result = {"index": 0, "ok": False}
        startup_s, self.startup_s = self.startup_s, 0.0
        try:
            async with asyncio.timeout(args.get("timeout_s", 20) - startup_s):
                if self.scope is None:
                    self.scope = self.pool._temporary_lease(self.job, self.cleanup)
                    try:
                        self.resource = await self.scope.__aenter__()
                    except BaseException:
                        self.scope = None
                        raise
                    cdp, tid, owner = self.resource
                else:
                    cdp, tid, owner = self.resource
                    lease = self.orch._get_active_lease(tid)
                    if lease is None or lease.owner_id != owner:
                        raise RuntimeError("Monitor tab lease expired")
                    refresh = getattr(cdp, "refresh_fixed_source", None)
                    refreshed = False
                    if callable(refresh):
                        stop = threading.Event()
                        refreshing = asyncio.create_task(asyncio.to_thread(refresh, tid, self.job["url"], stop))
                        try:
                            refreshed = await asyncio.shield(refreshing)
                        except asyncio.CancelledError:
                            stop.set()
                            await refreshing
                            raise
                    if not refreshed:
                        # Never return a previous snapshot as a fresh result.
                        await self.close()
                        if not self.cleanup.get("closed"):
                            raise RuntimeError("Monitor tab cleanup failed")
                        self.fallback = True
                        return await self.pool.run(args)
                obs = await self.orch.observe_fixed_url(tid, owner_id=owner, cdp=cdp)
                labels = self.pool._labels(obs, self.job, "")
                return {"ok": True, "results": [{k: v for k, v in labels.items() if k == "text" or v}]}
        except TimeoutError:
            result["error"] = "timeout"
        except Exception as exc:
            result["error"] = str(exc)
        return {"ok": False, "results": [result]}

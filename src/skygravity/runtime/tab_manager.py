"""Multi-tab CDP session state, exclusive tab leases, and managed-browser fallback mixin."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import time
import uuid
from collections import deque
from typing import Any, AsyncIterator, Sequence

from skygravity.core.contracts import (
    BrowserTab,
    Command,
    Frame,
    SceneDelta,
    TabLease,
)
from skygravity.perception.capture import FrameRingBuffer
from skygravity.perception.page_profiles import sanitize_page_url
from skygravity.perception.resolver import TargetResolver
from skygravity.perception.scene_graph import SceneGraph


@dataclasses.dataclass
class TabSession:
    """Isolated per-tab perception state, revision history, resolver, and lock for concurrent multi-tab work."""

    tab_id: str
    scene_graph: SceneGraph
    ring: FrameRingBuffer
    resolver: TargetResolver
    delta_history: deque[SceneDelta] = dataclasses.field(default_factory=lambda: deque(maxlen=64))
    rev_node_snapshots: dict[int, dict[str, tuple[str, str, tuple[int, int]]]] = dataclasses.field(default_factory=dict)
    rev_order: deque[int] = dataclasses.field(default_factory=lambda: deque(maxlen=64))
    last_canvas_crop: Frame | None = None
    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    action_lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)



class _OrchestratorTabMixin:
    """Multi-tab lifecycle, fallback managed Chromium, and exclusive worker tab leases."""

    # --- Multi-tab session & lifecycle management ---

    @property
    def using_fallback_browser(self) -> bool:
        return bool(self._using_fallback_browser and self._fallback_browser is not None)

    @staticmethod
    def _auto_launch_fallback_enabled() -> bool:
        raw = str(os.environ.get("SKYGRAVITY_AUTO_LAUNCH_BROWSER", "1") or "").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    def _managed_browser_fallback_note(self) -> str:
        endpoint = str(getattr(getattr(self.driver, "_cdp", None), "endpoint_url", "") or "http://127.0.0.1:9222")
        return (
            f"Launched isolated managed Chromium (unauthenticated profile) because no browser CDP endpoint "
            f"was reachable at {endpoint}. To reuse an existing Chrome session, start Chrome with "
            "--remote-debugging-port=9222 (or set SKYGRAVITY_AUTO_LAUNCH_BROWSER=0 to disable fallback)."
        )

    def _format_cdp_unavailable_hint(self, endpoint: str = "", detail: str = "") -> str:
        ep = (endpoint or "http://127.0.0.1:9222").strip()
        plat = getattr(self.driver, "platform_name", "unknown")
        if plat == "windows":
            launch_cmd = 'chrome.exe --remote-debugging-port=9222 --user-data-dir="%TEMP%\\skygravity-cdp"'
        elif plat == "macos":
            launch_cmd = 'open -na "Google Chrome" --args --remote-debugging-port=9222 --user-data-dir=/tmp/skygravity-cdp'
        else:
            launch_cmd = "google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/skygravity-cdp"
        extra = f" ({detail})" if detail else ""
        return (
            f"CDP endpoint {ep} is not reachable{extra}. "
            f"Start Chrome with `{launch_cmd}` to attach to an existing desktop browser, "
            "or run SkyGravity with `--platform browser` for managed headless Chromium."
        )

    def _create_fallback_browser_driver(self) -> Any:
        from skygravity.drivers.browser import CDPBrowserDriver

        return CDPBrowserDriver(headless=True, auto_launch=True)

    def _attach_scope_resolver(self, cdp: Any) -> Any:
        if cdp is not None and callable(getattr(cdp, "set_scope_resolver", None)):
            if getattr(cdp, "_scope_resolver", None) is None:
                cdp.set_scope_resolver(self._resolve_cdp_scope)
        return cdp

    def _get_cdp(self, *, ensure_started: bool = True) -> Any:
        # 1. Native CDPBrowserDriver (already owns managed browser lifecycle)
        ensure_fn = getattr(self.driver, "ensure_started", None)
        if callable(ensure_fn):
            if ensure_started:
                try:
                    ensure_fn()
                except Exception:
                    pass
            return self._attach_scope_resolver(getattr(self.driver, "_cdp", None))

        # 2. Reuse active managed Chromium fallback if already started
        with self._fallback_browser_lock:
            if self._fallback_browser is not None:
                if getattr(self._fallback_browser, "is_running", False):
                    return self._attach_scope_resolver(self._fallback_browser.cdp)
                self._using_fallback_browser = False

        driver_cdp = getattr(self.driver, "_cdp", None)
        if not ensure_started:
            return self._attach_scope_resolver(driver_cdp)

        # 3. Probe existing desktop browser CDP endpoint first
        probe_detail = ""
        if driver_cdp is not None and getattr(driver_cdp, "enabled", False):
            probe_fn = getattr(driver_cdp, "probe", None)
            if not callable(probe_fn):
                self._last_cdp_unavailable_reason = ""
                return self._attach_scope_resolver(driver_cdp)
            try:
                ok, probe_detail, _ = probe_fn(force=False)
            except Exception as exc:
                ok, probe_detail = (False, str(exc))
            if ok:
                self._last_cdp_unavailable_reason = ""
                return self._attach_scope_resolver(driver_cdp)

        # Preserve mock/synthetic driver behavior in unit tests without spawning Chrome
        platform_name = getattr(self.driver, "platform_name", "unknown")
        if platform_name == "mock":
            self._last_cdp_unavailable_reason = ""
            return self._attach_scope_resolver(driver_cdp)

        endpoint = str(getattr(driver_cdp, "endpoint_url", "") or "http://127.0.0.1:9222")

        # 4. Auto-launch isolated managed Chromium fallback unless explicitly disabled
        if not self._auto_launch_fallback_enabled():
            self._last_cdp_unavailable_reason = self._format_cdp_unavailable_hint(endpoint, probe_detail)
            return None

        with self._fallback_browser_lock:
            if self._fallback_browser is not None and getattr(self._fallback_browser, "is_running", False):
                self._using_fallback_browser = True
                return self._attach_scope_resolver(self._fallback_browser.cdp)
            try:
                fb = self._create_fallback_browser_driver()
                ok_start, start_detail = fb.start()
                if ok_start:
                    self._fallback_browser = fb
                    self._using_fallback_browser = True
                    self._last_cdp_unavailable_reason = ""
                    return self._attach_scope_resolver(fb.cdp)
                try:
                    fb.close()
                except Exception:
                    pass
                self._last_cdp_unavailable_reason = self._format_cdp_unavailable_hint(
                    endpoint,
                    f"auto-fallback failed: {start_detail}",
                )
                return None
            except Exception as exc:
                self._last_cdp_unavailable_reason = self._format_cdp_unavailable_hint(
                    endpoint,
                    f"auto-fallback error: {exc}",
                )
                return None

    async def _get_cdp_async(self, *, ensure_started: bool = True) -> Any:
        """Non-blocking variant of `_get_cdp` that offloads browser startup/probes off the event loop."""
        if not ensure_started:
            return self._get_cdp(ensure_started=False)
        return await asyncio.to_thread(self._get_cdp, ensure_started=True)

    def _get_or_create_tab_session(self, tab_id: str, *, isolated: bool = False) -> TabSession:
        tid = str(tab_id or "").strip()
        existing = self._tab_sessions.get(tid)
        if existing is not None:
            return existing
        if not isolated and not self._tab_sessions and self.scene_graph.rev == 0:
            session = TabSession(
                tab_id=tid,
                scene_graph=self.scene_graph,
                ring=self.ring,
                resolver=self.resolver,
                delta_history=self.delta_history,
                rev_node_snapshots=self._rev_node_snapshots,
                rev_order=self._rev_order,
                last_canvas_crop=self.last_canvas_crop,
            )
        else:
            sg = SceneGraph()
            ring = FrameRingBuffer(capacity=16)
            resolver = TargetResolver(
                sg,
                decider=self.decider,
                grounder=self.grounder,
                page_profiles=self.page_profiles,
            )
            session = TabSession(
                tab_id=tid,
                scene_graph=sg,
                ring=ring,
                resolver=resolver,
            )
        self._tab_sessions[tid] = session
        return session

    def _bind_active_tab(self, tab_id: str) -> TabSession:
        session = self._get_or_create_tab_session(tab_id)
        self.active_tab_id = session.tab_id
        self.scene_graph = session.scene_graph
        self.ring = session.ring
        self.resolver = session.resolver
        self.delta_history = session.delta_history
        self._rev_node_snapshots = session.rev_node_snapshots
        self._rev_order = session.rev_order
        self.last_canvas_crop = session.last_canvas_crop
        cdp = (
            self._fallback_browser.cdp
            if self._fallback_browser is not None
            else getattr(self.driver, "_cdp", None)
        )
        if cdp is not None and hasattr(cdp, "active_tab_id"):
            cdp.active_tab_id = session.tab_id
        return session

    def _prune_closed_tab_sessions(self, live_tab_ids: set[str]) -> None:
        if not live_tab_ids:
            return
        stale = [tid for tid in self._tab_sessions if tid not in live_tab_ids]
        for tid in stale:
            self._tab_sessions.pop(tid, None)
        with self._lease_lock:
            stale_leases = [tid for tid in self._tab_leases if tid not in live_tab_ids]
            for tid in stale_leases:
                self._tab_leases.pop(tid, None)

    def _tab_wire_entry(self, tab: BrowserTab) -> dict[str, Any]:
        entry = tab.to_wire_dict()
        raw_url = str(tab.url or "").strip()
        if raw_url.lower() == "about:blank":
            entry["url"] = "about:blank"
        else:
            entry["url"] = sanitize_page_url(raw_url)
        sess = self._tab_sessions.get(tab.tab_id)
        if sess is not None:
            entry["scene_revision"] = sess.scene_graph.rev
            entry["node_count"] = len(sess.scene_graph.nodes)
            entry["focused_id"] = sess.scene_graph.focused_id
        else:
            entry["scene_revision"] = 0
            entry["node_count"] = 0
            entry["focused_id"] = None
        lease = self._get_active_lease(tab.tab_id)
        entry["lease"] = lease.to_wire_dict() if lease is not None else None
        return entry

    def _sync_tabs_list(self, tabs: list[BrowserTab]) -> list[dict[str, Any]]:
        if tabs:
            self._prune_closed_tab_sessions({t.tab_id for t in tabs})
            active_t = next((t for t in tabs if t.active), tabs[0])
            if not self.active_tab_id or self.active_tab_id not in {t.tab_id for t in tabs}:
                self._bind_active_tab(active_t.tab_id)
        return [self._tab_wire_entry(t) for t in tabs]

    def list_tabs(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Return open CDP tabs enriched with per-tab SceneGraph revision and node counts."""
        cdp = self._get_cdp(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "list_tabs", None)):
            return []
        tabs: list[BrowserTab] = cdp.list_tabs(force=force)
        return self._sync_tabs_list(tabs)

    async def list_tabs_async(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Non-blocking async variant of `list_tabs`."""
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "list_tabs", None)):
            return []
        tabs: list[BrowserTab] = await asyncio.to_thread(cdp.list_tabs, force=force)
        return self._sync_tabs_list(tabs)

    async def open_tab(
        self,
        url: str = "about:blank",
        *,
        background: bool = False,
        wait_until: str = "domcontentloaded",
        wait_timeout_s: float = 8.0,
        new_window: bool = False,
        browser_context_id: str | None = None,
        expected_cdp: Any = None,
    ) -> dict[str, Any]:
        """Validate URL through SafetyGate and open a new CDP browser tab."""
        clean_url = (url or "about:blank").strip() or "about:blank"
        cmd = Command(
            verb="new_tab",
            text=clean_url,
            raw=f'new_tab {"--bg " if background else ""}"{clean_url}"',
            meta={"background": bool(background)},
        )
        verdict = await self.safety_gate.evaluate(
            cmd,
            decider=self.decider,
            platform=getattr(self.driver, "platform_name", "unknown"),
        )
        if not verdict.allowed:
            return {
                "ok": False,
                "status": "denied" if verdict.decision == "deny" else "awaiting_confirm",
                "error": verdict.reason,
                "tab": None,
            }
        cdp = await self._get_cdp_async(ensure_started=True)
        if expected_cdp is not None and cdp is not expected_cdp:
            return {"ok": False, "status": "error", "error": "Managed browser changed", "tab": None}
        if cdp is None or not callable(getattr(cdp, "new_tab", None)):
            return {
                "ok": False,
                "status": "error",
                "error": self._last_cdp_unavailable_reason or "CDP bridge unavailable",
                "tab": None,
            }

        new_tab_kwargs: dict[str, Any] = {
            "background": bool(background),
            "wait_until": wait_until,
            "wait_timeout_s": wait_timeout_s,
        }
        if new_window:
            new_tab_kwargs["new_window"] = True
        if browser_context_id is not None:
            new_tab_kwargs["browser_context_id"] = browser_context_id
        ok, tab, detail = await asyncio.to_thread(cdp.new_tab, clean_url, **new_tab_kwargs)
        if not ok or tab is None:
            return {"ok": False, "status": "error", "error": detail, "tab": None}
        self._get_or_create_tab_session(tab.tab_id, isolated=browser_context_id is not None)
        if not background:
            self._bind_active_tab(tab.tab_id)
            tab.active = True
        out: dict[str, Any] = {
            "ok": True,
            "status": "ok",
            "detail": detail,
            "tab": self._tab_wire_entry(tab),
            "active_tab_id": self.active_tab_id,
        }
        if self.using_fallback_browser:
            out["managed_browser_fallback"] = True
            out["managed_browser_note"] = self._managed_browser_fallback_note()
        return out

    async def open_tabs(
        self,
        urls: Sequence[str],
        *,
        background: bool = True,
        wait_until: str = "domcontentloaded",
        wait_timeout_s: float = 8.0,
        new_window: bool = False,
    ) -> list[dict[str, Any]]:
        """Batch-open multiple browser tabs concurrently after SafetyGate URL validation."""
        url_list = [str(u or "about:blank").strip() or "about:blank" for u in urls]
        if not url_list:
            return []

        results: list[dict[str, Any] | None] = [None] * len(url_list)
        safe_indices: list[int] = []
        safe_urls: list[str] = []
        platform_name = getattr(self.driver, "platform_name", "unknown")

        for idx, clean_url in enumerate(url_list):
            cmd = Command(
                verb="new_tab",
                text=clean_url,
                raw=f'new_tab {"--bg " if background else ""}"{clean_url}"',
                meta={"background": bool(background)},
            )
            verdict = await self.safety_gate.evaluate(
                cmd,
                decider=self.decider,
                platform=platform_name,
            )
            if not verdict.allowed:
                results[idx] = {
                    "ok": False,
                    "status": "denied" if verdict.decision == "deny" else "awaiting_confirm",
                    "error": verdict.reason,
                    "tab": None,
                }
            else:
                safe_indices.append(idx)
                safe_urls.append(clean_url)

        if not safe_urls:
            return [r for r in results if r is not None]

        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "new_tabs", None)):
            err_msg = self._last_cdp_unavailable_reason or "CDP bridge unavailable"
            for idx in safe_indices:
                results[idx] = {"ok": False, "status": "error", "error": err_msg, "tab": None}
            return [r for r in results if r is not None]

        # Batch-create all safe targets with a single /json/list refresh, then wait for load in parallel
        batch_kwargs: dict[str, Any] = {
            "background": bool(background),
            "wait_until": "none",
        }
        if new_window:
            batch_kwargs["new_window"] = True
        batch_raw = await asyncio.to_thread(cdp.new_tabs, safe_urls, **batch_kwargs)

        created_tabs: list[tuple[int, str, BrowserTab]] = []
        for pos, (ok, tab, detail) in enumerate(batch_raw):
            orig_idx = safe_indices[pos]
            if not ok or tab is None:
                results[orig_idx] = {"ok": False, "status": "error", "error": detail, "tab": None}
                continue
            self._get_or_create_tab_session(tab.tab_id)
            created_tabs.append((orig_idx, safe_urls[pos], tab))
            results[orig_idx] = {
                "ok": True,
                "status": "ok",
                "detail": detail,
                "tab": self._tab_wire_entry(tab),
                "active_tab_id": self.active_tab_id,
            }

        if not background and created_tabs:
            final_tab = created_tabs[-1][2]
            self._bind_active_tab(final_tab.tab_id)

        eff_wait = (wait_until or "none").strip().lower()
        if eff_wait != "none" and created_tabs and callable(getattr(cdp, "wait_for_load", None)):
            await asyncio.gather(
                *[
                    asyncio.to_thread(
                        cdp.wait_for_load,
                        tab.tab_id,
                        wait_until=eff_wait,
                        timeout_s=wait_timeout_s,
                        expected_url=orig_url,
                    )
                    for _, orig_url, tab in created_tabs
                ]
            )
            refreshed = await asyncio.to_thread(cdp.list_tabs, force=True)
            ref_by_id = {t.tab_id: t for t in refreshed}
            for orig_idx, _, tab in created_tabs:
                upd = ref_by_id.get(tab.tab_id, tab)
                if results[orig_idx] is not None:
                    results[orig_idx]["tab"] = self._tab_wire_entry(upd)
                    results[orig_idx]["active_tab_id"] = self.active_tab_id

        return [r for r in results if r is not None]

    def _get_active_lease(self, tab_id: str, *, now: float | None = None) -> TabLease | None:
        tid = str(tab_id or "").strip()
        if not tid:
            return None
        ts = time.time() if now is None else float(now)
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None or lease.is_expired(ts):
                return None
            return lease

    def _check_tab_lease(
        self,
        tab_id: str | None,
        owner_id: str | None = None,
        *,
        renew_ttl_s: float | None = None,
    ) -> tuple[bool, str]:
        """Verify exclusive tab lease ownership; slide TTL forward on matching owner activity."""
        tid = str(tab_id or "").strip()
        if not tid:
            return (True, "")
        caller = str(owner_id or "").strip()
        now = time.time()
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None or lease.is_expired(now):
                return (True, "")
            if lease.owner_id != caller:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return (
                    False,
                    f"Tab {tid} is exclusively leased by owner {lease.owner_id!r} (lease_id={lease.lease_id})",
                )
            if renew_ttl_s is not None and renew_ttl_s > 0.0:
                lease.expires_at = max(lease.expires_at, now + float(renew_ttl_s))
            return (True, "")

    def list_tab_leases(self, *, include_expired: bool = False) -> list[dict[str, Any]]:
        """List active (and optionally expired) tab leases."""
        now = time.time()
        with self._lease_lock:
            out: list[dict[str, Any]] = []
            for lease in self._tab_leases.values():
                if not include_expired and lease.is_expired(now):
                    continue
                out.append(lease.to_wire_dict(now=now))
            return out

    async def reap_expired_leases(
        self,
        *,
        now: float | None = None,
        close_ephemeral: bool = True,
    ) -> list[dict[str, Any]]:
        """Reap expired leases and auto-close expired ephemeral worker tabs to prevent orphan leaks."""
        ts = time.time() if now is None else float(now)
        expired: list[TabLease] = []
        with self._lease_lock:
            for tid, lease in list(self._tab_leases.items()):
                if lease.is_expired(ts):
                    expired.append(self._tab_leases.pop(tid))

        reaped: list[dict[str, Any]] = []
        for lease in expired:
            closed = False
            close_detail = ""
            if close_ephemeral and lease.ephemeral:
                res = await self.close_tab(lease.tab_id, force=True)
                closed = bool(res.get("ok"))
                close_detail = str(res.get("detail") or res.get("error") or "")
            self.metrics["leases_reaped"] = int(self.metrics.get("leases_reaped", 0)) + 1
            reaped.append(
                {
                    "lease_id": lease.lease_id,
                    "tab_id": lease.tab_id,
                    "owner_id": lease.owner_id,
                    "ephemeral": bool(lease.ephemeral),
                    "closed_tab": closed,
                    "detail": close_detail,
                }
            )
        return reaped

    async def acquire_tab_lease(
        self,
        owner_id: str,
        *,
        tab_id: str | None = None,
        url: str = "about:blank",
        auto_close: bool | None = None,
        ttl_s: float = 180.0,
        background: bool = True,
        wait_until: str = "domcontentloaded",
        wait_timeout_s: float = 8.0,
        label: str = "",
        browser_context_id: str | None = None,
        expected_cdp: Any = None,
    ) -> dict[str, Any]:
        """Acquire an exclusive tab lease for a worker agent (opening a new ephemeral tab if tab_id is omitted)."""
        owner = str(owner_id or "").strip()
        if not owner:
            return {"ok": False, "status": "error", "error": "`owner_id` is required to acquire a tab lease"}
        eff_ttl = max(1.0, min(3600.0, float(ttl_s)))
        await self.reap_expired_leases(close_ephemeral=True)

        req_tab_id = str(tab_id).strip() if tab_id not in (None, "") else ""
        now = time.time()

        if req_tab_id:
            cdp = await self._get_cdp_async(ensure_started=True)
            if cdp is None or not callable(getattr(cdp, "resolve_tab", None)):
                return {"ok": False, "status": "error", "error": "CDP bridge unavailable"}
            resolved = await asyncio.to_thread(cdp.resolve_tab, req_tab_id, force=False)
            if resolved is None:
                resolved = await asyncio.to_thread(cdp.resolve_tab, req_tab_id, force=True)
            if resolved is None:
                return {"ok": False, "status": "error", "error": f"Tab not found: {req_tab_id}"}

            with self._lease_lock:
                existing = self._tab_leases.get(resolved.tab_id)
                if existing is not None and not existing.is_expired(now):
                    if existing.owner_id != owner:
                        self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                        return {
                            "ok": False,
                            "status": "lease_conflict",
                            "error": f"Tab {resolved.tab_id} is already leased by owner {existing.owner_id!r}",
                            "lease": existing.to_wire_dict(now=now),
                        }
                    existing.expires_at = now + eff_ttl
                    if label:
                        existing.label = str(label).strip()
                    lease = existing
                else:
                    ephemeral = False if auto_close is None else bool(auto_close)
                    lease = TabLease(
                        lease_id=f"lease_{uuid.uuid4().hex[:10]}",
                        tab_id=resolved.tab_id,
                        owner_id=owner,
                        ephemeral=ephemeral,
                        acquired_at=now,
                        expires_at=now + eff_ttl,
                        label=str(label or "").strip(),
                    )
                    self._tab_leases[resolved.tab_id] = lease
                    self.metrics["leases_acquired"] = int(self.metrics.get("leases_acquired", 0)) + 1

            return {
                "ok": True,
                "status": "ok",
                "tab_id": resolved.tab_id,
                "tab": self._tab_wire_entry(resolved),
                "lease": lease.to_wire_dict(now=now),
                "active_tab_id": self.active_tab_id,
            }

        context_arg = {"browser_context_id": browser_context_id} if browser_context_id is not None else {}
        if expected_cdp is not None:
            context_arg["expected_cdp"] = expected_cdp
        opened = await self.open_tab(
            url,
            **context_arg,
            background=background,
            wait_until=wait_until,
            wait_timeout_s=wait_timeout_s,
        )
        if not opened.get("ok") or not isinstance(opened.get("tab"), dict):
            return {
                "ok": False,
                "status": str(opened.get("status") or "error"),
                "error": str(opened.get("error") or opened.get("detail") or "Failed to open leased tab"),
            }
        new_tid = str(opened["tab"].get("tab_id") or "")
        ephemeral = True if auto_close is None else bool(auto_close)
        now = time.time()
        lease = TabLease(
            lease_id=f"lease_{uuid.uuid4().hex[:10]}",
            tab_id=new_tid,
            owner_id=owner,
            ephemeral=ephemeral,
            acquired_at=now,
            expires_at=now + eff_ttl,
            label=str(label or "").strip(),
        )
        with self._lease_lock:
            self._tab_leases[new_tid] = lease
            self.metrics["leases_acquired"] = int(self.metrics.get("leases_acquired", 0)) + 1

        tab_wire = dict(opened["tab"])
        tab_wire["lease"] = lease.to_wire_dict(now=now)
        return {
            "ok": True,
            "status": "ok",
            "tab_id": new_tid,
            "tab": tab_wire,
            "lease": lease.to_wire_dict(now=now),
            "active_tab_id": self.active_tab_id,
        }

    def renew_tab_lease(self, tab_id: str, owner_id: str, *, ttl_s: float = 180.0) -> dict[str, Any]:
        """Extend the TTL of an existing tab lease held by `owner_id`."""
        tid = str(tab_id or "").strip()
        owner = str(owner_id or "").strip()
        eff_ttl = max(1.0, min(3600.0, float(ttl_s)))
        now = time.time()
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None or lease.is_expired(now):
                return {"ok": False, "status": "error", "error": f"No active lease for tab {tid!r}"}
            if lease.owner_id != owner:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return {
                    "ok": False,
                    "status": "lease_conflict",
                    "error": f"Tab {tid} is leased by {lease.owner_id!r}, not {owner!r}",
                }
            lease.expires_at = now + eff_ttl
            return {"ok": True, "status": "ok", "tab_id": tid, "lease": lease.to_wire_dict(now=now)}

    async def release_tab_lease(
        self,
        tab_id: str,
        *,
        owner_id: str | None = None,
        close_tab: bool | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Release a tab lease and automatically close the tab if ephemeral (or `close_tab=True`)."""
        tid = str(tab_id or "").strip()
        caller = str(owner_id or "").strip()
        with self._lease_lock:
            lease = self._tab_leases.get(tid)
            if lease is None:
                return {"ok": True, "status": "ok", "released": False, "closed_tab": False, "tab_id": tid}
            if not force and caller and lease.owner_id != caller:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return {
                    "ok": False,
                    "status": "lease_conflict",
                    "error": f"Tab {tid} is leased by {lease.owner_id!r}, not {caller!r}",
                    "tab_id": tid,
                }
            if not force and not caller:
                self.metrics["lease_conflicts"] = int(self.metrics.get("lease_conflicts", 0)) + 1
                return {
                    "ok": False,
                    "status": "lease_conflict",
                    "error": f"`owner_id` (or force=True) is required to release lease on tab {tid}",
                    "tab_id": tid,
                }
            self._tab_leases.pop(tid, None)
            self.metrics["leases_released"] = int(self.metrics.get("leases_released", 0)) + 1

        should_close = lease.ephemeral if close_tab is None else bool(close_tab)
        closed_ok = False
        close_detail = ""
        if should_close:
            res = await self.close_tab(tid, force=True)
            closed_ok = bool(res.get("ok"))
            close_detail = str(res.get("detail") or res.get("error") or "")

        return {
            "ok": True,
            "status": "ok",
            "released": True,
            "closed_tab": closed_ok if should_close else False,
            "close_requested": should_close,
            "detail": close_detail,
            "tab_id": tid,
            "owner_id": lease.owner_id,
            "lease_id": lease.lease_id,
            "active_tab_id": self.active_tab_id,
        }

    def _forget_disposed_worker_tab(self, tab_id: str) -> None:
        """Drop scene state after CDP confirms the isolated context was disposed."""
        if self.active_tab_id != tab_id:
            self._tab_sessions.pop(tab_id, None)

    async def release_owner_leases(
        self,
        owner_id: str,
        *,
        close_ephemeral: bool = True,
    ) -> dict[str, Any]:
        """Clean up a finished worker agent and all of its leased ephemeral tabs in one call."""
        owner = str(owner_id or "").strip()
        if not owner:
            return {"ok": False, "status": "error", "error": "`owner_id` is required", "released": []}
        with self._lease_lock:
            owned_tids = [tid for tid, l in self._tab_leases.items() if l.owner_id == owner]

        results: list[dict[str, Any]] = []
        for tid in owned_tids:
            with self._lease_lock:
                lease = self._tab_leases.get(tid)
                ephemeral = bool(lease.ephemeral) if lease is not None else False
            res = await self.release_tab_lease(
                tid,
                owner_id=owner,
                close_tab=(ephemeral and close_ephemeral),
                force=True,
            )
            results.append(res)

        return {
            "ok": True,
            "status": "ok",
            "owner_id": owner,
            "released_count": len(results),
            "closed_count": sum(1 for r in results if r.get("closed_tab")),
            "results": results,
            "active_tab_id": self.active_tab_id,
        }

    @contextlib.asynccontextmanager
    async def leased_tab(
        self,
        owner_id: str,
        *,
        tab_id: str | None = None,
        url: str = "about:blank",
        auto_close: bool | None = None,
        ttl_s: float = 180.0,
        background: bool = True,
        wait_until: str = "domcontentloaded",
        label: str = "",
    ) -> AsyncIterator[tuple[dict[str, Any], TabLease]]:
        """Async context manager coupling a worker agent's lifetime to an exclusively leased tab."""
        acq = await self.acquire_tab_lease(
            owner_id,
            tab_id=tab_id,
            url=url,
            auto_close=auto_close,
            ttl_s=ttl_s,
            background=background,
            wait_until=wait_until,
            label=label,
        )
        if not acq.get("ok"):
            raise RuntimeError(str(acq.get("error") or "Failed to acquire tab lease"))
        tid = str(acq["tab_id"])
        lease = self._get_active_lease(tid)
        if lease is None:
            raise RuntimeError(f"Lease missing immediately after acquisition for tab {tid}")
        try:
            yield (dict(acq["tab"]), lease)
        finally:
            await self.release_tab_lease(tid, owner_id=owner_id, force=True)

    async def _resolve_canonical_tab_id(
        self,
        tab_ref: str | int | None,
        *,
        ensure_started: bool = False,
    ) -> str:
        """Resolve an index, short prefix, or @query tab reference to its canonical full tab_id."""
        if tab_ref is None:
            return ""
        raw = str(tab_ref).strip()
        if not raw:
            return ""
        cdp = await self._get_cdp_async(ensure_started=ensure_started)
        if cdp is not None and callable(getattr(cdp, "resolve_tab", None)):
            target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=False)
            if target is None:
                target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=True)
            if target is not None and getattr(target, "tab_id", ""):
                return str(target.tab_id)
        return raw

    async def switch_tab(self, tab_ref: str | int, *, owner_id: str | None = None) -> dict[str, Any]:
        """Switch active browser tab and rebind orchestrator's active SceneGraph."""
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "activate_tab", None)):
            return {
                "ok": False,
                "status": "error",
                "error": self._last_cdp_unavailable_reason or "CDP bridge unavailable",
                "tab": None,
            }
        if callable(getattr(cdp, "resolve_tab", None)):
            target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=False)
            if target is None:
                target = await asyncio.to_thread(cdp.resolve_tab, tab_ref, force=True)
            if target is not None:
                ok_lease, lease_err = self._check_tab_lease(target.tab_id, owner_id, renew_ttl_s=180.0)
                if not ok_lease:
                    return {"ok": False, "status": "lease_conflict", "error": lease_err, "tab": None}
        ok, tab, detail = await asyncio.to_thread(cdp.activate_tab, tab_ref)
        if not ok or tab is None:
            return {"ok": False, "status": "error", "error": detail, "tab": None}
        self._bind_active_tab(tab.tab_id)
        tab.active = True
        return {
            "ok": True,
            "status": "ok",
            "detail": detail,
            "tab": self._tab_wire_entry(tab),
            "active_tab_id": self.active_tab_id,
        }

    async def close_tab(
        self,
        tab_ref: str | int | None = None,
        *,
        owner_id: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Close a browser tab and dispose of its isolated TabSession (respecting exclusive tab leases)."""
        cdp = await self._get_cdp_async(ensure_started=True)
        if cdp is None or not callable(getattr(cdp, "close_tab", None)):
            return {
                "ok": False,
                "status": "error",
                "error": self._last_cdp_unavailable_reason or "CDP bridge unavailable",
                "closed_tab_id": "",
            }
        if not force:
            eff_ref = tab_ref if (tab_ref is not None and str(tab_ref).strip() != "") else (self.active_tab_id or None)
            target = None
            if eff_ref is not None and callable(getattr(cdp, "resolve_tab", None)):
                target = await asyncio.to_thread(cdp.resolve_tab, eff_ref, force=False)
                if target is None:
                    target = await asyncio.to_thread(cdp.resolve_tab, eff_ref, force=True)
            check_tid = target.tab_id if target is not None else (str(eff_ref).strip() if eff_ref is not None else "")
            if check_tid:
                ok_lease, lease_err = self._check_tab_lease(check_tid, owner_id)
                if not ok_lease:
                    return {
                        "ok": False,
                        "status": "lease_conflict",
                        "error": lease_err,
                        "closed_tab_id": "",
                    }
        ok, closed_id, detail = await asyncio.to_thread(cdp.close_tab, tab_ref)
        if not ok:
            return {"ok": False, "status": "error", "error": detail, "closed_tab_id": closed_id}
        if closed_id:
            self._tab_sessions.pop(closed_id, None)
            with self._lease_lock:
                self._tab_leases.pop(closed_id, None)
        remaining = await asyncio.to_thread(cdp.list_tabs, force=True)
        if remaining:
            next_active = next((t for t in remaining if t.active), remaining[0])
            self._bind_active_tab(next_active.tab_id)
        else:
            self.active_tab_id = ""
        return {
            "ok": True,
            "status": "ok",
            "detail": detail,
            "closed_tab_id": closed_id,
            "active_tab_id": self.active_tab_id,
            "remaining_tabs": [self._tab_wire_entry(t) for t in remaining],
        }



__all__ = [
    "TabSession",
    "_OrchestratorTabMixin",
]

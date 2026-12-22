"""Line-delimited JSON-RPC 2.0 MCP Server for SkyGravity with priority `sky_stop` preemption."""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import dataclasses
import errno
import io
import json
import os
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

from PIL import Image

from skygravity import __version__
from skygravity.core.contracts import ActionMode, BBoxPx
from skygravity.perception.page_profiles import sanitize_page_url
from skygravity.runtime.live_board import (
    BoardBrowserBackend,
    BoardHub,
    LiveBoardServer,
    validate_slot_id,
)
from skygravity.runtime.orchestrator import SkyGravityOrchestrator

from skygravity.runtime.tab_workers import TabWorkers
from skygravity.runtime.feed import Feed
from skygravity.runtime.mcp_schema import (
    MCP_PROTOCOL_VERSION,
    MCP_TOOLS,
    _resize_frame_jpeg,
    validate_save_image_path,
)

class SkyGravityMCPServer:
    """Async line-delimited JSON-RPC 2.0 MCP server with out-of-band `sky_stop` preemption."""

    def __init__(
        self,
        orchestrator: SkyGravityOrchestrator,
        *,
        board_backend_factory: Callable[[], BoardBrowserBackend] | None = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.workers = TabWorkers(orchestrator)
        self.feed = Feed(self.workers)
        self._write_lock = asyncio.Lock()
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._cancellable_action_tasks: set[asyncio.Task[Any]] = set()
        self._board_server: LiveBoardServer | None = None
        self._board_backend_factory = board_backend_factory

    def _cancel_orchestrator_and_tasks(self, reason: str) -> dict[str, Any]:
        stop_summary = self.orchestrator.emergency_stop(reason)
        pending = [task for task in self._cancellable_action_tasks if not task.done()]
        for task in pending:
            if not task.cancelling():
                task.cancel()
        # Signal that cancellation has been requested, not that all cleanup
        # has already been acknowledged by Chromium.
        if pending:
            stop_summary["cleanup_status"] = "pending"
            stop_summary["pending_actions"] = len(pending)
        return stop_summary

    def _stop_from_board_thread(
        self,
        reason: str,
        loop: asyncio.AbstractEventLoop | None,
    ) -> dict[str, Any]:
        stop_reason = str(reason or "overlay_stop")
        if loop is not None and not loop.is_closed() and loop.is_running():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is loop:
                return self._cancel_orchestrator_and_tasks(stop_reason)
            fut: concurrent.futures.Future[dict[str, Any]] = concurrent.futures.Future()

            def _run_on_loop() -> None:
                if fut.cancelled():
                    return
                try:
                    fut.set_result(self._cancel_orchestrator_and_tasks(stop_reason))
                except Exception as exc:
                    fut.set_exception(exc)

            try:
                loop.call_soon_threadsafe(_run_on_loop)
                return fut.result(timeout=2.0)
            except (RuntimeError, concurrent.futures.TimeoutError):
                pass
        return self._cancel_orchestrator_and_tasks(stop_reason)

    def _ensure_board_server(self, port: int | None = None) -> LiveBoardServer:
        if self._board_server is not None and self._board_server.is_running:
            return self._board_server
        target_port = 8787 if port is None else int(port)
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        def _on_overlay_stop(reason: str) -> dict[str, Any]:
            return self._stop_from_board_thread(reason, loop)

        hub = (
            BoardHub(backend=self._board_backend_factory(), on_stop=_on_overlay_stop)
            if self._board_backend_factory is not None
            else BoardHub(on_stop=_on_overlay_stop)
        )
        try:
            srv = LiveBoardServer(hub=hub, port=target_port)
        except OSError as exc:
            if port is None and exc.errno == errno.EADDRINUSE:
                srv = LiveBoardServer(hub=hub, port=0)
            else:
                hub.shutdown()
                raise
        srv.start_background()
        self._board_server = srv
        return srv

    def _shutdown_board_server(self) -> None:
        srv = self._board_server
        self._board_server = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass

    @staticmethod
    def _is_priority_stop(msg: dict[str, Any]) -> bool:
        if msg.get("method") != "tools/call":
            return False
        params = msg.get("params")
        return isinstance(params, dict) and params.get("name") == "sky_stop"

    async def _send_json(self, writer: Any, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            writer.write(raw)
            drain = getattr(writer, "drain", None)
            if callable(drain):
                res = drain()
                if asyncio.iscoroutine(res):
                    await res

    @staticmethod
    def _tool_result(
        payload: dict[str, Any],
        *,
        is_error: bool = False,
        compact: bool = False,
        extra_content: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = [
            {"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":") if compact else None)}
        ]
        if extra_content:
            content.extend(extra_content)
        return {
            "content": content,
            "structuredContent": payload,
            "isError": is_error,
        }

    async def _handle_priority_stop(self, msg: dict[str, Any], writer: Any) -> None:
        stop_summary = self._cancel_orchestrator_and_tasks("mcp_stop")
        req_id = msg.get("id")
        if req_id is not None:
            await self._send_json(
                writer,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": self._tool_result(stop_summary, is_error=False),
                },
            )

    async def _handle_tool_call(self, params: dict[str, Any], writer=None) -> dict[str, Any]:
        name = str(params.get("name", "") or "")
        args = params.get("arguments")
        if not isinstance(args, dict):
            args = {}

        if name in {"sky_batch", "sky_feed"}:
            token = (params.get("_meta") or {}).get("progressToken")

            async def emit(step, total, packet):
                await self._send_json(writer, {
                    "jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": token, "progress": step, "total": total,
                               "message": json.dumps(packet, ensure_ascii=False, separators=(",", ":"))},
                })

            progress = emit if writer is not None and type(token) in (str, int, float) else None
            batch = asyncio.create_task(
                self.feed.run(args, progress) if name == "sky_feed" else self.workers.run(args)
            )
            self._cancellable_action_tasks.add(batch)
            try:
                payload = await batch
            except asyncio.CancelledError:
                payload = {"ok": False, "error": "Batch cancelled"}
            except ValueError as exc:
                payload = {"ok": False, "error": str(exc)}
            finally:
                self._cancellable_action_tasks.discard(batch)
            if name == "sky_feed" and not payload["ok"]:
                payload["status"] = "failed"
            return self._tool_result(
                payload, is_error=not payload["ok"], compact=args.get("mode", "lite") == "lite"
            )

        if name == "sky_tabs":
            action = str(args.get("action") or "list").strip().lower()
            if action == "list":
                if "refresh" in args and args.get("refresh") is not None:
                    force_list = bool(args["refresh"])
                elif "force" in args and args.get("force") is not None:
                    force_list = bool(args["force"])
                else:
                    force_list = True
                tabs = await self.orchestrator.list_tabs_async(force=force_list)
                list_payload: dict[str, Any] = {
                    "ok": True,
                    "action": "list",
                    "count": len(tabs),
                    "active_tab_id": self.orchestrator.active_tab_id,
                    "tabs": tabs,
                }
                if getattr(self.orchestrator, "using_fallback_browser", False):
                    list_payload["managed_browser_fallback"] = True
                    list_payload["managed_browser_note"] = self.orchestrator._managed_browser_fallback_note()
                elif not tabs and getattr(self.orchestrator, "_last_cdp_unavailable_reason", ""):
                    list_payload["warning"] = self.orchestrator._last_cdp_unavailable_reason
                return self._tool_result(list_payload)
            if action == "open":
                background = bool(args.get("background", True))
                new_window = bool(args.get("new_window", False))
                wait_until = str(args.get("wait_until") or "domcontentloaded").strip().lower()
                raw_wt = args.get("wait_timeout_s")
                try:
                    wait_timeout_s = max(0.2, float(raw_wt)) if raw_wt is not None else 8.0
                except (TypeError, ValueError):
                    wait_timeout_s = 8.0
                raw_urls = args.get("urls")
                if isinstance(raw_urls, list) and raw_urls:
                    results = await self.orchestrator.open_tabs(
                        [str(u) for u in raw_urls],
                        background=background,
                        wait_until=wait_until,
                        wait_timeout_s=wait_timeout_s,
                        new_window=new_window,
                    )
                    all_ok = all(bool(r.get("ok")) for r in results)
                    batch_payload: dict[str, Any] = {
                        "ok": all_ok,
                        "action": "open",
                        "count": len(results),
                        "active_tab_id": self.orchestrator.active_tab_id,
                        "results": results,
                    }
                    if getattr(self.orchestrator, "using_fallback_browser", False):
                        batch_payload["managed_browser_fallback"] = True
                        batch_payload["managed_browser_note"] = self.orchestrator._managed_browser_fallback_note()
                    return self._tool_result(
                        batch_payload,
                        is_error=not all_ok,
                    )
                url_arg = str(args.get("url") or "about:blank")
                res = await self.orchestrator.open_tab(
                    url_arg,
                    background=background,
                    wait_until=wait_until,
                    wait_timeout_s=wait_timeout_s,
                    new_window=new_window,
                )
                res["action"] = "open"
                return self._tool_result(res, is_error=not bool(res.get("ok")))
            if action == "switch":
                tab_ref = args.get("tab_id")
                if tab_ref is None or str(tab_ref).strip() == "":
                    return self._tool_result(
                        {"ok": False, "action": "switch", "error": "`tab_id` is required for action='switch'"},
                        is_error=True,
                    )
                owner_arg = str(args["owner_id"]).strip() if args.get("owner_id") not in (None, "") else None
                res = await self.orchestrator.switch_tab(tab_ref, owner_id=owner_arg)
                res["action"] = "switch"
                return self._tool_result(res, is_error=not bool(res.get("ok")))
            if action == "close":
                tab_ref = args.get("tab_id")
                owner_arg = str(args["owner_id"]).strip() if args.get("owner_id") not in (None, "") else None
                force_close = bool(args.get("force", False))
                res = await self.orchestrator.close_tab(
                    tab_ref if (tab_ref is not None and str(tab_ref).strip()) else None,
                    owner_id=owner_arg,
                    force=force_close,
                )
                res["action"] = "close"
                return self._tool_result(res, is_error=not bool(res.get("ok")))
            if action == "lease":
                owner_arg = str(args.get("owner_id") or "").strip()
                if not owner_arg:
                    return self._tool_result(
                        {"ok": False, "action": "lease", "error": "`owner_id` is required for action='lease'"},
                        is_error=True,
                    )
                tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") not in (None, "") else None
                url_arg = str(args.get("url") or "about:blank")
                auto_close_arg = bool(args["auto_close"]) if args.get("auto_close") is not None else None
                ttl_s = float(args.get("ttl_s", 180.0) or 180.0)
                background = bool(args.get("background", True))
                wait_until = str(args.get("wait_until") or "domcontentloaded").strip().lower()
                raw_wt = args.get("wait_timeout_s")
                wait_timeout_s = max(0.2, float(raw_wt)) if raw_wt is not None else 8.0
                label = str(args.get("label") or "")
                res = await self.orchestrator.acquire_tab_lease(
                    owner_arg,
                    tab_id=tab_id_arg,
                    url=url_arg,
                    auto_close=auto_close_arg,
                    ttl_s=ttl_s,
                    background=background,
                    wait_until=wait_until,
                    wait_timeout_s=wait_timeout_s,
                    label=label,
                )
                res["action"] = "lease"
                return self._tool_result(res, is_error=not bool(res.get("ok")))
            if action == "renew":
                tab_id_arg = str(args.get("tab_id") or "").strip()
                owner_arg = str(args.get("owner_id") or "").strip()
                ttl_s = float(args.get("ttl_s", 180.0) or 180.0)
                res = self.orchestrator.renew_tab_lease(tab_id_arg, owner_arg, ttl_s=ttl_s)
                res["action"] = "renew"
                return self._tool_result(res, is_error=not bool(res.get("ok")))
            if action == "release":
                tab_id_arg = str(args.get("tab_id") or "").strip()
                if not tab_id_arg:
                    return self._tool_result(
                        {"ok": False, "action": "release", "error": "`tab_id` is required for action='release'"},
                        is_error=True,
                    )
                owner_arg = str(args["owner_id"]).strip() if args.get("owner_id") not in (None, "") else None
                close_tab_arg = bool(args["close_tab"]) if args.get("close_tab") is not None else None
                force_rel = bool(args.get("force", False))
                res = await self.orchestrator.release_tab_lease(
                    tab_id_arg,
                    owner_id=owner_arg,
                    close_tab=close_tab_arg,
                    force=force_rel,
                )
                res["action"] = "release"
                return self._tool_result(res, is_error=not bool(res.get("ok")))
            if action == "release_owner":
                owner_arg = str(args.get("owner_id") or "").strip()
                close_ephemeral = bool(args.get("close_ephemeral", True))
                res = await self.orchestrator.release_owner_leases(owner_arg, close_ephemeral=close_ephemeral)
                res["action"] = "release_owner"
                return self._tool_result(res, is_error=not bool(res.get("ok")))
            if action == "leases":
                await self.orchestrator.reap_expired_leases(close_ephemeral=True)
                leases = self.orchestrator.list_tab_leases()
                return self._tool_result(
                    {
                        "ok": True,
                        "action": "leases",
                        "count": len(leases),
                        "leases": leases,
                        "active_tab_id": self.orchestrator.active_tab_id,
                    }
                )
            if action == "reap":
                close_ephemeral = bool(args.get("close_ephemeral", True))
                reaped = await self.orchestrator.reap_expired_leases(close_ephemeral=close_ephemeral)
                return self._tool_result(
                    {
                        "ok": True,
                        "action": "reap",
                        "reaped_count": len(reaped),
                        "reaped": reaped,
                        "active_tab_id": self.orchestrator.active_tab_id,
                    }
                )
            return self._tool_result(
                {"ok": False, "error": f"Unknown sky_tabs action: {action!r}"},
                is_error=True,
            )

        if name == "sky_observe":
            include_image = bool(args.get("include_image", False))
            inline_image_b64 = bool(args.get("inline_image_b64", False))
            node_id_arg = str(args["node_id"]).strip() if args.get("node_id") else None
            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") not in (None, "") else None
            all_tabs = bool(args.get("all_tabs", False))
            raw_max_w = args.get("max_image_width")
            max_image_width: int | None = None
            if raw_max_w is not None:
                try:
                    parsed_mw = int(raw_max_w)
                    if parsed_mw >= 64:
                        max_image_width = parsed_mw
                except (TypeError, ValueError):
                    max_image_width = None
            raw_save_arg = args.get("save_image_path")
            validated_save_path: Path | None = None
            if raw_save_arg is not None:
                try:
                    validated_save_path = validate_save_image_path(str(raw_save_arg))
                except ValueError as exc:
                    return self._tool_result(
                        {"ok": False, "status": "denied", "error": str(exc)},
                        is_error=True,
                    )
            parsed_region: BBoxPx | None = None
            raw_region = args.get("region")
            if isinstance(raw_region, (list, tuple)) and len(raw_region) == 4:
                try:
                    rx, ry, rw, rh = (int(raw_region[0]), int(raw_region[1]), int(raw_region[2]), int(raw_region[3]))
                    if rw > 0 and rh > 0:
                        parsed_region = BBoxPx(rx, ry, rw, rh)
                except (TypeError, ValueError):
                    parsed_region = None

            need_frame = include_image or inline_image_b64 or (validated_save_path is not None)
            include_delta = bool(args.get("include_delta", True))
            interactive_only = bool(args.get("interactive_only", False))
            prefer_main = bool(args.get("prefer_main", False))
            compact = bool(args.get("compact", False))
            filter_text = str(args.get("filter_text") or "").strip().lower()
            raw_max_nodes = args.get("max_nodes")
            max_nodes_cap: int | None = None
            if raw_max_nodes is not None:
                try:
                    parsed_cap = int(raw_max_nodes)
                    if parsed_cap > 0:
                        max_nodes_cap = parsed_cap
                except (TypeError, ValueError):
                    max_nodes_cap = None

            interactive_roles = frozenset(
                {
                    "button",
                    "link",
                    "textbox",
                    "searchbox",
                    "checkbox",
                    "combobox",
                    "menuitem",
                    "tab",
                    "radio",
                    "slider",
                }
            )

            def _is_interactive(n: dict[str, Any]) -> bool:
                return bool(
                    n.get("editable") is True
                    or n.get("focused") is True
                    or n.get("role") in interactive_roles
                )

            def _landmark_map_for_tab(tid: str | None) -> dict[str, str]:
                if not prefer_main:
                    return {}
                sessions = getattr(self.orchestrator, "_tab_sessions", None)
                sg = None
                if tid and isinstance(sessions, dict) and tid in sessions:
                    sg = getattr(sessions[tid], "scene_graph", None)
                if sg is None:
                    sg = getattr(self.orchestrator, "scene_graph", None)
                if sg is None:
                    return {}
                return {
                    nid: lm
                    for nid, node in sg.nodes.items()
                    if (lm := getattr(node, "landmark", ""))
                }

            def _landmark_rank(n: dict[str, Any], lmap: dict[str, str]) -> int:
                lm = lmap.get(str(n.get("id") or ""), "")
                if lm == "main":
                    return 0
                if lm == "chrome":
                    return 2
                return 1

            def _compact_node(n: dict[str, Any]) -> dict[str, Any]:
                out: dict[str, Any] = {
                    "id": n.get("id", ""),
                    "role": n.get("role", ""),
                    "label": n.get("label", ""),
                }
                if n.get("value"):
                    out["value"] = n["value"]
                if n.get("editable") is True:
                    out["editable"] = True
                if n.get("focused") is True:
                    out["focused"] = True
                if n.get("enabled") is False:
                    out["enabled"] = False
                if n.get("risk") and n.get("risk") != "safe":
                    out["risk"] = n["risk"]
                if n.get("dialog"):
                    out["dialog"] = n["dialog"]
                return out

            def _filter_nodes(
                raw_nodes_list: list[dict[str, Any]],
                *,
                landmark_map: dict[str, str] | None = None,
            ) -> list[dict[str, Any]]:
                lmap = landmark_map or {}
                out_nodes = list(raw_nodes_list)
                if interactive_only:
                    out_nodes = [n for n in out_nodes if _is_interactive(n)]
                if filter_text:
                    out_nodes = [
                        n
                        for n in out_nodes
                        if any(
                            filter_text in str(n.get(field) or "").lower()
                            for field in ("label", "value", "dialog", "id", "role")
                        )
                    ]
                if max_nodes_cap is not None and len(out_nodes) > max_nodes_cap:
                    if prefer_main:
                        ranked = sorted(
                            enumerate(out_nodes),
                            key=lambda item: (
                                0 if item[1].get("focused") is True else 1,
                                _landmark_rank(item[1], lmap),
                                0 if _is_interactive(item[1]) else 1,
                                item[0],
                            ),
                        )
                        kept = sorted(
                            ranked[:max_nodes_cap],
                            key=lambda item: (_landmark_rank(item[1], lmap), item[0]),
                        )
                        out_nodes = [item[1] for item in kept]
                    else:
                        ranked = sorted(
                            enumerate(out_nodes),
                            key=lambda item: (
                                0
                                if item[1].get("focused") is True
                                else (1 if _is_interactive(item[1]) else 2),
                                item[0],
                            ),
                        )
                        kept_indices = {idx for idx, _ in ranked[:max_nodes_cap]}
                        out_nodes = [n for idx, n in enumerate(out_nodes) if idx in kept_indices]
                elif prefer_main and lmap:
                    out_nodes = [
                        item[1]
                        for item in sorted(
                            enumerate(out_nodes),
                            key=lambda item: (_landmark_rank(item[1], lmap), item[0]),
                        )
                    ]
                if compact:
                    out_nodes = [_compact_node(n) for n in out_nodes]
                return out_nodes

            def _filter_delta(
                raw_delta: dict[str, Any],
                full_nodes: list[dict[str, Any]],
                *,
                landmark_map: dict[str, str] | None = None,
            ) -> dict[str, Any]:
                out_delta = dict(raw_delta)
                # On initial observation, `nodes` already contains the snapshot, so duplicating
                # all nodes in `delta.added` doubles payload size (especially for all_tabs=True).
                if out_delta.get("transition") == "initial":
                    raw_init_added = out_delta.pop("added", None)
                    if isinstance(raw_init_added, list) and raw_init_added:
                        out_delta["added_total"] = len(raw_init_added)

                has_filter = interactive_only or prefer_main or compact or bool(filter_text) or (max_nodes_cap is not None)
                if not has_filter:
                    return out_delta
                node_by_id = {str(n.get("id") or ""): n for n in full_nodes}

                raw_added = out_delta.get("added")
                if isinstance(raw_added, list) and raw_added:
                    filtered_added = _filter_nodes(raw_added, landmark_map=landmark_map)
                    if len(filtered_added) != len(raw_added):
                        out_delta["added_total"] = len(raw_added)
                    if filtered_added:
                        out_delta["added"] = filtered_added
                    else:
                        out_delta.pop("added", None)

                raw_updated = out_delta.get("updated")
                if isinstance(raw_updated, list) and raw_updated:
                    kept_updated: list[dict[str, Any]] = []
                    for item in raw_updated:
                        if not isinstance(item, dict):
                            continue
                        ref_node = node_by_id.get(str(item.get("id") or ""), item)
                        if interactive_only and not _is_interactive(ref_node):
                            continue
                        if filter_text and not any(
                            filter_text in str(ref_node.get(field) or item.get(field) or "").lower()
                            for field in ("label", "value", "dialog", "id", "role")
                        ):
                            continue
                        kept_updated.append(item)
                    if max_nodes_cap is not None and len(kept_updated) > max_nodes_cap:
                        kept_updated = kept_updated[:max_nodes_cap]
                    if len(kept_updated) != len(raw_updated):
                        out_delta["updated_total"] = len(raw_updated)
                    if kept_updated:
                        out_delta["updated"] = kept_updated
                    else:
                        out_delta.pop("updated", None)

                raw_removed = out_delta.get("removed")
                if isinstance(raw_removed, list) and max_nodes_cap is not None and len(raw_removed) > max_nodes_cap:
                    out_delta["removed_total"] = len(raw_removed)
                    out_delta["removed"] = raw_removed[:max_nodes_cap]

                return out_delta

            if all_tabs:
                tab_snaps = await self.orchestrator.observe_tabs(include_frame=include_image)
                thumb_w = max_image_width if max_image_width is not None else 640
                tab_payloads: list[dict[str, Any]] = []
                extra_multi: list[dict[str, Any]] = []
                for tab_meta, t_obs, t_delta in tab_snaps:
                    t_lmap = _landmark_map_for_tab(tab_meta.tab_id)
                    f_nodes = _filter_nodes(t_obs.nodes, landmark_map=t_lmap)
                    entry: dict[str, Any] = {
                        "tab_id": tab_meta.tab_id,
                        "index": tab_meta.index,
                        "active": tab_meta.active,
                        "title": t_obs.window_title or tab_meta.title,
                        "url": sanitize_page_url(t_obs.page_url or tab_meta.url),
                        "scene_revision": t_obs.scene_revision,
                        "nodes": f_nodes,
                        "total_node_count": len(t_obs.nodes),
                        "returned_node_count": len(f_nodes),
                    }
                    if not compact:
                        entry["focused_id"] = t_obs.focused_id
                        if t_obs.page_key:
                            entry["page_key"] = t_obs.page_key
                    elif t_obs.focused_id:
                        entry["focused_id"] = t_obs.focused_id
                    if include_delta:
                        entry["delta"] = _filter_delta(t_delta.to_wire_dict(), t_obs.nodes, landmark_map=t_lmap)
                    if include_image and t_obs.frame is not None:
                        img_bytes, img_w, img_h = await asyncio.to_thread(
                            _resize_frame_jpeg,
                            t_obs.frame.jpeg_bytes,
                            thumb_w,
                        )
                        entry["image"] = {
                            "mime_type": t_obs.frame.mime_type,
                            "width": img_w,
                            "height": img_h,
                        }
                        extra_multi.append(
                            {
                                "type": "image",
                                "data": base64.b64encode(img_bytes).decode("ascii"),
                                "mimeType": t_obs.frame.mime_type,
                            }
                        )
                    tab_payloads.append(entry)
                return self._tool_result(
                    {
                        "ok": True,
                        "all_tabs": True,
                        "active_tab_id": self.orchestrator.active_tab_id,
                        "tab_count": len(tab_payloads),
                        "tabs": tab_payloads,
                    },
                    extra_content=extra_multi,
                )

            try:
                obs, delta = await self.orchestrator.observe(
                    include_frame=need_frame,
                    region=parsed_region,
                    node_id=node_id_arg,
                    tab_id=tab_id_arg,
                )
            except KeyError as exc:
                return self._tool_result(
                    {"ok": False, "status": "error", "error": str(exc)},
                    is_error=True,
                )

            single_lmap = _landmark_map_for_tab(obs.tab_id or tab_id_arg)
            filtered_nodes = _filter_nodes(obs.nodes, landmark_map=single_lmap)

            if compact:
                payload: dict[str, Any] = {
                    "ok": True,
                    "scene_revision": obs.scene_revision,
                    "app": obs.app_name,
                    "window": obs.window_title,
                    "nodes": filtered_nodes,
                    "total_node_count": len(obs.nodes),
                    "returned_node_count": len(filtered_nodes),
                }
                if obs.focused_id:
                    payload["focused_id"] = obs.focused_id
            else:
                payload = {
                    "ok": True,
                    "scene_revision": obs.scene_revision,
                    "dhash": obs.dhash,
                    "timestamp": obs.timestamp,
                    "app": obs.app_name,
                    "window": obs.window_title,
                    "screen_size": [obs.screen_width, obs.screen_height],
                    "focused_id": obs.focused_id,
                    "nodes": filtered_nodes,
                    "total_node_count": len(obs.nodes),
                    "returned_node_count": len(filtered_nodes),
                }
            if include_delta:
                payload["delta"] = _filter_delta(delta.to_wire_dict(), obs.nodes, landmark_map=single_lmap)
            if obs.tab_id:
                payload["tab_id"] = obs.tab_id
            if not compact and obs.page_key:
                payload["page_key"] = obs.page_key
            sanitized_url = sanitize_page_url(obs.page_url)
            if sanitized_url:
                payload["page_url"] = sanitized_url
            extra: list[dict[str, Any]] = []
            if need_frame and obs.frame is not None:
                eff_bytes = obs.frame.jpeg_bytes
                eff_w = obs.frame.width
                eff_h = obs.frame.height
                if max_image_width is not None:
                    eff_bytes, eff_w, eff_h = await asyncio.to_thread(
                        _resize_frame_jpeg,
                        eff_bytes,
                        max_image_width,
                    )
                img_meta: dict[str, Any] = {
                    "mime_type": obs.frame.mime_type,
                    "width": eff_w,
                    "height": eff_h,
                }
                if obs.frame.crop_box is not None:
                    cb = obs.frame.crop_box
                    img_meta["crop_box"] = [cb.x, cb.y, cb.w, cb.h]
                if validated_save_path is not None:
                    validated_save_path.parent.mkdir(parents=True, exist_ok=True)
                    if validated_save_path.suffix.lower() == ".png":
                        with Image.open(io.BytesIO(eff_bytes)) as im:
                            png_buf = io.BytesIO()
                            im.save(png_buf, format="PNG")
                            validated_save_path.write_bytes(png_buf.getvalue())
                    else:
                        validated_save_path.write_bytes(eff_bytes)
                    img_meta["saved_path"] = str(validated_save_path)
                b64_img: str | None = None
                if inline_image_b64:
                    b64_img = base64.b64encode(eff_bytes).decode("ascii")
                    img_meta["data_b64"] = b64_img
                payload["image"] = img_meta
                if include_image:
                    if b64_img is None:
                        b64_img = base64.b64encode(eff_bytes).decode("ascii")
                    extra.append(
                        {
                            "type": "image",
                            "data": b64_img,
                            "mimeType": obs.frame.mime_type,
                        }
                    )
            return self._tool_result(payload, extra_content=extra)

        if name == "sky_diff":
            since_rev = int(args.get("since_rev", 0) or 0)
            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") not in (None, "") else None
            payload = self.orchestrator.diff_since(since_rev, tab_id=tab_id_arg)
            payload["ok"] = True
            return self._tool_result(payload)

        if name == "sky_act":
            # Security invariant: MCP callers can NEVER auto-confirm gated actions.
            if args.get("auto_confirm"):
                return self._tool_result(
                    {
                        "ok": False,
                        "status": "denied",
                        "error": "auto_confirm is forbidden for MCP callers",
                        "scene_revision": self.orchestrator.scene_graph.rev,
                    },
                    is_error=True,
                )

            mode_arg = str(args["mode"]) if args.get("mode") is not None else None
            owner_arg = str(args["owner_id"]).strip() if args.get("owner_id") not in (None, "") else None
            raw_tab_actions = args.get("tab_actions")
            if isinstance(raw_tab_actions, list) and raw_tab_actions:
                for item in raw_tab_actions:
                    if isinstance(item, dict) and item.get("auto_confirm"):
                        return self._tool_result(
                            {
                                "ok": False,
                                "status": "denied",
                                "error": "auto_confirm is forbidden for MCP callers",
                                "scene_revision": self.orchestrator.scene_graph.rev,
                            },
                            is_error=True,
                        )
                par_task = asyncio.create_task(
                    self.orchestrator.execute_parallel(
                        [dict(x) for x in raw_tab_actions if isinstance(x, dict)],
                        mode=mode_arg,
                        from_mcp=True,
                        owner_id=owner_arg,
                    )
                )
                self._cancellable_action_tasks.add(par_task)
                try:
                    results = await par_task
                except asyncio.CancelledError:
                    return self._tool_result(
                        {
                            "ok": False,
                            "status": "paused",
                            "detail": "Preempted by sky_stop",
                            "scene_revision": self.orchestrator.scene_graph.rev,
                            "results": [],
                        },
                        is_error=True,
                    )
                finally:
                    self._cancellable_action_tasks.discard(par_task)
                all_ok = all(bool(r.get("ok")) for r in results)
                return self._tool_result(
                    {
                        "ok": all_ok,
                        "parallel": True,
                        "active_tab_id": self.orchestrator.active_tab_id,
                        "results": results,
                    },
                    is_error=not all_ok,
                )

            raw_lines = args.get("lines")
            if isinstance(raw_lines, str):
                lines: list[str] | str = raw_lines
            elif isinstance(raw_lines, list):
                lines = [str(x) for x in raw_lines]
            else:
                return self._tool_result(
                    {"ok": False, "status": "error", "error": "`lines` (or `tab_actions`) must be provided"},
                    is_error=True,
                )

            scene_rev = args.get("scene_revision")
            parsed_rev = int(scene_rev) if scene_rev is not None else None
            expected_app = str(args.get("expected_app") or "").strip()
            expected_window = str(args.get("expected_window") or "").strip()
            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") not in (None, "") else None

            act_task = asyncio.create_task(
                self.orchestrator.execute_lines(
                    lines,
                    scene_revision=parsed_rev,
                    mode=mode_arg,
                    from_mcp=True,
                    expected_app=expected_app,
                    expected_window=expected_window,
                    tab_id=tab_id_arg,
                    owner_id=owner_arg,
                )
            )
            self._cancellable_action_tasks.add(act_task)
            try:
                outcomes = await act_task
            except asyncio.CancelledError:
                return self._tool_result(
                    {
                        "ok": False,
                        "status": "paused",
                        "detail": "Preempted by sky_stop",
                        "scene_revision": self.orchestrator.scene_graph.rev,
                        "outcomes": [],
                    },
                    is_error=True,
                )
            finally:
                self._cancellable_action_tasks.discard(act_task)

            all_ok = all(o.ok for o in outcomes)
            is_browser_platform = getattr(self.orchestrator.driver, "platform_name", "") == "browser"
            res_tab_id = (
                outcomes[-1].tab_id
                if outcomes and outcomes[-1].tab_id
                else (tab_id_arg or (self.orchestrator.active_tab_id if is_browser_platform else ""))
            )
            res_rev = (
                outcomes[-1].new_scene_revision
                if outcomes and outcomes[-1].new_scene_revision is not None
                else self.orchestrator.scene_graph.rev
            )
            act_payload: dict[str, Any] = {
                "ok": all_ok,
                "scene_revision": res_rev,
                "outcomes": [dataclasses.asdict(o) for o in outcomes],
            }
            if res_tab_id:
                act_payload["tab_id"] = res_tab_id
            return self._tool_result(act_payload, is_error=not all_ok)

        if name == "sky_guide":
            raw_lines = args.get("lines")
            if isinstance(raw_lines, str):
                lines = raw_lines
            elif isinstance(raw_lines, list):
                lines = [str(x) for x in raw_lines]
            else:
                return self._tool_result(
                    {"ok": False, "status": "error", "error": "`lines` must be a list of command strings"},
                    is_error=True,
                )
            outcomes = await self.orchestrator.execute_lines(
                lines,
                mode=ActionMode.GUIDE,
                from_mcp=True,
            )
            all_ok = all(o.ok for o in outcomes)
            return self._tool_result(
                {
                    "ok": all_ok,
                    "scene_revision": self.orchestrator.scene_graph.rev,
                    "outcomes": [dataclasses.asdict(o) for o in outcomes],
                },
                is_error=not all_ok,
            )

        if name == "sky_check":
            raw_qs = args.get("questions")
            if not isinstance(raw_qs, list):
                return self._tool_result(
                    {"ok": False, "error": "`questions` must be a list of strings or question objects"},
                    is_error=True,
                )
            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") not in (None, "") else None
            context_arg = str(args.get("context") or "")
            include_frame = bool(args.get("include_frame", True))
            include_scene = bool(args.get("include_scene", True))
            include_tabs = bool(args.get("include_tabs", False))
            timeout_s = float(args.get("timeout_s", 5.0) or 5.0)
            try:
                answers = await self.orchestrator.decide_questions(
                    raw_qs,
                    tab_id=tab_id_arg,
                    context=context_arg,
                    include_frame=include_frame,
                    include_scene=include_scene,
                    include_tabs=include_tabs,
                    timeout_s=timeout_s,
                )
            except (ValueError, KeyError) as exc:
                return self._tool_result({"ok": False, "error": str(exc)}, is_error=True)
            resolved_tid = getattr(self.orchestrator, "_last_decider_tab_id", "") or tab_id_arg or ""
            resolved_rev = (
                int(getattr(self.orchestrator, "_last_decider_scene_rev", self.orchestrator.scene_graph.rev))
                if resolved_tid
                else self.orchestrator.scene_graph.rev
            )
            payload_check: dict[str, Any] = {
                "ok": True,
                "scene_revision": resolved_rev,
                "answers": [dataclasses.asdict(a) for a in answers],
            }
            if resolved_tid:
                payload_check["tab_id"] = resolved_tid
            dec_diag = getattr(self.orchestrator.decider, "last_diagnostic", None)
            if isinstance(dec_diag, dict) and dec_diag:
                payload_check["diagnostic"] = dict(dec_diag)
            return self._tool_result(payload_check)

        if name == "sky_triage":
            goal_arg = str(args.get("goal") or "").strip()
            if not goal_arg:
                return self._tool_result({"ok": False, "error": "`goal` is required for sky_triage"}, is_error=True)
            raw_urls = args.get("urls")
            urls_arg = [str(u) for u in raw_urls] if isinstance(raw_urls, list) else []
            raw_subtasks = args.get("subtasks")
            subtasks_arg = [str(s) for s in raw_subtasks] if isinstance(raw_subtasks, list) else []
            max_workers = int(args.get("max_workers", 5) or 5)
            min_confidence = float(args.get("min_confidence", 0.60) if args.get("min_confidence") is not None else 0.60)
            force_decider = bool(args.get("force_decider", False))
            respect_intuition = False if force_decider else bool(args.get("respect_intuition", True))
            solo_threshold_s = float(args.get("solo_threshold_s", 120.0) or 120.0)
            elapsed_s = float(args.get("elapsed_s", 0.0) or 0.0)
            steps_taken = int(args.get("steps_taken", 0) or 0)
            discovered_items = int(args.get("discovered_items", 0) or 0)
            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") not in (None, "") else None
            include_tabs = bool(args.get("include_tabs", True))
            include_frame = bool(args.get("include_frame", False))
            context_arg = str(args.get("context") or "")
            timeout_s = float(args.get("timeout_s", 5.0) or 5.0)
            try:
                triage = await self.orchestrator.triage_task(
                    goal_arg,
                    urls=urls_arg,
                    subtasks=subtasks_arg,
                    max_workers=max_workers,
                    min_confidence=min_confidence,
                    tab_id=tab_id_arg,
                    include_tabs=include_tabs,
                    include_frame=include_frame,
                    context=context_arg,
                    timeout_s=timeout_s,
                    respect_intuition=respect_intuition,
                    solo_threshold_s=solo_threshold_s,
                    elapsed_s=elapsed_s,
                    steps_taken=steps_taken,
                    discovered_items=discovered_items,
                )
            except (ValueError, KeyError) as exc:
                return self._tool_result({"ok": False, "error": str(exc)}, is_error=True)
            triage_payload = triage.to_wire_dict()
            triage_payload["ok"] = True
            return self._tool_result(triage_payload)

        if name == "sky_stop":
            return self._tool_result(self.orchestrator.emergency_stop("mcp_stop"))

        if name == "sky_status":
            summary = await asyncio.to_thread(self.orchestrator.status_summary)
            return self._tool_result(summary)

        if name == "sky_board":
            action = str(args.get("action") or "status").strip().lower()
            compact = bool(args.get("compact", True))
            raw_port = args.get("port")
            port_arg: int | None = None
            if raw_port is not None:
                if isinstance(raw_port, bool):
                    return self._tool_result({"ok": False, "error": "port must be an integer"}, is_error=True)
                try:
                    port_arg = int(raw_port)
                    if not (0 <= port_arg <= 65535):
                        raise ValueError
                except (TypeError, ValueError):
                    return self._tool_result({"ok": False, "error": "port must be between 0 and 65535"}, is_error=True)

            async def _run_cancellable_board(coro: Any) -> Any:
                task = asyncio.create_task(coro)
                self._cancellable_action_tasks.add(task)
                try:
                    return await task
                finally:
                    self._cancellable_action_tasks.discard(task)

            def _board_state_payload(srv: LiveBoardServer) -> dict[str, Any]:
                snap = srv.hub.compact_snapshot() if compact else srv.hub.snapshot()
                return {
                    "ok": True,
                    "running": srv.is_running,
                    "board_url": srv.url,
                    **snap,
                }

            try:
                if action == "status":
                    srv = self._board_server
                    if srv is not None and srv.is_running:
                        return self._tool_result(_board_state_payload(srv), compact=compact)
                    return self._tool_result({"ok": True, "running": False, "board_url": ""}, compact=compact)

                if action == "stop":
                    self._shutdown_board_server()
                    return self._tool_result({"ok": True, "running": False, "stopped": True}, compact=compact)

                srv = self._ensure_board_server(port=port_arg)

                if action == "start":
                    session_body: dict[str, Any] = {
                        "reset": bool(args.get("reset", True)),
                        "phase": str(args.get("phase") or "running"),
                    }
                    if args.get("query") is not None:
                        session_body["query"] = str(args["query"])
                    if args.get("layout") is not None:
                        session_body["layout"] = str(args["layout"])
                    if args.get("phase_label") is not None:
                        session_body["phase_label"] = str(args["phase_label"])
                    srv.hub.update_session(session_body)

                    report_keys = ("heading", "cards", "card", "table_headers", "table_rows", "hint", "confirm_label", "confirm_state", "clear_cards")
                    if any(k in args for k in report_keys):
                        rep_sid = validate_slot_id(6 if args.get("slot") is None else args.get("slot"))
                        rep_body = {k: args[k] for k in report_keys if k in args}
                        if "label" in args and "slots" not in args:
                            rep_body["label"] = args["label"]
                        if "thought_line" in args and "slots" not in args:
                            rep_body["thought_line"] = args["thought_line"]
                        srv.hub.update_slot_report(rep_sid, rep_body)

                    results: list[dict[str, Any]] | None = None
                    if isinstance(args.get("slots"), list):
                        results = await _run_cancellable_board(
                            asyncio.to_thread(srv.hub.run_slots_parallel, "browse", args["slots"])
                        )
                    payload_out = _board_state_payload(srv)
                    payload_out["phase"] = payload_out["session"]["phase"]
                    if results is not None:
                        all_ok = all(bool(r.get("ok")) for r in results)
                        payload_out["ok"] = all_ok
                        payload_out["results"] = results
                        return self._tool_result(payload_out, is_error=not all_ok, compact=compact)
                    return self._tool_result(payload_out, compact=compact)

                if action in {"browse", "focus", "say"}:
                    if isinstance(args.get("slots"), list):
                        if action == "say":
                            results = await asyncio.to_thread(srv.hub.run_slots_parallel, action, args["slots"])
                        else:
                            results = await _run_cancellable_board(
                                asyncio.to_thread(srv.hub.run_slots_parallel, action, args["slots"])
                            )
                        all_ok = all(bool(r.get("ok")) for r in results)
                        payload_out = _board_state_payload(srv)
                        payload_out["ok"] = all_ok
                        payload_out["results"] = results
                        return self._tool_result(payload_out, is_error=not all_ok, compact=compact)

                    sid = validate_slot_id(args.get("slot"))
                    item_keys = (
                        "url",
                        "focus_text",
                        "scroll_y",
                        "thought_line",
                        "loading_thought",
                        "label",
                        "site_label",
                        "status",
                        "wait_s",
                        "x",
                        "y",
                        "click",
                    )
                    slot_body = {k: args[k] for k in item_keys if k in args}
                    if action == "browse":
                        slot_res = await _run_cancellable_board(
                            asyncio.to_thread(srv.hub.browse_slot, sid, slot_body)
                        )
                    elif action == "focus":
                        slot_res = await _run_cancellable_board(
                            asyncio.to_thread(srv.hub.focus_slot, sid, slot_body)
                        )
                    else:
                        slot_res = srv.hub.set_slot_say(sid, slot_body)
                    payload_out = _board_state_payload(srv)
                    payload_out["slot"] = sid
                    if slot_res.get("matched_text"):
                        payload_out["matched_text"] = slot_res["matched_text"]
                    return self._tool_result(payload_out, compact=compact)

                if action == "report":
                    rep_sid = validate_slot_id(6 if args.get("slot") is None else args.get("slot"))
                    report_keys = (
                        "heading",
                        "label",
                        "status",
                        "clear_cards",
                        "card",
                        "cards",
                        "table_headers",
                        "table_rows",
                        "hint",
                        "confirm_label",
                        "confirm_state",
                        "thought_line",
                    )
                    rep_body = {k: args[k] for k in report_keys if k in args}
                    srv.hub.update_slot_report(rep_sid, rep_body)
                    return self._tool_result(_board_state_payload(srv), compact=compact)

                if action == "standby":
                    if args.get("slot") is not None:
                        srv.hub.set_slot_standby(validate_slot_id(args["slot"]))
                    else:
                        srv.hub.set_all_standby()
                    return self._tool_result(_board_state_payload(srv), compact=compact)

                if action == "tiles":
                    tile_keys = ("display", "region", "layout", "count", "rects", "content_inset_top", "clear")
                    tile_body = {k: args[k] for k in tile_keys if k in args}
                    srv.hub.configure_tiles(tile_body)
                    return self._tool_result(_board_state_payload(srv), compact=compact)

                if action == "prompt":
                    prompt_body: dict[str, Any] = {
                        "text": str(args.get("text") or ""),
                        "source": str(args.get("source") or "mcp"),
                        "platform": str(args.get("platform") or "macos"),
                    }
                    res = srv.hub.ingest_prompt(prompt_body)
                    res["board_url"] = srv.url
                    return self._tool_result(res, compact=compact)

                if action == "prompts":
                    since = int(args.get("since_seq") or 0)
                    prompts = srv.hub.list_prompts(since_seq=since)
                    return self._tool_result(
                        {"ok": True, "board_url": srv.url, "count": len(prompts), "prompts": prompts},
                        compact=compact,
                    )

                return self._tool_result({"ok": False, "error": f"Unknown sky_board action: {action!r}"}, is_error=True)
            except asyncio.CancelledError:
                return self._tool_result(
                    {"ok": False, "status": "cancelled", "error": "Board operation cancelled"},
                    is_error=True,
                    compact=compact,
                )
            except (ValueError, KeyError, RuntimeError, OSError) as exc:
                return self._tool_result({"ok": False, "error": str(exc)}, is_error=True, compact=compact)

        raise KeyError(f"Unknown tool: {name!r}")

    async def _dispatch_message(self, msg: dict[str, Any], writer=None) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}

        if method == "notifications/initialized":
            if req_id is None:
                return None
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "initialize":
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "skygravity", "version": __version__},
            }
            return {"jsonrpc": "2.0", "id": req_id, "result": result} if req_id is not None else None

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}} if req_id is not None else None

        if method == "tools/list":
            result = {"tools": list(MCP_TOOLS)}
            return {"jsonrpc": "2.0", "id": req_id, "result": result} if req_id is not None else None

        if method == "tools/call":
            try:
                result = await self._handle_tool_call(params, writer)
                return {"jsonrpc": "2.0", "id": req_id, "result": result} if req_id is not None else None
            except KeyError as exc:
                if req_id is None:
                    return None
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": str(exc)},
                }
            except Exception as exc:
                if req_id is None:
                    return None
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": f"Tool execution error: {exc}"},
                }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method!r}"},
        }

    async def _dispatch_and_reply(self, msg: dict[str, Any], writer: Any) -> None:
        resp = await self._dispatch_message(msg, writer)
        if resp is not None and not asyncio.current_task().cancelling():
            try:
                await self._send_json(writer, resp)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    def _close_orchestrator_sync(self) -> None:
        self._shutdown_board_server()
        close_orch = getattr(self.orchestrator, "close", None)
        if callable(close_orch):
            try:
                close_orch()
                return
            except Exception:
                pass
        driver = getattr(self.orchestrator, "driver", None)
        close_drv = getattr(driver, "close", None)
        if callable(close_drv):
            try:
                close_drv()
            except Exception:
                pass

    async def serve_streams(
        self,
        reader: Any,
        writer: Any,
        *,
        close_on_exit: bool = False,
        shutdown_drain_s: float = 10.0,
    ) -> None:
        """Serve line-delimited JSON-RPC 2.0 MCP requests over async `reader`/`writer` streams."""
        cancelled = False
        request_tasks: dict[str | int, asyncio.Task[None]] = {}
        try:
            while True:
                raw_line = await reader.readline()
                if not raw_line:
                    break
                line = (
                    raw_line.decode("utf-8", errors="replace")
                    if isinstance(raw_line, (bytes, bytearray))
                    else str(raw_line)
                ).strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    try:
                        await self._send_json(
                            writer,
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {"code": -32700, "message": f"Parse error: {exc}"},
                            },
                        )
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                    continue

                if not isinstance(msg, dict):
                    try:
                        await self._send_json(
                            writer,
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {"code": -32600, "message": "Invalid Request"},
                            },
                        )
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                    continue

                if msg.get("method") == "notifications/cancelled":
                    params = msg.get("params")
                    req = params.get("requestId") if isinstance(params, dict) else None
                    if "id" not in msg and type(req) in (str, int):
                        candidate = request_tasks.get(req)
                        if candidate is not None and not candidate.done() and not candidate.cancelling():
                            candidate.cancel()
                    continue

                if self._is_priority_stop(msg):
                    try:
                        await self._handle_priority_stop(msg, writer)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                    continue

                req_id = msg.get("id")
                params = msg.get("params")
                cancellable = (msg.get("method") == "tools/call" and type(req_id) in (str, int)
                               and isinstance(params, dict) and params.get("name") in {"sky_batch", "sky_feed", "sky_board"})
                if cancellable and req_id in request_tasks:
                    await self._send_json(writer, {"jsonrpc": "2.0", "id": req_id,
                                                   "error": {"code": -32600, "message": "Request ID is already active"}})
                    continue
                task = asyncio.create_task(self._dispatch_and_reply(msg, writer))
                self._active_tasks.add(task)
                task.add_done_callback(self._active_tasks.discard)
                if cancellable:
                    request_tasks[req_id] = task

                    def unregister(done, key=req_id):
                        if request_tasks.get(key) is done:
                            request_tasks.pop(key)

                    task.add_done_callback(unregister)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            pending = list(self._active_tasks)
            if pending:
                if cancelled:
                    for t in pending:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                else:
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(*pending, return_exceptions=True),
                            timeout=max(0.5, float(shutdown_drain_s)),
                        )
                    except asyncio.TimeoutError:
                        for t in pending:
                            if not t.done():
                                t.cancel()
                        await asyncio.gather(*pending, return_exceptions=True)
            close_fn = getattr(writer, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            if close_on_exit:
                try:
                    await asyncio.to_thread(self._close_orchestrator_sync)
                except BaseException:
                    self._close_orchestrator_sync()

    async def serve_stdio(self, *, close_on_exit: bool = True) -> None:
        """Serve MCP over process stdin/stdout, cleaning up managed browser processes on EOF or signals."""
        loop = asyncio.get_running_loop()
        installed_signals: list[int] = []
        serve_task: asyncio.Task[None] | None = None

        def _on_term_signal() -> None:
            if serve_task is not None and not serve_task.done():
                serve_task.cancel()

        if sys.platform != "win32":
            for sig_name in ("SIGTERM", "SIGINT", "SIGHUP"):
                sig_val = getattr(signal, sig_name, None)
                if sig_val is None:
                    continue
                try:
                    loop.add_signal_handler(sig_val, _on_term_signal)
                    installed_signals.append(sig_val)
                except (NotImplementedError, RuntimeError, ValueError):
                    pass

        try:
            if sys.platform == "win32":
                # Windows ProactorEventLoop cannot register synchronous stdin/stdout
                # pipes with IOCP (raises OSError [WinError 6]); use thread-backed
                # readline + flushed binary stdout instead.
                class _ThreadStdinReader:
                    def __init__(self, stream: Any) -> None:
                        self._stream = stream

                    async def readline(self) -> bytes:
                        return await asyncio.to_thread(self._stream.readline)

                class _SyncStdoutWriter:
                    def __init__(self, stream: Any) -> None:
                        self._stream = stream

                    def write(self, data: bytes) -> None:
                        self._stream.write(data)

                    async def drain(self) -> None:
                        await asyncio.to_thread(self._stream.flush)

                    def close(self) -> None:
                        try:
                            self._stream.flush()
                        except Exception:
                            pass

                reader: Any = _ThreadStdinReader(sys.stdin.buffer)
                writer: Any = _SyncStdoutWriter(sys.stdout.buffer)
                serve_task = asyncio.create_task(
                    self.serve_streams(reader, writer, close_on_exit=False)
                )
                try:
                    await serve_task
                except asyncio.CancelledError:
                    pass
                finally:
                    writer.close()
                return

            reader = asyncio.StreamReader()
            protocol = asyncio.StreamReaderProtocol(reader)
            await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)

            write_transport, write_protocol = await loop.connect_write_pipe(
                asyncio.streams.FlowControlMixin,
                sys.stdout.buffer,
            )
            writer = asyncio.StreamWriter(write_transport, write_protocol, reader, loop)
            serve_task = asyncio.create_task(
                self.serve_streams(reader, writer, close_on_exit=False)
            )
            try:
                await serve_task
            except asyncio.CancelledError:
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass
        finally:
            for sig_val in installed_signals:
                try:
                    loop.remove_signal_handler(sig_val)
                except Exception:
                    pass
            if close_on_exit:
                self._close_orchestrator_sync()

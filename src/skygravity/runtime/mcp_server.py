"""Line-delimited JSON-RPC 2.0 MCP Server for SkyGravity with priority `sky_stop` preemption."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

from PIL import Image

from skygravity import __version__
from skygravity.core.contracts import ActionMode, BBoxPx
from skygravity.perception.page_profiles import sanitize_page_url
from skygravity.runtime.orchestrator import SkyGravityOrchestrator

_ALLOWED_CAPTURE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png"})
_SENSITIVE_PATH_SEGMENTS = frozenset(
    {
        "..",
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".git",
        ".config",
        ".agents",
        ".bashrc",
        ".zshrc",
        ".profile",
        ".bash_profile",
    }
)


def validate_save_image_path(raw_path: str, env: Mapping[str, str] | None = None) -> Path:
    """Validate and confine `save_image_path` to safe capture directories and image extensions."""
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError("save_image_path must be a non-empty valid path")

    raw_parts = Path(cleaned).parts
    if any(part in _SENSITIVE_PATH_SEGMENTS for part in raw_parts):
        raise ValueError(f"save_image_path contains forbidden path segment: {cleaned!r}")

    out_path = Path(cleaned).expanduser()
    if any(part in _SENSITIVE_PATH_SEGMENTS for part in out_path.parts):
        raise ValueError(f"save_image_path contains forbidden path segment: {cleaned!r}")

    if out_path.suffix.lower() not in _ALLOWED_CAPTURE_EXTENSIONS:
        raise ValueError("save_image_path must use .jpg, .jpeg, or .png extension")

    if out_path.is_symlink():
        raise ValueError("save_image_path must not be a symlink")
    if out_path.exists() and out_path.is_dir():
        raise ValueError("save_image_path must not be a directory")

    resolved_parent = out_path.parent.resolve()
    if any(part in _SENSITIVE_PATH_SEGMENTS for part in (*resolved_parent.parts, out_path.name)):
        raise ValueError(f"save_image_path resolves to a forbidden path segment: {resolved_parent}")

    safe_roots: list[Path] = [
        Path(tempfile.gettempdir()).resolve(),
        (Path.home() / ".cache" / "skygravity").resolve(),
        (Path.home() / ".skygravity").resolve(),
    ]
    tmp_root = Path("/tmp")
    if tmp_root.exists():
        safe_roots.append(tmp_root.resolve())

    environ = os.environ if env is None else env
    custom_dir = str(environ.get("SKYGRAVITY_CAPTURE_DIR") or "").strip()
    if custom_dir:
        safe_roots.append(Path(custom_dir).expanduser().resolve())

    cwd_resolved = Path.cwd().resolve()
    home_resolved = Path.home().resolve()
    if cwd_resolved != home_resolved:
        safe_roots.append(cwd_resolved)

    if not any(resolved_parent == root or resolved_parent.is_relative_to(root) for root in safe_roots):
        raise ValueError(f"save_image_path parent {resolved_parent} is outside allowed capture directories")

    return out_path

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "sky_observe",
        "description": "Capture the current Live UI Scene Graph snapshot, dHash, and optional screen/cropped frame.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_image": {
                    "type": "boolean",
                    "description": "Include JPEG image via MCP image content block when true (without duplicating base64 in JSON text).",
                    "default": False,
                },
                "node_id": {
                    "type": "string",
                    "description": "Optional SceneGraph node ID (#e_...) to crop the captured frame to that node/window.",
                },
                "region": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Optional [x, y, width, height] crop rectangle in logical screen pixels.",
                },
                "save_image_path": {
                    "type": "string",
                    "description": "Optional file path to save the captured/cropped JPEG on disk (avoids returning base64 in context when include_image is false).",
                },
                "inline_image_b64": {
                    "type": "boolean",
                    "description": "Legacy opt-in: also embed data_b64 inside the JSON text payload.",
                    "default": False,
                },
                "interactive_only": {
                    "type": "boolean",
                    "description": "When true, return only editable, focused, or interactive nodes to reduce payload size.",
                    "default": False,
                },
                "filter_text": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter against node label, value, dialog, id, or role.",
                },
                "max_nodes": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional positive cap on returned nodes (prioritizing focused and interactive nodes).",
                },
                "tab_id": {
                    "type": "string",
                    "description": "Optional CDP browser tab ID to observe in the background without stealing OS focus.",
                },
            },
        },
    },
    {
        "name": "sky_diff",
        "description": "Return compact SceneDeltas recorded since `since_rev`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_rev": {
                    "type": "integer",
                    "description": "Return deltas strictly newer than this revision.",
                    "default": 0,
                },
                "tab_id": {
                    "type": "string",
                    "description": "Optional CDP browser tab ID to inspect per-tab SceneDeltas.",
                },
            },
        },
    },
    {
        "name": "sky_act",
        "description": "Execute ordered SkyGravity DSL commands with stale-scene lock and 4-layer Safety Gate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered SkyGravity DSL command lines.",
                },
                "scene_revision": {
                    "type": "integer",
                    "description": "Expected SceneGraph revision for stale-scene protection.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["dry_run", "guide", "background", "drive"],
                    "description": "Execution mode override.",
                },
                "expected_app": {
                    "type": "string",
                    "description": "Optional expected foreground app substring; aborts with focus_mismatch if focus moved elsewhere.",
                },
                "expected_window": {
                    "type": "string",
                    "description": "Optional expected foreground window title substring; aborts with focus_mismatch if focus moved elsewhere.",
                },
                "tab_id": {
                    "type": "string",
                    "description": "Optional CDP browser tab ID to execute actions cursorlessly in the background.",
                },
            },
            "required": ["lines"],
        },
    },
    {
        "name": "sky_guide",
        "description": "Render non-destructive visual guidance annotations on the Overlay HUD.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Overlay drawing DSL lines (circle, box, label, step, clear).",
                }
            },
            "required": ["lines"],
        },
    },
    {
        "name": "sky_check",
        "description": "Batch one or more yes/no verification questions in a single gemini-decision-2 call.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Verification questions evaluated together in one request.",
                }
            },
            "required": ["questions"],
        },
    },
    {
        "name": "sky_stop",
        "description": "Priority emergency stop: immediately pre-empt active actions, release inputs, and clear overlay.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "sky_status",
        "description": "Return session state, mode, active window metadata, and latency telemetry (no secrets).",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "sky_tabs",
        "description": "List, open, close, or run concurrent parallel workflows across background CDP browser tabs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "open", "close", "batch_parallel"],
                    "description": "Tab lifecycle or parallel batch operation.",
                },
                "url": {
                    "type": "string",
                    "description": "Target HTTP(S) URL or 'about:blank' for action='open'.",
                },
                "tab_id": {
                    "type": "string",
                    "description": "Target CDP tab ID for action='close'.",
                },
                "background": {
                    "type": "boolean",
                    "description": "Open tab in background without stealing active focus (default true).",
                    "default": True,
                },
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tab_id": {"type": "string"},
                            "url": {"type": "string"},
                            "lines": {"type": "array", "items": {"type": "string"}},
                            "scene_revision": {"type": "integer"},
                            "observe_after": {"type": "boolean"},
                            "close_when_done": {"type": "boolean"},
                            "interactive_only": {"type": "boolean"},
                        },
                    },
                    "description": "Per-tab workflow specs executed concurrently via asyncio.gather for action='batch_parallel'.",
                },
            },
            "required": ["action"],
        },
    },
)


class SkyGravityMCPServer:
    """Async line-delimited JSON-RPC 2.0 MCP server with out-of-band `sky_stop` preemption."""

    def __init__(self, orchestrator: SkyGravityOrchestrator) -> None:
        self.orchestrator = orchestrator
        self._write_lock = asyncio.Lock()
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._cancellable_action_tasks: set[asyncio.Task[Any]] = set()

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
        extra_content: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = [
            {"type": "text", "text": json.dumps(payload, ensure_ascii=False)}
        ]
        if extra_content:
            content.extend(extra_content)
        return {
            "content": content,
            "structuredContent": payload,
            "isError": is_error,
        }

    async def _handle_priority_stop(self, msg: dict[str, Any], writer: Any) -> None:
        stop_summary = self.orchestrator.emergency_stop("mcp_stop")
        for task in list(self._cancellable_action_tasks):
            if not task.done():
                task.cancel()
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

    async def _handle_tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name", "") or "")
        args = params.get("arguments")
        if not isinstance(args, dict):
            args = {}

        if name == "sky_observe":
            include_image = bool(args.get("include_image", False))
            inline_image_b64 = bool(args.get("inline_image_b64", False))
            node_id_arg = str(args["node_id"]).strip() if args.get("node_id") else None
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
            interactive_only = bool(args.get("interactive_only", False))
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

            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") else None
            try:
                if tab_id_arg:
                    obs, delta = await self.orchestrator.observe_tab(
                        tab_id_arg,
                        include_frame=need_frame,
                        region=parsed_region,
                        node_id=node_id_arg,
                    )
                else:
                    obs, delta = await self.orchestrator.observe(
                        include_frame=need_frame,
                        region=parsed_region,
                        node_id=node_id_arg,
                    )
            except (KeyError, ValueError, RuntimeError) as exc:
                return self._tool_result(
                    {"ok": False, "status": "error", "error": str(exc)},
                    is_error=True,
                )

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

            filtered_nodes = list(obs.nodes)
            if interactive_only:
                filtered_nodes = [n for n in filtered_nodes if _is_interactive(n)]
            if filter_text:
                filtered_nodes = [
                    n
                    for n in filtered_nodes
                    if any(
                        filter_text in str(n.get(field) or "").lower()
                        for field in ("label", "value", "dialog", "id", "role")
                    )
                ]
            if max_nodes_cap is not None and len(filtered_nodes) > max_nodes_cap:
                ranked = sorted(
                    enumerate(filtered_nodes),
                    key=lambda item: (
                        0
                        if item[1].get("focused") is True
                        else (1 if _is_interactive(item[1]) else 2),
                        item[0],
                    ),
                )
                kept_indices = {idx for idx, _ in ranked[:max_nodes_cap]}
                filtered_nodes = [
                    n for idx, n in enumerate(filtered_nodes) if idx in kept_indices
                ]

            payload: dict[str, Any] = {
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
                "delta": delta.to_wire_dict(),
            }
            if tab_id_arg:
                payload["tab_id"] = tab_id_arg
            if obs.page_key:
                payload["page_key"] = obs.page_key
            sanitized_url = sanitize_page_url(obs.page_url)
            if sanitized_url:
                payload["page_url"] = sanitized_url
            extra: list[dict[str, Any]] = []
            if need_frame and obs.frame is not None:
                img_meta: dict[str, Any] = {
                    "mime_type": obs.frame.mime_type,
                    "width": obs.frame.width,
                    "height": obs.frame.height,
                }
                if obs.frame.crop_box is not None:
                    cb = obs.frame.crop_box
                    img_meta["crop_box"] = [cb.x, cb.y, cb.w, cb.h]
                if validated_save_path is not None:
                    validated_save_path.parent.mkdir(parents=True, exist_ok=True)
                    if validated_save_path.suffix.lower() == ".png":
                        with Image.open(io.BytesIO(obs.frame.jpeg_bytes)) as im:
                            png_buf = io.BytesIO()
                            im.save(png_buf, format="PNG")
                            validated_save_path.write_bytes(png_buf.getvalue())
                    else:
                        validated_save_path.write_bytes(obs.frame.jpeg_bytes)
                    img_meta["saved_path"] = str(validated_save_path)
                b64_img: str | None = None
                if inline_image_b64:
                    b64_img = obs.frame.b64()
                    img_meta["data_b64"] = b64_img
                payload["image"] = img_meta
                if include_image:
                    if b64_img is None:
                        b64_img = obs.frame.b64()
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
            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") else None
            try:
                if tab_id_arg:
                    payload = self.orchestrator.diff_tab_since(tab_id_arg, since_rev)
                else:
                    payload = self.orchestrator.diff_since(since_rev)
            except (KeyError, ValueError, RuntimeError) as exc:
                return self._tool_result(
                    {"ok": False, "status": "error", "error": str(exc)},
                    is_error=True,
                )
            payload["ok"] = True
            return self._tool_result(payload)

        if name == "sky_act":
            tab_id_arg = str(args["tab_id"]).strip() if args.get("tab_id") else None
            cur_rev = (
                self.orchestrator.get_tab_session(tab_id_arg).scene_graph.rev
                if tab_id_arg
                else self.orchestrator.scene_graph.rev
            )
            # Security invariant: MCP callers can NEVER auto-confirm gated actions.
            if args.get("auto_confirm"):
                return self._tool_result(
                    {
                        "ok": False,
                        "status": "denied",
                        "error": "auto_confirm is forbidden for MCP callers",
                        "scene_revision": cur_rev,
                    },
                    is_error=True,
                )

            raw_lines = args.get("lines")
            if isinstance(raw_lines, str):
                lines: list[str] | str = raw_lines
            elif isinstance(raw_lines, list):
                lines = [str(x) for x in raw_lines]
            else:
                return self._tool_result(
                    {"ok": False, "status": "error", "error": "`lines` must be a list of command strings"},
                    is_error=True,
                )

            scene_rev = args.get("scene_revision")
            parsed_rev = int(scene_rev) if scene_rev is not None else None
            mode_arg = str(args["mode"]) if args.get("mode") is not None else None
            expected_app = str(args.get("expected_app") or "").strip()
            expected_window = str(args.get("expected_window") or "").strip()

            if tab_id_arg:
                act_coro = self.orchestrator.execute_tab_lines(
                    tab_id_arg,
                    lines,
                    scene_revision=parsed_rev,
                    from_mcp=True,
                )
            else:
                act_coro = self.orchestrator.execute_lines(
                    lines,
                    scene_revision=parsed_rev,
                    mode=mode_arg,
                    from_mcp=True,
                    expected_app=expected_app,
                    expected_window=expected_window,
                )

            act_task = asyncio.create_task(act_coro)
            self._cancellable_action_tasks.add(act_task)
            try:
                outcomes = await act_task
            except asyncio.CancelledError:
                after_rev = (
                    self.orchestrator.get_tab_session(tab_id_arg).scene_graph.rev
                    if tab_id_arg
                    else self.orchestrator.scene_graph.rev
                )
                return self._tool_result(
                    {
                        "ok": False,
                        "status": "paused",
                        "detail": "Preempted by sky_stop",
                        "scene_revision": after_rev,
                        "outcomes": [],
                    },
                    is_error=True,
                )
            except (KeyError, ValueError, RuntimeError) as exc:
                return self._tool_result(
                    {"ok": False, "status": "error", "error": str(exc)},
                    is_error=True,
                )
            finally:
                self._cancellable_action_tasks.discard(act_task)

            after_rev = (
                self.orchestrator.get_tab_session(tab_id_arg).scene_graph.rev
                if tab_id_arg
                else self.orchestrator.scene_graph.rev
            )
            all_ok = all(o.ok for o in outcomes)
            act_payload: dict[str, Any] = {
                "ok": all_ok,
                "scene_revision": after_rev,
                "outcomes": [dataclasses.asdict(o) for o in outcomes],
            }
            if tab_id_arg:
                act_payload["tab_id"] = tab_id_arg
            return self._tool_result(act_payload, is_error=not all_ok)

        if name == "sky_tabs":
            # Security invariant: MCP callers can NEVER auto-confirm gated actions.
            raw_tasks_check = args.get("tasks")
            has_task_auto_confirm = isinstance(raw_tasks_check, list) and any(
                isinstance(t, Mapping) and t.get("auto_confirm") for t in raw_tasks_check
            )
            if args.get("auto_confirm") or has_task_auto_confirm:
                return self._tool_result(
                    {
                        "ok": False,
                        "status": "denied",
                        "error": "auto_confirm is forbidden for MCP callers",
                    },
                    is_error=True,
                )

            action = str(args.get("action") or "").strip().lower()
            try:
                if action == "list":
                    tabs = await self.orchestrator.list_tabs(force=True)
                    return self._tool_result(
                        {"ok": True, "action": "list", "tabs": tabs, "count": len(tabs)}
                    )
                if action == "open":
                    url = str(args.get("url") or "about:blank").strip() or "about:blank"
                    background = bool(args.get("background", True))
                    tab = await self.orchestrator.open_tab(url, background=background)
                    return self._tool_result({"ok": True, "action": "open", "tab": tab})
                if action == "close":
                    tid = str(args.get("tab_id") or "").strip()
                    if not tid:
                        return self._tool_result(
                            {"ok": False, "action": "close", "status": "error", "error": "`tab_id` is required"},
                            is_error=True,
                        )
                    closed = await self.orchestrator.close_tab(tid)
                    return self._tool_result(
                        {"ok": closed, "action": "close", "tab_id": tid},
                        is_error=not closed,
                    )
                if action == "batch_parallel":
                    raw_tasks = args.get("tasks")
                    if not isinstance(raw_tasks, list):
                        return self._tool_result(
                            {
                                "ok": False,
                                "action": "batch_parallel",
                                "status": "error",
                                "error": "`tasks` must be a list of task objects",
                            },
                            is_error=True,
                        )
                    batch_task = asyncio.create_task(
                        self.orchestrator.run_parallel_tabs(raw_tasks, from_mcp=True)
                    )
                    self._cancellable_action_tasks.add(batch_task)
                    try:
                        res = await batch_task
                    except asyncio.CancelledError:
                        return self._tool_result(
                            {
                                "ok": False,
                                "action": "batch_parallel",
                                "status": "paused",
                                "detail": "Preempted by sky_stop",
                                "results": [],
                            },
                            is_error=True,
                        )
                    finally:
                        self._cancellable_action_tasks.discard(batch_task)
                    res["action"] = "batch_parallel"
                    return self._tool_result(res, is_error=not bool(res.get("ok")))
                return self._tool_result(
                    {"ok": False, "status": "error", "error": f"Unknown sky_tabs action: {action!r}"},
                    is_error=True,
                )
            except ValueError as exc:
                return self._tool_result(
                    {"ok": False, "action": action, "status": "denied", "error": str(exc)},
                    is_error=True,
                )
            except (KeyError, RuntimeError) as exc:
                return self._tool_result(
                    {"ok": False, "action": action, "status": "error", "error": str(exc)},
                    is_error=True,
                )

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
                    {"ok": False, "error": "`questions` must be a list of strings"},
                    is_error=True,
                )
            answers = await self.orchestrator.check_questions([str(q) for q in raw_qs])
            payload_check: dict[str, Any] = {
                "ok": True,
                "scene_revision": self.orchestrator.scene_graph.rev,
                "answers": [dataclasses.asdict(a) for a in answers],
            }
            dec_diag = getattr(self.orchestrator.decider, "last_diagnostic", None)
            if isinstance(dec_diag, dict) and dec_diag:
                payload_check["diagnostic"] = dict(dec_diag)
            return self._tool_result(payload_check)

        if name == "sky_stop":
            return self._tool_result(self.orchestrator.emergency_stop("mcp_stop"))

        if name == "sky_status":
            return self._tool_result(self.orchestrator.status_summary())

        raise KeyError(f"Unknown tool: {name!r}")

    async def _dispatch_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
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
                result = await self._handle_tool_call(params)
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
        resp = await self._dispatch_message(msg)
        if resp is not None:
            await self._send_json(writer, resp)

    async def serve_streams(self, reader: Any, writer: Any) -> None:
        """Serve line-delimited JSON-RPC 2.0 MCP requests over async `reader`/`writer` streams."""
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
                    await self._send_json(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": f"Parse error: {exc}"},
                        },
                    )
                    continue

                if not isinstance(msg, dict):
                    await self._send_json(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Invalid Request"},
                        },
                    )
                    continue

                if self._is_priority_stop(msg):
                    await self._handle_priority_stop(msg, writer)
                    continue

                task = asyncio.create_task(self._dispatch_and_reply(msg, writer))
                self._active_tasks.add(task)
                task.add_done_callback(self._active_tasks.discard)
        finally:
            if self._active_tasks:
                await asyncio.gather(*list(self._active_tasks), return_exceptions=True)
            close_fn = getattr(writer, "close", None)
            if callable(close_fn):
                close_fn()

    async def serve_stdio(self) -> None:
        """Serve MCP over process stdin/stdout."""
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
            try:
                await self.serve_streams(reader, writer)
            finally:
                writer.close()
            return

        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)

        write_transport, write_protocol = await loop.connect_write_pipe(
            asyncio.streams.FlowControlMixin,
            sys.stdout.buffer,
        )
        writer = asyncio.StreamWriter(write_transport, write_protocol, reader, loop)
        try:
            await self.serve_streams(reader, writer)
        finally:
            writer.close()

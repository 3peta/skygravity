"""Line-delimited JSON-RPC 2.0 MCP Server for SkyGravity with priority `sky_stop` preemption."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import io
import json
import os
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping

from PIL import Image

from skygravity import __version__
from skygravity.core.contracts import ActionMode, BBoxPx
from skygravity.perception.page_profiles import sanitize_page_url
from skygravity.runtime.orchestrator import SkyGravityOrchestrator


def _resize_frame_jpeg(jpeg_bytes: bytes, max_width: int, *, quality: int = 68) -> tuple[bytes, int, int]:
    """Downscale a JPEG frame proportionally when wider than `max_width`."""
    with Image.open(io.BytesIO(jpeg_bytes)) as im:
        w, h = im.size
        if w <= max_width or max_width <= 0:
            return (jpeg_bytes, w, h)
        ratio = max_width / float(w)
        new_w = max(1, int(round(w * ratio)))
        new_h = max(1, int(round(h * ratio)))
        resized = im.convert("RGB").resize((new_w, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        resized.save(buf, format="JPEG", quality=max(30, min(90, int(quality))), optimize=True)
        return (buf.getvalue(), new_w, new_h)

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
                    "description": "Optional CDP browser tab ID, prefix, numeric index, or title/URL query to observe without switching active tab.",
                },
                "all_tabs": {
                    "type": "boolean",
                    "description": "When true, concurrently observe all open CDP browser tabs and return per-tab snapshots.",
                    "default": False,
                },
                "max_image_width": {
                    "type": "integer",
                    "minimum": 64,
                    "description": "Optional max pixel width for returned JPEG frames (defaults to 640px when all_tabs=true to keep payloads compact).",
                },
                "include_delta": {
                    "type": "boolean",
                    "description": "Include the SceneDelta object in the response (default: true). When interactive_only/filter_text/max_nodes are set, delta.added/updated are also filtered and capped; set include_delta=false to omit delta entirely.",
                    "default": True,
                },
                "prefer_main": {
                    "type": "boolean",
                    "description": "When true, prioritize nodes inside <main>/[role=main]/<article> landmarks ahead of <nav>/<header>/<footer>/<aside> chrome when ordering and capping via max_nodes.",
                    "default": False,
                },
                "compact": {
                    "type": "boolean",
                    "description": "When true, strip coordinates (norm_box) and redundant metadata from returned nodes and tab envelopes to minimize payload size for multi-tab reading while keeping actionable node IDs and risk flags.",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "sky_tabs",
        "description": (
            "Manage multiple concurrent Chromium browser tabs and exclusive worker tab leases via CDP "
            "(list, open, switch, close, lease, renew, release, release_owner, leases, reap)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "open", "switch", "close", "lease", "renew", "release", "release_owner", "leases", "reap"],
                    "description": "Tab or lease operation to perform (default: 'list').",
                    "default": "list",
                },
                "url": {
                    "type": "string",
                    "description": "Single URL to open when action='open' or action='lease' (defaults to 'about:blank').",
                },
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of URLs to open concurrently in separate tabs when action='open'.",
                },
                "tab_id": {
                    "type": "string",
                    "description": "Target tab ID, prefix, numeric index, or title/URL query for switch/close/lease/renew/release.",
                },
                "owner_id": {
                    "type": "string",
                    "description": "Worker/agent identifier owning an exclusive tab lease (required for lease/renew/release_owner).",
                },
                "auto_close": {
                    "type": "boolean",
                    "description": "When true, automatically close the tab on lease release or TTL expiry (defaults to true for newly opened leased tabs, false for pre-existing tabs).",
                },
                "close_tab": {
                    "type": "boolean",
                    "description": "Optional explicit override for whether action='release' closes the tab.",
                },
                "close_ephemeral": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true with action='release_owner' or 'reap', auto-close ephemeral worker tabs.",
                },
                "ttl_s": {
                    "type": "number",
                    "default": 180.0,
                    "description": "Lease TTL in seconds before automatic orphan reaping (1..3600, default: 180).",
                },
                "label": {
                    "type": "string",
                    "description": "Optional human-readable worker role or subtask label stored on the lease.",
                },
                "background": {
                    "type": "boolean",
                    "description": "When true with action='open' or 'lease', keep the current active tab focused while opening new tab(s) in the background (default: true).",
                    "default": True,
                },
                "new_window": {
                    "type": "boolean",
                    "description": "When true with action='open', isolate newly opened tab(s) in a separate browser window via CDP Target.createTarget(newWindow=true).",
                    "default": False,
                },
                "wait_until": {
                    "type": "string",
                    "enum": ["none", "domcontentloaded", "load", "networkidle"],
                    "description": "Page load readiness to wait for when opening a tab (default: 'domcontentloaded').",
                    "default": "domcontentloaded",
                },
                "wait_timeout_s": {
                    "type": "number",
                    "minimum": 0.2,
                    "description": "Max seconds to wait for page load readiness (default: 8.0).",
                    "default": 8.0,
                },
                "refresh": {
                    "type": "boolean",
                    "description": "Bypass CDP tab-list cache for action='list' (default: true).",
                    "default": True,
                },
                "force": {
                    "type": "boolean",
                    "description": "Force release/close across lease owners (default: false). If explicitly passed to action='list' without 'refresh', also controls cache bypass.",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "sky_diff",
        "description": "Return compact SceneDeltas recorded since `since_rev` (optionally scoped to `tab_id`).",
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
                    "description": "Optional CDP browser tab ID to inspect deltas for a specific tab.",
                },
            },
        },
    },
    {
        "name": "sky_act",
        "description": "Execute ordered SkyGravity DSL commands (single tab or parallel multi-tab batch) with stale-scene lock, exclusive tab-lease check, and 4-layer Safety Gate.",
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
                    "description": "Optional CDP browser tab ID, prefix, index, or title/URL query to act on without switching focus.",
                },
                "owner_id": {
                    "type": "string",
                    "description": "Optional worker/agent owner_id required when acting on an exclusively leased tab.",
                },
                "tab_actions": {
                    "type": "array",
                    "description": "Optional parallel multi-tab batch: each item specifies {tab_id, lines, scene_revision?, mode?, owner_id?} executed concurrently.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "tab_id": {"type": "string"},
                            "lines": {"type": "array", "items": {"type": "string"}},
                            "scene_revision": {"type": "integer"},
                            "mode": {"type": "string", "enum": ["dry_run", "guide", "background", "drive"]},
                            "owner_id": {"type": "string"},
                        },
                        "required": ["tab_id", "lines"],
                    },
                },
            },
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
        "description": (
            "Ask the fast decision model (gemini-decision-2 / configured decider) one or more yes/no, "
            "multi-choice, or risk_score questions in a single low-latency batched call. "
            "Supports optional tab_id targeting, extra context, open-tab listing, and text-only mode (include_frame=false)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "kind": {"type": "string", "enum": ["yes_no", "choice", "risk_score"]},
                                    "prompt": {"type": "string"},
                                    "options": {"type": "array", "items": {"type": "string"}},
                                },
                                "required": ["prompt"],
                            },
                        ]
                    },
                    "description": (
                        "List of plain yes/no question strings or structured decision objects "
                        "({name, kind: 'yes_no'|'choice'|'risk_score', prompt, options})."
                    ),
                },
                "tab_id": {
                    "type": "string",
                    "description": "Optional browser tab ID whose SceneGraph/frame should be inspected.",
                },
                "context": {
                    "type": "string",
                    "description": "Optional extra context text from the working agent.",
                },
                "include_frame": {
                    "type": "boolean",
                    "default": True,
                    "description": "Attach latest screenshot frame (set false for fastest zero-image text decisions).",
                },
                "include_scene": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include SceneGraph summary for the active or target tab.",
                },
                "include_tabs": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include sanitized open browser tabs list in decision context.",
                },
                "timeout_s": {
                    "type": "number",
                    "default": 5.0,
                    "description": "Decision model timeout in seconds (0.5..30.0).",
                },
            },
            "required": ["questions"],
        },
    },
    {
        "name": "sky_triage",
        "description": (
            "Pre-flight (and mid-task) task triage: runs a 0ms System-1 intuition check first "
            "(skipping the decision model for small tasks estimated < 2 min solo), and invokes the fast "
            "decision model when solo work looks >= solo_threshold_s or escalated mid-task to recommend "
            "execution_mode ('single_tab' | 'batch_tabs' | 'multi_agent'), recommended_agents (1..max_workers), "
            "side_effect_policy, and needs_visual_check."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "Natural-language task goal to triage before execution.",
                },
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional candidate URLs involved in the task (query secrets are auto-sanitized).",
                },
                "subtasks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional explicit subtasks or target items already identified.",
                },
                "max_workers": {
                    "type": "integer",
                    "default": 5,
                    "description": "Upper bound on recommended parallel worker agents (1..10, also capped by max_tabs).",
                },
                "min_confidence": {
                    "type": "number",
                    "default": 0.6,
                    "description": "Fail-closed confidence threshold (0.0..1.0) required to recommend multi_agent fan-out.",
                },
                "respect_intuition": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true (default), small tasks (< solo_threshold_s) return act_now in 0ms without calling the remote decider.",
                },
                "force_decider": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, bypass the 0ms intuition shortcut and always consult the decision model.",
                },
                "solo_threshold_s": {
                    "type": "number",
                    "default": 120.0,
                    "description": "Estimated solo wall-clock seconds above which the intuition gate triggers planning (default: 120s).",
                },
                "elapsed_s": {
                    "type": "number",
                    "default": 0.0,
                    "description": "Optional elapsed seconds so far for mid-task escalation checks.",
                },
                "steps_taken": {
                    "type": "integer",
                    "default": 0,
                    "description": "Optional turns already taken for mid-task escalation checks.",
                },
                "discovered_items": {
                    "type": "integer",
                    "default": 0,
                    "description": "Optional count of newly discovered links/items on the page for mid-task escalation checks.",
                },
                "tab_id": {
                    "type": "string",
                    "description": "Optional tab ID to include scene/frame context from.",
                },
                "include_tabs": {
                    "type": "boolean",
                    "default": True,
                    "description": "Include sanitized currently open tabs in triage context.",
                },
                "include_frame": {
                    "type": "boolean",
                    "default": False,
                    "description": "Attach latest screenshot frame (default false for lowest latency).",
                },
                "context": {
                    "type": "string",
                    "description": "Optional extra context or constraints from the working agent.",
                },
                "timeout_s": {
                    "type": "number",
                    "default": 5.0,
                    "description": "Decision model timeout in seconds (0.5..30.0).",
                },
            },
            "required": ["goal"],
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
        "description": "Return session state, mode, active window/tab metadata, open tabs, and latency telemetry (no secrets).",
        "inputSchema": {
            "type": "object",
            "properties": {},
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
            try:
                await self._send_json(writer, resp)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    def _close_orchestrator_sync(self) -> None:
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

                if self._is_priority_stop(msg):
                    try:
                        await self._handle_priority_stop(msg, writer)
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                    continue

                task = asyncio.create_task(self._dispatch_and_reply(msg, writer))
                self._active_tasks.add(task)
                task.add_done_callback(self._active_tasks.discard)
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

"""MCP tool schemas, protocol version, and capture/image safety helpers for SkyGravity."""

from __future__ import annotations

import io
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping

from PIL import Image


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
        "name": "sky_feed",
        "description": (
            "Read visible labels in URL priority order, exact deduplication, up to 40 per URL. "
            "Use target for a requested count, limit only for an upper bound. Quotas are per-URL caps. "
            "On needs_confirmation ask the user the question with options and actual counts. "
            "Never auto-relax. Only after explicit selection repeat original arguments with cursor "
            "and choice. For expand find additional URLs and start a new search without cursor or choice. "
            "Only criterion sends labels to configured decider for ranking within each URL. "
            "min_score is an uncalibrated relevance cutoff. audit adds selection counts and source indices. "
            "Reuse cursor with identical options. items resets state, same keeps it, order replaces it "
            "with old zero-based indices or new strings. polls>1 requires _meta.progressToken. "
            "Progress JSON is incremental, final result relative to original input cursor."
        ),
        "inputSchema": {
            "type": "object", "required": ["urls"], "additionalProperties": False,
            "properties": {
                "urls": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string"}},
                "filter_text": {"type": "string", "minLength": 1, "maxLength": 500},
                "limit": {"type": "integer", "minimum": 1, "maximum": 320},
                "target": {"type": "integer", "minimum": 1, "maximum": 320},
                "choice": {"enum": ["keep", "similar", "lower_score", "both"]},
                "quotas": {"type": "array", "minItems": 1, "maxItems": 8,
                           "items": {"type": "integer", "minimum": 1, "maximum": 40}},
                "criterion": {"type": "string", "minLength": 1, "maxLength": 500},
                "min_score": {"type": "number", "minimum": 0, "maximum": 1},
                "audit": {"type": "boolean"},
                "cursor": {"type": "string"},
                "policy": {
                    "type": "object", "additionalProperties": False,
                    "description": "Filter before classification. all scans supplied URLs, first stops at limit in source order. yen sorts single JPY prices ascending. criterion needs min_score. accept_any skips classification for known matches. near_titles is approximate.",
                    "properties": {
                        "stop": {"enum": ["all", "first"]},
                        "sort": {"enum": ["source", "yen"]},
                        "near_titles": {"type": "boolean"},
                        "dispatch": {"enum": ["agents", "batch", "microbatch", "auto"], "default": "agents",
                                     "description": "auto pools until deadline or capacity, agents decides per tab, batch pools all, microbatch uses timed groups. first stays sequential."},
                        "window_ms": {"type": "integer", "minimum": 1, "maximum": 500,
                                      "description": "From first arrival. Defaults to 50 ms for microbatch and 100 ms for auto."},
                        **{name: {"type": "array", "items": {"type": "string", "maxLength": 128},
                                  "minItems": 1, "maxItems": 32}
                           for name in ("require_any", "reject_any", "accept_any")},
                    },
                },
                "polls": {"type": "integer", "minimum": 1, "maximum": 12},
                "interval_s": {"type": "integer", "minimum": 1, "maximum": 60}
            },
        },
    },
    {
        "name": "sky_batch",
        "description": (
            "Run independent jobs in temporary background tabs on managed headless Chromium. "
            "Tabs share cookies. URL alone reads visible labels. Optional lines run fixed DSL actions "
            "(click, double, focus, fill, scroll, wait). Only goal invokes the configured planner. "
            "Results follow input order. Lite returns text plus nonempty summary and true truncation. "
            "Full or failed batches include status, index, cleanup and timing. Jobs may have side effects, avoid retrying successful jobs."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["jobs"],
            "additionalProperties": False,
            "properties": {
                "jobs": {
                    "type": "array", "minItems": 1, "maxItems": 32,
                    "items": {
                        "type": "object", "required": ["url"], "additionalProperties": False,
                        "not": {"required": ["goal", "lines"]},
                        "properties": {
                            "url": {"type": "string", "description": "HTTP(S) page to open"},
                            "goal": {"type": "string", "description": "Optional natural-language goal for this tab"},
                            "lines": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 12},
                            "until": {"type": "string", "description": "Wait for this visible substring before returning"},
                            "filter_text": {"type": "string", "description": "Return only matching labels (up to 40)"},
                        },
                    },
                },
                "mode": {"type": "string", "enum": ["lite", "full"], "default": "lite"},
                "parallel": {"type": "integer", "minimum": 1, "maximum": 5, "default": 4},
                "timeout_s": {"type": "integer", "minimum": 1, "maximum": 120, "default": 45},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": 12, "default": 5},
            },
        },
    },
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
    {
        "name": "sky_board",
        "description": (
            "Control the v0.3 6-Pane Live Research Board (fixed 6 slots: unused slots stay blue STANDBY, "
            "Slots 1-5 stream live headless Chromium pages with AI cursors and grounded <=28-char thought_line "
            "bubbles, Slot 6 hosts Lead synthesis cards/table/confirmation). Use batched slots[] on start/browse/"
            "focus/say and cards[] on report to minimize round-trips and tokens. Default layout 'auto' switches "
            "between 3x2 (landscape) and 2x3 (portrait/half-screen). Does not start a server for status/stop."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["start", "browse", "focus", "say", "report", "standby", "tiles", "prompt", "prompts", "status", "stop"],
                    "default": "status",
                },
                "port": {"type": "integer", "minimum": 0, "maximum": 65535},
                "query": {"type": "string"},
                "layout": {"type": "string", "enum": ["auto", "2x3", "3x2", "2x2"], "default": "auto"},
                "phase": {"type": "string", "enum": ["standby", "running", "confirm", "done"]},
                "phase_label": {"type": "string"},
                "reset": {"type": "boolean", "default": True},
                "slot": {"type": "integer", "minimum": 1, "maximum": 6},
                "url": {"type": "string"},
                "focus_text": {"type": "string"},
                "thought_line": {"type": "string"},
                "loading_thought": {"type": "string"},
                "label": {"type": "string"},
                "site_label": {"type": "string"},
                "status": {"type": "string"},
                "scroll_y": {"type": "integer"},
                "wait_s": {"type": "number", "minimum": 0, "maximum": 5},
                "x": {"type": "number", "minimum": 0, "maximum": 1},
                "y": {"type": "number", "minimum": 0, "maximum": 1},
                "click": {"type": "boolean"},
                "display": {
                    "type": "object",
                    "required": ["x", "y", "w", "h"],
                    "additionalProperties": False,
                    "properties": {
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "w": {"type": "number", "exclusiveMinimum": 0},
                        "h": {"type": "number", "exclusiveMinimum": 0},
                    },
                },
                "region": {"type": "string", "enum": ["right_half", "left_half", "right_two_thirds", "full"]},
                "count": {"type": "integer", "minimum": 1, "maximum": 6},
                "rects": {"type": "object"},
                "content_inset_top": {"type": "number", "minimum": 0},
                "clear": {"type": "boolean"},
                "text": {"type": "string"},
                "source": {"type": "string"},
                "platform": {"type": "string"},
                "since_seq": {"type": "integer", "minimum": 0},
                "slots": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 6,
                    "items": {
                        "type": "object",
                        "required": ["slot"],
                        "additionalProperties": False,
                        "properties": {
                            "slot": {"type": "integer", "minimum": 1, "maximum": 6},
                            "url": {"type": "string"},
                            "focus_text": {"type": "string"},
                            "scroll_y": {"type": "integer"},
                            "thought_line": {"type": "string"},
                            "loading_thought": {"type": "string"},
                            "label": {"type": "string"},
                            "site_label": {"type": "string"},
                            "status": {"type": "string"},
                            "wait_s": {"type": "number", "minimum": 0, "maximum": 5},
                            "x": {"type": "number", "minimum": 0, "maximum": 1},
                            "y": {"type": "number", "minimum": 0, "maximum": 1},
                            "click": {"type": "boolean"},
                        },
                    },
                },
                "heading": {"type": "string"},
                "hint": {"type": "string"},
                "confirm_label": {"type": "string"},
                "confirm_state": {"type": "string", "enum": ["idle", "awaiting_confirm", "done"]},
                "clear_cards": {"type": "boolean"},
                "card": {
                    "type": "object",
                    "required": ["tag", "text"],
                    "additionalProperties": False,
                    "properties": {
                        "tag": {"type": "string"},
                        "text": {"type": "string"},
                        "color": {"type": "string"},
                    },
                },
                "cards": {
                    "type": "array",
                    "maxItems": 6,
                    "items": {
                        "type": "object",
                        "required": ["tag", "text"],
                        "additionalProperties": False,
                        "properties": {
                            "tag": {"type": "string"},
                            "text": {"type": "string"},
                            "color": {"type": "string"},
                        },
                    },
                },
                "table_headers": {
                    "type": "array",
                    "maxItems": 4,
                    "items": {"type": "string"},
                },
                "table_rows": {
                    "type": "array",
                    "maxItems": 5,
                    "items": {
                        "type": "array",
                        "maxItems": 4,
                        "items": {"type": "string"},
                    },
                },
                "compact": {"type": "boolean", "default": True},
            },
        },
    },
)



__all__ = [
    "MCP_PROTOCOL_VERSION",
    "MCP_TOOLS",
    "_resize_frame_jpeg",
    "validate_save_image_path",
]

"""Frozen shared data contracts, Live UI Scene Graph types, and protocols for SkyGravity."""

from __future__ import annotations

import base64
import json
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence, runtime_checkable

GRID_MAX = 1000
MAX_LABEL_LEN = 160
MAX_VALUE_LEN = 120


def clean_ui_text(value: Any, max_len: int = MAX_LABEL_LEN) -> str:
    """Normalize UI text and strip Unicode format/zero-width chars (e.g. 'Se\\u200bnd' -> 'Send')."""
    if not isinstance(value, str):
        return ""
    kept = (ch for ch in value if unicodedata.category(ch) != "Cf")
    normalized = " ".join("".join(ch if ch.isprintable() else " " for ch in kept).split())
    return normalized[:max_len]


@dataclass(frozen=True, slots=True)
class BBoxPx:
    """Screen pixel bounding box (top-left x, y and positive width, height)."""

    x: int
    y: int
    w: int
    h: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + max(0, self.w) // 2, self.y + max(0, self.h) // 2)

    @property
    def area(self) -> int:
        return max(0, self.w) * max(0, self.h)

    def intersects_viewport(self, screen_w: int, screen_h: int) -> bool:
        if self.w <= 0 or self.h <= 0 or screen_w <= 0 or screen_h <= 0:
            return False
        cx, cy = self.center
        return 0 <= cx < screen_w and 0 <= cy < screen_h

    def to_norm1000(self, screen_w: int, screen_h: int) -> tuple[int, int, int, int]:
        """Quantize pixel bbox into Gemini's 0..1000 normalized grid."""
        sw = max(1, screen_w)
        sh = max(1, screen_h)
        nx = max(0, min(GRID_MAX, round(self.x * GRID_MAX / sw)))
        ny = max(0, min(GRID_MAX, round(self.y * GRID_MAX / sh)))
        nw = max(1, min(GRID_MAX, round(self.w * GRID_MAX / sw)))
        nh = max(1, min(GRID_MAX, round(self.h * GRID_MAX / sh)))
        return (nx, ny, nw, nh)

    @staticmethod
    def point_from_norm1000(nx: float, ny: float, screen_w: int, screen_h: int) -> tuple[int, int]:
        """Convert normalized 0..1000 point back to clamped screen pixels."""
        sw = max(1, screen_w)
        sh = max(1, screen_h)
        cx = max(0.0, min(float(GRID_MAX), float(nx)))
        cy = max(0.0, min(float(GRID_MAX), float(ny)))
        px = min(sw - 1, max(0, int(round((cx / GRID_MAX) * sw))))
        py = min(sh - 1, max(0, int(round((cy / GRID_MAX) * sh))))
        return (px, py)


@dataclass(slots=True)
class RawAXNode:
    """Platform-neutral raw Accessibility / UIAutomation / AT-SPI2 node emitted by OS drivers."""

    window_id: str
    role: str
    raw_role: str
    bbox_px: BBoxPx
    label: str = ""
    value: str = ""
    automation_id: str = ""
    path: str = ""
    editable: bool = False
    enabled: bool = True
    focused: bool = False
    help_text: str = ""
    dialog_context: str = ""
    window_title: str = ""
    app_name: str = ""
    pid: int = 0
    native_handle: Any = None
    page_url: str = ""
    landmark: str = ""  # "main" | "chrome" | ""


@dataclass(slots=True)
class SceneNode:
    """Canonical node in the Live UI Scene Graph with a deterministic stable ID."""

    id: str
    role: str
    label: str
    norm_box: tuple[int, int, int, int]
    bbox_px: BBoxPx
    value: str = ""
    editable: bool = False
    enabled: bool = True
    focused: bool = False
    risk: str = "safe"  # "safe" | "mutating" | "confirm" | "deny"
    source: str = "ax"  # "ax" | "visual"
    raw_role: str = ""
    help_text: str = ""
    dialog_context: str = ""
    window_title: str = ""
    app_name: str = ""
    pid: int = 0
    window_id: str = ""
    native_handle: Any = field(default=None, repr=False)
    automation_id: str = ""
    page_url: str = ""
    landmark: str = ""  # "main" | "chrome" | ""

    def to_wire_dict(self) -> dict[str, Any]:
        """Compact JSON representation sent to Gemini Live / MCP clients."""
        d: dict[str, Any] = {
            "id": self.id,
            "role": self.role,
            "label": self.label,
            "norm_box": list(self.norm_box),
            "editable": self.editable,
        }
        if self.value:
            d["value"] = self.value[:MAX_VALUE_LEN]
        if not self.enabled:
            d["enabled"] = False
        if self.focused:
            d["focused"] = True
        if self.risk != "safe":
            d["risk"] = self.risk
        if self.source != "ax":
            d["source"] = self.source
        if self.dialog_context:
            d["dialog"] = self.dialog_context[:MAX_VALUE_LEN]
        return d


@dataclass(slots=True)
class SceneDelta:
    """Differential patch emitted across UI state transitions."""

    rev: int
    prev_rev: int
    transition: str  # "none" | "initial" | "value_changed" | "focus_changed" | "elements_mutated" | "modal_opened" | "modal_closed" | "scroll_settled" | "app_switched" | "canvas_updated"
    app_name: str = ""
    window_title: str = ""
    focused_id: str | None = None
    added: list[dict[str, Any]] = field(default_factory=list)
    updated: list[dict[str, Any]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    canvas_dirty_rect: BBoxPx | None = None

    def is_empty(self) -> bool:
        return (
            not self.added
            and not self.updated
            and not self.removed
            and self.transition == "none"
            and self.canvas_dirty_rect is None
        )

    def to_wire_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "rev": self.rev,
            "prev_rev": self.prev_rev,
            "transition": self.transition,
        }
        if self.app_name:
            payload["app"] = self.app_name
        if self.window_title:
            payload["window"] = self.window_title
        if self.focused_id is not None:
            payload["focused"] = self.focused_id
        if self.added:
            payload["added"] = self.added
        if self.updated:
            payload["updated"] = self.updated
        if self.removed:
            payload["removed"] = self.removed
        if self.canvas_dirty_rect is not None:
            r = self.canvas_dirty_rect
            payload["canvas_dirty_px"] = [r.x, r.y, r.w, r.h]
        return payload

    def to_wire_json(self) -> str:
        return json.dumps(self.to_wire_dict(), ensure_ascii=False, separators=(",", ":"))


@dataclass(slots=True)
class Frame:
    """Captured desktop or cropped ROI frame."""

    jpeg_bytes: bytes
    width: int
    height: int
    timestamp: float
    seq: int
    dhash: int = 0
    crop_box: BBoxPx | None = None
    mime_type: str = "image/jpeg"

    def b64(self) -> str:
        return base64.b64encode(self.jpeg_bytes).decode("ascii")


@dataclass(slots=True)
class BrowserTab:
    """Metadata describing an open browser tab/page target managed via CDP."""

    tab_id: str
    title: str = ""
    url: str = ""
    ws_url: str = ""
    active: bool = False
    index: int = 0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "tab_id": self.tab_id,
            "title": self.title,
            "url": self.url,
            "active": self.active,
            "index": self.index,
        }


@dataclass(slots=True)
class Observation:
    """Synchronized snapshot combining SceneGraph revision, perceptual dHash, and optional frame."""

    scene_revision: int
    dhash: int
    timestamp: float
    app_name: str
    window_title: str
    screen_width: int
    screen_height: int
    focused_id: str | None = None
    nodes: list[dict[str, Any]] = field(default_factory=list)
    frame: Frame | None = None
    page_url: str = ""
    page_key: str = ""
    tab_id: str = ""


class ActionMode:
    DRY_RUN = "dry_run"
    GUIDE = "guide"
    BACKGROUND = "background"
    DRIVE = "drive"
    ALL = {DRY_RUN, GUIDE, BACKGROUND, DRIVE}


class SessionState:
    IDLE = "idle"
    LISTENING = "listening"
    ACTING = "acting"
    REVIEWING = "reviewing"
    PAUSED = "paused"
    TERMINATED = "terminated"


_ADDRESS_BAR_LABEL_MARKERS: tuple[str, ...] = (
    "アドレス検索バー",
    "アドレスバー",
    "検索または url",
    "url または検索",
    "address and search bar",
    "search or enter web address",
    "search or enter address",
    "search with google or enter address",
    "address bar",
    "omnibox",
)

_ADDRESS_BAR_AUTOMATION_IDS: frozenset[str] = frozenset(
    {"view_1012", "addresseditbox", "urlbar-input", "omnibox"}
)


def is_browser_address_bar(label: str, automation_id: str = "") -> bool:
    """Return True if UI metadata identifies a browser address/omnibox input."""
    lbl = clean_ui_text(label).lower()
    aid = clean_ui_text(automation_id).lower()
    if aid and aid in _ADDRESS_BAR_AUTOMATION_IDS:
        return True
    if lbl:
        return any(marker in lbl for marker in _ADDRESS_BAR_LABEL_MARKERS)
    return False


DRAW_VERBS = frozenset({"circle", "box", "label", "arrow", "step", "clear"})
TAB_VERBS = frozenset({"new_tab", "switch_tab", "close_tab", "list_tabs"})
PREP_OR_READONLY_VERBS = DRAW_VERBS | frozenset({"focus", "move", "wait", "say", "list_tabs"})
POINTER_VERBS = frozenset({"click", "double", "move", "scroll"})
MUTATING_VERBS = frozenset(
    {
        "click",
        "double",
        "scroll",
        "type",
        "fill",
        "press",
        "open_app",
        "navigate",
        "cli_bypass",
        "new_tab",
        "switch_tab",
        "close_tab",
    }
)


@dataclass(slots=True)
class Command:
    """Normalized atomic action or overlay drawing instruction."""

    verb: str
    target_id: str | None = None
    target_query: str | None = None
    x: int | None = None
    y: int | None = None
    text: str | None = None
    keys: tuple[str, ...] = ()
    dx: int = 0
    dy: int = 0
    radius: int = 28
    step_num: int = 1
    ttl_ms: int = 2500
    raw: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def is_draw_only(self) -> bool:
        return self.verb in DRAW_VERBS

    def is_read_only_or_prep(self) -> bool:
        return self.verb in PREP_OR_READONLY_VERBS


@dataclass(slots=True)
class ActionEnvelope:
    """Stale-safe execution envelope binding a Command to an observed scene_revision."""

    command_id: str
    scene_revision: int
    command: Command
    mode: str = ActionMode.BACKGROUND
    expected_dhash: int | None = None
    expected_effect: str = ""
    expected_app: str = ""
    expected_window: str = ""
    tab_id: str | None = None
    owner_id: str | None = None


@dataclass(slots=True)
class SafetyVerdict:
    """Decision returned by the 4-layer Safety Gate."""

    decision: str  # "allow" | "confirm" | "deny"
    reason: str
    risk_score: float = 0.0
    matched_rule: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"


@dataclass(slots=True)
class VerifyVerdict:
    """Post-action closed-loop verification result."""

    status: str  # "confirmed" | "contradicted" | "uncertain"
    reason: str
    confidence: float = 1.0
    via: str = "json_delta"  # "json_delta" | "pixel_diff" | "decision_api"


@dataclass(slots=True)
class ExecOutcome:
    """Result of executing a single ActionEnvelope."""

    ok: bool
    command_id: str
    status: str  # "ok" | "dry_run" | "stale_scene" | "denied" | "awaiting_confirm" | "paused" | "error"
    detail: str = ""
    tier_used: str = ""  # "tier0_bypass" | "tier1_ax_bg" | "tier2_reflex" | "tier3_drive" | "overlay"
    new_scene_revision: int | None = None
    verification: VerifyVerdict | None = None
    tab_id: str = ""


@dataclass(slots=True)
class ToolSpec:
    """Tool schema passed to Gemini Live / function calling."""

    name: str
    description: str
    parameters: dict[str, Any]
    non_blocking: bool = True


@dataclass(slots=True)
class LiveEvent:
    """Event emitted by GeminiLiveBackend."""

    kind: str  # "ready" | "transcript_in" | "transcript_out" | "audio_out" | "tool_call" | "tool_cancel" | "activity" | "interrupted" | "turn_complete" | "go_away" | "usage" | "error" | "closed"
    text: str = ""
    final: bool = False
    active: bool = False
    call_id: str = ""
    name: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    audio: bytes = b""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class DecisionQuestion:
    """Typed question for gemini-decision-1 (Decisions API) or fallback decider."""

    name: str
    kind: str  # "yes_no" | "choice" | "risk_score"
    prompt: str
    options: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DecisionAnswer:
    """Calibrated answer from gemini-decision-1 or fallback decider."""

    name: str
    probability: float = 0.0
    choice: str = ""
    reason: str = ""
    via: str = "gemini-decision-1"


EXECUTION_MODES: frozenset[str] = frozenset({"single_tab", "batch_tabs", "multi_agent"})
SIDE_EFFECT_POLICIES: frozenset[str] = frozenset(
    {"read_only_ok", "collect_parallel_confirm_parent", "serial_confirm_required"}
)


@dataclass(slots=True)
class TabLease:
    """Exclusive ownership lease binding a browser tab's lifecycle to a worker agent."""

    lease_id: str
    tab_id: str
    owner_id: str
    ephemeral: bool = True
    acquired_at: float = 0.0
    expires_at: float = 0.0
    label: str = ""

    def is_expired(self, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        return self.expires_at > 0.0 and ts >= self.expires_at

    def to_wire_dict(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        remaining = max(0.0, self.expires_at - ts) if self.expires_at > 0.0 else 0.0
        return {
            "lease_id": self.lease_id,
            "tab_id": self.tab_id,
            "owner_id": self.owner_id,
            "ephemeral": bool(self.ephemeral),
            "acquired_at": round(float(self.acquired_at), 3),
            "expires_at": round(float(self.expires_at), 3),
            "remaining_s": round(remaining, 2),
            "expired": self.is_expired(ts),
            "label": self.label,
        }


@dataclass(slots=True)
class IntuitionAssessment:
    """Zero-latency System-1 gate deciding whether to act immediately or pause and plan via decider."""

    should_plan: bool
    decision: str = "act_now"  # "act_now" | "needs_plan"
    estimated_solo_seconds: float = 0.0
    estimated_turns: int = 1
    threshold_seconds: float = 120.0
    escalated_mid_task: bool = False
    triggers: list[str] = field(default_factory=list)
    rationale: str = ""

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "should_plan": bool(self.should_plan),
            "decision": self.decision,
            "estimated_solo_seconds": round(float(self.estimated_solo_seconds), 1),
            "estimated_turns": int(self.estimated_turns),
            "threshold_seconds": round(float(self.threshold_seconds), 1),
            "escalated_mid_task": bool(self.escalated_mid_task),
            "triggers": list(self.triggers),
            "rationale": self.rationale,
        }


@dataclass(slots=True)
class TaskTriage:
    """Pre-flight execution strategy and agent-count recommendation from the decision model."""

    goal: str
    execution_mode: str = "single_tab"  # "single_tab" | "batch_tabs" | "multi_agent"
    recommended_agents: int = 1
    max_workers: int = 5
    has_side_effects: bool = False
    needs_visual_check: bool = False
    confidence: float = 0.0
    downgraded_from: str = ""
    side_effect_policy: str = "read_only_ok"
    rationale: str = ""
    via: str = ""
    skipped_decider: bool = False
    intuition: dict[str, Any] = field(default_factory=dict)
    answers: list[DecisionAnswer] = field(default_factory=list)
    diagnostic: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "execution_mode": self.execution_mode,
            "recommended_agents": int(self.recommended_agents),
            "max_workers": int(self.max_workers),
            "has_side_effects": bool(self.has_side_effects),
            "needs_visual_check": bool(self.needs_visual_check),
            "confidence": round(float(self.confidence), 4),
            "downgraded_from": self.downgraded_from,
            "side_effect_policy": self.side_effect_policy,
            "rationale": self.rationale,
            "via": self.via,
            "skipped_decider": bool(self.skipped_decider),
            "intuition": dict(self.intuition),
            "answers": [
                {
                    "name": a.name,
                    "probability": round(float(a.probability), 4),
                    "choice": a.choice,
                    "reason": a.reason,
                    "via": a.via,
                }
                for a in self.answers
            ],
            "diagnostic": dict(self.diagnostic),
            "latency_ms": round(float(self.latency_ms), 3),
        }


# --- v0.3 Unified Multi-Track Realtime Leader/Worker Contracts ---

TASK_SCALES: frozenset[str] = frozenset({"short_reflex", "medium_structured", "long_horizon"})
TASK_TRACKS: frozenset[str] = frozenset({"reflex_live", "solo_worker", "leader_workers", "external_agent"})
TRACK_ORDER: dict[str, int] = {
    "reflex_live": 0,
    "solo_worker": 1,
    "leader_workers": 2,
    "external_agent": 3,
}
LEADER_ACTORS: frozenset[str] = frozenset({"live", "leader_model", "external_agent"})
WORKER_ACTORS: frozenset[str] = frozenset({"none", "worker_model", "leader_model", "external_agent"})
REALIZATION_KINDS: frozenset[str] = frozenset(
    {
        "initial_route",
        "phase_complete",
        "heartbeat",
        "complexity_discovered",
        "simplification_discovered",
        "visual_required",
        "external_tools_required",
        "stalled_or_failed",
        "human_steer",
        "human_confirm",
        "human_abort",
        "safety_gate",
    }
)
REVIEW_ACTIONS: frozenset[str] = frozenset(
    {
        "continue",
        "promote",
        "demote",
        "reconfigure_workers",
        "replan_with_leader",
        "handoff_external",
        "ask_user",
        "abort",
    }
)
INTERRUPT_INTENTS: frozenset[str] = frozenset(
    {"status_query", "confirm_reply", "steer", "parallel_new", "abort", "chatter"}
)
TASK_STATES: frozenset[str] = frozenset(
    {"queued", "running", "awaiting_confirm", "awaiting_external", "paused", "completed", "failed", "aborted"}
)


@dataclass(slots=True)
class TopologySpec:
    """Model & track placement embedded inside each ExecutionPlan phase and TaskLedger."""

    scale: str = "short_reflex"  # "short_reflex" | "medium_structured" | "long_horizon"
    track: str = "reflex_live"  # "reflex_live" | "solo_worker" | "leader_workers" | "external_agent"
    leader_actor: str = "live"  # "live" | "leader_model" | "external_agent"
    worker_actor: str = "none"  # "none" | "worker_model" | "leader_model" | "external_agent"
    leader_model: str = ""
    worker_model: str = ""
    worker_count: int = 0
    needs_visual: bool = False
    review_every_steps: int = 0
    review_every_seconds: float = 0.0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "scale": self.scale,
            "track": self.track,
            "leader_actor": self.leader_actor,
            "worker_actor": self.worker_actor,
            "leader_model": self.leader_model,
            "worker_model": self.worker_model,
            "worker_count": int(self.worker_count),
            "needs_visual": bool(self.needs_visual),
            "review_every_steps": int(self.review_every_steps),
            "review_every_seconds": round(float(self.review_every_seconds), 2),
        }

    @classmethod
    def from_wire_dict(cls, data: dict[str, Any] | None) -> TopologySpec:
        d = data if isinstance(data, dict) else {}
        scale = str(d.get("scale") or "short_reflex").strip().lower()
        if scale not in TASK_SCALES:
            scale = "short_reflex"
        track = str(d.get("track") or "reflex_live").strip().lower()
        if track not in TASK_TRACKS:
            track = "reflex_live"
        leader_actor = str(d.get("leader_actor") or "live").strip().lower()
        if leader_actor not in LEADER_ACTORS:
            leader_actor = "live"
        worker_actor = str(d.get("worker_actor") or "none").strip().lower()
        if worker_actor not in WORKER_ACTORS:
            worker_actor = "none"
        return cls(
            scale=scale,
            track=track,
            leader_actor=leader_actor,
            worker_actor=worker_actor,
            leader_model=str(d.get("leader_model") or ""),
            worker_model=str(d.get("worker_model") or ""),
            worker_count=max(0, int(d.get("worker_count", 0) or 0)),
            needs_visual=bool(d.get("needs_visual", False)),
            review_every_steps=max(0, int(d.get("review_every_steps", 0) or 0)),
            review_every_seconds=max(0.0, float(d.get("review_every_seconds", 0.0) or 0.0)),
        )


@dataclass(slots=True)
class PlanPhase:
    """Single phase of an ExecutionPlan with its own explicit Leader/Worker TopologySpec."""

    phase_id: str
    title: str
    goal: str
    topology: TopologySpec
    subtasks: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    status: str = "pending"  # "pending" | "active" | "done" | "skipped" | "failed"
    exit_criteria: str = ""

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "title": self.title,
            "goal": self.goal,
            "subtasks": list(self.subtasks),
            "urls": list(self.urls),
            "topology": self.topology.to_wire_dict(),
            "status": self.status,
            "exit_criteria": self.exit_criteria,
        }

    @classmethod
    def from_wire_dict(cls, data: dict[str, Any], index: int = 0) -> PlanPhase:
        topo_raw = data.get("topology")
        topo = TopologySpec.from_wire_dict(topo_raw if isinstance(topo_raw, dict) else {})
        raw_sub = data.get("subtasks") or ()
        raw_urls = data.get("urls") or ()
        return cls(
            phase_id=str(data.get("phase_id") or f"p{index + 1}"),
            title=str(data.get("title") or f"Phase {index + 1}"),
            goal=str(data.get("goal") or ""),
            topology=topo,
            subtasks=[str(s) for s in raw_sub if str(s).strip()],
            urls=[str(u) for u in raw_urls if str(u).strip()],
            status=str(data.get("status") or "pending"),
            exit_criteria=str(data.get("exit_criteria") or ""),
        )


@dataclass(slots=True)
class ExecutionPlan:
    """Dynamic multi-phase plan embedding per-phase Leader/Worker model topologies."""

    plan_rev: int
    goal: str
    phases: list[PlanPhase] = field(default_factory=list)
    active_phase_index: int = 0
    created_by: str = "decider"  # "decider" | "leader_model" | "external_agent" | "live"
    rationale: str = ""

    def active_phase(self) -> PlanPhase | None:
        if 0 <= self.active_phase_index < len(self.phases):
            return self.phases[self.active_phase_index]
        return None

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "plan_rev": int(self.plan_rev),
            "goal": self.goal,
            "active_phase_index": int(self.active_phase_index),
            "created_by": self.created_by,
            "rationale": self.rationale,
            "phases": [p.to_wire_dict() for p in self.phases],
        }


@dataclass(slots=True)
class RealizationSignal:
    """Unified realization event emitted by any track/model/human to trigger mid-task review."""

    kind: str  # from REALIZATION_KINDS
    source: str  # "live" | "worker" | "leader" | "external_agent" | "safety_gate" | "heartbeat"
    summary: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    suggested_direction: str = ""  # "" | "promote" | "demote" | "replan" | "handoff_external" | "ask_user"
    timestamp: float = field(default_factory=time.time)

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "source": self.source,
            "summary": self.summary,
            "metrics": dict(self.metrics),
            "suggested_direction": self.suggested_direction,
            "timestamp": round(float(self.timestamp), 3),
        }


@dataclass(slots=True)
class TransitionRecord:
    """Immutable audit log entry for every promotion, demotion, worker reconfig, or replan."""

    seq: int
    timestamp: float
    trigger: str
    action: str
    from_topology: dict[str, Any]
    to_topology: dict[str, Any]
    reason: str = ""
    confidence: float = 0.0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "seq": int(self.seq),
            "timestamp": round(float(self.timestamp), 3),
            "trigger": self.trigger,
            "action": self.action,
            "from_topology": dict(self.from_topology),
            "to_topology": dict(self.to_topology),
            "reason": self.reason,
            "confidence": round(float(self.confidence), 4),
        }


@dataclass(slots=True)
class VoiceRouteDecision:
    """Decider entry-point routing result selecting scale, track, and Leader/Worker topology."""

    goal: str
    scale: str = "short_reflex"
    track: str = "reflex_live"
    topology: TopologySpec = field(default_factory=TopologySpec)
    has_side_effects: bool = False
    needs_visual_check: bool = False
    needs_external_tools: bool = False
    confidence: float = 0.0
    rationale: str = ""
    via: str = ""
    answers: list[DecisionAnswer] = field(default_factory=list)
    latency_ms: float = 0.0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "scale": self.scale,
            "track": self.track,
            "topology": self.topology.to_wire_dict(),
            "has_side_effects": bool(self.has_side_effects),
            "needs_visual_check": bool(self.needs_visual_check),
            "needs_external_tools": bool(self.needs_external_tools),
            "confidence": round(float(self.confidence), 4),
            "rationale": self.rationale,
            "via": self.via,
            "latency_ms": round(float(self.latency_ms), 3),
        }


@dataclass(slots=True)
class InterruptDecision:
    """Decider classification of a real-time human utterance arriving while task(s) are running."""

    utterance: str
    intent: str = "chatter"  # from INTERRUPT_INTENTS
    confidence: float = 0.0
    confirm_approved: bool | None = None
    target_task_id: str = ""
    rationale: str = ""
    via: str = ""
    latency_ms: float = 0.0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "utterance": self.utterance,
            "intent": self.intent,
            "confidence": round(float(self.confidence), 4),
            "confirm_approved": self.confirm_approved,
            "target_task_id": self.target_task_id,
            "rationale": self.rationale,
            "via": self.via,
            "latency_ms": round(float(self.latency_ms), 3),
        }


@dataclass(slots=True)
class ReviewDecision:
    """Decider checkpoint judgment for mid-task continue/promote/demote/replan/handoff."""

    action: str = "continue"  # from REVIEW_ACTIONS
    recommended_track: str = ""
    recommended_scale: str = ""
    recommended_workers: int = 1
    needs_visual: bool = False
    confidence: float = 0.0
    reason: str = ""
    suppressed_by_hysteresis: bool = False
    via: str = ""
    latency_ms: float = 0.0

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "recommended_track": self.recommended_track,
            "recommended_scale": self.recommended_scale,
            "recommended_workers": int(self.recommended_workers),
            "needs_visual": bool(self.needs_visual),
            "confidence": round(float(self.confidence), 4),
            "reason": self.reason,
            "suppressed_by_hysteresis": bool(self.suppressed_by_hysteresis),
            "via": self.via,
            "latency_ms": round(float(self.latency_ms), 3),
        }


@dataclass(slots=True)
class TaskEvent:
    """Async event emitted by TaskSupervisor for Live voice narration, MCP polling, and telemetry."""

    kind: str  # "task_started" | "topology_changed" | "phase_changed" | "fact_recorded" | "confirm_requested" | "confirm_resolved" | "steer_injected" | "external_handoff" | "task_completed" | "task_failed" | "task_aborted"
    task_id: str
    message: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "task_id": self.task_id,
            "message": self.message,
            "payload": dict(self.payload),
            "timestamp": round(float(self.timestamp), 3),
        }


@dataclass(slots=True)
class TaskLedger:
    """Single Source of Truth decoupled from Live WebSocket lifetime for lossless cross-track handoffs."""

    task_id: str
    goal: str
    active_topology: TopologySpec
    plan: ExecutionPlan
    state: str = "queued"  # from TASK_STATES
    constraints: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    pending_steers: list[dict[str, Any]] = field(default_factory=list)
    pending_confirmations: list[dict[str, Any]] = field(default_factory=list)
    leased_tabs: dict[str, str] = field(default_factory=dict)  # tab_id -> owner_id
    transitions: list[TransitionRecord] = field(default_factory=list)
    realizations: list[RealizationSignal] = field(default_factory=list)
    step_count: int = 0
    error_streak: int = 0
    steps_since_last_review: int = 0
    steps_since_last_transition: int = 0
    last_review_ts: float = 0.0
    last_transition_ts: float = 0.0
    external_owner: str = ""
    result_summary: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def compact_summary(self) -> dict[str, Any]:
        phase = self.plan.active_phase()
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "state": self.state,
            "topology": self.active_topology.to_wire_dict(),
            "plan_rev": self.plan.plan_rev,
            "phase_index": self.plan.active_phase_index,
            "phase_count": len(self.plan.phases),
            "active_phase": phase.title if phase else "",
            "remaining_subtasks": len(phase.subtasks) if phase else 0,
            "step_count": self.step_count,
            "error_streak": self.error_streak,
            "facts_count": len(self.facts),
            "recent_facts": list(self.facts[-5:]),
            "pending_steers": len(self.pending_steers),
            "pending_confirmations": sum(
                1 for c in self.pending_confirmations if c.get("status") == "pending"
            ),
            "leased_tab_count": len(self.leased_tabs),
            "transitions_count": len(self.transitions),
            "external_owner": self.external_owner,
        }

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "state": self.state,
            "constraints": list(self.constraints),
            "active_topology": self.active_topology.to_wire_dict(),
            "plan": self.plan.to_wire_dict(),
            "facts": list(self.facts),
            "pending_steers": [dict(s) for s in self.pending_steers],
            "pending_confirmations": [dict(c) for c in self.pending_confirmations],
            "leased_tabs": dict(self.leased_tabs),
            "transitions": [t.to_wire_dict() for t in self.transitions],
            "realizations": [r.to_wire_dict() for r in self.realizations[-20:]],
            "step_count": int(self.step_count),
            "error_streak": int(self.error_streak),
            "external_owner": self.external_owner,
            "result_summary": self.result_summary,
            "created_at": round(float(self.created_at), 3),
            "updated_at": round(float(self.updated_at), 3),
        }



@runtime_checkable
class OSDriver(Protocol):
    """Cross-platform OS perception & actuation boundary (macOS, Windows, Linux/Omarchy)."""

    platform_name: str

    def get_screen_size(self) -> tuple[int, int]: ...

    def get_active_window(self) -> dict[str, Any]: ...

    def read_ax_tree(self, exclude_apps: Sequence[str] = (), max_nodes: int = 250) -> list[RawAXNode]: ...

    def capture_frame(self, region: BBoxPx | None = None, exclude_apps: Sequence[str] = ()) -> Frame: ...

    def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]: ...

    def act_drive(self, command: Command) -> tuple[bool, str]: ...

    def release_all_inputs(self) -> None: ...

    def poll_physical_takeover(self) -> bool: ...

    def poll_kill_switch(self) -> bool: ...

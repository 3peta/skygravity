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

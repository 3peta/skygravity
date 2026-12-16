"""Deterministic MockOSDriver and reusable safety detectors for SkyGravity."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Sequence

from PIL import Image, ImageDraw

from skygravity.core.contracts import (
    BBoxPx,
    Command,
    Frame,
    RawAXNode,
    SceneNode,
    clean_ui_text,
)
from ._utils import compute_dhash, encode_jpeg, matches_excluded_app


class DoubleEscDetector:
    """Detects two Escape key presses within `window_s` seconds."""

    def __init__(self, window_s: float = 1.0) -> None:
        self.window_s = max(0.05, float(window_s))
        self._last_esc_ts: float | None = None

    def record_esc(self, now: float | None = None) -> bool:
        """Record an Escape press; return True when two presses occur within `window_s`."""
        ts = time.monotonic() if now is None else float(now)
        if self._last_esc_ts is not None:
            elapsed = ts - self._last_esc_ts
            if 0.0 <= elapsed <= self.window_s:
                self._last_esc_ts = None
                return True
        self._last_esc_ts = ts
        return False

    def reset(self) -> None:
        self._last_esc_ts = None


class PhysicalTakeoverDetector:
    """Detects human mouse movement beyond `deadband_px` or non-synthetic key input."""

    def __init__(self, deadband_px: float = 14.0) -> None:
        self.deadband_px = max(1.0, float(deadband_px))
        self.last_synthetic_pos: tuple[int, int] | None = None
        self.last_observed_pos: tuple[int, int] | None = None
        self._non_synthetic_key_pending: bool = False

    def record_synthetic_cursor(self, x: int, y: int) -> None:
        """Record cursor position set by synthetic Drive actuation."""
        pt = (int(x), int(y))
        self.last_synthetic_pos = pt
        self.last_observed_pos = pt

    def record_non_synthetic_key(self) -> None:
        """Flag that a non-synthetic (human) key press was observed."""
        self._non_synthetic_key_pending = True

    def check(
        self,
        observed_x: int,
        observed_y: int,
        non_synthetic_key: bool = False,
    ) -> bool:
        """Return True if human physical takeover occurred."""
        if non_synthetic_key or self._non_synthetic_key_pending:
            self._non_synthetic_key_pending = False
            return True

        obs = (int(observed_x), int(observed_y))
        ref = self.last_synthetic_pos if self.last_synthetic_pos is not None else self.last_observed_pos
        if ref is None:
            self.last_observed_pos = obs
            return False

        dist = math.hypot(obs[0] - ref[0], obs[1] - ref[1])
        self.last_observed_pos = obs
        return dist > self.deadband_px

    def reset(self, cursor_pos: tuple[int, int] | None = None) -> None:
        self.last_synthetic_pos = cursor_pos
        self.last_observed_pos = cursor_pos
        self._non_synthetic_key_pending = False


@dataclass(slots=True)
class _MockWidget:
    automation_id: str
    role: str
    raw_role: str
    label: str
    bbox_px: BBoxPx
    value: str = ""
    editable: bool = False
    enabled: bool = True
    focused: bool = False
    help_text: str = ""
    dialog_context: str = ""
    modal_only: bool = False


class MockOSDriver:
    """Full stateful mock OSDriver (`1920x1080`) for deterministic tests and `skygravity demo`."""

    platform_name: str = "mock"

    def __init__(
        self,
        width: int = 1920,
        height: int = 1080,
        app_name: str = "NotesCMS",
        window_title: str = "SkyGravity Notes - Draft",
        deadband_px: float = 14.0,
        esc_window_s: float = 1.0,
    ) -> None:
        self.width = int(width)
        self.height = int(height)
        self.app_name = app_name
        self.window_title = window_title
        self.window_id = "mock_win_1"
        self.pid = 4242

        self.cursor_pos: tuple[int, int] = (self.width // 2, self.height // 2)
        self.held_keys: set[str] = set()
        self.mouse_buttons_down: set[str] = set()
        self.scroll_offset: tuple[int, int] = (0, 0)
        self.modal_open: bool = False
        self.draft_saved_count: int = 0
        self.published: bool = False
        self.current_url: str = ""
        self.simulated_human_idle_s: float | None = None
        self.canvas_strokes: list[tuple[tuple[int, int, int, int], tuple[int, int, int]]] = []

        self._frame_seq = 0
        self._kill_latched = False
        self.esc_detector = DoubleEscDetector(window_s=esc_window_s)
        self.takeover_detector = PhysicalTakeoverDetector(deadband_px=deadband_px)
        self.takeover_detector.record_synthetic_cursor(*self.cursor_pos)

        self._widgets: list[_MockWidget] = [
            _MockWidget(
                automation_id="search_box",
                role="searchbox",
                raw_role="AXSearchField",
                label="検索 (Search)",
                bbox_px=BBoxPx(140, 120, 420, 44),
                editable=True,
                help_text="Search notes",
            ),
            _MockWidget(
                automation_id="note_title",
                role="textbox",
                raw_role="AXTextField",
                label="タイトル",
                bbox_px=BBoxPx(140, 200, 1080, 56),
                editable=True,
                focused=True,
                help_text="Note title",
            ),
            _MockWidget(
                automation_id="note_body",
                role="textarea",
                raw_role="AXTextArea",
                label="本文",
                bbox_px=BBoxPx(140, 280, 1080, 440),
                editable=True,
                help_text="Note body",
            ),
            _MockWidget(
                automation_id="btn_save_draft",
                role="button",
                raw_role="AXButton",
                label="下書き保存",
                bbox_px=BBoxPx(140, 750, 200, 52),
                help_text="Save draft locally",
            ),
            _MockWidget(
                automation_id="btn_publish",
                role="button",
                raw_role="AXButton",
                label="公開 (Publish)",
                bbox_px=BBoxPx(370, 750, 220, 52),
                help_text="Publish note publicly",
            ),
            _MockWidget(
                automation_id="modal_dialog",
                role="dialog",
                raw_role="AXSheet",
                label="公開確認",
                bbox_px=BBoxPx(620, 340, 680, 320),
                dialog_context="公開確認",
                modal_only=True,
            ),
            _MockWidget(
                automation_id="btn_confirm_publish",
                role="button",
                raw_role="AXButton",
                label="公開を確定",
                bbox_px=BBoxPx(700, 560, 220, 52),
                dialog_context="公開確認",
                modal_only=True,
            ),
            _MockWidget(
                automation_id="btn_cancel_publish",
                role="button",
                raw_role="AXButton",
                label="キャンセル",
                bbox_px=BBoxPx(960, 560, 220, 52),
                dialog_context="公開確認",
                modal_only=True,
            ),
        ]

    # --- Inspection / OSDriver protocol ---

    def get_screen_size(self) -> tuple[int, int]:
        return (self.width, self.height)

    def get_active_window(self) -> dict[str, Any]:
        return {
            "app_name": self.app_name,
            "window_title": self.window_title,
            "window_id": self.window_id,
            "pid": self.pid,
            "bbox": (0, 0, self.width, self.height),
        }

    def read_ax_tree(
        self,
        exclude_apps: Sequence[str] = (),
        max_nodes: int = 250,
    ) -> list[RawAXNode]:
        if matches_excluded_app((self.app_name, self.window_title), exclude_apps):
            return []
        nodes: list[RawAXNode] = []
        for idx, w in enumerate(self._widgets):
            if w.modal_only and not self.modal_open:
                continue
            if len(nodes) >= max_nodes:
                break
            nodes.append(
                RawAXNode(
                    window_id=self.window_id,
                    role=w.role,
                    raw_role=w.raw_role,
                    bbox_px=w.bbox_px,
                    label=clean_ui_text(w.label),
                    value=w.value,
                    automation_id=w.automation_id,
                    path=f"root/window[0]/{w.role}[{idx}]",
                    editable=w.editable,
                    enabled=w.enabled,
                    focused=w.focused,
                    help_text=w.help_text,
                    dialog_context=w.dialog_context,
                    window_title=self.window_title,
                    app_name=self.app_name,
                    pid=self.pid,
                    native_handle=w.automation_id,
                )
            )
        return nodes

    def capture_frame(
        self,
        region: BBoxPx | None = None,
        exclude_apps: Sequence[str] = (),
    ) -> Frame:
        self._frame_seq += 1
        img = Image.new("RGB", (self.width, self.height), (24, 28, 36))
        draw = ImageDraw.Draw(img)

        if matches_excluded_app((self.app_name, self.window_title), exclude_apps):
            # Entire excluded app window is masked in black.
            draw.rectangle([0, 0, self.width - 1, self.height - 1], fill=(0, 0, 0))
        else:
            # App chrome & header
            draw.rectangle([80, 60, self.width - 80, self.height - 60], fill=(38, 43, 54), outline=(72, 82, 98), width=2)
            draw.rectangle([80, 60, self.width - 80, 108], fill=(48, 55, 70))
            draw.text((108, 76), f"{self.app_name} — {self.window_title}", fill=(225, 232, 244))

            # Canvas panel on right side for canvas-only pixel diff tests
            canvas_box = (1260, 200, 1780, 720)
            draw.rectangle(canvas_box, fill=(248, 250, 252), outline=(148, 163, 184), width=2)
            for rect, color in self.canvas_strokes:
                draw.rectangle(rect, fill=color)

            # Render widgets
            for w in self._widgets:
                if w.modal_only and not self.modal_open:
                    continue
                bx = w.bbox_px
                x0, y0, x1, y1 = bx.x, bx.y, bx.x + bx.w, bx.y + bx.h
                if w.role == "button":
                    fill = (37, 99, 235) if "publish" in w.automation_id or "confirm" in w.automation_id else (67, 76, 94)
                    draw.rectangle([x0, y0, x1, y1], fill=fill, outline=(180, 195, 220), width=2)
                    draw.text((x0 + 16, y0 + 18), w.label, fill=(255, 255, 255))
                elif w.role == "dialog":
                    draw.rectangle([x0, y0, x1, y1], fill=(30, 35, 45), outline=(234, 179, 8), width=3)
                    draw.text((x0 + 24, y0 + 24), w.label, fill=(250, 204, 21))
                else:
                    outline = (96, 165, 250) if w.focused else (100, 116, 139)
                    draw.rectangle([x0, y0, x1, y1], fill=(20, 24, 31), outline=outline, width=2)
                    txt = w.value if w.value else f"[{w.label}]"
                    color = (241, 245, 249) if w.value else (148, 163, 184)
                    draw.text((x0 + 12, y0 + 14), txt[:80], fill=color)

            # Status footer
            status = f"saved={self.draft_saved_count} published={self.published} scroll={self.scroll_offset}"
            draw.text((140, 840), status, fill=(148, 163, 184))

        crop_box: BBoxPx | None = None
        if region is not None:
            rx = max(0, min(self.width - 1, region.x))
            ry = max(0, min(self.height - 1, region.y))
            rx2 = max(rx + 1, min(self.width, region.x + max(1, region.w)))
            ry2 = max(ry + 1, min(self.height, region.y + max(1, region.h)))
            img = img.crop((rx, ry, rx2, ry2))
            crop_box = BBoxPx(rx, ry, rx2 - rx, ry2 - ry)

        jpeg_bytes = encode_jpeg(img)
        return Frame(
            jpeg_bytes=jpeg_bytes,
            width=img.width,
            height=img.height,
            timestamp=time.monotonic(),
            seq=self._frame_seq,
            dhash=compute_dhash(img),
            crop_box=crop_box,
        )

    # --- Actuation ---

    def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        """Execute cursorless AX mutation without moving `self.cursor_pos`."""
        widget = self._resolve_widget(node=node, command=command)
        if widget is None:
            return (False, f"Target widget not found for node={node.id!r}")
        if not widget.enabled:
            return (False, f"Widget {widget.automation_id!r} is disabled")

        verb = command.verb
        if verb == "focus":
            self._focus_widget(widget)
            return (True, f"Focused {widget.automation_id}")

        if verb in {"fill", "type"}:
            if not widget.editable:
                return (False, f"Widget {widget.automation_id!r} is not editable")
            self._focus_widget(widget)
            text = command.text or ""
            if verb == "fill":
                widget.value = text
            else:
                widget.value = f"{widget.value}{text}"
            return (True, f"Set value on {widget.automation_id} ({len(widget.value)} chars)")

        if verb in {"click", "double"}:
            return self._activate_widget(widget)

        if verb == "scroll":
            sx, sy = self.scroll_offset
            self.scroll_offset = (sx + command.dx, sy + command.dy)
            return (True, f"Scrolled to {self.scroll_offset}")

        if verb == "press":
            return self._apply_keys(command.keys, target_widget=widget)

        return (False, f"Unsupported background verb: {verb!r}")

    def act_drive(self, command: Command) -> tuple[bool, str]:
        """Execute Drive-tier synthetic input, updating cursor and tracking held modifiers."""
        verb = command.verb

        if verb in {"move", "click", "double", "scroll"}:
            target_pt = self._resolve_drive_point(command)
            if target_pt is not None:
                self.cursor_pos = target_pt
                self.takeover_detector.record_synthetic_cursor(*target_pt)

            if verb == "move":
                return (True, f"Moved cursor to {self.cursor_pos}")

            if verb == "scroll":
                sx, sy = self.scroll_offset
                self.scroll_offset = (sx + command.dx, sy + command.dy)
                return (True, f"Scrolled at {self.cursor_pos} by ({command.dx}, {command.dy})")

            # click / double
            self.mouse_buttons_down.add("left")
            widget = self._widget_at_point(*self.cursor_pos)
            self.mouse_buttons_down.discard("left")
            if widget is not None:
                return self._activate_widget(widget)
            return (True, f"Clicked empty canvas at {self.cursor_pos}")

        if verb == "type":
            focused = self._focused_widget()
            if focused is None or not focused.editable:
                return (False, "No editable widget focused for Drive typing")
            focused.value = f"{focused.value}{command.text or ''}"
            return (True, f"Typed {len(command.text or '')} chars into {focused.automation_id}")

        if verb == "fill":
            widget = self._resolve_widget(node=None, command=command)
            if widget is None or not widget.editable:
                return (False, "Target editable widget not found for Drive fill")
            cx, cy = widget.bbox_px.center
            self.cursor_pos = (cx, cy)
            self.takeover_detector.record_synthetic_cursor(cx, cy)
            self._focus_widget(widget)
            widget.value = command.text or ""
            return (True, f"Filled {widget.automation_id}")

        if verb == "press":
            hold = bool(command.meta.get("hold"))
            modifiers = {"ctrl", "control", "shift", "alt", "option", "cmd", "command", "super", "win", "meta"}
            for key in command.keys:
                if hold or key in modifiers:
                    self.held_keys.add(key)
            ok, msg = self._apply_keys(command.keys, target_widget=self._focused_widget())
            if not hold:
                # Non-sticky chords release non-modifier key automatically; keep modifiers only when `hold=True`
                for key in command.keys:
                    if key not in modifiers or not command.meta.get("keep_modifiers"):
                        self.held_keys.discard(key)
            return (ok, msg)

        if verb == "focus":
            widget = self._resolve_widget(node=None, command=command)
            if widget is None:
                return (False, "Target widget not found")
            self._focus_widget(widget)
            return (True, f"Focused {widget.automation_id}")

        if verb == "open_app":
            app = (command.text or "").strip()
            if not app:
                return (False, "Missing app name")
            self.app_name = app
            self.window_title = f"{app} - Main"
            return (True, f"Switched active app to {app}")

        if verb == "navigate":
            url = (command.text or "").strip()
            if not url:
                return (False, "navigate requires a URL")
            self.current_url = url
            self.window_title = f"{url} - {self.app_name}"
            return (True, f"navigated to {url}")

        return (False, f"Unsupported drive verb: {verb!r}")

    def release_all_inputs(self) -> None:
        """Release all tracked synthetic modifier keys and mouse buttons."""
        self.held_keys.clear()
        self.mouse_buttons_down.clear()

    def seconds_since_human_input(self) -> float | None:
        return self.simulated_human_idle_s

    def poll_physical_takeover(self) -> bool:
        return self.takeover_detector.check(self.cursor_pos[0], self.cursor_pos[1])

    def poll_kill_switch(self) -> bool:
        if self._kill_latched:
            self._kill_latched = False
            return True
        return False

    # --- Simulation / Test helpers ---

    def trigger_human_mouse_move(self, dx: int, dy: int) -> tuple[int, int]:
        """Simulate human moving the physical mouse without updating synthetic target."""
        nx = max(0, min(self.width - 1, self.cursor_pos[0] + int(dx)))
        ny = max(0, min(self.height - 1, self.cursor_pos[1] + int(dy)))
        self.cursor_pos = (nx, ny)
        return self.cursor_pos

    def trigger_human_key(self, key: str = "a") -> None:
        """Simulate a non-synthetic human key press."""
        self.takeover_detector.record_non_synthetic_key()
        if key.strip().lower() in {"esc", "escape"}:
            self.trigger_esc_press()

    def trigger_esc_press(self, now: float | None = None) -> bool:
        """Simulate an Escape press; returns True and latches kill-switch on double-Esc."""
        triggered = self.esc_detector.record_esc(now=now)
        if triggered:
            self._kill_latched = True
        return triggered

    def open_modal(self) -> None:
        self.modal_open = True

    def close_modal(self) -> None:
        self.modal_open = False

    def draw_on_canvas(
        self,
        x: int = 1280,
        y: int = 220,
        w: int = 240,
        h: int = 460,
        color: tuple[int, int, int] = (30, 41, 59),
    ) -> None:
        """Paint a rectangle on the simulated canvas to trigger pixel-only diff without AX changes."""
        self.canvas_strokes.append(((x, y, x + w, y + h), color))

    # --- Internal helpers ---

    def _focus_widget(self, target: _MockWidget) -> None:
        for w in self._widgets:
            w.focused = w is target

    def _focused_widget(self) -> _MockWidget | None:
        for w in self._widgets:
            if w.focused and (not w.modal_only or self.modal_open):
                return w
        return None

    def _widget_at_point(self, x: int, y: int) -> _MockWidget | None:
        # Check modal widgets first when modal is open
        ordered = [w for w in self._widgets if w.modal_only and self.modal_open] + [
            w for w in self._widgets if not w.modal_only
        ]
        for w in ordered:
            b = w.bbox_px
            if b.x <= x < b.x + b.w and b.y <= y < b.y + b.h:
                return w
        return None

    def _resolve_widget(self, node: SceneNode | None, command: Command) -> _MockWidget | None:
        candidates = [w for w in self._widgets if not w.modal_only or self.modal_open]
        if node is not None:
            if node.native_handle:
                for w in candidates:
                    if w.automation_id == node.native_handle:
                        return w
            for w in candidates:
                if w.bbox_px == node.bbox_px:
                    return w
            for w in candidates:
                if clean_ui_text(w.label).lower() == clean_ui_text(node.label).lower():
                    return w
        if command.target_id:
            tid = command.target_id.lstrip("#")
            for w in candidates:
                if w.automation_id == tid:
                    return w
        if command.target_query:
            q = clean_ui_text(command.target_query).lower()
            for w in candidates:
                if q in clean_ui_text(w.label).lower() or q in w.automation_id.lower():
                    return w
        return None

    def _resolve_drive_point(self, command: Command) -> tuple[int, int] | None:
        if command.x is not None and command.y is not None:
            return (
                max(0, min(self.width - 1, int(command.x))),
                max(0, min(self.height - 1, int(command.y))),
            )
        meta_bbox = command.meta.get("bbox_px")
        if isinstance(meta_bbox, BBoxPx):
            return meta_bbox.center
        widget = self._resolve_widget(node=None, command=command)
        if widget is not None:
            return widget.bbox_px.center
        return None

    def _activate_widget(self, widget: _MockWidget) -> tuple[bool, str]:
        self._focus_widget(widget)
        if widget.automation_id == "btn_save_draft":
            self.draft_saved_count += 1
            return (True, f"Draft saved (#{self.draft_saved_count})")
        if widget.automation_id == "btn_publish":
            self.modal_open = True
            return (True, "Opened publish confirmation modal")
        if widget.automation_id == "btn_confirm_publish":
            self.published = True
            self.modal_open = False
            return (True, "Note published")
        if widget.automation_id == "btn_cancel_publish":
            self.modal_open = False
            return (True, "Cancelled publish modal")
        return (True, f"Clicked {widget.automation_id}")

    def _apply_keys(
        self,
        keys: tuple[str, ...],
        target_widget: _MockWidget | None = None,
    ) -> tuple[bool, str]:
        if not keys:
            return (False, "No keys specified")
        lowered = tuple(k.lower() for k in keys)
        if "escape" in lowered or "esc" in lowered:
            if self.modal_open:
                self.modal_open = False
                return (True, "Closed modal via Escape")
            return (True, "Pressed Escape")
        if lowered in {("ctrl", "s"), ("cmd", "s"), ("command", "s")}:
            self.draft_saved_count += 1
            return (True, f"Saved draft via hotkey (#{self.draft_saved_count})")
        if "enter" in lowered or "return" in lowered:
            if target_widget is not None and target_widget.role == "button":
                return self._activate_widget(target_widget)
            return (True, "Pressed Enter")
        return (True, f"Pressed {'+'.join(lowered)}")

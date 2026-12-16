"""Click-through Overlay HUD and fail-closed human confirmation gate for SkyGravity."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, ClassVar

from skygravity.core.contracts import BBoxPx, Command, DRAW_VERBS

logger = logging.getLogger(__name__)

OVERLAY_WINDOW_TITLE = "SkyGravity Overlay"


@dataclass(slots=True)
class OverlayAnnotation:
    """Single visual guidance primitive rendered on the SkyGravity Overlay HUD."""

    kind: str
    x: int
    y: int
    w: int = 0
    h: int = 0
    radius: int = 28
    text: str = ""
    step_num: int = 0
    expires_at: float = 0.0


class OverlayHUD:
    """Non-intrusive visual guidance overlay and fail-closed confirmation manager."""

    # SECURITY INVARIANT: External MCP tool calls must NEVER auto-confirm gated actions.
    allow_mcp_auto_confirm: ClassVar[bool] = False
    window_title: ClassVar[str] = OVERLAY_WINDOW_TITLE

    def __init__(self, enable_tk: bool = False) -> None:
        self.enable_tk = bool(enable_tk)
        self.annotations: list[OverlayAnnotation] = []
        self.pending_confirmation: dict[str, str] | None = None
        self.confirmation_log: list[dict[str, Any]] = []
        self._tk_root: Any = None
        self._tk_canvas: Any = None

        if self.enable_tk:
            self._init_tk_window()

    def _init_tk_window(self) -> None:  # pragma: no cover - GUI display optional
        try:
            import tkinter as tk

            root = tk.Tk()
            root.title(self.window_title)
            root.attributes("-topmost", True)
            root.overrideredirect(True)
            canvas = tk.Canvas(root, highlightthickness=0)
            canvas.pack(fill="both", expand=True)
            self._tk_root = root
            self._tk_canvas = canvas
        except Exception as exc:
            logger.debug("Tkinter overlay unavailable; running headless in memory: %s", exc)
            self._tk_root = None
            self._tk_canvas = None

    def prune_expired(self, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        self.annotations = [
            ann for ann in self.annotations if ann.expires_at <= 0.0 or ann.expires_at > ts
        ]

    def active_annotations(self, now: float | None = None) -> list[OverlayAnnotation]:
        self.prune_expired(now=now)
        return list(self.annotations)

    def clear(self) -> None:
        self.annotations.clear()
        self._sync_tk()

    def apply_draw_command(
        self,
        cmd: Command,
        target_box: BBoxPx | None = None,
        now: float | None = None,
    ) -> OverlayAnnotation | None:
        """Apply a drawing Command (`circle`, `box`, `label`, `arrow`, `step`, `clear`)."""
        ts = time.monotonic() if now is None else float(now)
        self.prune_expired(now=ts)

        verb = cmd.verb
        if verb not in DRAW_VERBS:
            raise ValueError(f"Command {verb!r} is not a draw verb")

        if verb == "clear":
            self.clear()
            return None

        ttl_s = (cmd.ttl_ms / 1000.0) if cmd.ttl_ms > 0 else 0.0
        expires_at = (ts + ttl_s) if ttl_s > 0.0 else 0.0

        if target_box is not None:
            cx, cy = target_box.center
            bx, by, bw, bh = target_box.x, target_box.y, target_box.w, target_box.h
        else:
            cx = int(cmd.x or 0)
            cy = int(cmd.y or 0)
            bx, by, bw, bh = cx, cy, 0, 0

        if verb == "circle":
            ann = OverlayAnnotation(
                kind="circle",
                x=cx,
                y=cy,
                radius=cmd.radius,
                text=cmd.text or "",
                expires_at=expires_at,
            )
        elif verb == "box":
            ann = OverlayAnnotation(
                kind="box",
                x=bx,
                y=by,
                w=bw,
                h=bh,
                text=cmd.text or "",
                expires_at=expires_at,
            )
        elif verb == "label":
            ann = OverlayAnnotation(
                kind="label",
                x=bx,
                y=max(0, by - 24) if target_box is not None else cy,
                w=bw,
                h=bh,
                text=cmd.text or "",
                expires_at=expires_at,
            )
        elif verb == "arrow":
            ann = OverlayAnnotation(
                kind="arrow",
                x=cx,
                y=cy,
                w=bw,
                h=bh,
                text=cmd.text or "",
                expires_at=expires_at,
            )
        else:  # "step"
            ann = OverlayAnnotation(
                kind="step",
                x=cx,
                y=cy,
                radius=cmd.radius,
                text=cmd.text or "",
                step_num=cmd.step_num,
                expires_at=expires_at,
            )

        self.annotations.append(ann)
        self._sync_tk()
        return ann

    async def request_confirmation(
        self,
        command_id: str,
        summary: str,
        risk_reason: str,
        timeout_s: float = 20.0,
        responder: Callable[[], Awaitable[bool]] | None = None,
    ) -> bool:
        """Request explicit human confirmation; fails closed (`False`) when headless or timed out."""
        if getattr(self, "allow_mcp_auto_confirm", False):
            logger.error(
                "Security invariant violation attempted: allow_mcp_auto_confirm must remain False; failing closed."
            )
            return False

        if responder is None:
            logger.warning(
                "Headless non-interactive confirmation for %s (%s: %s) has no human responder; failing closed.",
                command_id,
                summary,
                risk_reason,
            )
            self.confirmation_log.append(
                {
                    "command_id": command_id,
                    "summary": summary,
                    "risk_reason": risk_reason,
                    "approved": False,
                    "reason": "no_human_responder_fail_closed",
                }
            )
            return False

        self.pending_confirmation = {
            "command_id": command_id,
            "summary": summary,
            "risk_reason": risk_reason,
        }
        approved = False
        outcome_reason = "denied"
        try:
            approved = bool(await asyncio.wait_for(responder(), timeout=max(0.01, float(timeout_s))))
            outcome_reason = "approved" if approved else "rejected"
        except asyncio.TimeoutError:
            logger.warning("Confirmation timed out for %s after %.2fs; failing closed.", command_id, timeout_s)
            approved = False
            outcome_reason = "timeout_fail_closed"
        except Exception as exc:
            logger.warning("Confirmation responder failed for %s (%s); failing closed.", command_id, exc)
            approved = False
            outcome_reason = "error_fail_closed"
        finally:
            self.pending_confirmation = None
            self.confirmation_log.append(
                {
                    "command_id": command_id,
                    "summary": summary,
                    "risk_reason": risk_reason,
                    "approved": approved,
                    "reason": outcome_reason,
                }
            )
        return approved

    def _sync_tk(self) -> None:  # pragma: no cover - GUI display optional
        if self._tk_canvas is None or self._tk_root is None:
            return
        try:
            self._tk_canvas.delete("all")
            for ann in self.active_annotations():
                if ann.kind == "circle":
                    r = ann.radius
                    self._tk_canvas.create_oval(
                        ann.x - r, ann.y - r, ann.x + r, ann.y + r, outline="#38bdf8", width=3
                    )
                elif ann.kind == "box":
                    self._tk_canvas.create_rectangle(
                        ann.x, ann.y, ann.x + ann.w, ann.y + ann.h, outline="#38bdf8", width=3
                    )
                elif ann.kind == "label":
                    self._tk_canvas.create_text(
                        ann.x, ann.y, text=ann.text, fill="#f8fafc", anchor="nw"
                    )
                elif ann.kind == "step":
                    r = ann.radius
                    self._tk_canvas.create_oval(
                        ann.x - r, ann.y - r, ann.x + r, ann.y + r, fill="#0284c7", outline="#f8fafc"
                    )
                    self._tk_canvas.create_text(
                        ann.x, ann.y, text=f"{ann.step_num}. {ann.text}".strip(), fill="#ffffff"
                    )
            self._tk_root.update_idletasks()
        except Exception:
            pass

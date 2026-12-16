"""Cross-platform click-through Overlay HUD and fail-closed human confirmation gate for SkyGravity.

Supports native transparent click-through backends:
  - Linux / Wayland / Hyprland: GTK4 + gtk4-layer-shell (`Gtk4LayerShellOverlayBackend`)
  - macOS: AppKit transparent non-activating `NSPanel` (`AppKitOverlayBackend`)
  - Windows: Win32 `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST` (`Win32OverlayBackend`)
  - Fallback: Tkinter (`TkOverlayBackend`) or headless in-memory (`HeadlessOverlayBackend`)
"""

from __future__ import annotations

import asyncio
import ctypes
import importlib.util
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, ClassVar, Mapping, Protocol, Sequence

from skygravity.core.contracts import BBoxPx, Command, DRAW_VERBS

logger = logging.getLogger(__name__)

OVERLAY_WINDOW_TITLE = "SkyGravity Overlay"

# Win32 extended window styles for click-through transparent topmost HUD
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WIN32_OVERLAY_EX_STYLE = (
    WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
)
LWA_COLORKEY = 0x00000001
SW_SHOWNOACTIVATE = 4
SW_HIDE = 0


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


class OverlayBackend(Protocol):
    """Platform rendering backend for non-intrusive visual guidance annotations."""

    backend_name: str
    click_through: bool

    def render(self, annotations: Sequence[OverlayAnnotation]) -> None: ...

    def close(self) -> None: ...


class HeadlessOverlayBackend:
    """Zero-overhead in-memory backend for headless runs, MCP servers, and unit tests."""

    backend_name: str = "headless"
    click_through: bool = True

    def __init__(self) -> None:
        self.last_rendered: list[OverlayAnnotation] = []

    def render(self, annotations: Sequence[OverlayAnnotation]) -> None:
        self.last_rendered = list(annotations)

    def close(self) -> None:
        self.last_rendered.clear()


class Gtk4LayerShellOverlayBackend:  # pragma: no cover - requires live Wayland compositor
    """Wayland / Hyprland native transparent click-through HUD using GTK4 + gtk4-layer-shell."""

    backend_name: str = "gtk4_layer_shell"
    click_through: bool = True

    def __init__(self, title: str = OVERLAY_WINDOW_TITLE) -> None:
        import cairo  # type: ignore[import-not-found]
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gtk", "4.0")
        gi.require_version("Gtk4LayerShell", "1.0")
        from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell  # type: ignore[import-not-found]

        self._cairo = cairo
        self._Gdk = Gdk
        self._GLib = GLib
        self._Gtk = Gtk
        self._LayerShell = Gtk4LayerShell
        self._annotations: list[OverlayAnnotation] = []

        if not Gtk.is_initialized():
            Gtk.init()

        win = Gtk.Window(title=title)
        win.set_decorated(False)
        win.set_can_focus(False)
        win.set_focusable(False)

        Gtk4LayerShell.init_for_window(win)
        Gtk4LayerShell.set_layer(win, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_namespace(win, "skygravity-overlay")
        Gtk4LayerShell.set_keyboard_mode(win, Gtk4LayerShell.KeyboardMode.NONE)
        Gtk4LayerShell.set_exclusive_zone(win, -1)
        for edge in (
            Gtk4LayerShell.Edge.TOP,
            Gtk4LayerShell.Edge.BOTTOM,
            Gtk4LayerShell.Edge.LEFT,
            Gtk4LayerShell.Edge.RIGHT,
        ):
            Gtk4LayerShell.set_anchor(win, edge, True)

        css = Gtk.CssProvider()
        css.load_from_data(b"window, drawingarea { background-color: transparent; background: none; }")
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

        area = Gtk.DrawingArea()
        area.set_can_target(False)
        area.set_draw_func(self._on_draw)
        win.set_child(area)
        win.connect("realize", self._apply_click_through)

        self._win = win
        self._area = area

    def _apply_click_through(self, widget: Any) -> None:
        surface = widget.get_surface()
        if surface is not None and hasattr(surface, "set_input_region"):
            surface.set_input_region(self._cairo.Region())

    def _on_draw(self, _area: Any, cr: Any, _w: int, _h: int) -> None:
        cr.set_operator(self._cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.0)
        cr.paint()
        cr.set_operator(self._cairo.OPERATOR_OVER)

        for ann in self._annotations:
            if ann.kind == "circle":
                cr.set_source_rgba(0.22, 0.74, 0.97, 0.95)
                cr.set_line_width(3.0)
                cr.arc(ann.x, ann.y, max(4, ann.radius), 0, 2 * math.pi)
                cr.stroke()
            elif ann.kind == "box":
                cr.set_source_rgba(0.22, 0.74, 0.97, 0.14)
                cr.rectangle(ann.x, ann.y, max(1, ann.w), max(1, ann.h))
                cr.fill_preserve()
                cr.set_source_rgba(0.22, 0.74, 0.97, 0.95)
                cr.set_line_width(3.0)
                cr.stroke()
            elif ann.kind == "arrow":
                cr.set_source_rgba(0.98, 0.45, 0.09, 0.95)
                cr.set_line_width(3.5)
                sx, sy = ann.x - 42, ann.y - 42
                cr.move_to(sx, sy)
                cr.line_to(ann.x, ann.y)
                cr.stroke()
                cr.arc(ann.x, ann.y, 5, 0, 2 * math.pi)
                cr.fill()
            elif ann.kind == "step":
                r = max(14, ann.radius)
                cr.set_source_rgba(0.01, 0.52, 0.78, 0.92)
                cr.arc(ann.x, ann.y, r, 0, 2 * math.pi)
                cr.fill_preserve()
                cr.set_source_rgba(0.97, 0.98, 0.99, 0.95)
                cr.set_line_width(2.0)
                cr.stroke()
                cr.select_font_face("Sans", self._cairo.FONT_SLANT_NORMAL, self._cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(14.0)
                cr.move_to(ann.x - 5, ann.y + 5)
                cr.show_text(str(ann.step_num))
            if ann.text and ann.kind in {"label", "step", "circle", "box"}:
                tx = ann.x + (ann.radius + 8 if ann.kind in {"step", "circle"} else 0)
                ty = ann.y + (4 if ann.kind in {"step", "circle"} else max(16, 0))
                cr.select_font_face("Sans", self._cairo.FONT_SLANT_NORMAL, self._cairo.FONT_WEIGHT_BOLD)
                cr.set_font_size(14.0)
                ext = cr.text_extents(ann.text)
                cr.set_source_rgba(0.06, 0.09, 0.16, 0.86)
                cr.rectangle(tx - 6, ty - ext.height - 4, ext.width + 12, ext.height + 10)
                cr.fill()
                cr.set_source_rgba(0.97, 0.98, 0.99, 0.98)
                cr.move_to(tx, ty)
                cr.show_text(ann.text)

    def _pump_events(self) -> None:
        ctx = self._GLib.MainContext.default()
        for _ in range(16):
            if not ctx.iteration(False):
                break

    def render(self, annotations: Sequence[OverlayAnnotation]) -> None:
        self._annotations = list(annotations)
        if self._annotations:
            self._win.present()
            self._apply_click_through(self._win)
            self._area.queue_draw()
        else:
            self._win.set_visible(False)
        self._pump_events()

    def close(self) -> None:
        self._annotations.clear()
        try:
            self._win.close()
            self._pump_events()
        except Exception:
            pass


class AppKitOverlayBackend:  # pragma: no cover - requires macOS AppKit
    """macOS native click-through transparent floating NSPanel HUD."""

    backend_name: str = "appkit_nspanel"
    click_through: bool = True

    def __init__(self, title: str = OVERLAY_WINDOW_TITLE) -> None:
        import AppKit  # type: ignore[import-not-found]

        self._AppKit = AppKit
        screen = AppKit.NSScreen.mainScreen()
        frame = screen.frame() if screen is not None else ((0.0, 0.0), (1920.0, 1080.0))
        style = int(getattr(AppKit, "NSWindowStyleMaskBorderless", 0)) | int(
            getattr(AppKit, "NSWindowStyleMaskNonactivatingPanel", 1 << 7)
        )
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            style,
            int(getattr(AppKit, "NSBackingStoreBuffered", 2)),
            False,
        )
        panel.setTitle_(title)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(False)
        panel.setIgnoresMouseEvents_(True)
        panel.setLevel_(int(getattr(AppKit, "NSFloatingWindowLevel", 3)))
        behavior = int(getattr(AppKit, "NSWindowCollectionBehaviorCanJoinAllSpaces", 1)) | int(
            getattr(AppKit, "NSWindowCollectionBehaviorFullScreenAuxiliary", 1 << 8)
        )
        panel.setCollectionBehavior_(behavior)
        self._panel = panel
        self._annotations: list[OverlayAnnotation] = []

    def render(self, annotations: Sequence[OverlayAnnotation]) -> None:
        self._annotations = list(annotations)
        if self._annotations:
            self._panel.orderFrontRegardless()
            view = self._panel.contentView()
            if view is not None:
                view.setNeedsDisplay_(True)
        else:
            self._panel.orderOut_(None)

    def close(self) -> None:
        self._annotations.clear()
        try:
            self._panel.close()
        except Exception:
            pass


class Win32OverlayBackend:  # pragma: no cover - requires Windows Win32
    """Windows native click-through transparent topmost HUD using Win32 layered window."""

    backend_name: str = "win32_layered"
    click_through: bool = True
    ex_style: ClassVar[int] = WIN32_OVERLAY_EX_STYLE

    def __init__(self, title: str = OVERLAY_WINDOW_TITLE) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32OverlayBackend requires Windows")
        self._user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        self._gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]
        self._title = title
        self._hwnd = 0
        self._annotations: list[OverlayAnnotation] = []
        w = int(self._user32.GetSystemMetrics(0)) or 1920
        h = int(self._user32.GetSystemMetrics(1)) or 1080
        hwnd = int(
            self._user32.CreateWindowExW(
                self.ex_style,
                "STATIC",
                title,
                WS_POPUP,
                0,
                0,
                w,
                h,
                0,
                0,
                0,
                0,
            )
        )
        if hwnd == 0:
            raise RuntimeError("CreateWindowExW failed for SkyGravity Overlay")
        # Pure black (0x000000) becomes fully transparent via LWA_COLORKEY
        self._user32.SetLayeredWindowAttributes(hwnd, 0x000000, 0, LWA_COLORKEY)
        self._hwnd = hwnd

    def render(self, annotations: Sequence[OverlayAnnotation]) -> None:
        self._annotations = list(annotations)
        if not self._hwnd:
            return
        if not self._annotations:
            self._user32.ShowWindow(self._hwnd, SW_HIDE)
            return
        self._user32.ShowWindow(self._hwnd, SW_SHOWNOACTIVATE)
        hdc = self._user32.GetDC(self._hwnd)
        if not hdc:
            return
        try:
            pen = self._gdi32.CreatePen(0, 3, 0x00F8BD38)  # BGR for #38bdf8
            old_pen = self._gdi32.SelectObject(hdc, pen)
            null_brush = self._gdi32.GetStockObject(5)  # HOLLOW_BRUSH
            old_brush = self._gdi32.SelectObject(hdc, null_brush)
            for ann in self._annotations:
                if ann.kind in {"circle", "step"}:
                    r = max(6, ann.radius)
                    self._gdi32.Ellipse(hdc, ann.x - r, ann.y - r, ann.x + r, ann.y + r)
                elif ann.kind == "box":
                    self._gdi32.Rectangle(hdc, ann.x, ann.y, ann.x + max(1, ann.w), ann.y + max(1, ann.h))
            self._gdi32.SelectObject(hdc, old_pen)
            self._gdi32.SelectObject(hdc, old_brush)
            self._gdi32.DeleteObject(pen)
        finally:
            self._user32.ReleaseDC(self._hwnd, hdc)

    def close(self) -> None:
        self._annotations.clear()
        if self._hwnd:
            try:
                self._user32.DestroyWindow(self._hwnd)
            except Exception:
                pass
            self._hwnd = 0


class TkOverlayBackend:  # pragma: no cover - GUI display optional
    """Legacy Tkinter fallback overlay backend."""

    backend_name: str = "tkinter"
    click_through: bool = False

    def __init__(self, title: str = OVERLAY_WINDOW_TITLE) -> None:
        import tkinter as tk

        root = tk.Tk()
        root.title(title)
        root.attributes("-topmost", True)
        root.overrideredirect(True)
        canvas = tk.Canvas(root, highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        self._root = root
        self._canvas = canvas

    def render(self, annotations: Sequence[OverlayAnnotation]) -> None:
        try:
            self._canvas.delete("all")
            for ann in annotations:
                if ann.kind == "circle":
                    r = ann.radius
                    self._canvas.create_oval(
                        ann.x - r, ann.y - r, ann.x + r, ann.y + r, outline="#38bdf8", width=3
                    )
                elif ann.kind == "box":
                    self._canvas.create_rectangle(
                        ann.x, ann.y, ann.x + ann.w, ann.y + ann.h, outline="#38bdf8", width=3
                    )
                elif ann.kind == "label":
                    self._canvas.create_text(
                        ann.x, ann.y, text=ann.text, fill="#f8fafc", anchor="nw"
                    )
                elif ann.kind == "step":
                    r = ann.radius
                    self._canvas.create_oval(
                        ann.x - r, ann.y - r, ann.x + r, ann.y + r, fill="#0284c7", outline="#f8fafc"
                    )
                    self._canvas.create_text(
                        ann.x, ann.y, text=f"{ann.step_num}. {ann.text}".strip(), fill="#ffffff"
                    )
            self._root.update_idletasks()
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._root.destroy()
        except Exception:
            pass


def _has_gtk4_layer_shell() -> bool:
    if importlib.util.find_spec("gi") is None:
        return False
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gtk", "4.0")
        gi.require_version("Gtk4LayerShell", "1.0")
        return True
    except Exception:
        return False


def detect_overlay_backend(
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Report the best available native click-through Overlay HUD backend for `platform`."""
    plat = (platform or sys.platform).strip().lower()
    environ = os.environ if env is None else env

    if plat in {"darwin", "macos"}:
        has_appkit = importlib.util.find_spec("AppKit") is not None
        if has_appkit:
            return {
                "backend": "appkit_nspanel",
                "click_through": True,
                "available": True,
                "detail": "AppKit NSPanel (transparent, ignoresMouseEvents=True)",
            }
        return {
            "backend": "tkinter" if importlib.util.find_spec("tkinter") else "headless",
            "click_through": False,
            "available": False,
            "detail": "PyObjC AppKit missing; install skygravity[macos] for native click-through NSPanel HUD",
        }

    if plat in {"win32", "windows"}:
        is_win = sys.platform == "win32"
        return {
            "backend": "win32_layered",
            "click_through": True,
            "available": is_win,
            "detail": "Win32 layered topmost transparent HUD (WS_EX_LAYERED|WS_EX_TRANSPARENT)",
        }

    if plat.startswith("linux") or plat in {"omarchy", "hyprland", "wayland", "x11"}:
        is_wayland = bool(environ.get("WAYLAND_DISPLAY") or environ.get("HYPRLAND_INSTANCE_SIGNATURE"))
        if is_wayland and _has_gtk4_layer_shell():
            return {
                "backend": "gtk4_layer_shell",
                "click_through": True,
                "available": True,
                "detail": "GTK4 + gtk4-layer-shell (Wayland OVERLAY layer, empty Cairo input region)",
            }
        if importlib.util.find_spec("tkinter") is not None:
            return {
                "backend": "tkinter",
                "click_through": False,
                "available": True,
                "detail": "Tkinter fallback (install gtk4-layer-shell for native Wayland click-through HUD)",
            }
        return {
            "backend": "headless",
            "click_through": True,
            "available": False,
            "detail": "No GUI overlay toolkit available; running headless in memory",
        }

    return {
        "backend": "headless",
        "click_through": True,
        "available": True,
        "detail": "Headless in-memory overlay",
    }


class OverlayHUD:
    """Non-intrusive visual guidance overlay and fail-closed confirmation manager."""

    # SECURITY INVARIANT: External MCP tool calls must NEVER auto-confirm gated actions.
    allow_mcp_auto_confirm: ClassVar[bool] = False
    window_title: ClassVar[str] = OVERLAY_WINDOW_TITLE

    def __init__(
        self,
        enable_tk: bool = False,
        *,
        enable_native: bool = False,
        backend: OverlayBackend | None = None,
    ) -> None:
        self.enable_tk = bool(enable_tk)
        self.enable_native = bool(enable_native)
        self.annotations: list[OverlayAnnotation] = []
        self.pending_confirmation: dict[str, str] | None = None
        self.confirmation_log: list[dict[str, Any]] = []
        self._tk_root: Any = None
        self._tk_canvas: Any = None

        if backend is not None:
            self._backend: OverlayBackend = backend
        elif self.enable_native:
            self._backend = self._init_native_backend()
        elif self.enable_tk:
            self._backend = self._init_tk_backend()
        else:
            self._backend = HeadlessOverlayBackend()

    @property
    def backend_name(self) -> str:
        return getattr(self._backend, "backend_name", "headless")

    @property
    def click_through(self) -> bool:
        return bool(getattr(self._backend, "click_through", True))

    @staticmethod
    def detect_native_backend(
        platform: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        return detect_overlay_backend(platform=platform, env=env)

    def _init_native_backend(self) -> OverlayBackend:  # pragma: no cover - GUI display optional
        info = detect_overlay_backend()
        kind = info["backend"]
        try:
            if kind == "gtk4_layer_shell":
                return Gtk4LayerShellOverlayBackend(title=self.window_title)
            if kind == "appkit_nspanel":
                return AppKitOverlayBackend(title=self.window_title)
            if kind == "win32_layered":
                return Win32OverlayBackend(title=self.window_title)
            if kind == "tkinter":
                return self._init_tk_backend()
        except Exception as exc:
            logger.debug("Native overlay backend %s unavailable; falling back to headless: %s", kind, exc)
        return HeadlessOverlayBackend()

    def _init_tk_backend(self) -> OverlayBackend:  # pragma: no cover - GUI display optional
        try:
            be = TkOverlayBackend(title=self.window_title)
            self._tk_root = be._root
            self._tk_canvas = be._canvas
            return be
        except Exception as exc:
            logger.debug("Tkinter overlay unavailable; running headless in memory: %s", exc)
            self._tk_root = None
            self._tk_canvas = None
            return HeadlessOverlayBackend()

    def close(self) -> None:
        self.annotations.clear()
        self._backend.close()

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
        self._sync_backend()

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
        self._sync_backend(now=ts)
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

    def _sync_backend(self, now: float | None = None) -> None:
        try:
            self._backend.render(self.active_annotations(now=now))
        except Exception:
            pass

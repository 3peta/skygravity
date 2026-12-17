"""macOS OSDriver using Quartz/CoreGraphics, PyObjC AXUIElement, and zero-install JXA."""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from PIL import Image

from skygravity.core.contracts import (
    BBoxPx,
    Command,
    Frame,
    RawAXNode,
    SceneNode,
    clean_ui_text,
)
from ._utils import compute_dhash, encode_jpeg, mask_excluded_rects, matches_excluded_app
from .cdp_bridge import CDPBrowserBridge, CDPNodeHandle
from .mock import DoubleEscDetector, PhysicalTakeoverDetector

SKY_USER_DATA_TAG = 0x534B5947

if sys.platform == "darwin":
    try:
        import Quartz  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - optional PyObjC
        Quartz = None
    try:
        import AppKit  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - optional PyObjC
        AppKit = None
    try:
        import ApplicationServices  # type: ignore[import-not-found]
    except Exception:  # pragma: no cover - optional PyObjC
        ApplicationServices = None
else:
    Quartz = None
    AppKit = None
    ApplicationServices = None

_MAC_ROLE_MAP: dict[str, str] = {
    "AXButton": "button",
    "AXCheckBox": "checkbox",
    "AXRadioButton": "radio",
    "AXTextField": "textbox",
    "AXSearchField": "searchbox",
    "AXTextArea": "textarea",
    "AXComboBox": "combobox",
    "AXPopUpButton": "combobox",
    "AXMenuButton": "button",
    "AXMenuItem": "menuitem",
    "AXLink": "link",
    "AXStaticText": "text",
    "AXWindow": "window",
    "AXSheet": "dialog",
    "AXDialog": "dialog",
    "AXTab": "tab",
    "AXSlider": "slider",
    "AXImage": "image",
    "AXRow": "row",
    "AXCell": "cell",
}

_EDITABLE_AX_ROLES = frozenset(
    {"AXTextField", "AXSearchField", "AXTextArea", "AXComboBox"}
)

_MAC_KEYCODES: dict[str, int] = {
    "a": 0x00,
    "s": 0x01,
    "d": 0x02,
    "f": 0x03,
    "h": 0x04,
    "g": 0x05,
    "z": 0x06,
    "x": 0x07,
    "c": 0x08,
    "v": 0x09,
    "b": 0x0B,
    "q": 0x0C,
    "w": 0x0D,
    "e": 0x0E,
    "r": 0x0F,
    "y": 0x10,
    "t": 0x11,
    "1": 0x12,
    "2": 0x13,
    "3": 0x14,
    "4": 0x15,
    "6": 0x16,
    "5": 0x17,
    "equal": 0x18,
    "=": 0x18,
    "9": 0x19,
    "7": 0x1A,
    "minus": 0x1B,
    "-": 0x1B,
    "8": 0x1C,
    "0": 0x1D,
    "rightbracket": 0x1E,
    "]": 0x1E,
    "o": 0x1F,
    "u": 0x20,
    "leftbracket": 0x21,
    "[": 0x21,
    "i": 0x22,
    "p": 0x23,
    "return": 0x24,
    "enter": 0x24,
    "l": 0x25,
    "j": 0x26,
    "quote": 0x27,
    "'": 0x27,
    "k": 0x28,
    "semicolon": 0x29,
    ";": 0x29,
    "backslash": 0x2A,
    "\\": 0x2A,
    "comma": 0x2B,
    ",": 0x2B,
    "slash": 0x2C,
    "/": 0x2C,
    "n": 0x2D,
    "m": 0x2E,
    "period": 0x2F,
    ".": 0x2F,
    "tab": 0x30,
    "space": 0x31,
    "grave": 0x32,
    "`": 0x32,
    "backspace": 0x33,
    "delete": 0x33,
    "esc": 0x35,
    "escape": 0x35,
    "cmd": 0x37,
    "command": 0x37,
    "meta": 0x37,
    "super": 0x37,
    "shift": 0x38,
    "option": 0x3A,
    "alt": 0x3A,
    "ctrl": 0x3B,
    "control": 0x3B,
    "f5": 0x60,
    "f6": 0x61,
    "f7": 0x62,
    "f3": 0x63,
    "f8": 0x64,
    "f9": 0x65,
    "f11": 0x67,
    "f10": 0x6D,
    "f12": 0x6F,
    "home": 0x73,
    "pageup": 0x74,
    "page_up": 0x74,
    "forwarddelete": 0x75,
    "f4": 0x76,
    "end": 0x77,
    "f2": 0x78,
    "pagedown": 0x79,
    "page_down": 0x79,
    "f1": 0x7A,
    "left": 0x7B,
    "right": 0x7C,
    "down": 0x7D,
    "up": 0x7E,
}

_MODIFIER_KEYCODES: tuple[tuple[str, int], ...] = (
    ("command", 0x37),
    ("shift", 0x38),
    ("option", 0x3A),
    ("control", 0x3B),
)

_MODIFIER_FLAG_NAMES: dict[str, str] = {
    "cmd": "kCGEventFlagMaskCommand",
    "command": "kCGEventFlagMaskCommand",
    "meta": "kCGEventFlagMaskCommand",
    "super": "kCGEventFlagMaskCommand",
    "shift": "kCGEventFlagMaskShift",
    "option": "kCGEventFlagMaskAlternate",
    "alt": "kCGEventFlagMaskAlternate",
    "ctrl": "kCGEventFlagMaskControl",
    "control": "kCGEventFlagMaskControl",
}

_JXA_AX_SCRIPT = r"""
ObjC.import('stdlib');
function safe(fn, fallback) { try { var v = fn(); return v === undefined || v === null ? fallback : v; } catch (e) { return fallback; } }
var se = Application("System Events");
var front = safe(function() { return se.processes.whose({frontmost: true})[0]; }, null);
if (!front) {
  JSON.stringify({app: "", window: "", pid: 0, elements: []});
} else {
  var appName = safe(function() { return String(front.name()); }, "");
  var pid = safe(function() { return Number(front.unixId()); }, 0);
  var win = safe(function() { return front.windows[0]; }, null);
  var winTitle = win ? safe(function() { return String(win.name()); }, "") : "";
  var out = [];
  var maxNodes = __MAX_NODES__;
  function walk(el, depth, path) {
    if (!el || out.length >= maxNodes || depth > 8) return;
    var role = safe(function() { return String(el.role()); }, "");
    var name = safe(function() { return String(el.name() || ""); }, "");
    var title = safe(function() { return String(el.title() || ""); }, "");
    var desc = safe(function() { return String(el.description() || ""); }, "");
    var val = safe(function() { var v = el.value(); return v === null || v === undefined ? "" : String(v); }, "");
    var pos = safe(function() { return el.position(); }, null);
    var size = safe(function() { return el.size(); }, null);
    var enabled = safe(function() { return Boolean(el.enabled()); }, true);
    var focused = safe(function() { return Boolean(el.focused()); }, false);
    if (pos && size && size[0] > 0 && size[1] > 0) {
      out.push({
        role: role,
        name: name || title || desc,
        title: title,
        value: val,
        position: [Number(pos[0]), Number(pos[1])],
        size: [Number(size[0]), Number(size[1])],
        enabled: enabled,
        focused: focused,
        path: path
      });
    }
    var children = safe(function() { return el.uiElements(); }, []);
    for (var i = 0; i < children.length && out.length < maxNodes; i++) {
      walk(children[i], depth + 1, path + "/" + role + "[" + i + "]");
    }
  }
  if (win) walk(win, 0, "root");
  JSON.stringify({app: appName, window: winTitle, pid: pid, elements: out});
}
"""


def _default_subprocess_runner(
    args: Sequence[str],
    timeout: float = 2.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _load_coregraphics() -> ctypes.CDLL | None:
    if sys.platform != "darwin":
        return None
    candidates = [
        "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics",
        ctypes.util.find_library("CoreGraphics") or "",
    ]
    for path in candidates:
        if not path:
            continue
        try:
            lib = ctypes.CDLL(path)
            lib.CGMainDisplayID.restype = ctypes.c_uint32
            lib.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
            lib.CGDisplayPixelsWide.restype = ctypes.c_size_t
            lib.CGDisplayPixelsHigh.argtypes = [ctypes.c_uint32]
            lib.CGDisplayPixelsHigh.restype = ctypes.c_size_t
            return lib
        except OSError:
            continue
    return None


class MacOSDriver:
    """macOS driver using Quartz, PyObjC AXUIElement, and bounded JXA fallbacks."""

    platform_name: str = "macos"

    def __init__(
        self,
        subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
        jxa_timeout_s: float = 2.0,
        deadband_px: float = 14.0,
        esc_window_s: float = 1.0,
        capture_provider: Callable[[BBoxPx | None, Sequence[str]], Image.Image] | None = None,
        cdp_bridge: CDPBrowserBridge | None = None,
    ) -> None:
        self._run = subprocess_runner or _default_subprocess_runner
        self._custom_runner = subprocess_runner is not None
        self._jxa_timeout_s = max(0.1, float(jxa_timeout_s))
        self._capture_provider = capture_provider
        self._cg = _load_coregraphics()
        if cdp_bridge is not None:
            self._cdp: CDPBrowserBridge | None = cdp_bridge
        elif subprocess_runner is None:
            self._cdp = CDPBrowserBridge()
        else:
            self._cdp = None

        self._frame_seq = 0
        self._held_keys: set[str] = set()
        self._mouse_down = False
        self._esc_prev_down = False
        self._kill_latched = False
        self._last_synthetic_mono: float = 0.0

        self.esc_detector = DoubleEscDetector(window_s=esc_window_s)
        self.takeover_detector = PhysicalTakeoverDetector(deadband_px=deadband_px)

    # --- Parsing helpers (exposed for unit tests) ---

    @staticmethod
    def map_ax_role(raw_role: str) -> str:
        return _MAC_ROLE_MAP.get(raw_role, raw_role.removeprefix("AX").lower() or "unknown")

    @classmethod
    def parse_jxa_ax_json(
        cls,
        raw_json: str,
        exclude_apps: Sequence[str] = (),
        max_nodes: int = 250,
    ) -> list[RawAXNode]:
        """Parse JXA System Events JSON payload into normalized RawAXNode list."""
        text = (raw_json or "").strip()
        if not text:
            return []
        payload = json.loads(text)
        if isinstance(payload, list):
            app_name = ""
            window_title = ""
            pid = 0
            window_id = "macos_win_0"
            elements = payload
        elif isinstance(payload, dict):
            app_name = clean_ui_text(payload.get("app") or payload.get("app_name") or "")
            window_title = clean_ui_text(payload.get("window") or payload.get("window_title") or "")
            pid = int(payload.get("pid") or 0)
            window_id = str(payload.get("window_id") or f"macos_{pid}_{window_title[:24]}")
            elements = payload.get("elements") or []
        else:
            return []

        if matches_excluded_app((app_name, window_title), exclude_apps):
            return []

        out: list[RawAXNode] = []
        for idx, item in enumerate(elements):
            if len(out) >= max_nodes or not isinstance(item, dict):
                break
            raw_role = str(item.get("role") or "AXUnknown")
            pos = item.get("position") or [0, 0]
            size = item.get("size") or [0, 0]
            try:
                x, y = int(round(float(pos[0]))), int(round(float(pos[1])))
                w, h = int(round(float(size[0]))), int(round(float(size[1])))
            except (IndexError, TypeError, ValueError):
                continue
            if w <= 0 or h <= 0:
                continue

            label = clean_ui_text(item.get("name") or item.get("title") or item.get("description") or "")
            value = clean_ui_text(str(item.get("value") or ""))
            role = cls.map_ax_role(raw_role)
            editable = bool(item.get("editable", raw_role in _EDITABLE_AX_ROLES))
            out.append(
                RawAXNode(
                    window_id=window_id,
                    role=role,
                    raw_role=raw_role,
                    bbox_px=BBoxPx(x, y, w, h),
                    label=label,
                    value=value,
                    automation_id=clean_ui_text(item.get("identifier") or ""),
                    path=str(item.get("path") or f"root/el[{idx}]"),
                    editable=editable,
                    enabled=bool(item.get("enabled", True)),
                    focused=bool(item.get("focused", False)),
                    help_text=clean_ui_text(item.get("help") or ""),
                    dialog_context=clean_ui_text(item.get("dialog_context") or ""),
                    window_title=window_title,
                    app_name=app_name,
                    pid=pid,
                )
            )
        return out

    # --- OSDriver protocol ---

    def get_screen_size(self) -> tuple[int, int]:
        if Quartz is not None:
            try:
                did = Quartz.CGMainDisplayID()
                w = int(Quartz.CGDisplayPixelsWide(did))
                h = int(Quartz.CGDisplayPixelsHigh(did))
                if w > 0 and h > 0:
                    return (w, h)
            except Exception:
                pass
        if self._cg is not None:
            try:
                did = self._cg.CGMainDisplayID()
                w = int(self._cg.CGDisplayPixelsWide(did))
                h = int(self._cg.CGDisplayPixelsHigh(did))
                if w > 0 and h > 0:
                    return (w, h)
            except Exception:
                pass
        return (1920, 1080)

    def _query_active_window_title_pyobjc(self, pid: int) -> str:
        if ApplicationServices is None or pid <= 0:
            return ""
        try:
            app_el = ApplicationServices.AXUIElementCreateApplication(pid)
            err, focused_win = ApplicationServices.AXUIElementCopyAttributeValue(
                app_el, "AXFocusedWindow", None
            )
            if err != 0 or focused_win is None:
                return ""
            _, win_title_raw = ApplicationServices.AXUIElementCopyAttributeValue(
                focused_win, "AXTitle", None
            )
            return clean_ui_text(str(win_title_raw or ""))
        except Exception:
            return ""

    def get_active_window(self) -> dict[str, Any]:
        if AppKit is not None:
            try:
                app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
                if app is not None:
                    app_name = clean_ui_text(app.localizedName() or "")
                    pid = int(app.processIdentifier())
                    win_title = (
                        self._query_active_window_title_pyobjc(pid)
                        if ApplicationServices is not None
                        else self._query_active_window_title_jxa()
                    )
                    return {
                        "app_name": app_name,
                        "window_title": win_title or app_name,
                        "window_id": f"macos_{pid}",
                        "pid": pid,
                    }
            except Exception:
                pass

        script = (
            'var se=Application("System Events");'
            'var p=se.processes.whose({frontmost:true})[0];'
            'var w=p.windows.length?p.windows[0].name():"";'
            'JSON.stringify({app_name:String(p.name()),window_title:String(w),pid:Number(p.unixId())});'
        )
        try:
            res = self._run(
                ["osascript", "-l", "JavaScript", "-e", script],
                timeout=self._jxa_timeout_s,
            )
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout.strip())
                pid = int(data.get("pid") or 0)
                return {
                    "app_name": clean_ui_text(data.get("app_name") or ""),
                    "window_title": clean_ui_text(data.get("window_title") or ""),
                    "window_id": f"macos_{pid}",
                    "pid": pid,
                }
        except Exception:
            pass
        return {"app_name": "", "window_title": "", "window_id": "macos_0", "pid": 0}

    def read_ax_tree(
        self,
        exclude_apps: Sequence[str] = (),
        max_nodes: int = 250,
    ) -> list[RawAXNode]:
        # Tier 0.5 CDP DOM bridge for Chromium/Electron browsers when reachable
        if self._cdp is not None:
            active = self.get_active_window()
            if not matches_excluded_app(
                (str(active.get("app_name") or ""), str(active.get("window_title") or "")),
                exclude_apps,
            ):
                cdp_nodes = self._cdp.read_dom_nodes(active_window=active, max_nodes=max_nodes)
                if cdp_nodes:
                    return cdp_nodes

        # Prefer PyObjC AXUIElement when available on macOS (skipped when custom subprocess_runner is injected)
        if not self._custom_runner and ApplicationServices is not None and AppKit is not None:
            nodes = self._read_ax_tree_pyobjc(exclude_apps=exclude_apps, max_nodes=max_nodes)
            if nodes:
                return nodes

        # Zero-install native JXA fallback
        script = _JXA_AX_SCRIPT.replace("__MAX_NODES__", str(max(1, int(max_nodes))))
        try:
            res = self._run(
                ["osascript", "-l", "JavaScript", "-e", script],
                timeout=self._jxa_timeout_s,
            )
            if res.returncode != 0 or not res.stdout:
                return []
            return self.parse_jxa_ax_json(
                res.stdout,
                exclude_apps=exclude_apps,
                max_nodes=max_nodes,
            )
        except Exception:
            return []

    def capture_frame(
        self,
        region: BBoxPx | None = None,
        exclude_apps: Sequence[str] = (),
    ) -> Frame:
        self._frame_seq += 1
        img: Image.Image | None = None
        excluded_rects = self._get_excluded_window_rects(exclude_apps)

        if self._capture_provider is not None:
            img = self._capture_provider(region, exclude_apps)
        elif not self._custom_runner and Quartz is not None:
            img = self._capture_via_quartz(region=region, exclude_apps=exclude_apps)

        if img is None:
            img = self._capture_via_screencapture(region=region)

        if img is None:
            sw, sh = self.get_screen_size()
            w = region.w if region is not None else sw
            h = region.h if region is not None else sh
            img = Image.new("RGB", (max(1, w), max(1, h)), (0, 0, 0))

        # Apply privacy masking if any excluded window rects were detected
        if excluded_rects:
            img = mask_excluded_rects(img, excluded_rects, crop_region=region)

        crop_box: BBoxPx | None = None
        if region is not None:
            crop_box = BBoxPx(region.x, region.y, img.width, img.height)

        return Frame(
            jpeg_bytes=encode_jpeg(img),
            width=img.width,
            height=img.height,
            timestamp=time.monotonic(),
            seq=self._frame_seq,
            dhash=compute_dhash(img),
            crop_box=crop_box,
        )

    @staticmethod
    def check_accessibility_permissions() -> dict[str, Any]:
        """Inspect real macOS Accessibility & Screen Recording trust flags when running on Darwin."""
        ax_trusted: bool | None = None
        screen_recording: bool | None = None
        if sys.platform == "darwin":
            if ApplicationServices is not None and hasattr(ApplicationServices, "AXIsProcessTrusted"):
                try:
                    ax_trusted = bool(ApplicationServices.AXIsProcessTrusted())
                except Exception:
                    ax_trusted = None
            if Quartz is not None and hasattr(Quartz, "CGPreflightScreenCaptureAccess"):
                try:
                    screen_recording = bool(Quartz.CGPreflightScreenCaptureAccess())
                except Exception:
                    screen_recording = None
        return {
            "ax_trusted": ax_trusted,
            "screen_recording": screen_recording,
        }

    def _focus_window_cursorless(self, pid: int = 0, app_name: str = "") -> tuple[bool, str]:
        """Activate a macOS app/window without moving the physical cursor."""
        if AppKit is not None and pid > 0:
            try:
                app_cls = getattr(AppKit, "NSRunningApplication", None)
                if app_cls is not None:
                    running = app_cls.runningApplicationWithProcessIdentifier_(int(pid))
                    if running is not None:
                        opts = int(getattr(AppKit, "NSApplicationActivateIgnoringOtherApps", 1 << 1))
                        if bool(running.activateWithOptions_(opts)):
                            return (True, f"AppKit activate pid={pid}")
            except Exception:
                pass

        clean_app = (app_name or "").strip()
        if pid <= 0 and not clean_app:
            return (False, "Missing pid or app_name for macOS cursorless focus")

        if pid > 0:
            jxa = (
                'var se=Application("System Events");'
                f'var ps=se.processes.whose({{unixId:{int(pid)}}});'
                'if(ps.length){ps[0].frontmost=true;JSON.stringify({ok:true,detail:"jxa_frontmost_pid"});}'
                'else{JSON.stringify({ok:false,detail:"process_not_found"});}'
            )
        else:
            jxa = (
                'var se=Application("System Events");'
                f'var ps=se.processes.whose({{name:{json.dumps(clean_app)}}});'
                'if(ps.length){ps[0].frontmost=true;JSON.stringify({ok:true,detail:"jxa_frontmost_app"});}'
                'else{JSON.stringify({ok:false,detail:"process_not_found"});}'
            )
        try:
            res = self._run(
                ["osascript", "-l", "JavaScript", "-e", jxa],
                timeout=self._jxa_timeout_s,
            )
            if res.returncode == 0 and res.stdout.strip():
                parsed = json.loads(res.stdout.strip().splitlines()[-1])
                return (bool(parsed.get("ok")), str(parsed.get("detail") or ""))
            return (False, (res.stderr or "").strip() or "JXA focus failed")
        except Exception as exc:
            return (False, str(exc))

    def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        """Cursorless CDP / AX actuation via PyObjC AXUIElement or targeted JXA."""
        if isinstance(node.native_handle, CDPNodeHandle) and self._cdp is not None:
            return self._cdp.act_node(node, command)
        if (
            command.verb == "focus"
            and (node.raw_role == "AXWindow" or node.role == "window")
            and (node.pid > 0 or node.app_name)
        ):
            ok_win, msg_win = self._focus_window_cursorless(pid=node.pid, app_name=node.app_name)
            if ok_win:
                return (True, msg_win)

        if ApplicationServices is not None and node.native_handle is not None:
            ok, msg = self._act_background_pyobjc(node.native_handle, command)
            if ok:
                return (True, msg)

        ok_jxa, msg_jxa = self._act_background_jxa(node, command)
        if not ok_jxa and command.verb == "focus" and (node.pid > 0 or node.app_name):
            ok_win, msg_win = self._focus_window_cursorless(pid=node.pid, app_name=node.app_name)
            if ok_win:
                return (True, msg_win)
        return (ok_jxa, msg_jxa)

    def act_drive(self, command: Command) -> tuple[bool, str]:
        """Synthetic input tagged with kCGEventSourceUserData = SKY_USER_DATA_TAG."""
        verb = command.verb
        if verb == "focus":
            meta_raw_role = str(command.meta.get("raw_role") or "")
            meta_role = str(command.meta.get("role") or "")
            meta_pid = int(command.meta.get("pid") or 0)
            meta_app = str(command.meta.get("app_name") or "")
            if (
                (meta_raw_role == "AXWindow" or meta_role == "window" or (command.x is None and command.y is None))
                and (meta_pid > 0 or meta_app)
            ):
                ok_focus, focus_msg = self._focus_window_cursorless(pid=meta_pid, app_name=meta_app)
                if ok_focus:
                    return (True, focus_msg)
        if verb in {"move", "click", "double", "scroll", "focus"}:
            x = command.x
            y = command.y
            if x is None or y is None:
                meta_bbox = command.meta.get("bbox_px")
                if isinstance(meta_bbox, BBoxPx):
                    x, y = meta_bbox.center
            if x is not None and y is not None:
                self.takeover_detector.record_synthetic_cursor(x, y)
                self._post_mouse_event("move", x, y)
            if verb == "move":
                return (True, f"Moved cursor to ({x}, {y})")
            if verb == "scroll":
                self._post_scroll_event(command.dx, command.dy)
                return (True, f"Scrolled ({command.dx}, {command.dy})")
            if x is None or y is None:
                return (False, f"Drive {verb} requires target coordinates")
            self._mouse_down = True
            self._post_mouse_event("click", x, y, click_count=2 if verb == "double" else 1)
            self._mouse_down = False
            return (True, f"{verb} at ({x}, {y})")

        if verb == "fill":
            x = command.x
            y = command.y
            if x is None or y is None:
                meta_bbox = command.meta.get("bbox_px")
                if isinstance(meta_bbox, BBoxPx):
                    x, y = meta_bbox.center
            if x is not None and y is not None:
                self.takeover_detector.record_synthetic_cursor(x, y)
                self._post_mouse_event("move", x, y)
                self._mouse_down = True
                self._post_mouse_event("click", x, y, click_count=1)
                self._mouse_down = False
            ok_sel, sel_msg = self._post_key_chord(("cmd", "a"), hold=False)
            if not ok_sel:
                return (False, f"fill select-all failed: {sel_msg}")
            text = command.text or ""
            if not text:
                ok_clr, clr_msg = self._post_key_chord(("backspace",), hold=False)
                return (ok_clr, "fill cleared (0 chars)" if ok_clr else f"fill clear failed: {clr_msg}")
            ok_type, type_msg = self._post_unicode_text(text)
            return (ok_type, f"fill via drive ({len(text)} chars)" if ok_type else f"fill type failed: {type_msg}")

        if verb == "press":
            return self._post_key_chord(command.keys, hold=bool(command.meta.get("hold")))

        if verb == "type":
            return self._post_unicode_text(command.text or "")

        if verb == "open_app":
            app = (command.text or "").strip()
            if not app:
                return (False, "Missing app name")
            low = app.lower()
            is_url_or_path = (
                low.startswith(("http://", "https://", "file://", "mailto:"))
                or app.startswith(("/", "~/"))
                or os.path.exists(os.path.expanduser(app))
            )
            cmd_args = ["open", app] if is_url_or_path else ["open", "-a", app]
            res = self._run(cmd_args, timeout=2.0)
            label = " ".join(cmd_args)
            return (res.returncode == 0, label if res.returncode == 0 else (res.stderr or "open failed"))

        if verb == "navigate":
            url = (command.text or "").strip()
            if not url:
                return (False, "navigate requires a URL")
            ok_chord, msg_chord = self._post_key_chord(("cmd", "l"), hold=False)
            if not ok_chord:
                return (False, f"navigate focus address bar failed: {msg_chord}")
            time.sleep(0.03)
            ok_txt, msg_txt = self._post_unicode_text(url)
            if not ok_txt:
                return (False, f"navigate type URL failed: {msg_txt}")
            time.sleep(0.02)
            ok_ent, msg_ent = self._post_key_chord(("enter",), hold=False)
            if not ok_ent:
                return (False, f"navigate submit failed: {msg_ent}")
            return (True, f"navigated to {url}")

        return (False, f"Unsupported drive verb: {verb!r}")

    def release_all_inputs(self) -> None:
        if Quartz is not None:
            try:
                source = self._tagged_event_source()
                for name, keycode in _MODIFIER_KEYCODES:
                    ev = Quartz.CGEventCreateKeyboardEvent(source, keycode, False)
                    if ev is not None:
                        Quartz.CGEventSetIntegerValueField(
                            ev, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG
                        )
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
                if self._mouse_down:
                    loc = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
                    up = Quartz.CGEventCreateMouseEvent(
                        source, Quartz.kCGEventLeftMouseUp, loc, Quartz.kCGMouseButtonLeft
                    )
                    if up is not None:
                        Quartz.CGEventSetIntegerValueField(
                            up, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG
                        )
                        Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
            except Exception:
                pass
        self._held_keys.clear()
        self._mouse_down = False

    def seconds_since_human_input(self) -> float | None:
        if Quartz is None:
            return None
        try:
            event_types = (
                Quartz.kCGEventKeyDown,
                Quartz.kCGEventMouseMoved,
                Quartz.kCGEventLeftMouseDown,
            )
            elapsed_s = min(
                float(
                    Quartz.CGEventSourceSecondsSinceLastEventType(
                        Quartz.kCGEventSourceStateHIDSystemState, ev_type
                    )
                )
                for ev_type in event_types
            )
            if self._last_synthetic_mono > 0.0:
                since_synth = time.monotonic() - self._last_synthetic_mono
                if elapsed_s >= since_synth - 0.15:
                    return None
            return elapsed_s
        except Exception:
            return None

    def poll_physical_takeover(self) -> bool:
        if Quartz is None:
            return False
        try:
            ev = Quartz.CGEventCreate(None)
            loc = Quartz.CGEventGetLocation(ev)
            ox, oy = int(round(loc.x)), int(round(loc.y))
            # Detect recent non-synthetic keyboard event via HID state if available
            human_key = False
            since_key = Quartz.CGEventSourceSecondsSinceLastEventType(
                Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGEventKeyDown
            )
            if since_key < 0.08 and not self._held_keys:
                # Could be human typing when we aren't holding keys
                human_key = True
            return self.takeover_detector.check(ox, oy, non_synthetic_key=human_key)
        except Exception:
            return False

    def poll_kill_switch(self) -> bool:
        if self._kill_latched:
            self._kill_latched = False
            return True
        if Quartz is None:
            return False
        try:
            down = bool(
                Quartz.CGEventSourceKeyState(
                    Quartz.kCGEventSourceStateHIDSystemState, _MAC_KEYCODES["escape"]
                )
            )
            if down and not self._esc_prev_down:
                self._esc_prev_down = True
                return self.esc_detector.record_esc()
            if not down:
                self._esc_prev_down = False
        except Exception:
            pass
        return False

    # --- Internal macOS implementations ---

    def _query_active_window_title_jxa(self) -> str:
        try:
            res = self._run(
                [
                    "osascript",
                    "-l",
                    "JavaScript",
                    "-e",
                    'Application("System Events").processes.whose({frontmost:true})[0].windows[0].name()',
                ],
                timeout=self._jxa_timeout_s,
            )
            if res.returncode == 0:
                return clean_ui_text(res.stdout)
        except Exception:
            pass
        return ""

    def _read_ax_tree_pyobjc(
        self,
        exclude_apps: Sequence[str],
        max_nodes: int,
    ) -> list[RawAXNode]:  # pragma: no cover - requires macOS PyObjC
        try:
            front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
            if front is None:
                return []
            app_name = clean_ui_text(front.localizedName() or "")
            pid = int(front.processIdentifier())
            if matches_excluded_app((app_name,), exclude_apps):
                return []
            app_el = ApplicationServices.AXUIElementCreateApplication(pid)
            err, focused_win = ApplicationServices.AXUIElementCopyAttributeValue(
                app_el, "AXFocusedWindow", None
            )
            if err != 0 or focused_win is None:
                return []
            _, win_title_raw = ApplicationServices.AXUIElementCopyAttributeValue(
                focused_win, "AXTitle", None
            )
            win_title = clean_ui_text(str(win_title_raw or ""))
            if matches_excluded_app((app_name, win_title), exclude_apps):
                return []

            out: list[RawAXNode] = []

            def walk(el: Any, depth: int, path: str) -> None:
                if len(out) >= max_nodes or depth > 8:
                    return
                _, raw_role = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXRole", None)
                raw_role_s = str(raw_role or "AXUnknown")
                _, title = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXTitle", None)
                _, desc = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXDescription", None)
                _, val = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXValue", None)
                _, enabled = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXEnabled", None)
                _, focused = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXFocused", None)
                _, pos_val = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXPosition", None)
                _, size_val = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXSize", None)
                if pos_val is not None and size_val is not None:
                    ok_p, pt = ApplicationServices.AXValueGetValue(pos_val, ApplicationServices.kAXValueCGPointType, None)
                    ok_s, sz = ApplicationServices.AXValueGetValue(size_val, ApplicationServices.kAXValueCGSizeType, None)
                    if ok_p and ok_s and sz.width > 0 and sz.height > 0:
                        out.append(
                            RawAXNode(
                                window_id=f"macos_{pid}",
                                role=self.map_ax_role(raw_role_s),
                                raw_role=raw_role_s,
                                bbox_px=BBoxPx(int(pt.x), int(pt.y), int(sz.width), int(sz.height)),
                                label=clean_ui_text(str(title or desc or "")),
                                value=clean_ui_text(str(val or "")),
                                path=path,
                                editable=raw_role_s in _EDITABLE_AX_ROLES,
                                enabled=bool(True if enabled is None else enabled),
                                focused=bool(focused),
                                window_title=win_title,
                                app_name=app_name,
                                pid=pid,
                                native_handle=el,
                            )
                        )
                _, children = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXChildren", None)
                if children:
                    for idx, child in enumerate(children):
                        if len(out) >= max_nodes:
                            break
                        walk(child, depth + 1, f"{path}/{raw_role_s}[{idx}]")

            walk(focused_win, 0, "root")
            return out
        except Exception:
            return []

    def _get_excluded_window_rects(self, exclude_apps: Sequence[str]) -> list[BBoxPx]:
        if not exclude_apps or self._custom_runner or Quartz is None:
            return []
        rects: list[BBoxPx] = []
        try:
            info_list = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
            )
            for win in info_list or ():
                owner = str(win.get("kCGWindowOwnerName") or "")
                title = str(win.get("kCGWindowName") or "")
                if matches_excluded_app((owner, title), exclude_apps):
                    b = win.get("kCGWindowBounds") or {}
                    rects.append(
                        BBoxPx(
                            int(b.get("X", 0)),
                            int(b.get("Y", 0)),
                            int(b.get("Width", 0)),
                            int(b.get("Height", 0)),
                        )
                    )
        except Exception:
            pass
        return rects

    def _capture_via_quartz(
        self,
        region: BBoxPx | None,
        exclude_apps: Sequence[str],
    ) -> Image.Image | None:  # pragma: no cover - requires macOS Quartz
        try:
            rect = (
                Quartz.CGRectMake(region.x, region.y, region.w, region.h)
                if region is not None
                else Quartz.CGRectInfinite
            )
            cg_img = Quartz.CGWindowListCreateImage(
                rect,
                Quartz.kCGWindowListOptionOnScreenOnly,
                Quartz.kCGNullWindowID,
                Quartz.kCGWindowImageDefault,
            )
            if cg_img is None:
                return None
            w = Quartz.CGImageGetWidth(cg_img)
            h = Quartz.CGImageGetHeight(cg_img)
            bpr = Quartz.CGImageGetBytesPerRow(cg_img)
            provider = Quartz.CGImageGetDataProvider(cg_img)
            data = Quartz.CGDataProviderCopyData(provider)
            img = Image.frombuffer("RGBA", (w, h), bytes(data), "raw", "BGRA", bpr, 1).convert("RGB")
            if region is not None:
                target_w, target_h = max(1, int(region.w)), max(1, int(region.h))
            else:
                sw, sh = self.get_screen_size()
                target_w, target_h = max(1, int(sw)), max(1, int(sh))
            # Retina/HiDPI displays return 2x physical pixels; normalize to logical point coordinates.
            if img.width != target_w or img.height != target_h:
                img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
            return img
        except Exception:
            return None

    def _capture_via_screencapture(self, region: BBoxPx | None) -> Image.Image | None:
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tmp_path = tf.name
        try:
            cmd = ["screencapture", "-x", "-t", "jpg"]
            if region is not None:
                cmd.extend(["-R", f"{region.x},{region.y},{region.w},{region.h}"])
            cmd.append(tmp_path)
            res = self._run(cmd, timeout=2.0)
            if res.returncode != 0 or not Path(tmp_path).exists() or Path(tmp_path).stat().st_size == 0:
                return None
            with Image.open(tmp_path) as im:
                img = im.convert("RGB")
            if region is not None and (img.width > region.w or img.height > region.h):
                sw, sh = self.get_screen_size()
                is_full_screen = (
                    (img.width == sw and img.height == sh)
                    or (
                        img.width >= region.x + region.w
                        and img.height >= region.y + region.h
                        and abs((img.width / max(1, region.w)) - (img.height / max(1, region.h))) >= 0.05
                    )
                )
                if is_full_screen:
                    img = img.crop((region.x, region.y, region.x + region.w, region.y + region.h))
                else:
                    # `screencapture -R` already cropped to `region`; Retina displays return 2x pixels.
                    img = img.resize((region.w, region.h), Image.Resampling.LANCZOS)
            return img
        except Exception:
            return None
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _act_background_pyobjc(self, el: Any, command: Command) -> tuple[bool, str]:  # pragma: no cover
        try:
            verb = command.verb
            if verb == "focus":
                err = ApplicationServices.AXUIElementSetAttributeValue(el, "AXFocused", True)
                return (err == 0, f"AXFocused err={err}")
            if verb in {"fill", "type"}:
                ApplicationServices.AXUIElementSetAttributeValue(el, "AXFocused", True)
                next_text = command.text or ""
                if verb == "type":
                    err_cur, cur_val = ApplicationServices.AXUIElementCopyAttributeValue(el, "AXValue", None)
                    existing = str(cur_val) if (err_cur == 0 and cur_val is not None) else ""
                    next_text = existing + next_text
                err = ApplicationServices.AXUIElementSetAttributeValue(el, "AXValue", next_text)
                return (err == 0, f"AXValue err={err}")
            if verb in {"click", "double"}:
                err = ApplicationServices.AXUIElementPerformAction(el, "AXPress")
                return (err == 0, f"AXPress err={err}")
            return (False, f"Unsupported PyObjC verb: {verb}")
        except Exception as exc:
            return (False, str(exc))

    def _act_background_jxa(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        verb = command.verb
        if verb not in {"focus", "fill", "type", "click", "double"}:
            return (False, f"Unsupported macOS background verb: {verb!r}")
        raw_role = json.dumps(node.raw_role or "")
        label = json.dumps(node.label or "")
        text_val = json.dumps(command.text or "")
        bx = node.bbox_px
        jxa = f"""
var se = Application("System Events");
var p = se.processes.whose({{frontmost: true}})[0];
var win = p.windows[0];
var targetRole = {raw_role};
var targetLabel = {label};
var tx = {bx.x}, ty = {bx.y};
function findEl(root, depth) {{
  if (!root || depth > 8) return null;
  try {{
    var r = String(root.role());
    var n = "";
    try {{ n = String(root.name() || root.title() || ""); }} catch(e) {{}}
    var pos = null;
    try {{ pos = root.position(); }} catch(e) {{}}
    var posMatch = pos && Math.abs(pos[0] - tx) <= 6 && Math.abs(pos[1] - ty) <= 6;
    if ((targetRole && r === targetRole) && ((targetLabel && n === targetLabel) || posMatch)) return root;
    var ch = root.uiElements();
    for (var i = 0; i < ch.length; i++) {{
      var found = findEl(ch[i], depth + 1);
      if (found) return found;
    }}
  }} catch(e) {{}}
  return null;
}}
var el = findEl(win, 0);
if (!el) {{ JSON.stringify({{ok:false, detail:"element_not_found"}}); }}
else {{
  var v = {json.dumps(verb)};
  if (v === "focus") {{ el.focused = true; JSON.stringify({{ok:true, detail:"focused"}}); }}
  else if (v === "fill") {{ el.focused = true; el.value = {text_val}; JSON.stringify({{ok:true, detail:"set_value"}}); }}
  else if (v === "type") {{ el.focused = true; var cur = ""; try {{ var cv = el.value(); cur = (cv === null || cv === undefined) ? "" : String(cv); }} catch(e) {{}} el.value = cur + {text_val}; JSON.stringify({{ok:true, detail:"append_value"}}); }}
  else {{ el.actions.byName("AXPress").perform(); JSON.stringify({{ok:true, detail:"ax_press"}}); }}
}}
"""
        try:
            res = self._run(
                ["osascript", "-l", "JavaScript", "-e", jxa],
                timeout=self._jxa_timeout_s,
            )
            if res.returncode == 0 and res.stdout.strip():
                parsed = json.loads(res.stdout.strip())
                return (bool(parsed.get("ok")), str(parsed.get("detail") or ""))
            return (False, res.stderr.strip() or "JXA background actuation failed")
        except Exception as exc:
            return (False, str(exc))

    def _tagged_event_source(self) -> Any:  # pragma: no cover - requires macOS Quartz
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        if src is not None:
            Quartz.CGEventSourceSetUserData(src, SKY_USER_DATA_TAG)
        return src

    def _post_mouse_event(
        self,
        kind: str,
        x: int,
        y: int,
        click_count: int = 1,
    ) -> None:
        if Quartz is None:
            return
        self._last_synthetic_mono = time.monotonic()
        src = self._tagged_event_source()
        pt = (float(x), float(y))
        if kind == "move":
            ev = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventMouseMoved, pt, Quartz.kCGMouseButtonLeft)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            return
        for c in range(1, click_count + 1):
            down = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventLeftMouseDown, pt, Quartz.kCGMouseButtonLeft)
            up = Quartz.CGEventCreateMouseEvent(src, Quartz.kCGEventLeftMouseUp, pt, Quartz.kCGMouseButtonLeft)
            for ev in (down, up):
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventClickState, c)
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def _post_scroll_event(self, dx: int, dy: int) -> None:
        if Quartz is None:
            return
        self._last_synthetic_mono = time.monotonic()
        src = self._tagged_event_source()
        ev = Quartz.CGEventCreateScrollWheelEvent(
            src, Quartz.kCGScrollEventUnitLine, 2, int(dy), int(dx)
        )
        if ev is not None:
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)

    def _post_key_chord(self, keys: tuple[str, ...], hold: bool = False) -> tuple[bool, str]:
        if not keys:
            return (False, "No keys provided")
        unknown = [k for k in keys if k.lower() not in _MAC_KEYCODES]
        if unknown:
            return (False, f"Unknown macOS keys: {tuple(unknown)}")
        if Quartz is None:
            for k in keys:
                if hold:
                    self._held_keys.add(k)
            return (True, f"Simulated macOS chord {'+'.join(keys)}")
        self._last_synthetic_mono = time.monotonic()
        src = self._tagged_event_source()
        codes = [_MAC_KEYCODES[k.lower()] for k in keys]
        mod_flags = 0
        for k in keys:
            flag_attr = _MODIFIER_FLAG_NAMES.get(k.lower())
            if flag_attr:
                mod_flags |= int(getattr(Quartz, flag_attr, 0))
        for code in codes:
            ev = Quartz.CGEventCreateKeyboardEvent(src, code, True)
            if mod_flags and hasattr(Quartz, "CGEventSetFlags"):
                Quartz.CGEventSetFlags(ev, mod_flags)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        for k in keys:
            self._held_keys.add(k)
        if not hold:
            for code in reversed(codes):
                ev = Quartz.CGEventCreateKeyboardEvent(src, code, False)
                if mod_flags and hasattr(Quartz, "CGEventSetFlags"):
                    Quartz.CGEventSetFlags(ev, mod_flags)
                Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG)
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
            self._held_keys.difference_update(keys)
        return (True, f"Posted chord {'+'.join(keys)}")

    def _post_unicode_text(self, text: str) -> tuple[bool, str]:
        if Quartz is None:
            return (True, f"Simulated typing {len(text)} chars")
        self._last_synthetic_mono = time.monotonic()
        src = self._tagged_event_source()
        for ch in text:
            down = Quartz.CGEventCreateKeyboardEvent(src, 0, True)
            Quartz.CGEventKeyboardSetUnicodeString(down, len(ch), ch)
            Quartz.CGEventSetIntegerValueField(down, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, down)
            up = Quartz.CGEventCreateKeyboardEvent(src, 0, False)
            Quartz.CGEventKeyboardSetUnicodeString(up, len(ch), ch)
            Quartz.CGEventSetIntegerValueField(up, Quartz.kCGEventSourceUserData, SKY_USER_DATA_TAG)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, up)
        return (True, f"Typed {len(text)} chars")

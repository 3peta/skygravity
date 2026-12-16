"""Windows OSDriver using pure-Python ctypes Win32 + PowerShell UIAutomationClient."""

from __future__ import annotations

import ctypes
import json
import math
import subprocess
import sys
import time
from typing import Any, Callable, Sequence

from PIL import Image, ImageGrab

from skygravity.core.contracts import (
    BBoxPx,
    Command,
    Frame,
    RawAXNode,
    SceneNode,
    clean_ui_text,
)
from ._utils import compute_dhash, encode_jpeg, mask_excluded_rects, matches_excluded_app
from .mock import DoubleEscDetector, PhysicalTakeoverDetector

SKY_EXTRA_INFO = 0x534B5947

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_ESCAPE = 0x1B
VK_LWIN = 0x5B
VK_RWIN = 0x5C

_WIN_VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": VK_SHIFT,
    "ctrl": VK_CONTROL,
    "control": VK_CONTROL,
    "alt": VK_MENU,
    "option": VK_MENU,
    "esc": VK_ESCAPE,
    "escape": VK_ESCAPE,
    "space": 0x20,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "delete": 0x2E,
    "win": VK_LWIN,
    "super": VK_LWIN,
    "cmd": VK_LWIN,
    "meta": VK_LWIN,
}
for _ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    _WIN_VK_MAP[_ch.lower()] = ord(_ch)

_UIA_ROLE_MAP: dict[str, str] = {
    "button": "button",
    "checkbox": "checkbox",
    "radiobutton": "radio",
    "edit": "textbox",
    "document": "textarea",
    "combobox": "combobox",
    "menuitem": "menuitem",
    "hyperlink": "link",
    "text": "text",
    "window": "window",
    "pane": "panel",
    "tabitem": "tab",
    "slider": "slider",
    "list": "list",
    "listitem": "listitem",
}
_EDITABLE_UIA_TYPES = frozenset({"edit", "document", "combobox"})


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_ushort),
        ("wParamH", ctypes.c_ushort),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = [("type", ctypes.c_uint32), ("union", _INPUT_UNION)]


_PS_UIA_SCRIPT = r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::FocusedElement
$fg = $null
try {
  $w = $root
  while ($w -ne $null -and $w.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window) {
    $w = [System.Windows.Automation.TreeWalker]::RawViewWalker.GetParent($w)
  }
  $fg = $w
} catch {}
if ($fg -eq $null) { $fg = [System.Windows.Automation.AutomationElement]::RootElement }
$items = New-Object System.Collections.ArrayList
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$stack = New-Object System.Collections.Stack
$stack.Push(@($fg, 0))
while ($stack.Count -gt 0 -and $items.Count -lt __MAX_NODES__) {
  $pair = $stack.Pop()
  $el = $pair[0]; $depth = $pair[1]
  if ($el -eq $null -or $depth -gt 8) { continue }
  $c = $el.Current
  $r = $c.BoundingRectangle
  if ($r.Width -gt 0 -and $r.Height -gt 0 -and -not [double]::IsInfinity($r.X) -and -not [double]::IsInfinity($r.Y)) {
    $val = ""
    $vp = $null
    if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
      $val = $vp.Current.Value
    }
    [void]$items.Add([PSCustomObject]@{
      ControlType = $c.ControlType.ProgrammaticName
      Name = $c.Name
      AutomationId = $c.AutomationId
      BoundingRectangle = @{ X = [int]$r.X; Y = [int]$r.Y; Width = [int]$r.Width; Height = [int]$r.Height }
      IsEnabled = [bool]$c.IsEnabled
      HasKeyboardFocus = [bool]$c.HasKeyboardFocus
      Value = $val
    })
  }
  $child = $walker.GetFirstChild($el)
  $children = @()
  while ($child -ne $null) { $children += $child; $child = $walker.GetNextSibling($child) }
  [array]::Reverse($children)
  foreach ($ch in $children) { $stack.Push(@($ch, ($depth + 1))) }
}
$items | ConvertTo-Json -Depth 4 -Compress
"""


def _default_ps_runner(script: str, timeout: float = 1.5) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class WindowsDriver:
    """Windows OSDriver using pure-Python ctypes Win32 + PowerShell UIAutomation."""

    platform_name: str = "windows"

    def __init__(
        self,
        ps_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
        ps_timeout_s: float = 1.5,
        deadband_px: float = 14.0,
        esc_window_s: float = 1.0,
        image_grabber: Callable[[tuple[int, int, int, int] | None], Image.Image] | None = None,
        window_enumerator: Callable[[], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._ps_run = ps_runner or _default_ps_runner
        self._ps_timeout_s = max(0.2, float(ps_timeout_s))
        self._image_grabber = image_grabber
        self._window_enumerator = window_enumerator

        self._user32 = None
        self._gdi32 = None
        self._kernel32 = None
        if sys.platform == "win32":
            windll = getattr(ctypes, "windll", None)
            if windll is not None:
                self._user32 = windll.user32
                self._gdi32 = windll.gdi32
                self._kernel32 = windll.kernel32
                try:
                    self._user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
                except Exception:
                    pass

        self._frame_seq = 0
        self._held_keys: set[str] = set()
        self._mouse_down = False
        self._esc_prev_down = False
        self._kill_latched = False

        self.esc_detector = DoubleEscDetector(window_s=esc_window_s)
        self.takeover_detector = PhysicalTakeoverDetector(deadband_px=deadband_px)

    # --- Parsing helpers (exposed for unit tests) ---

    @staticmethod
    def map_control_type(control_type: str) -> str:
        short = (control_type or "").split(".")[-1].strip().lower()
        return _UIA_ROLE_MAP.get(short, short or "unknown")

    @staticmethod
    def _parse_bounding_rect(raw: Any) -> BBoxPx | None:
        if isinstance(raw, dict):
            if "X" in raw or "x" in raw:
                vals = (
                    raw.get("X", raw.get("x", 0)),
                    raw.get("Y", raw.get("y", 0)),
                    raw.get("Width", raw.get("width", raw.get("w", 0))),
                    raw.get("Height", raw.get("height", raw.get("h", 0))),
                )
            elif "Left" in raw or "left" in raw:
                left = float(raw.get("Left", raw.get("left", 0)))
                top = float(raw.get("Top", raw.get("top", 0)))
                right = float(raw.get("Right", raw.get("right", left)))
                bottom = float(raw.get("Bottom", raw.get("bottom", top)))
                vals = (left, top, right - left, bottom - top)
            else:
                return None
        elif isinstance(raw, (list, tuple)) and len(raw) == 4:
            vals = (raw[0], raw[1], raw[2], raw[3])
        else:
            return None

        try:
            fx, fy, fw, fh = (float(v) for v in vals)
        except (TypeError, ValueError):
            return None
        if not all(math.isfinite(v) for v in (fx, fy, fw, fh)):
            return None
        if fw <= 0 or fh <= 0:
            return None
        return BBoxPx(int(round(fx)), int(round(fy)), int(round(fw)), int(round(fh)))

    @classmethod
    def parse_uia_json(
        cls,
        raw_json: str,
        window_id: str = "win_0",
        app_name: str = "",
        window_title: str = "",
        pid: int = 0,
        exclude_apps: Sequence[str] = (),
        max_nodes: int = 250,
    ) -> list[RawAXNode]:
        """Parse PowerShell UIAutomationClient JSON array into RawAXNode objects."""
        if matches_excluded_app((app_name, window_title), exclude_apps):
            return []
        text = (raw_json or "").strip()
        if not text:
            return []
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            # PowerShell ConvertTo-Json emits a single object instead of array if count == 1
            elements = parsed.get("elements") if "elements" in parsed else [parsed]
        elif isinstance(parsed, list):
            elements = parsed
        else:
            return []

        out: list[RawAXNode] = []
        for idx, item in enumerate(elements):
            if len(out) >= max_nodes or not isinstance(item, dict):
                break
            bbox = cls._parse_bounding_rect(item.get("BoundingRectangle"))
            if bbox is None:
                continue
            raw_ct = str(item.get("ControlType") or "ControlType.Custom")
            short_ct = raw_ct.split(".")[-1].strip().lower()
            role = cls.map_control_type(raw_ct)
            auto_id = clean_ui_text(str(item.get("AutomationId") or ""))
            label = clean_ui_text(str(item.get("Name") or ""))
            val = clean_ui_text(str(item.get("Value") or ""))
            item_app = clean_ui_text(str(item.get("ProcessName") or app_name))
            item_win = clean_ui_text(str(item.get("WindowTitle") or window_title))
            if matches_excluded_app((item_app, item_win), exclude_apps):
                continue

            out.append(
                RawAXNode(
                    window_id=window_id,
                    role=role,
                    raw_role=raw_ct,
                    bbox_px=bbox,
                    label=label,
                    value=val,
                    automation_id=auto_id,
                    path=f"uia/{role}[{idx}]",
                    editable=bool(item.get("Editable", short_ct in _EDITABLE_UIA_TYPES)),
                    enabled=bool(item.get("IsEnabled", True)),
                    focused=bool(item.get("HasKeyboardFocus", False)),
                    window_title=item_win,
                    app_name=item_app,
                    pid=pid,
                    native_handle=auto_id or None,
                )
            )
        return out

    # --- OSDriver protocol ---

    def get_screen_size(self) -> tuple[int, int]:
        if self._user32 is not None:
            try:
                w = int(self._user32.GetSystemMetrics(0))
                h = int(self._user32.GetSystemMetrics(1))
                if w > 0 and h > 0:
                    return (w, h)
            except Exception:
                pass
        return (1920, 1080)

    def get_active_window(self) -> dict[str, Any]:
        if self._user32 is not None:
            try:
                hwnd = int(self._user32.GetForegroundWindow())
                length = int(self._user32.GetWindowTextLengthW(hwnd))
                buf = ctypes.create_unicode_buffer(max(1, length + 1))
                self._user32.GetWindowTextW(hwnd, buf, length + 1)
                pid = ctypes.c_uint32(0)
                self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                app_name = self._process_name_for_pid(pid.value)
                return {
                    "app_name": clean_ui_text(app_name),
                    "window_title": clean_ui_text(buf.value),
                    "window_id": str(hwnd),
                    "pid": int(pid.value),
                }
            except Exception:
                pass
        return {"app_name": "", "window_title": "", "window_id": "win_0", "pid": 0}

    def read_ax_tree(
        self,
        exclude_apps: Sequence[str] = (),
        max_nodes: int = 250,
    ) -> list[RawAXNode]:
        active = self.get_active_window()
        app_name = str(active.get("app_name") or "")
        win_title = str(active.get("window_title") or "")
        win_id = str(active.get("window_id") or "win_0")
        pid = int(active.get("pid") or 0)
        if matches_excluded_app((app_name, win_title), exclude_apps):
            return []

        script = _PS_UIA_SCRIPT.replace("__MAX_NODES__", str(max(1, int(max_nodes))))
        try:
            res = self._ps_run(script, timeout=self._ps_timeout_s)
            if res.returncode != 0 or not res.stdout:
                return []
            return self.parse_uia_json(
                res.stdout,
                window_id=win_id,
                app_name=app_name,
                window_title=win_title,
                pid=pid,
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
        bbox_tuple = (
            (region.x, region.y, region.x + region.w, region.y + region.h)
            if region is not None
            else None
        )
        img: Image.Image | None = None
        if self._image_grabber is not None:
            img = self._image_grabber(bbox_tuple).convert("RGB")
        elif sys.platform == "win32":
            try:
                img = ImageGrab.grab(bbox=bbox_tuple, all_screens=True).convert("RGB")
            except Exception:
                img = None

        if img is None:
            sw, sh = self.get_screen_size()
            w = region.w if region is not None else sw
            h = region.h if region is not None else sh
            img = Image.new("RGB", (max(1, w), max(1, h)), (0, 0, 0))

        # Crop if an image_grabber returned full screen while region was requested
        if region is not None and (img.width > region.w or img.height > region.h):
            rx = max(0, min(img.width - 1, region.x))
            ry = max(0, min(img.height - 1, region.y))
            rx2 = max(rx + 1, min(img.width, region.x + max(1, region.w)))
            ry2 = max(ry + 1, min(img.height, region.y + max(1, region.h)))
            img = img.crop((rx, ry, rx2, ry2))

        excluded_rects = self._get_excluded_window_rects(exclude_apps)
        if excluded_rects:
            img = mask_excluded_rects(img, excluded_rects, crop_region=region)

        crop_box = BBoxPx(region.x, region.y, img.width, img.height) if region is not None else None
        return Frame(
            jpeg_bytes=encode_jpeg(img),
            width=img.width,
            height=img.height,
            timestamp=time.monotonic(),
            seq=self._frame_seq,
            dhash=compute_dhash(img),
            crop_box=crop_box,
        )

    def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        """Cursorless UIAutomation InvokePattern / ValuePattern / SetFocus."""
        verb = command.verb
        if verb not in {"focus", "fill", "type", "click", "double"}:
            return (False, f"Unsupported Windows background verb: {verb!r}")

        auto_id = str(node.native_handle or "")
        name = node.label or ""
        bx = node.bbox_px
        action = "focus" if verb == "focus" else ("set_value" if verb in {"fill", "type"} else "invoke")
        text_literal = (command.text or "").replace("'", "''")
        auto_literal = auto_id.replace("'", "''")
        name_literal = name.replace("'", "''")

        script = f"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$root = [System.Windows.Automation.AutomationElement]::RootElement
$target = $null
$aid = '{auto_literal}'
$nm = '{name_literal}'
if ($aid) {{
  $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
  $cand = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
  foreach ($el in $cand) {{
    $r = $el.Current.BoundingRectangle
    if ([Math]::Abs($r.X - {bx.x}) -le 8 -and [Math]::Abs($r.Y - {bx.y}) -le 8) {{ $target = $el; break }}
  }}
  if ($target -eq $null -and $cand.Count -gt 0) {{ $target = $cand[0] }}
}}
if ($target -eq $null -and $nm) {{
  $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $nm)
  $target = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $cond)
}}
if ($target -eq $null) {{ Write-Output '{{"ok":false,"detail":"element_not_found"}}'; exit 0 }}
$act = '{action}'
if ($act -eq 'focus') {{
  $target.SetFocus()
  Write-Output '{{"ok":true,"detail":"focused"}}'
}} elseif ($act -eq 'set_value') {{
  $vp = $null
  if ($target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {{
    $vp.SetValue('{text_literal}')
    Write-Output '{{"ok":true,"detail":"value_set"}}'
  }} else {{
    Write-Output '{{"ok":false,"detail":"ValuePattern_unsupported"}}'
  }}
}} else {{
  $ip = $null
  if ($target.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$ip)) {{
    $ip.Invoke()
    Write-Output '{{"ok":true,"detail":"invoked"}}'
  }} else {{
    Write-Output '{{"ok":false,"detail":"InvokePattern_unsupported"}}'
  }}
}}
"""
        try:
            res = self._ps_run(script, timeout=self._ps_timeout_s)
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout.strip().splitlines()[-1])
                return (bool(data.get("ok")), str(data.get("detail") or ""))
            return (False, res.stderr.strip() or "PowerShell UIA action failed")
        except Exception as exc:
            return (False, str(exc))

    def act_drive(self, command: Command) -> tuple[bool, str]:
        """Win32 SendInput with SKY_EXTRA_INFO tag."""
        verb = command.verb
        if verb in {"move", "click", "double", "scroll"}:
            x, y = command.x, command.y
            if x is None or y is None:
                meta_bbox = command.meta.get("bbox_px")
                if isinstance(meta_bbox, BBoxPx):
                    x, y = meta_bbox.center
            if x is not None and y is not None:
                self.takeover_detector.record_synthetic_cursor(x, y)
                self._send_mouse_abs_move(x, y)
            if verb == "move":
                return (True, f"Moved cursor to ({x}, {y})")
            if verb == "scroll":
                self._send_mouse_wheel(command.dx, command.dy)
                return (True, f"Scrolled ({command.dx}, {command.dy})")
            if x is None or y is None:
                return (False, f"Drive {verb} requires target coordinates")
            clicks = 2 if verb == "double" else 1
            self._mouse_down = True
            for _ in range(clicks):
                self._send_mouse_flags(MOUSEEVENTF_LEFTDOWN)
                self._send_mouse_flags(MOUSEEVENTF_LEFTUP)
            self._mouse_down = False
            return (True, f"{verb} at ({x}, {y})")

        if verb == "press":
            return self._send_key_chord(command.keys, hold=bool(command.meta.get("hold")))

        if verb == "type":
            return self._send_unicode_text(command.text or "")

        return (False, f"Unsupported Windows drive verb: {verb!r}")

    def release_all_inputs(self) -> None:
        inputs: list[INPUT] = []
        for vk in (VK_CONTROL, VK_SHIFT, VK_MENU, VK_LWIN, VK_RWIN):
            inputs.append(self._make_key_input(vk=vk, flags=KEYEVENTF_KEYUP))
        for flag in (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_MIDDLEUP):
            inputs.append(self._make_mouse_input(flags=flag))
        self._send_inputs(inputs)
        self._held_keys.clear()
        self._mouse_down = False

    def poll_physical_takeover(self) -> bool:
        if self._user32 is None:
            return False
        pt = POINT()
        if not self._user32.GetCursorPos(ctypes.byref(pt)):
            return False
        return self.takeover_detector.check(int(pt.x), int(pt.y))

    def poll_kill_switch(self) -> bool:
        if self._kill_latched:
            self._kill_latched = False
            return True
        if self._user32 is None:
            return False
        state = int(self._user32.GetAsyncKeyState(VK_ESCAPE))
        down = bool(state & 0x8000)
        if down and not self._esc_prev_down:
            self._esc_prev_down = True
            return self.esc_detector.record_esc()
        if not down:
            self._esc_prev_down = False
        return False

    # --- Internal Win32 helpers ---

    def _get_excluded_window_rects(self, exclude_apps: Sequence[str]) -> list[BBoxPx]:
        if not exclude_apps:
            return []
        windows = self._enumerate_visible_windows()
        rects: list[BBoxPx] = []
        for win in windows:
            app_name = str(win.get("app_name") or "")
            title = str(win.get("window_title") or "")
            if matches_excluded_app((app_name, title), exclude_apps):
                bbox = win.get("bbox")
                if isinstance(bbox, BBoxPx) and bbox.w > 0 and bbox.h > 0:
                    rects.append(bbox)
                elif isinstance(bbox, (tuple, list)) and len(bbox) == 4:
                    bx = BBoxPx(int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
                    if bx.w > 0 and bx.h > 0:
                        rects.append(bx)
        return rects

    def _enumerate_visible_windows(self) -> list[dict[str, Any]]:
        if self._window_enumerator is not None:
            return self._window_enumerator()
        if self._user32 is None:
            return []
        results: list[dict[str, Any]] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd: int, _lparam: int) -> bool:
            if not self._user32.IsWindowVisible(hwnd):
                return True
            rect = RECT()
            if not self._user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w <= 0 or h <= 0:
                return True
            length = int(self._user32.GetWindowTextLengthW(hwnd))
            buf = ctypes.create_unicode_buffer(max(1, length + 1))
            self._user32.GetWindowTextW(hwnd, buf, length + 1)
            pid = ctypes.c_uint32(0)
            self._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            results.append(
                {
                    "app_name": self._process_name_for_pid(pid.value),
                    "window_title": buf.value,
                    "bbox": BBoxPx(int(rect.left), int(rect.top), int(w), int(h)),
                }
            )
            return True

        self._user32.EnumWindows(WNDENUMPROC(callback), 0)
        return results

    def _process_name_for_pid(self, pid: int) -> str:
        if self._kernel32 is None or pid <= 0:
            return ""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = self._kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            size = ctypes.c_uint32(512)
            buf = ctypes.create_unicode_buffer(512)
            if self._kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value.rsplit("\\", 1)[-1]
        finally:
            self._kernel32.CloseHandle(handle)
        return ""

    def _make_mouse_input(
        self,
        dx: int = 0,
        dy: int = 0,
        mouse_data: int = 0,
        flags: int = 0,
    ) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi = MOUSEINPUT(
            dx=int(dx),
            dy=int(dy),
            mouseData=int(mouse_data) & 0xFFFFFFFF,
            dwFlags=int(flags),
            time=0,
            dwExtraInfo=SKY_EXTRA_INFO,
        )
        return inp

    def _make_key_input(
        self,
        vk: int = 0,
        scan: int = 0,
        flags: int = 0,
    ) -> INPUT:
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(
            wVk=int(vk),
            wScan=int(scan),
            dwFlags=int(flags),
            time=0,
            dwExtraInfo=SKY_EXTRA_INFO,
        )
        return inp

    def _send_inputs(self, inputs: Sequence[INPUT]) -> None:
        if self._user32 is None or not inputs:
            return
        arr = (INPUT * len(inputs))(*inputs)
        self._user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))

    def _send_mouse_abs_move(self, x: int, y: int) -> None:
        sw, sh = self.get_screen_size()
        nx = int(round((max(0, x) * 65535) / max(1, sw - 1)))
        ny = int(round((max(0, y) * 65535) / max(1, sh - 1)))
        self._send_inputs(
            [self._make_mouse_input(dx=nx, dy=ny, flags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE)]
        )

    def _send_mouse_flags(self, flags: int) -> None:
        self._send_inputs([self._make_mouse_input(flags=flags)])

    def _send_mouse_wheel(self, dx: int, dy: int) -> None:
        events: list[INPUT] = []
        if dy:
            events.append(self._make_mouse_input(mouse_data=int(dy) * 120, flags=MOUSEEVENTF_WHEEL))
        if dx:
            events.append(self._make_mouse_input(mouse_data=int(dx) * 120, flags=MOUSEEVENTF_HWHEEL))
        self._send_inputs(events)

    def _send_key_chord(self, keys: tuple[str, ...], hold: bool = False) -> tuple[bool, str]:
        vks = [_WIN_VK_MAP[k.lower()] for k in keys if k.lower() in _WIN_VK_MAP]
        if not vks:
            return (False, f"Unknown Windows keys: {keys}")
        downs = [self._make_key_input(vk=vk, flags=0) for vk in vks]
        self._send_inputs(downs)
        for k in keys:
            self._held_keys.add(k)
        if not hold:
            ups = [self._make_key_input(vk=vk, flags=KEYEVENTF_KEYUP) for vk in reversed(vks)]
            self._send_inputs(ups)
            self._held_keys.difference_update(keys)
        return (True, f"Sent Windows chord {'+'.join(keys)}")

    def _send_unicode_text(self, text: str) -> tuple[bool, str]:
        events: list[INPUT] = []
        for ch in text:
            code = ord(ch)
            events.append(self._make_key_input(vk=0, scan=code, flags=KEYEVENTF_UNICODE))
            events.append(self._make_key_input(vk=0, scan=code, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        self._send_inputs(events)
        return (True, f"Typed {len(text)} chars")

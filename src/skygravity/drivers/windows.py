"""Windows OSDriver using pure-Python ctypes Win32 + PowerShell UIAutomationClient."""

from __future__ import annotations

import atexit
import ctypes
import json
import math
import os
import queue
import subprocess
import sys
import threading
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
from .cdp_bridge import CDPBrowserBridge, CDPNodeHandle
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
    "pageup": 0x21,
    "page_up": 0x21,
    "pagedown": 0x22,
    "page_down": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "win": VK_LWIN,
    "super": VK_LWIN,
    "cmd": VK_LWIN,
    "meta": VK_LWIN,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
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


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]


def has_non_ascii(text: str) -> bool:
    """Return True if `text` contains any non-ASCII character (e.g. Japanese/CJK)."""
    return any(ord(ch) > 127 for ch in (text or ""))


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


_WINDOWS_APP_ALIASES: dict[str, str] = {
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "notepad": "notepad.exe",
    "paint": "mspaint.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
}

_PS_PERSISTENT_UIA_WORKER = r"""
$ErrorActionPreference = "Stop"
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = [Console]::OutputEncoding

Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes

function Get-TargetRootWindow([long]$hwnd) {
  $fg = $null
  if ($hwnd -gt 0) {
    try {
      $fg = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$hwnd)
    } catch { $fg = $null }
  }
  if ($fg -eq $null) {
    try {
      $w = [System.Windows.Automation.AutomationElement]::FocusedElement
      while ($w -ne $null -and $w.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window) {
        $w = [System.Windows.Automation.TreeWalker]::RawViewWalker.GetParent($w)
      }
      $fg = $w
    } catch { $fg = $null }
  }
  return $fg
}

function Invoke-ReadTree([long]$hwnd, [int]$maxNodes, [int]$timeBudgetMs = 1600) {
  $sw = [System.Diagnostics.Stopwatch]::StartNew()
  $fg = Get-TargetRootWindow $hwnd
  if ($fg -eq $null) { $fg = [System.Windows.Automation.AutomationElement]::RootElement }
  $fgRect = $null
  $activeDocId = $null
  try {
    $fgRect = $fg.Current.BoundingRectangle
    if ($fgRect.Width -gt 40 -and $fgRect.Height -gt 120 -and -not [double]::IsInfinity($fgRect.X) -and -not [double]::IsInfinity($fgRect.Y)) {
      $probeX = $fgRect.X + ($fgRect.Width * 0.5)
      $probeY = $fgRect.Y + [Math]::Min(($fgRect.Height * 0.55), 360.0)
      $ptEl = [System.Windows.Automation.AutomationElement]::FromPoint((New-Object System.Windows.Point($probeX, $probeY)))
      $docCand = $ptEl
      $outerDoc = $null
      $hop = 0
      $rawWalker = [System.Windows.Automation.TreeWalker]::RawViewWalker
      while ($hop -lt 25 -and $docCand -ne $null) {
        try {
          $candCt = $docCand.Current.ControlType.ProgrammaticName
          if ($candCt -eq "ControlType.Document") {
            $outerDoc = $docCand
          } elseif ($candCt -eq "ControlType.Window") {
            break
          }
          $docCand = $rawWalker.GetParent($docCand)
        } catch { break }
        $hop++
      }
      if ($outerDoc -ne $null) {
        $activeDocId = $outerDoc.GetRuntimeId()
      }
    }
  } catch {}
  $items = New-Object System.Collections.ArrayList
  $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
  $stack = New-Object System.Collections.Stack
  $stack.Push(@($fg, 0, $false))
  $visited = 0
  $truncated = $false
  $maxVisited = [Math]::Max(1500, $maxNodes * 8)
  while ($stack.Count -gt 0 -and $items.Count -lt $maxNodes -and $visited -lt $maxVisited) {
    if ($sw.ElapsedMilliseconds -ge $timeBudgetMs) {
      $truncated = $true
      break
    }
    $pair = $stack.Pop()
    $el = $pair[0]; $depth = $pair[1]; $inActiveDoc = [bool]$pair[2]
    if ($el -eq $null -or $depth -gt 24) { continue }
    $visited++
    try {
      $c = $el.Current
      $ctName = $c.ControlType.ProgrammaticName
      if ($depth -gt 0 -and [bool]$c.IsOffscreen -and $ctName -eq "ControlType.Document") {
        continue
      }
      if ($depth -gt 1 -and [bool]$c.IsOffscreen -and $ctName -ne "ControlType.Pane" -and $ctName -ne "ControlType.Window") {
        continue
      }
      $nextInActiveDoc = $inActiveDoc
      if ($ctName -eq "ControlType.Document" -and -not $inActiveDoc) {
        if ($activeDocId -ne $null) {
          $elRid = $null
          try { $elRid = $el.GetRuntimeId() } catch {}
          if ($elRid -ne $null -and -not [System.Windows.Automation.Automation]::Compare($elRid, $activeDocId)) {
            continue
          }
        }
        $nextInActiveDoc = $true
      }
      $r = $c.BoundingRectangle
      if ($r.Width -gt 0 -and $r.Height -gt 0 -and -not [double]::IsInfinity($r.X) -and -not [double]::IsInfinity($r.Y)) {
        $elName = [string]$c.Name
        $elAid = [string]$c.AutomationId
        $elFocus = [bool]$c.HasKeyboardFocus
        $val = ""
        if ($ctName -eq "ControlType.Edit" -or $ctName -eq "ControlType.Document" -or $ctName -eq "ControlType.ComboBox") {
          $vp = $null
          try {
            if ($el.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
              $val = [string]$vp.Current.Value
            }
          } catch {}
        }
        $isUnnamedContainer = ($depth -gt 0) -and (-not $elName) -and (-not $elAid) -and (-not $val) -and (-not $elFocus) -and ($ctName -eq "ControlType.Pane" -or $ctName -eq "ControlType.Group" -or $ctName -eq "ControlType.Custom")
        if (-not $isUnnamedContainer) {
          [void]$items.Add([PSCustomObject]@{
            ControlType = $ctName
            Name = $elName
            AutomationId = $elAid
            BoundingRectangle = @{ X = [int]$r.X; Y = [int]$r.Y; Width = [int]$r.Width; Height = [int]$r.Height }
            IsEnabled = [bool]$c.IsEnabled
            HasKeyboardFocus = $elFocus
            Value = $val
            InsideDocument = [bool]$inActiveDoc
          })
        }
      }
      $child = $walker.GetFirstChild($el)
      $children = New-Object System.Collections.ArrayList
      while ($child -ne $null) {
        [void]$children.Add($child)
        $child = $walker.GetNextSibling($child)
      }
      $children.Reverse()
      foreach ($ch in $children) { $stack.Push(@($ch, ($depth + 1), $nextInActiveDoc)) }
    } catch {}
  }
  $winRectObj = $null
  try {
    if ($fgRect -ne $null -and -not [double]::IsInfinity($fgRect.X) -and -not [double]::IsInfinity($fgRect.Y)) {
      $winRectObj = @{ X = [int]$fgRect.X; Y = [int]$fgRect.Y; Width = [int]$fgRect.Width; Height = [int]$fgRect.Height }
    }
  } catch {}
  return @{
    ok = $true
    elements = @($items)
    truncated = $truncated
    elapsed_ms = [int]$sw.ElapsedMilliseconds
    visited = $visited
    window_rect = $winRectObj
  }
}

function Find-BestMatch($cand, [int]$tx, [int]$ty) {
  if ($cand -eq $null -or $cand.Count -eq 0) { return $null }
  $best = $null
  $bestDist = [double]::PositiveInfinity
  foreach ($el in $cand) {
    try {
      $r = $el.Current.BoundingRectangle
      if (-not [double]::IsInfinity($r.X) -and -not [double]::IsInfinity($r.Y)) {
        $dist = [Math]::Abs($r.X - $tx) + [Math]::Abs($r.Y - $ty)
        if ($dist -lt $bestDist) { $bestDist = $dist; $best = $el }
      }
    } catch {}
  }
  if ($best -eq $null) { return $cand[0] }
  return $best
}

function Test-BelongsToWindow($el, [long]$hwnd, [int]$rootPid) {
  if ($el -eq $null) { return $false }
  $cur = $el
  $seenPidMatch = $false
  $hop = 0
  while ($hop -lt 30 -and $cur -ne $null) {
    try {
      $c = $cur.Current
      $curHwnd = [long]$c.NativeWindowHandle
      if ($hwnd -gt 0 -and $curHwnd -eq $hwnd) { return $true }
      if ($rootPid -gt 0 -and [int]$c.ProcessId -eq $rootPid) { $seenPidMatch = $true }
      $cur = [System.Windows.Automation.TreeWalker]::RawViewWalker.GetParent($cur)
    } catch {
      break
    }
    $hop++
  }
  if ($seenPidMatch -and ($hwnd -le 0 -or $cur -ne $null)) { return $true }
  return $false
}

function Invoke-ActBg($req) {
  $hwnd = [long]($req.hwnd)
  $scopeRoot = Get-TargetRootWindow $hwnd
  if ($scopeRoot -eq $null) {
    return @{ ok = $false; detail = "foreground_window_not_found" }
  }
  $rootPid = 0
  try { $rootPid = [int]$scopeRoot.Current.ProcessId } catch {}
  $aid = [string]($req.automation_id)
  $nm = [string]($req.name)
  $tx = [int]($req.x)
  $ty = [int]($req.y)
  $cx = [int]($req.cx)
  $cy = [int]($req.cy)
  $target = $null

  # Step 0: O(1) FromPoint(cx, cy) resolution scoped to target window
  if ($cx -gt 0 -or $cy -gt 0) {
    try {
      $ptEl = [System.Windows.Automation.AutomationElement]::FromPoint((New-Object System.Windows.Point($cx, $cy)))
      if ($ptEl -ne $null -and (Test-BelongsToWindow $ptEl $hwnd $rootPid)) {
        $target = $ptEl
      }
    } catch {}
  }

  # Step 1: AutomationIdProperty fallback
  if ($target -eq $null -and $aid) {
    $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
    $cand = $scopeRoot.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    $target = Find-BestMatch $cand $tx $ty
  }

  # Step 2: Exact NameProperty fallback
  if ($target -eq $null -and $nm) {
    $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $nm)
    $cand = $scopeRoot.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    $target = Find-BestMatch $cand $tx $ty
  }

  # Step 3: Normalized-whitespace fuzzy Name match within 400ms budget
  if ($target -eq $null -and $nm) {
    $normTarget = ($nm -replace '\s+', ' ').Trim()
    if ($normTarget) {
      $fuzzySw = [System.Diagnostics.Stopwatch]::StartNew()
      $walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
      $stack = New-Object System.Collections.Stack
      $stack.Push($scopeRoot)
      $bestFuzzy = $null
      $bestDist = [double]::PositiveInfinity
      while ($stack.Count -gt 0 -and $fuzzySw.ElapsedMilliseconds -lt 400) {
        $el = $stack.Pop()
        if ($el -eq $null) { continue }
        try {
          $elNorm = ([string]$el.Current.Name -replace '\s+', ' ').Trim()
          if ($elNorm -and ($elNorm -eq $normTarget -or $elNorm.Contains($normTarget) -or $normTarget.Contains($elNorm))) {
            $r = $el.Current.BoundingRectangle
            $dist = if (-not [double]::IsInfinity($r.X) -and -not [double]::IsInfinity($r.Y)) { [Math]::Abs($r.X - $tx) + [Math]::Abs($r.Y - $ty) } else { 1000000.0 }
            if ($dist -lt $bestDist) {
              $bestDist = $dist
              $bestFuzzy = $el
            }
          }
          $child = $walker.GetFirstChild($el)
          $children = New-Object System.Collections.ArrayList
          while ($child -ne $null) {
            [void]$children.Add($child)
            $child = $walker.GetNextSibling($child)
          }
          $children.Reverse()
          foreach ($ch in $children) { $stack.Push($ch) }
        } catch {}
      }
      $target = $bestFuzzy
    }
  }

  if ($target -eq $null) {
    return @{ ok = $false; detail = "element_not_found_in_foreground_window" }
  }

  $act = [string]($req.action)
  if ($act -eq "focus") {
    $target.SetFocus()
    return @{ ok = $true; detail = "focused" }
  } elseif ($act -eq "set_value" -or $act -eq "append_value") {
    $cur = $target
    for ($up = 0; $up -le 2 -and $cur -ne $null; $up++) {
      $vp = $null
      if ($cur.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {
        $nextVal = [string]($req.text)
        if ($act -eq "append_value") {
          $curVal = ""
          try { if ($vp.Current.Value -ne $null) { $curVal = [string]$vp.Current.Value } } catch {}
          $nextVal = $curVal + $nextVal
        }
        $vp.SetValue($nextVal)
        return @{ ok = $true; detail = $(if ($act -eq "append_value") { "value_appended" } else { "value_set" }) }
      }
      try { $cur = [System.Windows.Automation.TreeWalker]::RawViewWalker.GetParent($cur) } catch { break }
    }
    return @{ ok = $false; detail = "ValuePattern_unsupported" }
  } else {
    $cur = $target
    for ($up = 0; $up -le 3 -and $cur -ne $null; $up++) {
      $ip = $null
      if ($cur.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$ip)) {
        $ip.Invoke()
        return @{ ok = $true; detail = "invoked" }
      }
      $tp = $null
      if ($cur.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$tp)) {
        $tp.Toggle()
        return @{ ok = $true; detail = "toggled" }
      }
      $sp = $null
      if ($cur.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sp)) {
        $sp.Select()
        return @{ ok = $true; detail = "selected" }
      }
      $ep = $null
      if ($cur.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$ep)) {
        if ($ep.Current.ExpandCollapseState -eq [System.Windows.Automation.ExpandCollapseState]::Collapsed) {
          $ep.Expand()
          return @{ ok = $true; detail = "expanded" }
        } else {
          $ep.Collapse()
          return @{ ok = $true; detail = "collapsed" }
        }
      }
      try { $cur = [System.Windows.Automation.TreeWalker]::RawViewWalker.GetParent($cur) } catch { break }
    }
    return @{ ok = $false; detail = "InvokePattern_unsupported" }
  }
}

[Console]::Out.WriteLine('{"ready":true}')
[Console]::Out.Flush()

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($line -eq $null) { break }
  if ([string]::IsNullOrWhiteSpace($line)) { continue }
  try {
    $req = $line | ConvertFrom-Json
    $op = [string]($req.op)
    if ($op -eq "read_tree") {
      $maxN = [int]($req.max_nodes)
      if ($maxN -le 0) { $maxN = 250 }
      $budgetMs = 1600
      if ($null -ne $req.time_budget_ms -and [int]($req.time_budget_ms) -gt 0) {
        $budgetMs = [int]($req.time_budget_ms)
      }
      $resp = Invoke-ReadTree ([long]($req.hwnd)) $maxN $budgetMs
    } elseif ($op -eq "act_bg") {
      $resp = Invoke-ActBg $req
    } elseif ($op -eq "ping") {
      $resp = @{ ok = $true; pong = $true }
    } else {
      $resp = @{ ok = $false; detail = "unknown_op:$op" }
    }
  } catch {
    $resp = @{ ok = $false; detail = $_.Exception.Message }
  }
  $jsonOut = $resp | ConvertTo-Json -Depth 5 -Compress
  [Console]::Out.WriteLine($jsonOut)
  [Console]::Out.Flush()
}
"""


class _PersistentUIAWorker:
    """Long-lived PowerShell UIAutomation worker eliminating per-call cold start overhead."""

    def __init__(self, startup_timeout_s: float = 8.0) -> None:
        self._startup_timeout_s = max(2.0, float(startup_timeout_s))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_q: queue.Queue[str | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._ready = False
        self.restart_count = 0
        self.timeout_count = 0
        atexit.register(self.close)

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    @property
    def ready(self) -> bool:
        return self._ready and self.alive

    def _drain_queue(self) -> None:
        while True:
            try:
                self._stdout_q.get_nowait()
            except queue.Empty:
                break

    def _start_locked(self) -> None:
        self._stop_locked()
        self._stdout_q = queue.Queue()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_PERSISTENT_UIA_WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        self._proc = proc
        self.restart_count += 1

        def _reader(p: subprocess.Popen[str], q: queue.Queue[str | None]) -> None:
            try:
                assert p.stdout is not None
                for line in p.stdout:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        t = threading.Thread(target=_reader, args=(proc, self._stdout_q), daemon=True)
        t.start()
        self._reader_thread = t

        deadline = time.monotonic() + self._startup_timeout_s
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.timeout_count += 1
                self._stop_locked()
                raise TimeoutError(f"Persistent UIA worker startup timed out ({self._startup_timeout_s:.1f}s)")
            try:
                line = self._stdout_q.get(timeout=rem)
            except queue.Empty as exc:
                self.timeout_count += 1
                self._stop_locked()
                raise TimeoutError(f"Persistent UIA worker startup timed out ({self._startup_timeout_s:.1f}s)") from exc
            if line is None:
                stderr_txt = ""
                try:
                    if proc.stderr is not None:
                        stderr_txt = proc.stderr.read().strip()
                except Exception:
                    pass
                self._stop_locked()
                raise RuntimeError(f"Persistent UIA worker exited during startup: {stderr_txt or 'eof'}")
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and obj.get("ready"):
                    self._ready = True
                    return
            except json.JSONDecodeError:
                continue

    def _stop_locked(self) -> None:
        self._ready = False
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._stop_locked()

    def request(self, payload: dict[str, Any], timeout_s: float = 2.0) -> dict[str, Any]:
        with self._lock:
            if not self.ready:
                self._start_locked()
            proc = self._proc
            if proc is None or proc.stdin is None or proc.poll() is not None:
                self._start_locked()
                proc = self._proc
            assert proc is not None and proc.stdin is not None

            self._drain_queue()
            raw_req = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            try:
                proc.stdin.write(raw_req)
                proc.stdin.flush()
            except Exception:
                self._start_locked()
                proc = self._proc
                assert proc is not None and proc.stdin is not None
                proc.stdin.write(raw_req)
                proc.stdin.flush()

            try:
                line = self._stdout_q.get(timeout=max(0.2, float(timeout_s)))
            except queue.Empty as exc:
                self.timeout_count += 1
                self._stop_locked()
                raise TimeoutError(f"Persistent UIA worker timed out after {timeout_s:.2f}s") from exc

            if line is None:
                self._stop_locked()
                raise RuntimeError("Persistent UIA worker terminated unexpectedly")
            parsed = json.loads(line.strip())
            if not isinstance(parsed, dict):
                raise ValueError("Persistent UIA worker returned non-dict JSON")
            return parsed


def _default_ps_runner(script: str, timeout: float = 1.5) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class WindowsDriver:
    """Windows OSDriver using pure-Python ctypes Win32 + persistent PowerShell UIAutomation."""

    platform_name: str = "windows"

    def __init__(
        self,
        ps_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
        ps_timeout_s: float = 3.0,
        deadband_px: float = 14.0,
        esc_window_s: float = 1.0,
        image_grabber: Callable[[tuple[int, int, int, int] | None], Image.Image] | None = None,
        window_enumerator: Callable[[], list[dict[str, Any]]] | None = None,
        app_opener: Callable[[str], None] | None = None,
        use_persistent_uia: bool | None = None,
        cdp_bridge: CDPBrowserBridge | None = None,
        cjk_clipboard_paste: bool = True,
        clipboard_paster: Callable[[str], tuple[bool, str]] | None = None,
    ) -> None:
        self._custom_ps_runner = ps_runner is not None
        self._ps_run = ps_runner or _default_ps_runner
        self._ps_timeout_s = max(0.2, float(ps_timeout_s))
        self._image_grabber = image_grabber
        self._window_enumerator = window_enumerator
        self._app_opener = app_opener
        self._cjk_clipboard_paste = bool(cjk_clipboard_paste)
        self._clipboard_paster = clipboard_paster
        if cdp_bridge is not None:
            self._cdp: CDPBrowserBridge | None = cdp_bridge
        elif not self._custom_ps_runner:
            self._cdp = CDPBrowserBridge()
        else:
            self._cdp = None
        if use_persistent_uia is None:
            self._use_persistent_uia = (not self._custom_ps_runner) and (sys.platform == "win32")
        else:
            self._use_persistent_uia = bool(use_persistent_uia)
        self._uia_worker: _PersistentUIAWorker | None = (
            _PersistentUIAWorker() if self._use_persistent_uia else None
        )
        self._uia_last_op: str = ""
        self._uia_last_ms: float = 0.0
        self._uia_last_node_count: int = 0
        self._uia_last_error: str = ""
        self._uia_last_truncated: bool = False
        self._uia_last_y_offset_px: int = 0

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
                try:
                    self._kernel32.GlobalAlloc.argtypes = [ctypes.c_uint32, ctypes.c_size_t]
                    self._kernel32.GlobalAlloc.restype = ctypes.c_void_p
                    self._kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
                    self._kernel32.GlobalLock.restype = ctypes.c_void_p
                    self._kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
                    self._kernel32.GlobalUnlock.restype = ctypes.c_bool
                    self._kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
                    self._kernel32.GlobalFree.restype = ctypes.c_void_p
                    self._user32.GetClipboardData.argtypes = [ctypes.c_uint32]
                    self._user32.GetClipboardData.restype = ctypes.c_void_p
                    self._user32.SetClipboardData.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
                    self._user32.SetClipboardData.restype = ctypes.c_void_p
                except Exception:
                    pass

        self._frame_seq = 0
        self._held_keys: set[str] = set()
        self._mouse_down = False
        self._esc_prev_down = False
        self._kill_latched = False
        self._last_synthetic_mono: float = 0.0
        self._last_synthetic_input_tick: int | None = None

        self.esc_detector = DoubleEscDetector(window_s=esc_window_s)
        self.takeover_detector = PhysicalTakeoverDetector(deadband_px=deadband_px)

    def close(self) -> None:
        if self._uia_worker is not None:
            self._uia_worker.close()

    def uia_diagnostics(self) -> dict[str, Any]:
        return {
            "mode": "persistent_worker" if self._uia_worker is not None else "oneshot_ps_runner",
            "worker_alive": self._uia_worker.alive if self._uia_worker is not None else False,
            "worker_ready": self._uia_worker.ready if self._uia_worker is not None else False,
            "restart_count": self._uia_worker.restart_count if self._uia_worker is not None else 0,
            "timeout_count": self._uia_worker.timeout_count if self._uia_worker is not None else 0,
            "last_op": self._uia_last_op,
            "last_ms": round(self._uia_last_ms, 2),
            "last_node_count": self._uia_last_node_count,
            "last_truncated": self._uia_last_truncated,
            "last_error": self._uia_last_error,
            "doc_y_offset_px": self._uia_last_y_offset_px,
        }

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
    def fix_browser_document_y_offset(
        cls,
        elements: list[dict[str, Any]],
        win_y: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Auto-correct Chromium UIA client-relative (0, 0) Document Y coordinates to screen coordinates."""
        if not elements:
            return (elements, 0)

        chrome_types = {
            "ControlType.ToolBar",
            "ControlType.Tab",
            "ControlType.TabItem",
            "ControlType.Edit",
        }
        chrome_bottom = win_y
        found_chrome = False
        doc_idx: int | None = None
        doc_bbox: BBoxPx | None = None

        for idx, item in enumerate(elements):
            if not isinstance(item, dict):
                continue
            ct = str(item.get("ControlType") or "")
            bbox = cls._parse_bounding_rect(item.get("BoundingRectangle"))
            if bbox is None:
                continue
            if not bool(item.get("InsideDocument", False)) and ct in chrome_types:
                if bbox.y >= win_y and (bbox.y + bbox.h) <= win_y + 220:
                    chrome_bottom = max(chrome_bottom, bbox.y + bbox.h)
                    found_chrome = True
            if doc_idx is None and ct == "ControlType.Document":
                doc_idx = idx
                doc_bbox = bbox

        if not found_chrome or doc_idx is None or doc_bbox is None:
            return (elements, 0)

        if chrome_bottom < win_y + 48 or doc_bbox.y > win_y + 8:
            return (elements, 0)

        y_shift = chrome_bottom - doc_bbox.y
        if y_shift <= 0:
            return (elements, 0)

        out: list[dict[str, Any]] = []
        for idx, item in enumerate(elements):
            if not isinstance(item, dict):
                out.append(item)
                continue
            should_shift = False
            if item.get("InsideDocument") is True:
                should_shift = True
            elif idx == doc_idx:
                should_shift = True
            elif "InsideDocument" not in item and idx > doc_idx:
                ct = str(item.get("ControlType") or "")
                bbox = cls._parse_bounding_rect(item.get("BoundingRectangle"))
                if (
                    bbox is not None
                    and ct not in {"ControlType.Window", "ControlType.TitleBar", "ControlType.MenuBar"}
                    and doc_bbox.y <= bbox.y < doc_bbox.y + doc_bbox.h
                ):
                    should_shift = True

            if not should_shift:
                out.append(item)
                continue

            new_item = dict(item)
            raw_rect = item.get("BoundingRectangle")
            if isinstance(raw_rect, dict):
                nr = dict(raw_rect)
                if "Y" in nr:
                    nr["Y"] = int(round(float(nr["Y"]))) + y_shift
                elif "y" in nr:
                    nr["y"] = int(round(float(nr["y"]))) + y_shift
                elif "Top" in nr or "Bottom" in nr:
                    if "Top" in nr:
                        nr["Top"] = int(round(float(nr["Top"]))) + y_shift
                    if "Bottom" in nr:
                        nr["Bottom"] = int(round(float(nr["Bottom"]))) + y_shift
                elif "top" in nr or "bottom" in nr:
                    if "top" in nr:
                        nr["top"] = int(round(float(nr["top"]))) + y_shift
                    if "bottom" in nr:
                        nr["bottom"] = int(round(float(nr["bottom"]))) + y_shift
                new_item["BoundingRectangle"] = nr
            elif isinstance(raw_rect, (list, tuple)) and len(raw_rect) == 4:
                nl = list(raw_rect)
                nl[1] = int(round(float(nl[1]))) + y_shift
                new_item["BoundingRectangle"] = nl
            out.append(new_item)

        return (out, y_shift)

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
        win_y: int = 0,
        diagnostics_out: dict[str, int] | None = None,
    ) -> list[RawAXNode]:
        """Parse PowerShell UIAutomationClient JSON array into RawAXNode objects."""
        if matches_excluded_app((app_name, window_title), exclude_apps):
            return []
        text = (raw_json or "").strip()
        if not text:
            return []
        parsed = json.loads(text)
        eff_win_y = int(win_y)
        if isinstance(parsed, dict):
            win_rect = parsed.get("window_rect")
            if isinstance(win_rect, dict) and eff_win_y == 0 and "Y" in win_rect:
                try:
                    eff_win_y = int(win_rect.get("Y", 0))
                except (TypeError, ValueError):
                    pass
            # PowerShell ConvertTo-Json emits a single object instead of array if count == 1
            elements = parsed.get("elements") if "elements" in parsed else [parsed]
        elif isinstance(parsed, list):
            elements = parsed
        else:
            return []

        if not isinstance(elements, list):
            return []

        elements, y_offset = cls.fix_browser_document_y_offset(elements, win_y=eff_win_y)
        if diagnostics_out is not None:
            diagnostics_out["doc_y_offset_px"] = y_offset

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
        try:
            hwnd = int(win_id)
        except (TypeError, ValueError):
            hwnd = 0
        if matches_excluded_app((app_name, win_title), exclude_apps):
            return []

        # Tier 0.5 CDP DOM bridge for Chromium/Edge/Electron browsers when reachable
        if self._cdp is not None:
            cdp_nodes = self._cdp.read_dom_nodes(active_window=active, max_nodes=max_nodes)
            if cdp_nodes:
                return cdp_nodes

        t0 = time.perf_counter()
        self._uia_last_op = "read_ax_tree"
        self._uia_last_truncated = False
        self._uia_last_y_offset_px = 0
        if self._uia_worker is not None:
            try:
                resp = self._uia_worker.request(
                    {
                        "op": "read_tree",
                        "hwnd": hwnd,
                        "max_nodes": max(1, int(max_nodes)),
                        "time_budget_ms": max(400, int(self._ps_timeout_s * 650)),
                    },
                    timeout_s=self._ps_timeout_s,
                )
                self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
                if not resp.get("ok"):
                    self._uia_last_error = str(resp.get("detail") or "worker_error")
                    self._uia_last_node_count = 0
                    return []
                self._uia_last_truncated = bool(resp.get("truncated", False))
                win_rect = resp.get("window_rect")
                win_y = int(win_rect.get("Y", 0)) if isinstance(win_rect, dict) else 0
                diag_out: dict[str, int] = {}
                nodes = self.parse_uia_json(
                    json.dumps(resp.get("elements") or [], ensure_ascii=False),
                    window_id=win_id,
                    app_name=app_name,
                    window_title=win_title,
                    pid=pid,
                    exclude_apps=exclude_apps,
                    max_nodes=max_nodes,
                    win_y=win_y,
                    diagnostics_out=diag_out,
                )
                self._uia_last_y_offset_px = diag_out.get("doc_y_offset_px", 0)
                self._uia_last_node_count = len(nodes)
                self._uia_last_error = ""
                return nodes
            except Exception as exc:
                self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
                self._uia_last_node_count = 0
                self._uia_last_error = f"{type(exc).__name__}: {exc}"
                return []

        script = _PS_UIA_SCRIPT.replace("__MAX_NODES__", str(max(1, int(max_nodes))))
        try:
            res = self._ps_run(script, timeout=self._ps_timeout_s)
            self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
            if res.returncode != 0 or not res.stdout:
                self._uia_last_error = (res.stderr or "").strip() or f"ps_exit_{res.returncode}"
                self._uia_last_node_count = 0
                return []
            diag_out = {}
            nodes = self.parse_uia_json(
                res.stdout,
                window_id=win_id,
                app_name=app_name,
                window_title=win_title,
                pid=pid,
                exclude_apps=exclude_apps,
                max_nodes=max_nodes,
                diagnostics_out=diag_out,
            )
            self._uia_last_y_offset_px = diag_out.get("doc_y_offset_px", 0)
            self._uia_last_node_count = len(nodes)
            self._uia_last_error = ""
            return nodes
        except Exception as exc:
            self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
            self._uia_last_node_count = 0
            self._uia_last_error = f"{type(exc).__name__}: {exc}"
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

    def _focus_window_cursorless(self, window_id: str = "") -> tuple[bool, str]:
        """Focus a Win32 HWND without moving the physical mouse cursor."""
        try:
            hwnd = int(str(window_id or "").strip())
        except (TypeError, ValueError):
            hwnd = 0
        if hwnd <= 0:
            return (False, "Missing numeric HWND for Windows cursorless focus")
        if self._user32 is None:
            return (False, "Win32 user32 unavailable for cursorless focus")
        try:
            if hasattr(self._user32, "IsIconic") and self._user32.IsIconic(hwnd):
                self._user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            ok = bool(self._user32.SetForegroundWindow(hwnd))
            return (ok, f"SetForegroundWindow({hwnd})" if ok else f"SetForegroundWindow({hwnd}) failed")
        except Exception as exc:
            return (False, str(exc))

    def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        """Cursorless CDP / UIAutomation InvokePattern / ValuePattern / SetFocus scoped to foreground window."""
        if isinstance(node.native_handle, CDPNodeHandle) and self._cdp is not None:
            return self._cdp.act_node(node, command)
        verb = command.verb
        if verb not in {"focus", "fill", "type", "click", "double"}:
            return (False, f"Unsupported Windows background verb: {verb!r}")

        if (
            verb == "focus"
            and node.window_id
            and (node.raw_role in {"window", "ControlType.Window"} or node.role == "window")
        ):
            ok_win, msg_win = self._focus_window_cursorless(node.window_id)
            if ok_win:
                return (True, msg_win)

        auto_id = str(node.native_handle or node.automation_id or "")
        name = node.label or ""
        bx = node.bbox_px
        cx, cy = bx.center
        if verb == "focus":
            action = "focus"
        elif verb == "fill":
            action = "set_value"
        elif verb == "type":
            action = "append_value"
        else:
            action = "invoke"
        hwnd = 0
        if node.window_id:
            try:
                hwnd = int(node.window_id)
            except (TypeError, ValueError):
                hwnd = 0
        if hwnd <= 0:
            active = self.get_active_window()
            try:
                hwnd = int(active.get("window_id") or 0)
            except (TypeError, ValueError):
                hwnd = 0

        t0 = time.perf_counter()
        self._uia_last_op = f"act_background:{action}"
        if self._uia_worker is not None:
            try:
                resp = self._uia_worker.request(
                    {
                        "op": "act_bg",
                        "hwnd": hwnd,
                        "action": action,
                        "automation_id": auto_id,
                        "name": name,
                        "x": int(bx.x),
                        "y": int(bx.y),
                        "cx": int(cx),
                        "cy": int(cy),
                        "text": command.text or "",
                    },
                    timeout_s=self._ps_timeout_s,
                )
                self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
                ok = bool(resp.get("ok"))
                detail = str(resp.get("detail") or "")
                self._uia_last_error = "" if ok else detail
                return (ok, detail)
            except Exception as exc:
                self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
                self._uia_last_error = f"{type(exc).__name__}: {exc}"
                return (False, str(exc))

        text_literal = (command.text or "").replace("'", "''")
        auto_literal = auto_id.replace("'", "''")
        name_literal = name.replace("'", "''")

        script = f"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$scopeRoot = $null
if ({hwnd} -gt 0) {{
  try {{ $scopeRoot = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]{hwnd}) }} catch {{}}
}}
if ($scopeRoot -eq $null) {{
  try {{
    $w = [System.Windows.Automation.AutomationElement]::FocusedElement
    while ($w -ne $null -and $w.Current.ControlType -ne [System.Windows.Automation.ControlType]::Window) {{
      $w = [System.Windows.Automation.TreeWalker]::RawViewWalker.GetParent($w)
    }}
    $scopeRoot = $w
  }} catch {{}}
}}
if ($scopeRoot -eq $null) {{ Write-Output '{{"ok":false,"detail":"foreground_window_not_found"}}'; exit 0 }}
$target = $null
$aid = '{auto_literal}'
$nm = '{name_literal}'
if ($aid) {{
  $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, $aid)
  $cand = $scopeRoot.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
  foreach ($el in $cand) {{
    $r = $el.Current.BoundingRectangle
    if ([Math]::Abs($r.X - {bx.x}) -le 8 -and [Math]::Abs($r.Y - {bx.y}) -le 8) {{ $target = $el; break }}
  }}
  if ($target -eq $null -and $cand.Count -gt 0) {{ $target = $cand[0] }}
}}
if ($target -eq $null -and $nm) {{
  $cond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, $nm)
  $cand = $scopeRoot.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
  foreach ($el in $cand) {{
    $r = $el.Current.BoundingRectangle
    if ([Math]::Abs($r.X - {bx.x}) -le 16 -and [Math]::Abs($r.Y - {bx.y}) -le 16) {{ $target = $el; break }}
  }}
  if ($target -eq $null -and $cand.Count -gt 0) {{ $target = $cand[0] }}
}}
if ($target -eq $null) {{ Write-Output '{{"ok":false,"detail":"element_not_found_in_foreground_window"}}'; exit 0 }}
$act = '{action}'
if ($act -eq 'focus') {{
  $target.SetFocus()
  Write-Output '{{"ok":true,"detail":"focused"}}'
}} elseif ($act -eq 'set_value' -or $act -eq 'append_value') {{
  $vp = $null
  if ($target.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {{
    $nextVal = '{text_literal}'
    if ($act -eq 'append_value') {{
      $curVal = ''
      try {{ if ($vp.Current.Value -ne $null) {{ $curVal = [string]$vp.Current.Value }} }} catch {{}}
      $nextVal = $curVal + $nextVal
    }}
    $vp.SetValue($nextVal)
    $det = if ($act -eq 'append_value') {{ 'value_appended' }} else {{ 'value_set' }}
    Write-Output ('{{"ok":true,"detail":"' + $det + '"}}')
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
            self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout.strip().splitlines()[-1])
                ok = bool(data.get("ok"))
                detail = str(data.get("detail") or "")
                self._uia_last_error = "" if ok else detail
                return (ok, detail)
            err = res.stderr.strip() or "PowerShell UIA action failed"
            self._uia_last_error = err
            return (False, err)
        except Exception as exc:
            self._uia_last_ms = (time.perf_counter() - t0) * 1000.0
            self._uia_last_error = f"{type(exc).__name__}: {exc}"
            return (False, str(exc))

    def _open_app_target(self, target: str) -> tuple[bool, str]:
        cleaned = (target or "").strip()
        if not cleaned:
            return (False, "open_app requires a target app name, file path, or URL")
        lower = cleaned.lower()
        resolved = cleaned if ("://" in cleaned or "\\" in cleaned or "/" in cleaned) else _WINDOWS_APP_ALIASES.get(lower, cleaned)

        if self._app_opener is not None:
            try:
                self._app_opener(resolved)
                return (True, f"Opened {resolved}")
            except Exception as exc:
                return (False, f"Failed to open {resolved!r}: {exc}")

        if hasattr(os, "startfile"):
            try:
                os.startfile(resolved)  # type: ignore[attr-defined]
                return (True, f"Opened {resolved}")
            except OSError as exc:
                # Fall back to direct executable spawn (e.g., command on PATH)
                try:
                    subprocess.Popen([resolved])
                    return (True, f"Launched {resolved}")
                except Exception:
                    return (False, f"Failed to open {resolved!r}: {exc}")
        try:
            subprocess.Popen([resolved])
            return (True, f"Launched {resolved}")
        except Exception as exc:
            return (False, f"Failed to open {resolved!r}: {exc}")

    def act_drive(self, command: Command) -> tuple[bool, str]:
        """Win32 SendInput with SKY_EXTRA_INFO tag + safe Windows open_app."""
        verb = command.verb
        if verb == "open_app":
            return self._open_app_target(command.text or "")
        if verb == "focus":
            meta_wid = str(command.meta.get("window_id") or "")
            meta_raw_role = str(command.meta.get("raw_role") or "")
            meta_role = str(command.meta.get("role") or "")
            if meta_wid and (
                meta_raw_role in {"window", "ControlType.Window"}
                or meta_role == "window"
                or (command.x is None and command.y is None)
            ):
                ok_win, msg_win = self._focus_window_cursorless(meta_wid)
                if ok_win:
                    return (True, msg_win)
        if verb in {"move", "click", "double", "scroll", "focus"}:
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

        if verb == "fill":
            x, y = command.x, command.y
            if x is None or y is None:
                meta_bbox = command.meta.get("bbox_px")
                if isinstance(meta_bbox, BBoxPx):
                    x, y = meta_bbox.center
            if x is not None and y is not None:
                self.takeover_detector.record_synthetic_cursor(x, y)
                self._send_mouse_abs_move(x, y)
                self._mouse_down = True
                self._send_mouse_flags(MOUSEEVENTF_LEFTDOWN)
                self._send_mouse_flags(MOUSEEVENTF_LEFTUP)
                self._mouse_down = False
                time.sleep(0.03)
            self._send_key_chord(("ctrl", "a"), hold=False)
            time.sleep(0.02)
            ok_t, msg_t = self._send_unicode_text(command.text or "")
            loc = f" at ({x}, {y})" if (x is not None and y is not None) else ""
            return (ok_t, f"Filled{loc}: {msg_t}")

        if verb == "navigate":
            url = (command.text or "").strip()
            if not url:
                return (False, "navigate requires a URL")
            ok_chord, msg_chord = self._send_key_chord(("ctrl", "l"), hold=False)
            if not ok_chord:
                return (False, f"navigate focus address bar failed: {msg_chord}")
            time.sleep(0.03)
            ok_txt, msg_txt = self._send_unicode_text(url)
            if not ok_txt:
                return (False, f"navigate type URL failed: {msg_txt}")
            time.sleep(0.02)
            ok_ent, msg_ent = self._send_key_chord(("enter",), hold=False)
            if not ok_ent:
                return (False, f"navigate submit failed: {msg_ent}")
            return (True, f"navigated to {url}")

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

    def _record_synthetic_input_tick(self) -> None:
        """Record monotonic time and post-SendInput GetLastInputInfo dwTime to ignore self-generated inputs."""
        self._last_synthetic_mono = time.monotonic()
        if self._user32 is None:
            return
        try:
            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if self._user32.GetLastInputInfo(ctypes.byref(lii)):
                self._last_synthetic_input_tick = int(lii.dwTime)
        except Exception:
            pass

    def seconds_since_human_input(self) -> float | None:
        if self._user32 is None or self._kernel32 is None:
            return None
        try:
            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if not self._user32.GetLastInputInfo(ctypes.byref(lii)):
                return None
            cur_tick = int(lii.dwTime)
            if self._last_synthetic_input_tick is not None and cur_tick == self._last_synthetic_input_tick:
                return None
            tick_now = int(self._kernel32.GetTickCount())
            elapsed_s = ((tick_now - cur_tick) & 0xFFFFFFFF) / 1000.0
            if self._last_synthetic_mono > 0.0:
                since_synth = time.monotonic() - self._last_synthetic_mono
                if elapsed_s >= since_synth - 0.15:
                    return None
            return elapsed_s
        except Exception:
            return None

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
        self._last_synthetic_mono = time.monotonic()
        arr = (INPUT * len(inputs))(*inputs)
        self._user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
        self._record_synthetic_input_tick()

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

    def _paste_via_win32_clipboard(self, text: str) -> tuple[bool, str]:
        if self._clipboard_paster is not None:
            self._last_synthetic_mono = time.monotonic()
            return self._clipboard_paster(text)
        if self._user32 is None or self._kernel32 is None:
            return (False, "Win32 clipboard unavailable")

        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        prev_text: str | None = None

        if not self._user32.OpenClipboard(None):
            return (False, "OpenClipboard failed")
        try:
            h_prev = self._user32.GetClipboardData(CF_UNICODETEXT)
            if h_prev:
                ptr_prev = self._kernel32.GlobalLock(h_prev)
                if ptr_prev:
                    try:
                        prev_text = ctypes.wstring_at(ptr_prev)
                    finally:
                        self._kernel32.GlobalUnlock(h_prev)

            raw = (text + "\x00").encode("utf-16-le")
            hmem = self._kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
            if not hmem:
                return (False, "GlobalAlloc failed")
            ptr = self._kernel32.GlobalLock(hmem)
            if not ptr:
                self._kernel32.GlobalFree(hmem)
                return (False, "GlobalLock failed")
            try:
                ctypes.memmove(ptr, raw, len(raw))
            finally:
                self._kernel32.GlobalUnlock(hmem)

            self._user32.EmptyClipboard()
            if not self._user32.SetClipboardData(CF_UNICODETEXT, hmem):
                self._kernel32.GlobalFree(hmem)
                return (False, "SetClipboardData failed")
        finally:
            self._user32.CloseClipboard()

        self._last_synthetic_mono = time.monotonic()
        ok_paste, msg_paste = self._send_key_chord(("ctrl", "v"), hold=False)
        time.sleep(0.04)

        if prev_text is not None:
            try:
                if self._user32.OpenClipboard(None):
                    try:
                        restore_raw = (prev_text + "\x00").encode("utf-16-le")
                        h_rest = self._kernel32.GlobalAlloc(GMEM_MOVEABLE, len(restore_raw))
                        if h_rest:
                            p_rest = self._kernel32.GlobalLock(h_rest)
                            if p_rest:
                                try:
                                    ctypes.memmove(p_rest, restore_raw, len(restore_raw))
                                finally:
                                    self._kernel32.GlobalUnlock(h_rest)
                                self._user32.EmptyClipboard()
                                if not self._user32.SetClipboardData(CF_UNICODETEXT, h_rest):
                                    self._kernel32.GlobalFree(h_rest)
                    finally:
                        self._user32.CloseClipboard()
            except Exception:
                pass

        return (ok_paste, f"Pasted {len(text)} chars via clipboard" if ok_paste else msg_paste)

    def _send_unicode_text(self, text: str) -> tuple[bool, str]:
        if (
            self._cjk_clipboard_paste
            and has_non_ascii(text)
            and not self._custom_ps_runner
            and (self._clipboard_paster is not None or self._user32 is not None)
        ):
            ok_clip, msg_clip = self._paste_via_win32_clipboard(text)
            if ok_clip:
                return (True, msg_clip)

        events: list[INPUT] = []
        for ch in text:
            code = ord(ch)
            events.append(self._make_key_input(vk=0, scan=code, flags=KEYEVENTF_UNICODE))
            events.append(self._make_key_input(vk=0, scan=code, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
        self._send_inputs(events)
        return (True, f"Typed {len(text)} chars")

"""Linux / Omarchy (Arch + Hyprland Wayland) OSDriver with AT-SPI2 and X11 fallback."""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence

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

try:  # pragma: no cover - optional GI / AT-SPI2 bindings
    import gi  # type: ignore[import-not-found]

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi  # type: ignore[import-not-found]
except Exception:
    Atspi = None

_ATSPI_ROLE_MAP: dict[str, str] = {
    "push button": "button",
    "toggle button": "button",
    "check box": "checkbox",
    "radio button": "radio",
    "text": "textbox",
    "entry": "textbox",
    "password text": "textbox",
    "combo box": "combobox",
    "menu item": "menuitem",
    "link": "link",
    "label": "text",
    "frame": "window",
    "dialog": "dialog",
    "alert": "dialog",
    "page tab": "tab",
    "slider": "slider",
    "list item": "listitem",
}

_ATSPI_EDITABLE_ROLES = frozenset({"text", "entry", "password text", "combo box"})

_X11_KEYSYM_MAP: dict[str, str] = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "space": "space",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Page_Up",
    "page_up": "Page_Up",
    "pagedown": "Page_Down",
    "page_down": "Page_Down",
    "insert": "Insert",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "shift": "shift",
    "super": "super",
    "win": "super",
    "cmd": "super",
    "meta": "super",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}

_WTYPE_MOD_MAP: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "option": "alt",
    "altgr": "altgr",
    "super": "logo",
    "win": "logo",
    "cmd": "logo",
    "meta": "logo",
    "logo": "logo",
}


def _normalize_x11_key(key: str) -> str:
    k = (key or "").strip()
    return _X11_KEYSYM_MAP.get(k.lower(), k)


def _normalize_wtype_mod(key: str) -> str:
    k = (key or "").strip()
    return _WTYPE_MOD_MAP.get(k.lower(), k.lower())


def _is_url_or_path(target: str) -> bool:
    low = target.lower()
    return (
        low.startswith(("http://", "https://", "file://", "mailto:"))
        or target.startswith(("/", "~/", "./", "../"))
        or os.path.exists(os.path.expanduser(target))
    )


def _default_subprocess_runner(
    args: Sequence[str],
    timeout: float = 0.8,
    text: bool = True,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(
        list(args),
        capture_output=True,
        text=text,
        timeout=timeout,
        check=False,
        env=dict(env) if env is not None else None,
    )


class LinuxOmarchyDriver:
    """Linux OSDriver with first-class Omarchy (Hyprland Wayland) and X11 fallback support."""

    platform_name: str = "linux"

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        deadband_px: float = 14.0,
        esc_window_s: float = 1.0,
        cdp_bridge: CDPBrowserBridge | None = None,
    ) -> None:
        self._env = dict(os.environ if env is None else env)
        self._custom_runner = subprocess_runner is not None
        self._run = subprocess_runner or _default_subprocess_runner
        self._which = which_fn or shutil.which
        self.backend = self.detect_backend(self._env)
        if cdp_bridge is not None:
            self._cdp: CDPBrowserBridge | None = cdp_bridge
        elif not self._custom_runner:
            self._cdp = CDPBrowserBridge(env=self._env)
        else:
            self._cdp = None

        self._frame_seq = 0
        self._held_keys: set[str] = set()
        self._mouse_down = False
        self._kill_latched = False
        self._hypr_lua_dispatch = False
        self._excluded_cache_key: tuple[str, ...] | None = None
        self._excluded_cache_ts: float = 0.0
        self._excluded_cache_rects: list[BBoxPx] = []

        self.esc_detector = DoubleEscDetector(window_s=esc_window_s)
        self.takeover_detector = PhysicalTakeoverDetector(deadband_px=deadband_px)

    def _run_cmd(
        self,
        args: Sequence[str],
        *,
        timeout: float = 0.8,
        text: bool = True,
    ) -> subprocess.CompletedProcess[Any]:
        if not self._custom_runner:
            return _default_subprocess_runner(args, timeout=timeout, text=text, env=self._env)
        if text is False:
            try:
                return self._run(args, timeout=timeout, text=False)
            except TypeError:
                return self._run(args, timeout=timeout)
        return self._run(args, timeout=timeout)

    @staticmethod
    def detect_backend(env: Mapping[str, str]) -> str:
        if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
            return "hyprland"
        if env.get("WAYLAND_DISPLAY"):
            return "wayland"
        if env.get("DISPLAY"):
            return "x11"
        return "headless"

    # --- Hyprland JSON & grim helpers (exposed for unit tests) ---

    @staticmethod
    def parse_hypr_monitors(raw_json: str) -> tuple[int, int]:
        """Extract focused/primary monitor logical resolution from `hyprctl -j monitors`."""
        data = json.loads(raw_json or "[]")
        if not isinstance(data, list) or not data:
            return (1920, 1080)
        chosen = next((m for m in data if isinstance(m, dict) and m.get("focused")), data[0])
        if not isinstance(chosen, dict):
            return (1920, 1080)
        w = int(chosen.get("width") or 1920)
        h = int(chosen.get("height") or 1080)
        scale = float(chosen.get("scale") or 1.0)
        if scale > 0 and scale != 1.0:
            # Hyprland logical coordinates divide physical pixels by monitor scale
            w = max(1, int(round(w / scale)))
            h = max(1, int(round(h / scale)))
        return (w, h)

    @staticmethod
    def parse_hypr_activewindow(raw_json: str) -> dict[str, Any]:
        """Parse `hyprctl -j activewindow` JSON into normalized window metadata."""
        data = json.loads(raw_json or "{}")
        if not isinstance(data, dict) or not data:
            return {"app_name": "", "window_title": "", "window_id": "", "pid": 0}
        at = data.get("at") or [0, 0]
        size = data.get("size") or [0, 0]
        ws = data.get("workspace")
        ws_id = ws.get("id") if isinstance(ws, dict) else None
        return {
            "app_name": clean_ui_text(str(data.get("class") or data.get("initialClass") or "")),
            "window_title": clean_ui_text(str(data.get("title") or data.get("initialTitle") or "")),
            "window_id": str(data.get("address") or ""),
            "pid": int(data.get("pid") or 0),
            "workspace_id": ws_id,
            "bbox": BBoxPx(int(at[0]), int(at[1]), int(size[0]), int(size[1]))
            if len(at) == 2 and len(size) == 2
            else None,
        }

    @staticmethod
    def parse_hypr_clients(
        raw_json: str,
        exclude_apps: Sequence[str] = (),
        active_workspace_id: Any = None,
    ) -> tuple[list[dict[str, Any]], list[BBoxPx]]:
        """Parse `hyprctl -j clients` into visible client dicts and excluded window rects."""
        data = json.loads(raw_json or "[]")
        if not isinstance(data, list):
            return ([], [])

        clients: list[dict[str, Any]] = []
        excluded_rects: list[BBoxPx] = []

        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get("hidden", False) or not item.get("mapped", True):
                continue
            at = item.get("at") or [0, 0]
            size = item.get("size") or [0, 0]
            try:
                bx = BBoxPx(int(at[0]), int(at[1]), int(size[0]), int(size[1]))
            except (IndexError, TypeError, ValueError):
                continue
            if bx.w <= 0 or bx.h <= 0:
                continue

            ws = item.get("workspace")
            ws_id = ws.get("id") if isinstance(ws, dict) else None
            pinned = bool(item.get("pinned", False))
            if (
                active_workspace_id is not None
                and ws_id is not None
                and not pinned
                and ws_id != active_workspace_id
            ):
                continue

            app_cls = clean_ui_text(str(item.get("class") or item.get("initialClass") or ""))
            title = clean_ui_text(str(item.get("title") or item.get("initialTitle") or ""))
            init_cls = clean_ui_text(str(item.get("initialClass") or ""))
            init_title = clean_ui_text(str(item.get("initialTitle") or ""))

            if matches_excluded_app((app_cls, title, init_cls, init_title), exclude_apps):
                excluded_rects.append(bx)
                continue

            clients.append(
                {
                    "window_id": str(item.get("address") or ""),
                    "app_name": app_cls,
                    "window_title": title,
                    "pid": int(item.get("pid") or 0),
                    "bbox": bx,
                    "workspace_id": ws_id,
                }
            )
        return (clients, excluded_rects)

    @staticmethod
    def build_grim_command(region: BBoxPx | None = None, output_path: str = "-") -> list[str]:
        """Build `grim` CLI args with native `-g "x,y wxh"` crop when `region` is given."""
        cmd = ["grim", "-t", "jpeg"]
        if region is not None:
            cmd.extend(["-g", f"{region.x},{region.y} {max(1, region.w)}x{max(1, region.h)}"])
        cmd.append(output_path)
        return cmd

    # --- OSDriver protocol ---

    def get_screen_size(self) -> tuple[int, int]:
        if self.backend == "hyprland":
            try:
                res = self._run_cmd(["hyprctl", "-j", "monitors"], timeout=0.6)
                if res.returncode == 0 and res.stdout:
                    return self.parse_hypr_monitors(
                        res.stdout.decode("utf-8", "replace") if isinstance(res.stdout, bytes) else res.stdout
                    )
            except Exception:
                pass
        if self.backend == "x11" and self._which("xdotool"):
            try:
                res = self._run_cmd(["xdotool", "getdisplaygeometry"], timeout=0.6)
                if res.returncode == 0 and res.stdout:
                    parts = res.stdout.strip().split()
                    if len(parts) == 2:
                        return (int(parts[0]), int(parts[1]))
            except Exception:
                pass
        return (1920, 1080)

    def _get_x11_window_bbox(self, wid: str) -> BBoxPx | None:
        if not wid or not self._which("xdotool"):
            return None
        try:
            res = self._run_cmd(["xdotool", "getwindowgeometry", "--shell", wid], timeout=0.4)
            if res.returncode != 0 or not res.stdout:
                return None
            kv: dict[str, str] = {}
            for line in res.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip()
            x = int(kv["X"])
            y = int(kv["Y"])
            w = int(kv["WIDTH"])
            h = int(kv["HEIGHT"])
            if w > 0 and h > 0:
                return BBoxPx(x, y, w, h)
        except Exception:
            pass
        return None

    def get_active_window(self) -> dict[str, Any]:
        if self.backend == "hyprland":
            try:
                res = self._run_cmd(["hyprctl", "-j", "activewindow"], timeout=0.6)
                if res.returncode == 0 and res.stdout:
                    raw = res.stdout.decode("utf-8", "replace") if isinstance(res.stdout, bytes) else res.stdout
                    return self.parse_hypr_activewindow(raw)
            except Exception:
                pass
        if self.backend == "x11" and self._which("xdotool"):
            try:
                wid_res = self._run_cmd(["xdotool", "getactivewindow"], timeout=0.5)
                wid = wid_res.stdout.strip() if wid_res.returncode == 0 and wid_res.stdout else ""
                if not wid:
                    focus_res = self._run_cmd(["xdotool", "getwindowfocus"], timeout=0.5)
                    wid = focus_res.stdout.strip() if focus_res.returncode == 0 and focus_res.stdout else ""
                if wid and wid != "0":
                    name_res = self._run_cmd(["xdotool", "getwindowname", wid], timeout=0.5)
                    pid_res = self._run_cmd(["xdotool", "getwindowpid", wid], timeout=0.5)
                    title = clean_ui_text(name_res.stdout if name_res.returncode == 0 else "")
                    pid = int(pid_res.stdout.strip()) if pid_res.returncode == 0 and pid_res.stdout.strip().isdigit() else 0
                    bbox = self._get_x11_window_bbox(wid)
                    out: dict[str, Any] = {
                        "app_name": title.split(" - ")[-1] if " - " in title else title,
                        "window_title": title,
                        "window_id": wid,
                        "pid": pid,
                    }
                    if bbox is not None:
                        out["bbox"] = bbox
                    return out
            except Exception:
                pass
        if self._cdp is not None and self._cdp.enabled:
            tab = self._cdp.resolve_tab()
            if tab is not None:
                return {
                    "app_name": "chromium",
                    "window_title": tab.title,
                    "window_id": tab.tab_id,
                    "tab_id": tab.tab_id,
                    "page_url": tab.url,
                    "pid": 0,
                }
        return {"app_name": "", "window_title": "", "window_id": "", "pid": 0}

    def read_ax_tree(
        self,
        exclude_apps: Sequence[str] = (),
        max_nodes: int = 250,
        *,
        tab_id: str | None = None,
    ) -> list[RawAXNode]:
        active = self.get_active_window()
        if tab_id is None and matches_excluded_app(
            (str(active.get("app_name") or ""), str(active.get("window_title") or "")),
            exclude_apps,
        ):
            return []

        # 0. Try Tier 0.5 CDP DOM bridge for Chromium/Electron browsers when reachable
        if self._cdp is not None:
            cdp_nodes = self._cdp.read_dom_nodes(active_window=active, max_nodes=max_nodes, tab_id=tab_id)
            if cdp_nodes or tab_id is not None:
                return cdp_nodes

        # 1. Try AT-SPI2 accessible tree when available
        if Atspi is not None:
            atspi_nodes = self._read_atspi_tree(
                active_window=active,
                exclude_apps=exclude_apps,
                max_nodes=max_nodes,
            )
            if atspi_nodes:
                return atspi_nodes

        # 2. Fallback to Hyprland window-level landmarks
        if self.backend == "hyprland":
            try:
                res = self._run_cmd(["hyprctl", "-j", "clients"], timeout=0.6)
                if res.returncode == 0 and res.stdout:
                    raw = res.stdout.decode("utf-8", "replace") if isinstance(res.stdout, bytes) else res.stdout
                    clients, _ = self.parse_hypr_clients(
                        raw,
                        exclude_apps=exclude_apps,
                        active_workspace_id=active.get("workspace_id"),
                    )
                    nodes: list[RawAXNode] = []
                    for idx, c in enumerate(clients[:max_nodes]):
                        nodes.append(
                            RawAXNode(
                                window_id=c["window_id"],
                                role="window",
                                raw_role="hypr_client",
                                bbox_px=c["bbox"],
                                label=c["window_title"] or c["app_name"],
                                path=f"hyprland/client[{idx}]",
                                enabled=True,
                                focused=(c["window_id"] == active.get("window_id")),
                                window_title=c["window_title"],
                                app_name=c["app_name"],
                                pid=c["pid"],
                            )
                        )
                    return nodes
            except Exception:
                pass

        # 3. Fallback single active window landmark on X11/headless
        bbox = active.get("bbox")
        if isinstance(bbox, BBoxPx) and bbox.w > 0 and bbox.h > 0:
            return [
                RawAXNode(
                    window_id=str(active.get("window_id") or "win_0"),
                    role="window",
                    raw_role="window",
                    bbox_px=bbox,
                    label=str(active.get("window_title") or active.get("app_name") or ""),
                    focused=True,
                    window_title=str(active.get("window_title") or ""),
                    app_name=str(active.get("app_name") or ""),
                    pid=int(active.get("pid") or 0),
                )
            ]
        return []

    def capture_frame(
        self,
        region: BBoxPx | None = None,
        exclude_apps: Sequence[str] = (),
        *,
        tab_id: str | None = None,
    ) -> Frame:
        if tab_id is not None and self._cdp is not None and self._cdp.enabled:
            shot = self._cdp.capture_tab_screenshot(tab_id=tab_id, region=region)
            if shot is not None:
                return shot

        self._frame_seq += 1
        excluded_rects = self._get_excluded_rects(exclude_apps)
        img: Image.Image | None = None

        if self.backend in {"hyprland", "wayland"}:
            img = self._capture_via_grim(region)
            if img is not None:
                if region is not None:
                    target_w, target_h = max(1, int(region.w)), max(1, int(region.h))
                    if img.width != target_w or img.height != target_h:
                        img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
                else:
                    sw, sh = self.get_screen_size()
                    target_w, target_h = max(1, int(sw)), max(1, int(sh))
                    # Under fractional/HiDPI scaling (e.g. 2304x1440 @ scale 1.333 -> 1728x1080),
                    # grim outputs physical pixels while Hyprland cursor/window coords are logical.
                    if (img.width > target_w or img.height > target_h) and (
                        img.width != target_w or img.height != target_h
                    ):
                        img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)

        if img is None and self.backend == "x11":
            img = self._capture_x11(region)

        if img is None and self._cdp is not None and self._cdp.enabled:
            shot = self._cdp.capture_tab_screenshot(region=region)
            if shot is not None:
                return shot

        if img is None:
            sw, sh = self.get_screen_size()
            w = region.w if region is not None else sw
            h = region.h if region is not None else sh
            img = Image.new("RGB", (max(1, w), max(1, h)), (0, 0, 0))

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

    @staticmethod
    def check_ydotool_ready(
        env: Mapping[str, str] | None = None,
        which_fn: Callable[[str], str | None] | None = None,
    ) -> tuple[bool, str]:
        """Verify not just that `ydotool` exists on PATH, but that ydotoold/uinput is usable."""
        which = which_fn or shutil.which
        if not which("ydotool"):
            return (False, "ydotool binary not installed")
        environ = os.environ if env is None else env
        candidates: list[str] = []
        if environ.get("YDOTOOL_SOCKET"):
            candidates.append(str(environ["YDOTOOL_SOCKET"]))
        try:
            uid = os.getuid()
            candidates.append(f"/run/user/{uid}/.ydotool_socket")
        except AttributeError:
            pass
        candidates.append("/tmp/.ydotool_socket")

        for sock in candidates:
            if sock and os.path.exists(sock):
                if os.access(sock, os.R_OK | os.W_OK):
                    return (True, f"ydotool socket ready ({sock})")
                return (False, f"ydotool socket exists but is not writable ({sock})")

        if os.path.exists("/dev/uinput") and os.access("/dev/uinput", os.R_OK | os.W_OK):
            return (True, "ydotool ready (/dev/uinput writable)")

        return (
            False,
            "ydotool installed, but ydotoold socket is unavailable and /dev/uinput is not writable "
            "(run: sudo usermod -aG input $USER && systemctl --user enable --now ydotool, then re-login)",
        )

    def _hypr_dispatch(
        self,
        lua_expr: str | Sequence[str],
        legacy_args: Sequence[str],
        *,
        timeout: float = 0.8,
    ) -> subprocess.CompletedProcess[Any]:
        """Run a Hyprland dispatcher supporting both classic syntax and Omarchy Lua (`hl.dsp.*`)."""
        legacy_cmd = ["hyprctl", "dispatch", *legacy_args]
        lua_exprs = (lua_expr,) if isinstance(lua_expr, str) else tuple(lua_expr)
        if self._hypr_lua_dispatch:
            for expr in lua_exprs:
                res = self._run_cmd(["hyprctl", "dispatch", expr], timeout=timeout)
                if res.returncode == 0:
                    return res
            return self._run_cmd(legacy_cmd, timeout=timeout)

        res = self._run_cmd(legacy_cmd, timeout=timeout)
        if res.returncode == 0:
            return res
        for expr in lua_exprs:
            res_lua = self._run_cmd(["hyprctl", "dispatch", expr], timeout=timeout)
            if res_lua.returncode == 0:
                self._hypr_lua_dispatch = True
                return res_lua
        return res

    def _focus_hypr_window(self, window_id: str = "", app_name: str = "") -> tuple[bool, str]:
        """Focus a Hyprland window cursorlessly via `focuswindow` / `hl.dsp.focus`."""
        wid = (window_id or "").strip()
        app = (app_name or "").strip()
        if wid:
            selector = f"address:{wid}"
        elif app:
            selector = f"class:{app}"
        else:
            return (False, "Missing window_id or app_name for Hyprland focus")
        lua_expr = f"hl.dsp.focus({{ window = {json.dumps(selector)} }})"
        res = self._hypr_dispatch(lua_expr, ["focuswindow", selector], timeout=0.8)
        if res.returncode == 0:
            return (True, f"hyprland focus {selector}")
        err = (
            res.stderr.decode("utf-8", "replace")
            if isinstance(res.stderr, bytes)
            else str(res.stderr or "")
        ).strip()
        return (False, err or f"hyprland focus failed for {selector}")

    def act_background(self, node: SceneNode, command: Command) -> tuple[bool, str]:
        """Cursorless CDP / AT-SPI2 Action / EditableText execution with Hyprland window-focus fast path."""
        if isinstance(node.native_handle, CDPNodeHandle) and self._cdp is not None:
            return self._cdp.act_node(node, command)
        if (
            command.verb == "focus"
            and self.backend == "hyprland"
            and (node.window_id or node.app_name)
            and (Atspi is None or node.native_handle is None or node.raw_role == "hypr_client")
        ):
            return self._focus_hypr_window(window_id=node.window_id, app_name=node.app_name)
        if Atspi is None or node.native_handle is None:
            return (False, "AT-SPI2 native handle unavailable for cursorless background execution")
        return self._act_atspi(node.native_handle, command)

    def _open_app(self, target: str) -> tuple[bool, str]:
        app = (target or "").strip()
        if not app:
            return (False, "Missing app name")

        # URLs and paths use xdg-open directly so shell metacharacters (&, ?) are never interpreted
        if _is_url_or_path(app):
            if self._which("xdg-open"):
                if self._custom_runner:
                    res = self._run_cmd(["xdg-open", app], timeout=1.5)
                    return (res.returncode == 0, f"xdg-open {app}")
                try:
                    subprocess.Popen(
                        ["xdg-open", app],
                        env=self._env,
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return (True, f"xdg-open {app}")
                except Exception as exc:
                    return (False, f"xdg-open failed: {exc}")
            if self.backend == "hyprland":
                cmd_str = f"xdg-open {shlex.quote(app)}"
                res = self._hypr_dispatch(f"hl.dsp.exec_cmd({json.dumps(cmd_str)})", ["exec", cmd_str], timeout=1.0)
                return (res.returncode == 0, f"hyprctl exec xdg-open {app}")
            return (False, f"No URL opener (xdg-open) available on backend {self.backend}")

        if self.backend == "hyprland":
            res = self._hypr_dispatch(f"hl.dsp.exec_cmd({json.dumps(app)})", ["exec", app], timeout=1.0)
            return (res.returncode == 0, f"hyprctl exec {app}")

        if self.backend in {"x11", "wayland"}:
            try:
                parts = shlex.split(app)
            except ValueError:
                parts = [app]
            if not parts:
                return (False, "Missing app name")
            exe = parts[0]
            if not self._which(exe):
                return (False, f"Executable not found on PATH: {exe}")
            if self._custom_runner:
                res = self._run_cmd(parts, timeout=1.5)
                return (res.returncode == 0, f"launch {' '.join(parts)}")
            try:
                subprocess.Popen(
                    parts,
                    env=self._env,
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return (True, f"launch {' '.join(parts)}")
            except Exception as exc:
                return (False, f"Failed to launch {exe}: {exc}")

        return (False, f"open_app unsupported on backend {self.backend}")

    def act_drive(self, command: Command) -> tuple[bool, str]:
        """Execute Drive-tier synthetic input on Hyprland/Wayland or X11."""
        verb = command.verb
        if verb == "focus" and self.backend == "hyprland":
            wid = str(command.meta.get("window_id") or "")
            app = str(command.meta.get("app_name") or "")
            if wid or app:
                ok_focus, focus_msg = self._focus_hypr_window(window_id=wid, app_name=app)
                if ok_focus:
                    return (True, focus_msg)
        if verb in {"move", "click", "double", "scroll", "focus"}:
            x, y = command.x, command.y
            if x is None or y is None:
                meta_bbox = command.meta.get("bbox_px")
                if isinstance(meta_bbox, BBoxPx):
                    x, y = meta_bbox.center
            if x is not None and y is not None:
                self.takeover_detector.record_synthetic_cursor(x, y)
                self._move_cursor(x, y)
            if verb == "move":
                return (True, f"Moved cursor to ({x}, {y})")
            if verb == "scroll":
                return self._scroll(command.dx, command.dy)
            if x is None or y is None:
                return (False, f"Drive {verb} requires target coordinates")
            return self._click(double=(verb == "double"))

        if verb == "fill":
            x, y = command.x, command.y
            if x is None or y is None:
                meta_bbox = command.meta.get("bbox_px")
                if isinstance(meta_bbox, BBoxPx):
                    x, y = meta_bbox.center
            if x is not None and y is not None:
                self.takeover_detector.record_synthetic_cursor(x, y)
                self._move_cursor(x, y)
                ok_click, click_msg = self._click(double=False)
                if not ok_click:
                    return (False, f"fill focus click failed: {click_msg}")
            ok_sel, sel_msg = self._press_keys(("ctrl", "a"), hold=False)
            if not ok_sel:
                return (False, f"fill select-all failed: {sel_msg}")
            text = command.text or ""
            if not text:
                ok_clr, clr_msg = self._press_keys(("backspace",), hold=False)
                return (ok_clr, "fill cleared (0 chars)" if ok_clr else f"fill clear failed: {clr_msg}")
            ok_type, type_msg = self._type_text(text)
            return (ok_type, f"fill via drive ({len(text)} chars)" if ok_type else f"fill type failed: {type_msg}")

        if verb == "type":
            return self._type_text(command.text or "")

        if verb == "press":
            return self._press_keys(command.keys, hold=bool(command.meta.get("hold")))

        if verb == "open_app":
            return self._open_app(command.text or "")

        if verb == "navigate":
            url = (command.text or "").strip()
            if not url:
                return (False, "navigate requires a URL")
            ok_chord, msg_chord = self._press_keys(("ctrl", "l"), hold=False)
            if not ok_chord:
                return (False, f"navigate focus address bar failed: {msg_chord}")
            time.sleep(0.03)
            ok_txt, msg_txt = self._type_text(url)
            if not ok_txt:
                return (False, f"navigate type URL failed: {msg_txt}")
            time.sleep(0.02)
            ok_ent, msg_ent = self._press_keys(("enter",), hold=False)
            if not ok_ent:
                return (False, f"navigate submit failed: {msg_ent}")
            return (True, f"navigated to {url}")

        return (False, f"Unsupported Linux drive verb: {verb!r}")

    def release_all_inputs(self) -> None:
        if self.backend in {"hyprland", "wayland"}:
            if self._which("ydotool"):
                # Release common modifier keycodes (29=LCtrl, 42=LShift, 56=LAlt, 125=LSuper)
                try:
                    self._run_cmd(["ydotool", "key", "29:0", "42:0", "56:0", "125:0"], timeout=0.5)
                except Exception:
                    pass
        elif self.backend == "x11" and self._which("xdotool"):
            keys_to_release = ["Control_L", "Shift_L", "Alt_L", "Super_L"]
            for k in sorted(self._held_keys):
                nk = _normalize_x11_key(k)
                if nk and nk not in keys_to_release:
                    keys_to_release.append(nk)
            try:
                self._run_cmd(["xdotool", "keyup", *keys_to_release], timeout=0.5)
            except Exception:
                pass
        self._held_keys.clear()
        self._mouse_down = False

    def seconds_since_human_input(self) -> float | None:
        return None

    def poll_physical_takeover(self) -> bool:
        pos = self._get_cursor_pos()
        if pos is None:
            return False
        return self.takeover_detector.check(pos[0], pos[1])

    def poll_kill_switch(self) -> bool:
        if self._kill_latched:
            self._kill_latched = False
            return True
        return False

    # --- Internal Linux helpers ---

    def _get_excluded_rects(self, exclude_apps: Sequence[str]) -> list[BBoxPx]:
        if not exclude_apps:
            return []
        if self.backend == "hyprland":
            try:
                active = self.get_active_window()
                res = self._run_cmd(["hyprctl", "-j", "clients"], timeout=0.6)
                if res.returncode != 0 or not res.stdout:
                    return []
                raw = res.stdout.decode("utf-8", "replace") if isinstance(res.stdout, bytes) else res.stdout
                _, rects = self.parse_hypr_clients(
                    raw,
                    exclude_apps=exclude_apps,
                    active_workspace_id=active.get("workspace_id"),
                )
                return rects
            except Exception:
                return []
        if self.backend == "x11" and self._which("xdotool"):
            key = tuple(str(a).strip() for a in exclude_apps if str(a).strip())
            if not key:
                return []
            now = time.monotonic()
            if (
                not self._custom_runner
                and self._excluded_cache_key == key
                and (now - self._excluded_cache_ts) < 0.5
            ):
                return list(self._excluded_cache_rects)
            pattern = "|".join(re.escape(a) for a in key)
            rects: list[BBoxPx] = []
            try:
                search_res = self._run_cmd(
                    ["xdotool", "search", "--onlyvisible", "--name", pattern],
                    timeout=0.4,
                )
                if search_res.returncode == 0 and search_res.stdout:
                    for wid in search_res.stdout.splitlines()[:20]:
                        wid = wid.strip()
                        if not wid:
                            continue
                        bx = self._get_x11_window_bbox(wid)
                        if bx is not None:
                            rects.append(bx)
            except Exception:
                pass
            if not self._custom_runner:
                self._excluded_cache_key = key
                self._excluded_cache_ts = now
                self._excluded_cache_rects = list(rects)
            return rects
        return []

    def _capture_via_grim(self, region: BBoxPx | None) -> Image.Image | None:
        cmd = self.build_grim_command(region=region, output_path="-")
        try:
            res = self._run_cmd(cmd, timeout=2.0, text=False)
        except Exception:
            return None

        if res.returncode != 0 or not res.stdout:
            return None
        data = res.stdout if isinstance(res.stdout, bytes) else res.stdout.encode("latin1")
        try:
            with Image.open(io.BytesIO(data)) as im:
                return im.convert("RGB")
        except Exception:
            return None

    def _capture_x11(self, region: BBoxPx | None) -> Image.Image | None:
        bbox = (
            (region.x, region.y, region.x + region.w, region.y + region.h)
            if region is not None
            else None
        )
        xdisp = self._env.get("DISPLAY") or None
        try:
            try:
                return ImageGrab.grab(bbox=bbox, xdisplay=xdisp).convert("RGB")
            except TypeError:
                return ImageGrab.grab(bbox=bbox).convert("RGB")
        except Exception:
            return None

    def _get_cursor_pos(self) -> tuple[int, int] | None:
        if self.backend == "hyprland":
            try:
                res = self._run_cmd(["hyprctl", "-j", "cursorpos"], timeout=0.4)
                if res.returncode == 0 and res.stdout:
                    raw = res.stdout.decode("utf-8", "replace") if isinstance(res.stdout, bytes) else res.stdout
                    data = json.loads(raw)
                    if "x" in data and "y" in data:
                        return (int(round(float(data["x"]))), int(round(float(data["y"]))))
            except Exception:
                pass
        if self.backend == "x11" and self._which("xdotool"):
            try:
                res = self._run_cmd(["xdotool", "getmouselocation", "--shell"], timeout=0.4)
                if res.returncode == 0 and res.stdout:
                    kv = {}
                    for line in res.stdout.splitlines():
                        if "=" in line:
                            k, v = line.split("=", 1)
                            kv[k.strip()] = v.strip()
                    if "X" in kv and "Y" in kv:
                        return (int(kv["X"]), int(kv["Y"]))
            except Exception:
                pass
        return None

    def _move_cursor(self, x: int, y: int) -> None:
        ix, iy = int(x), int(y)
        if self.backend == "hyprland":
            self._hypr_dispatch(
                (
                    f"hl.dsp.cursor.move({{{ix}, {iy}}})",
                    f"hl.dsp.cursor.move({{ x = {ix}, y = {iy} }})",
                    f"hl.dsp.cursor.move({ix}, {iy})",
                ),
                ["movecursor", str(ix), str(iy)],
                timeout=0.5,
            )
        elif self.backend == "wayland" and self._which("ydotool"):
            self._run_cmd(["ydotool", "mousemove", "--absolute", "-x", str(ix), "-y", str(iy)], timeout=0.5)
        elif self.backend == "x11" and self._which("xdotool"):
            self._run_cmd(["xdotool", "mousemove", str(ix), str(iy)], timeout=0.5)

    def _click(self, double: bool = False) -> tuple[bool, str]:
        self._mouse_down = True
        try:
            if self.backend in {"hyprland", "wayland"} and self._which("ydotool"):
                code = "0xC0"
                args = ["ydotool", "click", code] + ([code] if double else [])
                res = self._run_cmd(args, timeout=0.8)
                return (res.returncode == 0, "ydotool click")
            if self.backend == "x11" and self._which("xdotool"):
                args = ["xdotool", "click"] + (["--repeat", "2"] if double else []) + ["1"]
                res = self._run_cmd(args, timeout=0.8)
                return (res.returncode == 0, "xdotool click")
            return (False, f"No click tool available for backend {self.backend}")
        finally:
            self._mouse_down = False

    def _scroll(self, dx: int, dy: int) -> tuple[bool, str]:
        if self.backend in {"hyprland", "wayland"}:
            if self._which("ydotool"):
                res = self._run_cmd(["ydotool", "mousemove", "-w", "--", str(dx), str(dy)], timeout=0.8)
                if res.returncode == 0:
                    return (True, f"ydotool scroll ({dx}, {dy})")
            # Fallback to wtype keyboard scrolling when ydotoold is unavailable or lacks /dev/uinput permission
            if self._which("wtype"):
                if dy != 0:
                    if abs(dy) >= 3:
                        key = "Page_Up" if dy > 0 else "Page_Down"
                        repeats = max(1, min(5, abs(dy) // 3))
                    else:
                        key = "Up" if dy > 0 else "Down"
                        repeats = abs(dy)
                elif dx != 0:
                    key = "Left" if dx < 0 else "Right"
                    repeats = max(1, min(10, abs(dx)))
                else:
                    return (True, "wtype scroll noop (0, 0)")
                args = ["wtype"]
                for _ in range(repeats):
                    args.extend(["-k", key])
                res = self._run_cmd(args, timeout=0.8)
                if res.returncode == 0:
                    return (True, f"wtype scroll fallback ({key} x{repeats})")
            return (False, f"Scroll failed on {self.backend} (ydotool/wtype unavailable)")
        if self.backend == "x11" and self._which("xdotool"):
            btn = "4" if dy > 0 else "5"
            res = self._run_cmd(["xdotool", "click", "--repeat", str(max(1, abs(dy))), btn], timeout=0.8)
            return (res.returncode == 0, f"xdotool scroll ({dx}, {dy})")
        return (False, f"No scroll tool available for backend {self.backend}")

    def _type_text(self, text: str) -> tuple[bool, str]:
        if self.backend in {"hyprland", "wayland"}:
            if self._which("wtype"):
                res = self._run_cmd(["wtype", "--", text], timeout=1.5)
                return (res.returncode == 0, f"wtype ({len(text)} chars)")
            if self._which("ydotool"):
                res = self._run_cmd(["ydotool", "type", "--", text], timeout=1.5)
                return (res.returncode == 0, f"ydotool type ({len(text)} chars)")
        if self.backend == "x11" and self._which("xdotool"):
            res = self._run_cmd(["xdotool", "type", "--clearmodifiers", "--", text], timeout=1.5)
            return (res.returncode == 0, f"xdotool type ({len(text)} chars)")
        return (False, f"No typing tool available for backend {self.backend}")

    def _press_keys(self, keys: tuple[str, ...], hold: bool = False) -> tuple[bool, str]:
        if not keys:
            return (False, "No keys provided")
        for k in keys:
            if hold:
                self._held_keys.add(k)
        if self.backend in {"hyprland", "wayland"} and self._which("wtype"):
            mods = [_normalize_wtype_mod(k) for k in keys[:-1]]
            main_key = _normalize_x11_key(keys[-1])
            args = ["wtype"]
            for m in mods:
                args.extend(["-M", m])
            args.extend(["-k", main_key])
            for m in reversed(mods):
                args.extend(["-m", m])
            res = self._run_cmd(args, timeout=0.8)
            return (res.returncode == 0, f"wtype {'+'.join((*mods, main_key))}")
        if self.backend == "x11" and self._which("xdotool"):
            norm_keys = [_normalize_x11_key(k) for k in keys]
            chord = "+".join(norm_keys)
            verb = "keydown" if hold else "key"
            res = self._run_cmd(["xdotool", verb, chord], timeout=0.8)
            stderr_text = (
                res.stderr.decode("utf-8", "replace")
                if isinstance(res.stderr, bytes)
                else str(res.stderr or "")
            )
            if "No such key name" in stderr_text:
                return (False, f"xdotool rejected key chord {chord!r}: {stderr_text.strip()}")
            return (res.returncode == 0, f"xdotool {verb} {chord}")
        return (False, f"No key tool available for backend {self.backend}")

    def _read_atspi_tree(
        self,
        active_window: dict[str, Any],
        exclude_apps: Sequence[str],
        max_nodes: int,
    ) -> list[RawAXNode]:  # pragma: no cover - requires live AT-SPI2 session
        try:
            desktop = Atspi.get_desktop(0)
            if desktop is None:
                return []
            target_pid = int(active_window.get("pid") or 0)
            target_app = clean_ui_text(str(active_window.get("app_name") or "")).lower()
            out: list[RawAXNode] = []

            def walk(acc: Any, depth: int, path: str, app_name: str, win_title: str, pid: int) -> None:
                if acc is None or len(out) >= max_nodes or depth > 8:
                    return
                raw_role = str(acc.get_role_name() or "unknown").lower()
                role = _ATSPI_ROLE_MAP.get(raw_role, raw_role.replace(" ", "_"))
                name = clean_ui_text(acc.get_name() or "")
                state_set = acc.get_state_set()
                enabled = bool(state_set.contains(Atspi.StateType.ENABLED))
                focused = bool(state_set.contains(Atspi.StateType.FOCUSED))
                editable = bool(
                    state_set.contains(Atspi.StateType.EDITABLE) or raw_role in _ATSPI_EDITABLE_ROLES
                )
                val = ""
                try:
                    txt_iface = acc.get_text_iface()
                    if txt_iface is not None:
                        val = clean_ui_text(txt_iface.get_text(0, min(160, txt_iface.get_character_count())))
                except Exception:
                    pass
                try:
                    comp = acc.get_component_iface()
                    if comp is not None:
                        ext = comp.get_extents(Atspi.CoordType.SCREEN)
                        if ext.width > 0 and ext.height > 0:
                            out.append(
                                RawAXNode(
                                    window_id=str(active_window.get("window_id") or f"atspi_{pid}"),
                                    role=role,
                                    raw_role=raw_role,
                                    bbox_px=BBoxPx(int(ext.x), int(ext.y), int(ext.width), int(ext.height)),
                                    label=name,
                                    value=val,
                                    path=path,
                                    editable=editable,
                                    enabled=enabled,
                                    focused=focused,
                                    window_title=win_title,
                                    app_name=app_name,
                                    pid=pid,
                                    native_handle=acc,
                                )
                            )
                except Exception:
                    pass
                n_ch = acc.get_child_count()
                for i in range(n_ch):
                    if len(out) >= max_nodes:
                        break
                    walk(acc.get_child_at_index(i), depth + 1, f"{path}/{role}[{i}]", app_name, win_title, pid)

            for i in range(desktop.get_child_count()):
                app = desktop.get_child_at_index(i)
                if app is None:
                    continue
                app_name = clean_ui_text(app.get_name() or "")
                if matches_excluded_app((app_name,), exclude_apps):
                    continue
                pid = int(app.get_process_id() or 0)
                if target_pid and pid != target_pid:
                    continue
                if not target_pid and target_app and target_app not in app_name.lower():
                    continue
                for j in range(app.get_child_count()):
                    win = app.get_child_at_index(j)
                    if win is None:
                        continue
                    win_title = clean_ui_text(win.get_name() or "")
                    walk(win, 0, "root", app_name, win_title, pid)
            return out
        except Exception:
            return []

    def _act_atspi(self, acc: Any, command: Command) -> tuple[bool, str]:  # pragma: no cover
        try:
            verb = command.verb
            if verb == "focus":
                comp = acc.get_component_iface()
                if comp is not None and comp.grab_focus():
                    return (True, "AT-SPI grab_focus")
                return (False, "AT-SPI Component.grab_focus failed")
            if verb in {"fill", "type"}:
                ed = acc.get_editable_text_iface()
                if ed is None:
                    return (False, "AT-SPI EditableText unavailable")
                new_text = command.text or ""
                if verb == "type":
                    existing = ""
                    try:
                        txt_iface = acc.get_text_iface()
                        if txt_iface is not None:
                            char_count = int(txt_iface.get_character_count() or 0)
                            if char_count > 0:
                                existing = str(txt_iface.get_text(0, char_count) or "")
                    except Exception:
                        existing = ""
                    set_fn = getattr(ed, "set_text_contents", None)
                    if callable(set_fn):
                        ok = bool(set_fn(existing + new_text))
                        return (ok, "AT-SPI append set_text_contents" if ok else "AT-SPI append set_text_contents failed")
                    ins_fn = getattr(ed, "insert_text", None)
                    if callable(ins_fn):
                        ok = bool(ins_fn(len(existing), new_text, len(new_text)))
                        return (ok, "AT-SPI insert_text" if ok else "AT-SPI insert_text failed")
                    return (False, "AT-SPI EditableText lacks set_text_contents and insert_text")
                ok = bool(ed.set_text_contents(new_text))
                return (ok, "AT-SPI set_text_contents" if ok else "AT-SPI set_text_contents failed")
            if verb in {"click", "double"}:
                act = acc.get_action_iface()
                if act is None or act.get_n_actions() <= 0:
                    return (False, "AT-SPI Action unavailable")
                ok = bool(act.do_action(0))
                return (ok, "AT-SPI do_action(0)" if ok else "AT-SPI do_action failed")
            return (False, f"Unsupported AT-SPI background verb: {verb!r}")
        except Exception as exc:
            return (False, str(exc))

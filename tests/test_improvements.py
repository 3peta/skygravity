"""Unit & integration tests for cross-platform focus, Hyprland Lua dispatch, sky_observe crop/dedup, and doctor checks."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from skygravity.cli import run_doctor
from skygravity.config import SkyGravityConfig, load_config
from skygravity.core.contracts import ActionMode, BBoxPx, Command, SceneNode
from skygravity.drivers import linux_omarchy as linux_mod
from skygravity.drivers import macos as macos_mod
from skygravity.drivers import overlay as overlay_mod
from skygravity.drivers.cdp_bridge import (
    CDPBrowserBridge,
    CDPNodeHandle,
    is_chromium_browser,
    strip_browser_title_suffix,
)
from skygravity.drivers.linux_omarchy import LinuxOmarchyDriver
from skygravity.drivers.macos import MacOSDriver
from skygravity.drivers.mock import MockOSDriver
from skygravity.drivers.overlay import (
    WIN32_OVERLAY_EX_STYLE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    OverlayAnnotation,
    OverlayHUD,
    detect_overlay_backend,
)
from skygravity.drivers.windows import WindowsDriver, _WIN_VK_MAP
from skygravity.runtime import SkyGravityMCPServer, SkyGravityOrchestrator


class LinuxHyprlandLuaAndFallbacksTests(unittest.TestCase):
    def test_hyprland_lua_dispatch_fallback_caching_and_cursorless_focus(self) -> None:
        recorded: list[list[str]] = []

        def lua_only_runner(args: list[str], timeout: float = 0.8) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            # Simulate Omarchy Lua Hyprland rejecting legacy multi-arg dispatch syntax
            if args[:2] == ["hyprctl", "dispatch"] and len(args) > 3:
                return subprocess.CompletedProcess(
                    args,
                    7,
                    stdout="",
                    stderr='error: dispatch in lua is a shorthand for hl.dispatch(...)',
                )
            return subprocess.CompletedProcess(args, 0, stdout="ok\n", stderr="")

        drv = LinuxOmarchyDriver(
            env={"HYPRLAND_INSTANCE_SIGNATURE": "omarchy-sig"},
            subprocess_runner=lua_only_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"hyprctl", "wtype"} else None,
        )

        win_node = SceneNode(
            id="e_win1",
            role="static",
            raw_role="hypr_client",
            label="Chrome",
            norm_box=(500, 0, 500, 1000),
            bbox_px=BBoxPx(720, 0, 720, 900),
            app_name="google-chrome",
            window_id="0x55aa1234",
        )

        # 1. Cursorless focus in background mode without AT-SPI2 or ydotool
        ok, msg = drv.act_background(win_node, Command(verb="focus", target_id="e_win1"))
        self.assertTrue(ok, msg)
        self.assertIn("address:0x55aa1234", msg)
        self.assertEqual(recorded[0], ["hyprctl", "dispatch", "focuswindow", "address:0x55aa1234"])
        self.assertEqual(
            recorded[1],
            ["hyprctl", "dispatch", 'hl.dsp.focus({ window = "address:0x55aa1234" })'],
        )
        self.assertTrue(drv._hypr_lua_dispatch)

        # 2. Cached Lua mode goes straight to Lua expression on subsequent dispatches
        recorded.clear()
        ok_app, _ = drv.act_drive(Command(verb="open_app", text="obsidian"))
        self.assertTrue(ok_app)
        self.assertEqual(recorded, [["hyprctl", "dispatch", 'hl.dsp.exec_cmd("obsidian")']])

        # 3. Drive-mode focus uses cursorless Hyprland focus instead of ydotool click
        recorded.clear()
        ok_drv, msg_drv = drv.act_drive(
            Command(
                verb="focus",
                x=1000,
                y=400,
                meta={"window_id": "0x55aa1234", "app_name": "google-chrome"},
            )
        )
        self.assertTrue(ok_drv, msg_drv)
        self.assertEqual(
            recorded,
            [["hyprctl", "dispatch", 'hl.dsp.focus({ window = "address:0x55aa1234" })']],
        )

    def test_wayland_scroll_falls_back_to_wtype_when_ydotool_fails(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 0.8) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            if args[0] == "ydotool":
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="failed to connect to ydotoold")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = LinuxOmarchyDriver(
            env={"HYPRLAND_INSTANCE_SIGNATURE": "sig1"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"ydotool", "wtype"} else None,
        )

        ok, msg = drv.act_drive(Command(verb="scroll", dx=0, dy=-6))
        self.assertTrue(ok, msg)
        self.assertIn("wtype scroll fallback", msg)
        self.assertEqual(recorded[-1], ["wtype", "-k", "Page_Down", "-k", "Page_Down"])

        ok_up, msg_up = drv.act_drive(Command(verb="scroll", dx=0, dy=2))
        self.assertTrue(ok_up, msg_up)
        self.assertEqual(recorded[-1], ["wtype", "-k", "Up", "-k", "Up"])

    def test_check_ydotool_ready_detects_missing_daemon_and_writable_socket(self) -> None:
        ok_missing, detail_missing = LinuxOmarchyDriver.check_ydotool_ready(
            env={},
            which_fn=lambda name: None,
        )
        self.assertFalse(ok_missing)
        self.assertIn("not installed", detail_missing)

        with tempfile.TemporaryDirectory() as td:
            sock = Path(td) / ".ydotool_socket"
            sock.write_text("", encoding="utf-8")
            os.chmod(sock, 0o600)
            ok_ready, detail_ready = LinuxOmarchyDriver.check_ydotool_ready(
                env={"YDOTOOL_SOCKET": str(sock)},
                which_fn=lambda name: "/usr/bin/ydotool" if name == "ydotool" else None,
            )
            self.assertTrue(ok_ready, detail_ready)
            self.assertIn(str(sock), detail_ready)

        with mock.patch("os.path.exists", return_value=False):
            ok_unavail, detail_unavail = LinuxOmarchyDriver.check_ydotool_ready(
                env={},
                which_fn=lambda name: "/usr/bin/ydotool" if name == "ydotool" else None,
            )
            self.assertFalse(ok_unavail)
            self.assertIn("usermod -aG input", detail_unavail)


class MacOSAndWindowsCursorlessFocusTests(unittest.TestCase):
    def test_macos_cursorless_window_focus_via_jxa_and_appkit(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout='{"ok":true,"detail":"jxa_frontmost_pid"}\n', stderr="")

        drv = MacOSDriver(subprocess_runner=fake_runner)
        win_node = SceneNode(
            id="e_macwin",
            role="static",
            raw_role="AXWindow",
            label="Safari",
            norm_box=(0, 0, 500, 1000),
            bbox_px=BBoxPx(0, 0, 960, 1080),
            app_name="Safari",
            pid=4321,
            window_id="macos_4321",
        )

        with mock.patch.object(macos_mod, "AppKit", None):
            ok_bg, msg_bg = drv.act_background(win_node, Command(verb="focus", target_id="e_macwin"))
            self.assertTrue(ok_bg, msg_bg)
            self.assertEqual(msg_bg, "jxa_frontmost_pid")
            self.assertEqual(recorded[-1][:3], ["osascript", "-l", "JavaScript"])

            ok_drv, msg_drv = drv.act_drive(
                Command(
                    verb="focus",
                    x=400,
                    y=400,
                    meta={"raw_role": "AXWindow", "pid": 4321, "app_name": "Safari"},
                )
            )
            self.assertTrue(ok_drv, msg_drv)
            self.assertEqual(msg_drv, "jxa_frontmost_pid")

        # AppKit fast path avoids spawning osascript altogether
        activated: list[tuple[int, int]] = []

        class FakeRunningApp:
            def __init__(self, pid: int) -> None:
                self.pid = pid

            def activateWithOptions_(self, opts: int) -> bool:
                activated.append((self.pid, opts))
                return True

        fake_appkit = SimpleNamespace(
            NSApplicationActivateIgnoringOtherApps=2,
            NSRunningApplication=SimpleNamespace(
                runningApplicationWithProcessIdentifier_=lambda pid: FakeRunningApp(pid)
            ),
        )
        recorded.clear()
        with mock.patch.object(macos_mod, "AppKit", fake_appkit):
            ok_ak, msg_ak = drv.act_background(win_node, Command(verb="focus", target_id="e_macwin"))
            self.assertTrue(ok_ak, msg_ak)
            self.assertIn("AppKit activate pid=4321", msg_ak)
            self.assertEqual(activated, [(4321, 2)])
            self.assertEqual(recorded, [])

        perms = MacOSDriver.check_accessibility_permissions()
        self.assertIn("ax_trusted", perms)
        self.assertIn("screen_recording", perms)

    def test_windows_vk_navigation_keys_and_cursorless_hwnd_focus(self) -> None:
        for k in ("pageup", "page_up", "pagedown", "page_down", "home", "end", "insert", "f1", "f12"):
            self.assertIn(k, _WIN_VK_MAP, f"Missing Windows VK mapping for {k!r}")

        calls: list[tuple[str, tuple[int, ...]]] = []

        class FakeUser32:
            def IsIconic(self, hwnd: int) -> int:
                calls.append(("IsIconic", (hwnd,)))
                return 1

            def ShowWindow(self, hwnd: int, cmd: int) -> int:
                calls.append(("ShowWindow", (hwnd, cmd)))
                return 1

            def SetForegroundWindow(self, hwnd: int) -> int:
                calls.append(("SetForegroundWindow", (hwnd,)))
                return 1

        drv = WindowsDriver(use_persistent_uia=False)
        drv._user32 = FakeUser32()

        win_node = SceneNode(
            id="e_win_hwnd",
            role="static",
            raw_role="ControlType.Window",
            label="Chrome",
            norm_box=(500, 0, 500, 1000),
            bbox_px=BBoxPx(960, 0, 960, 1080),
            app_name="chrome.exe",
            window_id="987654",
        )

        ok_bg, msg_bg = drv.act_background(win_node, Command(verb="focus", target_id="e_win_hwnd"))
        self.assertTrue(ok_bg, msg_bg)
        self.assertIn("SetForegroundWindow(987654)", msg_bg)
        self.assertEqual(
            calls,
            [
                ("IsIconic", (987654,)),
                ("ShowWindow", (987654, 9)),
                ("SetForegroundWindow", (987654,)),
            ],
        )

        calls.clear()
        ok_drv, msg_drv = drv.act_drive(
            Command(
                verb="focus",
                x=1200,
                y=500,
                meta={"window_id": "987654", "raw_role": "ControlType.Window"},
            )
        )
        self.assertTrue(ok_drv, msg_drv)
        self.assertIn("SetForegroundWindow(987654)", msg_drv)


class MCPObserveCropAndDoctorTests(unittest.IsolatedAsyncioTestCase):
    async def test_sky_observe_node_crop_dedup_and_save_image_path(self) -> None:
        driver = MockOSDriver()
        orch = SkyGravityOrchestrator(driver=driver)
        mcp = SkyGravityMCPServer(orch)

        # Initial observe without image
        res0 = await mcp._handle_tool_call({"name": "sky_observe", "arguments": {"include_image": False}})
        nodes = res0["structuredContent"]["nodes"]
        title_id = next(n["id"] for n in nodes if n["label"] == "タイトル")

        # 1. include_image=True + node_id crops frame & does NOT duplicate data_b64 in JSON payload
        res_img = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"include_image": True, "node_id": f"#{title_id}"},
            }
        )
        img_meta = res_img["structuredContent"]["image"]
        self.assertNotIn("data_b64", img_meta)
        self.assertIn("crop_box", img_meta)
        self.assertLess(img_meta["width"], driver.width)
        self.assertLess(img_meta["height"], driver.height)
        image_blocks = [c for c in res_img["content"] if c.get("type") == "image"]
        self.assertEqual(len(image_blocks), 1)

        # 2. save_image_path + explicit region saves cropped JPEG with ZERO base64 in MCP response
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "crop.jpg"
            res_save = await mcp._handle_tool_call(
                {
                    "name": "sky_observe",
                    "arguments": {
                        "include_image": False,
                        "region": [100, 120, 320, 240],
                        "save_image_path": str(out_file),
                    },
                }
            )
            self.assertTrue(out_file.is_file())
            with Image.open(out_file) as im:
                self.assertEqual(im.size, (320, 240))
            save_meta = res_save["structuredContent"]["image"]
            self.assertEqual(save_meta["saved_path"], str(out_file))
            self.assertEqual(save_meta["crop_box"], [100, 120, 320, 240])
            self.assertNotIn("data_b64", save_meta)
            self.assertEqual([c for c in res_save["content"] if c.get("type") == "image"], [])

        # 3. Legacy inline_image_b64=True opt-in still works
        res_inline = await mcp._handle_tool_call(
            {
                "name": "sky_observe",
                "arguments": {"include_image": True, "inline_image_b64": True},
            }
        )
        self.assertIn("data_b64", res_inline["structuredContent"]["image"])

    def test_doctor_cross_platform_checks(self) -> None:
        for plat in ("linux", "macos", "windows"):
            doc = run_doctor(platform=plat)
            names = {c["name"] for c in doc["checks"]}
            self.assertIn("browser_accessibility", names, f"Missing browser_accessibility on {plat}")
            self.assertIn("cdp_bridge", names, f"Missing cdp_bridge on {plat}")
            self.assertIn("overlay_hud", names, f"Missing overlay_hud on {plat}")
            if plat == "macos":
                mac_chk = next(c for c in doc["checks"] if c["name"] == "macos_backend")
                self.assertIn("ax_trusted=", mac_chk["detail"])
            if plat == "windows":
                win_chk = next(c for c in doc["checks"] if c["name"] == "windows_backend")
                self.assertIn("win32_ctypes=", win_chk["detail"])


class CDPBridgeOverlayAndBackgroundKbdTests(unittest.IsolatedAsyncioTestCase):
    def test_cdp_bridge_dom_extraction_actuation_and_security(self) -> None:
        self.assertTrue(is_chromium_browser("google-chrome", "X - Google Chrome"))
        self.assertFalse(is_chromium_browser("alacritty", "bash"))
        self.assertEqual(strip_browser_title_suffix("(2) skydive gemini - 検索 / X - Google Chrome"), "(2) skydive gemini - 検索 / X")

        # Non-loopback CDP endpoint must be rejected
        bad_cdp = CDPBrowserBridge(endpoint_url="http://192.168.1.50:9222")
        self.assertFalse(bad_cdp.enabled)

        eval_calls: list[tuple[str, str]] = []
        fake_targets = [
            {"id": "t1", "type": "page", "title": "ホーム / X", "url": "https://x.com/home", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/t1"},
            {"id": "t2", "type": "page", "title": "skydive gemini - 検索 / X", "url": "https://x.com/search?q=skydive", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/t2"},
        ]

        def fake_http(url: str, timeout: float) -> object:
            return fake_targets

        def fake_ws(ws_url: str, expr: str, timeout: float) -> object:
            eval_calls.append((ws_url, expr))
            if "querySelectorAll" in expr:
                return {
                    "title": "skydive gemini - 検索 / X",
                    "url": "https://x.com/search?q=skydive",
                    "viewport": [700, 760],
                    "screen_origin": [727, 128],
                    "nodes": [
                        {
                            "ref": "sky_0_input",
                            "raw_role": "searchbox",
                            "label": "検索クエリ",
                            "value": "skydive gemini",
                            "editable": True,
                            "enabled": True,
                            "focused": False,
                            "dialog_context": "",
                            "automation_id": "SearchBox_Search_Input",
                            "rect": [120, 12, 420, 40],
                            "path": "cdp/input[0]",
                        },
                        {
                            "ref": "sky_1_article",
                            "raw_role": "article",
                            "label": "DeskDive: 16MB Rust alternative to OpenAI Skydive with Gemini Live",
                            "value": "",
                            "editable": False,
                            "enabled": True,
                            "focused": False,
                            "dialog_context": "",
                            "automation_id": "tweet_1",
                            "rect": [60, 140, 560, 220],
                            "path": "cdp/article[1]",
                        },
                    ],
                }
            if "window.scrollBy" in expr:
                return {"ok": True, "detail": "cdp_scroll"}
            return {"ok": True, "detail": "cdp_fill"}

        cdp = CDPBrowserBridge(
            endpoint_url="http://127.0.0.1:9222",
            http_get_json=fake_http,
            ws_eval=fake_ws,
        )
        active = {
            "app_name": "google-chrome",
            "window_title": "(2) skydive gemini - 検索 / X - Google Chrome",
            "window_id": "0x55aa",
            "pid": 2000,
            "bbox": BBoxPx(727, 42, 701, 846),
        }
        nodes = cdp.read_dom_nodes(active_window=active, max_nodes=50)
        self.assertEqual(len(nodes), 2)
        self.assertEqual(cdp.last_ws_url, "ws://127.0.0.1:9222/devtools/page/t2")
        self.assertEqual(nodes[0].role, "searchbox")
        self.assertTrue(nodes[0].editable)
        self.assertIsInstance(nodes[0].native_handle, CDPNodeHandle)
        # Screen Y = win.y (42) + (win.h 846 - vp.h 760 = 86) + rect.y (12) = 140
        self.assertEqual(nodes[0].bbox_px.y, 140)

        # Tier 0.5 cursorless fill & scroll via LinuxOmarchyDriver (works identically on macOS/Windows)
        drv = LinuxOmarchyDriver(
            env={"HYPRLAND_INSTANCE_SIGNATURE": "sig1"},
            subprocess_runner=lambda args, timeout=0.8: subprocess.CompletedProcess(args, 0, stdout="", stderr=""),
            cdp_bridge=cdp,
        )
        scene_node = SceneNode(
            id="e_cdp0",
            role="searchbox",
            label="検索クエリ",
            norm_box=(500, 150, 300, 40),
            bbox_px=nodes[0].bbox_px,
            editable=True,
            native_handle=nodes[0].native_handle,
        )
        ok_fill, msg_fill = drv.act_background(scene_node, Command(verb="fill", target_id="e_cdp0", text="skygravity"))
        self.assertTrue(ok_fill, msg_fill)
        self.assertEqual(msg_fill, "cdp_fill")

        ok_scroll, msg_scroll = drv.act_background(scene_node, Command(verb="scroll", dx=0, dy=-4))
        self.assertTrue(ok_scroll, msg_scroll)
        self.assertIn("cdp scroll", msg_scroll)

    def test_native_overlay_backend_detection_and_render_lifecycle(self) -> None:
        # Win32 layered click-through flags invariant
        for flag in (WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_TOPMOST, WS_EX_NOACTIVATE):
            self.assertTrue(bool(WIN32_OVERLAY_EX_STYLE & flag))

        # Linux Wayland detection picks gtk4_layer_shell when available
        with mock.patch.object(overlay_mod, "_has_gtk4_layer_shell", return_value=True):
            info_linux = detect_overlay_backend("linux", env={"WAYLAND_DISPLAY": "wayland-0"})
            self.assertEqual(info_linux["backend"], "gtk4_layer_shell")
            self.assertTrue(info_linux["click_through"])
            self.assertTrue(info_linux["available"])

        # macOS detection picks appkit_nspanel when AppKit is installed
        with mock.patch("importlib.util.find_spec", side_effect=lambda name: object() if name == "AppKit" else None):
            info_mac = detect_overlay_backend("macos")
            self.assertEqual(info_mac["backend"], "appkit_nspanel")
            self.assertTrue(info_mac["click_through"])

        # Windows detection reports win32_layered click-through
        info_win = detect_overlay_backend("windows")
        self.assertEqual(info_win["backend"], "win32_layered")
        self.assertTrue(info_win["click_through"])

        # Custom OverlayBackend receives render/clear/close calls
        rendered_batches: list[list[OverlayAnnotation]] = []
        closed = []

        class RecordingBackend:
            backend_name = "test_native"
            click_through = True

            def render(self, annotations):
                rendered_batches.append(list(annotations))

            def close(self):
                closed.append(True)

        hud = OverlayHUD(backend=RecordingBackend())
        self.assertEqual(hud.backend_name, "test_native")
        self.assertTrue(hud.click_through)
        hud.apply_draw_command(Command(verb="circle", x=100, y=200, radius=24, text="Click"))
        self.assertEqual(len(rendered_batches[-1]), 1)
        hud.clear()
        self.assertEqual(rendered_batches[-1], [])
        hud.close()
        self.assertEqual(closed, [True])

    async def test_background_mode_keyboard_fallback_and_actionable_hints(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 0.8) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            if args == ["hyprctl", "-j", "monitors"]:
                return subprocess.CompletedProcess(args, 0, stdout='[{"width":1440,"height":900,"scale":1.0,"focused":true}]', stderr="")
            if args == ["hyprctl", "-j", "activewindow"]:
                return subprocess.CompletedProcess(args, 0, stdout='{"address":"0x1","class":"google-chrome","title":"X","pid":123,"at":[720,0],"size":[720,900],"workspace":{"id":1}}', stderr="")
            if args == ["hyprctl", "-j", "clients"]:
                return subprocess.CompletedProcess(args, 0, stdout='[{"address":"0x1","class":"google-chrome","title":"X","pid":123,"at":[720,0],"size":[720,900],"mapped":true,"hidden":false,"workspace":{"id":1}}]', stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = LinuxOmarchyDriver(
            env={"HYPRLAND_INSTANCE_SIGNATURE": "sig1"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"hyprctl", "wtype"} else None,
        )

        # Default config: background_keyboard_fallback=True -> press & scroll work cursorlessly in background mode
        with mock.patch.object(linux_mod, "Atspi", None):
            orch = SkyGravityOrchestrator(driver=drv)
            obs, _ = await orch.observe(include_frame=False)
            out_press = await orch.execute_lines(["press pagedown"], scene_revision=obs.scene_revision, mode=ActionMode.BACKGROUND)
            self.assertTrue(out_press[0].ok, out_press[0].detail)
            self.assertEqual(out_press[0].tier_used, "tier2_bg_kbd")
            self.assertIn(["wtype", "-k", "Page_Down"], recorded)

            out_scroll = await orch.execute_lines(["scroll 0 -6"], scene_revision=obs.scene_revision, mode=ActionMode.BACKGROUND)
            self.assertTrue(out_scroll[0].ok, out_scroll[0].detail)
            self.assertEqual(out_scroll[0].tier_used, "tier2_bg_kbd")

            # Non-keyboard pointer click on non-AX node must still refuse & provide actionable hint
            win_id = obs.nodes[0]["id"]
            out_click = await orch.execute_lines([f"click #{win_id}"], scene_revision=obs.scene_revision, mode=ActionMode.BACKGROUND)
            self.assertFalse(out_click[0].ok)
            self.assertIn("hint:", out_click[0].detail)

            # With background_keyboard_fallback=False, press stays blocked with hint
            cfg_strict = load_config(env={"SKYGRAVITY_BG_KEYBOARD_FALLBACK": "false"})
            self.assertFalse(cfg_strict.background_keyboard_fallback)
            orch_strict = SkyGravityOrchestrator(config=cfg_strict, driver=drv)
            obs2, _ = await orch_strict.observe(include_frame=False)
            out_strict = await orch_strict.execute_lines(["press pagedown"], scene_revision=obs2.scene_revision, mode=ActionMode.BACKGROUND)
            self.assertFalse(out_strict[0].ok)
            self.assertIn("hint:", out_strict[0].detail)


if __name__ == "__main__":
    unittest.main()

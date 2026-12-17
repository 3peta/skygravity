"""Regression tests for Linux (X11/Wayland/Hyprland) and macOS driver & packaging fixes."""

from __future__ import annotations

import io
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from skygravity.core.contracts import BBoxPx, Command
from skygravity.drivers import linux_omarchy as linux_mod
from skygravity.drivers import macos as macos_mod
from skygravity.drivers.linux_omarchy import LinuxOmarchyDriver
from skygravity.drivers.macos import MacOSDriver, _MAC_KEYCODES


def _make_jpeg_bytes(w: int = 800, h: int = 600, color: tuple[int, int, int] = (80, 140, 210)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class LinuxDriverRegressionTests(unittest.TestCase):
    def test_x11_keysym_normalization_hold_and_stderr_rejection(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 0.8) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            if args == ["xdotool", "key", "bogus_key"]:
                return subprocess.CompletedProcess(
                    args, 0, stdout="", stderr="(symbol) No such key name 'bogus_key'. Ignoring it."
                )
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = LinuxOmarchyDriver(
            env={"DISPLAY": ":99"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name == "xdotool" else None,
        )

        for raw_keys, expected in [
            (("enter",), "Return"),
            (("esc",), "Escape"),
            (("tab",), "Tab"),
            (("backspace",), "BackSpace"),
            (("ctrl", "l"), "ctrl+l"),
            (("super", "r"), "super+r"),
            (("f5",), "F5"),
        ]:
            ok, msg = drv.act_drive(Command(verb="press", keys=raw_keys))
            self.assertTrue(ok, msg)
            self.assertEqual(recorded[-1], ["xdotool", "key", expected])

        # hold=True uses xdotool keydown and release_all_inputs releases held keys
        ok, _ = drv.act_drive(Command(verb="press", keys=("ctrl", "shift"), meta={"hold": True}))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["xdotool", "keydown", "ctrl+shift"])
        drv.release_all_inputs()
        self.assertEqual(recorded[-1][:2], ["xdotool", "keyup"])
        self.assertIn("ctrl", recorded[-1])

        # xdotool stderr "No such key name" must fail even when returncode == 0
        ok, msg = drv.act_drive(Command(verb="press", keys=("bogus_key",)))
        self.assertFalse(ok)
        self.assertIn("No such key name", msg)

    def test_wayland_wtype_modifier_normalization_and_cursor_move(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 0.8) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = LinuxOmarchyDriver(
            env={"WAYLAND_DISPLAY": "wayland-0"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"wtype", "ydotool", "xdg-open"} else None,
        )
        self.assertEqual(drv.backend, "wayland")

        ok, _ = drv.act_drive(Command(verb="press", keys=("super", "enter")))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["wtype", "-M", "logo", "-k", "Return", "-m", "logo"])

        ok, _ = drv.act_drive(Command(verb="click", x=320, y=240))
        self.assertTrue(ok)
        self.assertIn(["ydotool", "mousemove", "--absolute", "-x", "320", "-y", "240"], recorded)
        self.assertIn(["ydotool", "click", "0xC0"], recorded)

        # Typing text starting with '-' uses '--' separator so CLI flags are never injected
        ok, _ = drv.act_drive(Command(verb="type", text="--version"))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["wtype", "--", "--version"])

    def test_linux_open_app_across_x11_wayland_and_hyprland(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 1.5) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv_x11 = LinuxOmarchyDriver(
            env={"DISPLAY": ":99"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"xdg-open", "firefox"} else None,
        )
        ok, _ = drv_x11.act_drive(Command(verb="open_app", text="https://maps.google.com/?q=tokyo&z=15"))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["xdg-open", "https://maps.google.com/?q=tokyo&z=15"])

        ok, _ = drv_x11.act_drive(Command(verb="open_app", text="firefox"))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["firefox"])

        ok, msg = drv_x11.act_drive(Command(verb="open_app", text="nonexistent-bin-xyz"))
        self.assertFalse(ok)
        self.assertIn("not found", msg)

        # Hyprland uses xdg-open directly for URLs to preserve '&' query params, and hyprctl exec for apps
        drv_hypr = LinuxOmarchyDriver(
            env={"HYPRLAND_INSTANCE_SIGNATURE": "sig1"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"xdg-open"} else None,
        )
        ok, _ = drv_hypr.act_drive(Command(verb="open_app", text="https://example.com/?a=1&b=2"))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["xdg-open", "https://example.com/?a=1&b=2"])

        ok, _ = drv_hypr.act_drive(Command(verb="open_app", text="obsidian"))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["hyprctl", "dispatch", "exec", "obsidian"])

    def test_x11_active_window_bbox_and_exclude_apps_masking(self) -> None:
        def fake_runner(args: list[str], timeout: float = 0.8) -> subprocess.CompletedProcess[str]:
            if args == ["xdotool", "getactivewindow"]:
                return subprocess.CompletedProcess(args, 0, stdout="101\n", stderr="")
            if args == ["xdotool", "getwindowname", "101"]:
                return subprocess.CompletedProcess(args, 0, stdout="Notes - Chromium\n", stderr="")
            if args == ["xdotool", "getwindowpid", "101"]:
                return subprocess.CompletedProcess(args, 0, stdout="4242\n", stderr="")
            if args == ["xdotool", "getwindowgeometry", "--shell", "101"]:
                return subprocess.CompletedProcess(args, 0, stdout="X=10\nY=20\nWIDTH=1000\nHEIGHT=700\n", stderr="")
            if args[:4] == ["xdotool", "search", "--onlyvisible", "--name"] and "1Password" in args[4]:
                return subprocess.CompletedProcess(args, 0, stdout="202\n", stderr="")
            if args == ["xdotool", "getwindowgeometry", "--shell", "202"]:
                return subprocess.CompletedProcess(args, 0, stdout="X=50\nY=60\nWIDTH=200\nHEIGHT=150\n", stderr="")
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="")

        drv = LinuxOmarchyDriver(
            env={"DISPLAY": ":99"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name == "xdotool" else None,
        )
        win = drv.get_active_window()
        self.assertEqual(win["bbox"], BBoxPx(10, 20, 1000, 700))

        # Without AT-SPI2, read_ax_tree still yields active X11 window landmark
        with mock.patch.object(linux_mod, "Atspi", None):
            nodes = drv.read_ax_tree()
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].bbox_px, BBoxPx(10, 20, 1000, 700))

        rects = drv._get_excluded_rects(["1Password"])
        self.assertEqual(rects, [BBoxPx(50, 60, 200, 150)])

        # Bare X11/Xvfb without an EWMH WM: getactivewindow fails, falls back to getwindowfocus
        def bare_x11_runner(args: list[str], timeout: float = 0.8) -> subprocess.CompletedProcess[str]:
            if args == ["xdotool", "getactivewindow"]:
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="no _NET_ACTIVE_WINDOW")
            if args == ["xdotool", "getwindowfocus"]:
                return subprocess.CompletedProcess(args, 0, stdout="101\n", stderr="")
            return fake_runner(args, timeout=timeout)

        drv_bare = LinuxOmarchyDriver(
            env={"DISPLAY": ":99"},
            subprocess_runner=bare_x11_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name == "xdotool" else None,
        )
        bare_win = drv_bare.get_active_window()
        self.assertEqual(bare_win["window_title"], "Notes - Chromium")
        self.assertEqual(bare_win["bbox"], BBoxPx(10, 20, 1000, 700))

    def test_hyprland_fractional_scaling_grim_resize_and_omarchy_lua_cursor_move(self) -> None:
        import json

        monitors_json = json.dumps(
            [{"id": 0, "name": "eDP-1", "width": 2304, "height": 1440, "scale": 1.333333, "focused": True}]
        )
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 0.8, text: bool = True) -> subprocess.CompletedProcess[object]:
            recorded.append(list(args))
            if args[:3] == ["hyprctl", "-j", "monitors"]:
                return subprocess.CompletedProcess(args, 0, stdout=monitors_json, stderr="")
            if args[0] == "grim":
                # Simulate physical 2304x1440 screenshot on scale=1.333 display
                img = Image.new("RGB", (2304, 1440), (40, 80, 120))
                buf = io.BytesIO()
                img.save(buf, format="JPEG")
                return subprocess.CompletedProcess(args, 0, stdout=buf.getvalue(), stderr=b"")
            if args == ["hyprctl", "dispatch", "movecursor", "1438", "839"]:
                # Omarchy Hyprland Lua rejects legacy movecursor with exit code 7
                return subprocess.CompletedProcess(args, 7, stdout="", stderr="unknown dispatcher")
            if args == ["hyprctl", "dispatch", "hl.dsp.cursor.move({1438, 839})"]:
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if args[0] == "ydotool":
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = LinuxOmarchyDriver(
            env={"HYPRLAND_INSTANCE_SIGNATURE": "omarchy-1", "WAYLAND_DISPLAY": "wayland-1"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"grim", "ydotool", "hyprctl"} else None,
        )
        # Logical screen size is 1728x1080
        self.assertEqual(drv.get_screen_size(), (1728, 1080))

        # Full-screen grim capture (2304x1440 physical) is normalized to logical (1728, 1080)
        frame = drv.capture_frame()
        self.assertEqual((frame.width, frame.height), (1728, 1080))

        # Click moves cursor via Omarchy Lua table syntax hl.dsp.cursor.move({1438, 839}) + ydotool click
        ok, _ = drv.act_drive(Command(verb="click", x=1438, y=839))
        self.assertTrue(ok)
        self.assertIn(["hyprctl", "dispatch", "hl.dsp.cursor.move({1438, 839})"], recorded)
        self.assertTrue(drv._hypr_lua_dispatch)


class MacOSDriverRegressionTests(unittest.TestCase):
    def test_macos_keycodes_complete_and_modifier_flags_applied(self) -> None:
        # All lowercase ASCII letters and digits must be mapped
        for ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            self.assertIn(ch, _MAC_KEYCODES, f"Missing macOS keycode for {ch!r}")
        for fn in [f"f{i}" for i in range(1, 13)] + ["home", "end", "pageup", "pagedown", "enter", "esc", "tab"]:
            self.assertIn(fn, _MAC_KEYCODES, f"Missing macOS keycode for {fn!r}")

        posted: list[dict[str, object]] = []

        class FakeQuartz:
            kCGEventSourceStateHIDSystemState = 1
            kCGEventSourceUserData = 42
            kCGHIDEventTap = 0
            kCGEventFlagMaskCommand = 0x100000
            kCGEventFlagMaskShift = 0x20000
            kCGEventFlagMaskAlternate = 0x80000
            kCGEventFlagMaskControl = 0x40000

            @staticmethod
            def CGEventSourceCreate(state: int) -> dict[str, int]:
                return {"state": state}

            @staticmethod
            def CGEventSourceSetUserData(src: dict[str, int], tag: int) -> None:
                src["tag"] = tag

            @staticmethod
            def CGEventCreateKeyboardEvent(src: object, code: int, down: bool) -> dict[str, object]:
                return {"code": code, "down": down, "flags": 0}

            @staticmethod
            def CGEventSetFlags(ev: dict[str, object], flags: int) -> None:
                ev["flags"] = flags

            @staticmethod
            def CGEventSetIntegerValueField(ev: dict[str, object], field: int, val: int) -> None:
                ev["user_data"] = val

            @staticmethod
            def CGEventPost(tap: int, ev: dict[str, object]) -> None:
                posted.append(dict(ev))

        drv = MacOSDriver()
        with mock.patch.object(macos_mod, "Quartz", FakeQuartz):
            ok, _ = drv.act_drive(Command(verb="press", keys=("cmd", "shift", "l")))
            self.assertTrue(ok)
            expected_flags = FakeQuartz.kCGEventFlagMaskCommand | FakeQuartz.kCGEventFlagMaskShift
            self.assertEqual(len(posted), 6)  # 3 down + 3 up
            # Verify 'l' (0x25) event carries Command|Shift flags
            l_events = [e for e in posted if e["code"] == _MAC_KEYCODES["l"]]
            self.assertEqual(len(l_events), 2)
            for ev in l_events:
                self.assertEqual(ev["flags"], expected_flags)

            # Unknown key must be rejected instead of silently dropped
            ok_bad, msg_bad = drv.act_drive(Command(verb="press", keys=("cmd", "not_a_real_key")))
            self.assertFalse(ok_bad)
            self.assertIn("Unknown macOS keys", msg_bad)

    def test_macos_open_app_urls_vs_apps(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = MacOSDriver(subprocess_runner=fake_runner)
        ok, _ = drv.act_drive(Command(verb="open_app", text="https://example.com/maps?q=1&z=2"))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["open", "https://example.com/maps?q=1&z=2"])

        ok, _ = drv.act_drive(Command(verb="open_app", text="Google Chrome"))
        self.assertTrue(ok)
        self.assertEqual(recorded[-1], ["open", "-a", "Google Chrome"])

    def test_macos_get_active_window_avoids_osascript_when_pyobjc_available(self) -> None:
        called_osascript = False

        def fake_runner(args: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
            nonlocal called_osascript
            called_osascript = True
            return subprocess.CompletedProcess(args, 0, stdout="ShouldNotBeCalled", stderr="")

        fake_app = SimpleNamespace(localizedName=lambda: "Google Chrome", processIdentifier=lambda: 777)
        fake_workspace = SimpleNamespace(frontmostApplication=lambda: fake_app)
        fake_appkit = SimpleNamespace(NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: fake_workspace))

        class FakeAppServices:
            @staticmethod
            def AXUIElementCreateApplication(pid: int) -> str:
                return f"app:{pid}"

            @staticmethod
            def AXUIElementCopyAttributeValue(el: str, attr: str, _unused: object) -> tuple[int, object]:
                if el == "app:777" and attr == "AXFocusedWindow":
                    return (0, "win:1")
                if el == "win:1" and attr == "AXTitle":
                    return (0, "Google Maps")
                return (1, None)

        drv = MacOSDriver(subprocess_runner=fake_runner)
        with mock.patch.object(macos_mod, "AppKit", fake_appkit), mock.patch.object(
            macos_mod, "ApplicationServices", FakeAppServices
        ):
            info = drv.get_active_window()

        self.assertFalse(called_osascript)
        self.assertEqual(info["app_name"], "Google Chrome")
        self.assertEqual(info["window_title"], "Google Maps")
        self.assertEqual(info["pid"], 777)

    def test_macos_screencapture_retina_2x_region_not_double_cropped(self) -> None:
        def fake_runner(args: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
            out_path = Path(args[-1])
            # Retina 2x capture of region (400, 300, 200, 150) returns a 400x300 already-cropped image
            img = Image.new("RGB", (400, 300), (15, 220, 45))
            buf = io.BytesIO()
            img.save(buf, format="JPEG")
            out_path.write_bytes(buf.getvalue())
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = MacOSDriver(subprocess_runner=fake_runner)
        frame = drv.capture_frame(region=BBoxPx(400, 300, 200, 150))
        self.assertEqual((frame.width, frame.height), (200, 150))
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
            r, g, b = im.getpixel((100, 75))
            # If double-cropped at (400, 300), image would have been black padding; green proves intact pixels
            self.assertGreater(g, 180)
            self.assertLess(r, 60)

    def test_macos_custom_runner_isolates_from_pyobjc_and_quartz_retina_2x_resizes(self) -> None:
        import json

        # 1. When subprocess_runner is injected, read_ax_tree and capture_frame MUST use it instead of live PyObjC/Quartz
        jxa_payload = json.dumps(
            {
                "app": "MockApp",
                "window": "MockWin",
                "pid": 123,
                "elements": [
                    {"role": "AXButton", "name": "Mock OK", "position": [10, 10], "size": [80, 28], "enabled": True},
                ],
            }
        )

        def fake_runner(args: list[str], timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
            if args and args[0] == "screencapture":
                out_path = Path(args[-1])
                img = Image.new("RGB", (320, 240), (10, 20, 30))
                buf = io.BytesIO()
                img.save(buf, format="JPEG")
                out_path.write_bytes(buf.getvalue())
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=jxa_payload, stderr="")

        pyobjc_called = False

        class _ExplodingQuartz:
            kCGWindowListOptionOnScreenOnly = 1
            kCGNullWindowID = 0
            kCGWindowImageDefault = 0

            @staticmethod
            def CGRectMake(x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
                return (x, y, w, h)

            @staticmethod
            def CGWindowListCreateImage(*_args: object) -> object:
                nonlocal pyobjc_called
                pyobjc_called = True
                return object()

            @staticmethod
            def CGWindowListCopyWindowInfo(*_args: object) -> list[object]:
                nonlocal pyobjc_called
                pyobjc_called = True
                return []

        drv = MacOSDriver(subprocess_runner=fake_runner)
        with mock.patch.object(macos_mod, "Quartz", _ExplodingQuartz), \
             mock.patch.object(macos_mod, "AppKit", object()), \
             mock.patch.object(macos_mod, "ApplicationServices", object()), \
             mock.patch.object(drv, "_read_ax_tree_pyobjc", side_effect=AssertionError("Must not call PyObjC AX")):
            nodes = drv.read_ax_tree()
            frame = drv.capture_frame(region=BBoxPx(0, 0, 320, 240), exclude_apps=("SecretApp",))

        self.assertFalse(pyobjc_called)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].label, "Mock OK")
        self.assertEqual((frame.width, frame.height), (320, 240))

        # 2. Native _capture_via_quartz on Retina 2x (640x480 physical for 320x240 logical region) resizes to (320, 240)
        raw_bgra = bytes([45, 220, 15, 255] * (640 * 480))

        class _RetinaQuartz:
            kCGWindowListOptionOnScreenOnly = 1
            kCGNullWindowID = 0
            kCGWindowImageDefault = 0
            CGRectInfinite = (0, 0, 0, 0)

            @staticmethod
            def CGRectMake(x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
                return (x, y, w, h)

            @staticmethod
            def CGWindowListCreateImage(*_args: object) -> object:
                return object()

            @staticmethod
            def CGImageGetWidth(_img: object) -> int:
                return 640

            @staticmethod
            def CGImageGetHeight(_img: object) -> int:
                return 480

            @staticmethod
            def CGImageGetBytesPerRow(_img: object) -> int:
                return 640 * 4

            @staticmethod
            def CGImageGetDataProvider(_img: object) -> object:
                return object()

            @staticmethod
            def CGDataProviderCopyData(_prov: object) -> bytes:
                return raw_bgra

        native_drv = MacOSDriver()
        with mock.patch.object(macos_mod, "Quartz", _RetinaQuartz):
            img = native_drv._capture_via_quartz(region=BBoxPx(10, 20, 320, 240), exclude_apps=())
        self.assertIsNotNone(img)
        assert img is not None
        self.assertEqual(img.size, (320, 240))

    def test_macos_drive_fill_and_focus(self) -> None:
        events: list[tuple[str, object]] = []

        drv = MacOSDriver()
        with mock.patch.object(drv, "_post_mouse_event", side_effect=lambda *a, **kw: events.append(("mouse", (a, kw)))), \
             mock.patch.object(drv, "_post_key_chord", side_effect=lambda keys, hold=False: (events.append(("chord", keys)), (True, "ok"))[1]), \
             mock.patch.object(drv, "_post_unicode_text", side_effect=lambda txt: (events.append(("type", txt)), (True, "ok"))[1]):
            ok_focus, _ = drv.act_drive(Command(verb="focus", meta={"bbox_px": BBoxPx(100, 200, 80, 30)}))
            self.assertTrue(ok_focus)
            self.assertEqual(events[0][0], "mouse")
            self.assertEqual(events[1][0], "mouse")

            events.clear()
            ok_fill, msg = drv.act_drive(Command(verb="fill", text="Hello Sky", meta={"bbox_px": BBoxPx(10, 20, 100, 30)}))
            self.assertTrue(ok_fill, msg)
            self.assertEqual([e[0] for e in events], ["mouse", "mouse", "chord", "type"])
            self.assertEqual(events[2][1], ("cmd", "a"))
            self.assertEqual(events[3][1], "Hello Sky")

            # Empty text clears selection with Backspace
            events.clear()
            ok_clr, msg_clr = drv.act_drive(Command(verb="fill", text=""))
            self.assertTrue(ok_clr, msg_clr)
            self.assertEqual(events, [("chord", ("cmd", "a")), ("chord", ("backspace",))])

    def test_linux_drive_fill_and_focus_x11(self) -> None:
        recorded: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 1.5) -> subprocess.CompletedProcess[str]:
            recorded.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        drv = LinuxOmarchyDriver(
            env={"DISPLAY": ":99"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name == "xdotool" else None,
        )
        ok_focus, _ = drv.act_drive(Command(verb="focus", x=250, y=120))
        self.assertTrue(ok_focus)
        self.assertEqual(recorded, [["xdotool", "mousemove", "250", "120"], ["xdotool", "click", "1"]])

        recorded.clear()
        ok_fill, msg = drv.act_drive(Command(verb="fill", text="Cell Value", meta={"bbox_px": BBoxPx(100, 50, 200, 30)}))
        self.assertTrue(ok_fill, msg)
        self.assertEqual(
            recorded,
            [
                ["xdotool", "mousemove", "200", "65"],
                ["xdotool", "click", "1"],
                ["xdotool", "key", "ctrl+a"],
                ["xdotool", "type", "--clearmodifiers", "--", "Cell Value"],
            ],
        )

        recorded.clear()
        ok_clr, _ = drv.act_drive(Command(verb="fill", text=""))
        self.assertTrue(ok_clr)
        self.assertEqual(recorded, [["xdotool", "key", "ctrl+a"], ["xdotool", "key", "BackSpace"]])


class PackagingSanityTests(unittest.TestCase):
    def test_packaging_scripts_and_omarchy_lua_fixed(self) -> None:
        root = Path(__file__).resolve().parents[1]
        macos_sh = (root / "packaging" / "macos" / "install-macos.sh").read_text(encoding="utf-8")
        self.assertIn('.[macos]', macos_sh)
        self.assertIn('.[live]', macos_sh)
        self.assertNotIn('.[live,macos]', macos_sh)

        linux_sh = (root / "packaging" / "linux" / "install-linux.sh").read_text(encoding="utf-8")
        self.assertIn("--system-site-packages", linux_sh)

        omarchy_lua = (root / "packaging" / "omarchy" / "skygravity.lua").read_text(encoding="utf-8")
        self.assertNotIn('"skygravity stop"', omarchy_lua)


if __name__ == "__main__":
    unittest.main()

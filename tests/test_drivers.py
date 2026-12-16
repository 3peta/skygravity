"""Comprehensive unit tests for skygravity.drivers across Mock, macOS, Windows, Linux/Omarchy, and OverlayHUD."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import unittest
from pathlib import Path

from PIL import Image

from skygravity.core.contracts import BBoxPx, Command, OSDriver, SceneNode
from skygravity.drivers import (
    DoubleEscDetector,
    LinuxOmarchyDriver,
    MacOSDriver,
    MockOSDriver,
    OverlayAnnotation,
    OverlayHUD,
    PhysicalTakeoverDetector,
    WindowsDriver,
    create_os_driver,
)
from skygravity.drivers.windows import INPUT_MOUSE, SKY_EXTRA_INFO


def _make_jpeg_bytes(w: int = 800, h: int = 600, color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    img = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class DriverProtocolAndFactoryTests(unittest.TestCase):
    def test_all_drivers_implement_osdriver_protocol_and_import_cleanly(self) -> None:
        drivers = [
            create_os_driver("mock"),
            create_os_driver("macos"),
            create_os_driver("windows"),
            create_os_driver("linux", env={"HYPRLAND_INSTANCE_SIGNATURE": "sig1"}),
        ]
        for drv in drivers:
            self.assertIsInstance(drv, OSDriver)
        self.assertEqual([d.platform_name for d in drivers], ["mock", "macos", "windows", "linux"])


class SafetyDetectorsTests(unittest.TestCase):
    def test_double_esc_detector_within_and_outside_window(self) -> None:
        det = DoubleEscDetector(window_s=1.0)
        self.assertFalse(det.record_esc(now=10.0))
        self.assertTrue(det.record_esc(now=10.6))  # < 1.0s

        # Reset after trigger; presses > 1.0s apart must NOT trigger
        self.assertFalse(det.record_esc(now=20.0))
        self.assertFalse(det.record_esc(now=21.25))  # > 1.0s
        self.assertTrue(det.record_esc(now=21.8))  # within 1.0s of 21.25

    def test_physical_takeover_detector_deadband_and_non_synthetic_key(self) -> None:
        det = PhysicalTakeoverDetector(deadband_px=14.0)
        det.record_synthetic_cursor(500, 500)
        self.assertFalse(det.check(505, 505))  # distance ~7.07 <= 14.0
        self.assertTrue(det.check(520, 500))  # distance 20.0 > 14.0

        det.record_synthetic_cursor(520, 500)
        self.assertFalse(det.check(520, 500))
        det.record_non_synthetic_key()
        self.assertTrue(det.check(520, 500))
        self.assertFalse(det.check(520, 500))


class MockOSDriverTests(unittest.TestCase):
    def test_full_workflow_ax_cursorless_bg_canvas_diff_and_safety(self) -> None:
        drv = MockOSDriver()
        self.assertEqual(drv.get_screen_size(), (1920, 1080))
        win = drv.get_active_window()
        self.assertEqual(win["app_name"], "NotesCMS")

        # 1. Read AX tree & exclude_apps privacy check
        ax_nodes = drv.read_ax_tree()
        labels = [n.label for n in ax_nodes]
        self.assertIn("検索 (Search)", labels)
        self.assertIn("タイトル", labels)
        self.assertIn("本文", labels)
        self.assertIn("下書き保存", labels)
        self.assertIn("公開 (Publish)", labels)
        self.assertEqual(drv.read_ax_tree(exclude_apps=["notescms"]), [])

        # 2. Cursorless background fill & click must not move cursor
        start_cursor = drv.cursor_pos
        title_raw = next(n for n in ax_nodes if n.label == "タイトル")
        title_scene = SceneNode(
            id="e_title",
            role=title_raw.role,
            label=title_raw.label,
            norm_box=title_raw.bbox_px.to_norm1000(1920, 1080),
            bbox_px=title_raw.bbox_px,
            editable=True,
            native_handle=title_raw.native_handle,
        )
        ok, _ = drv.act_background(title_scene, Command(verb="fill", target_id="e_title", text="Gemini Live Demo"))
        self.assertTrue(ok)
        self.assertEqual(drv.cursor_pos, start_cursor)

        updated_nodes = drv.read_ax_tree()
        self.assertEqual(next(n for n in updated_nodes if n.label == "タイトル").value, "Gemini Live Demo")

        # 3. Click Publish opens modal without moving cursor
        pub_raw = next(n for n in updated_nodes if n.label == "公開 (Publish)")
        pub_scene = SceneNode(
            id="e_pub",
            role=pub_raw.role,
            label=pub_raw.label,
            norm_box=pub_raw.bbox_px.to_norm1000(1920, 1080),
            bbox_px=pub_raw.bbox_px,
            native_handle=pub_raw.native_handle,
        )
        ok, _ = drv.act_background(pub_scene, Command(verb="click", target_id="e_pub"))
        self.assertTrue(ok)
        self.assertTrue(drv.modal_open)
        self.assertEqual(drv.cursor_pos, start_cursor)
        modal_labels = [n.label for n in drv.read_ax_tree()]
        self.assertIn("公開を確定", modal_labels)

        # 4. Capture JPEG frame + canvas-only pixel diff + exclude_apps blackout
        frame_before = drv.capture_frame()
        self.assertTrue(frame_before.jpeg_bytes.startswith(b"\xff\xd8"))
        drv.draw_on_canvas()
        frame_after = drv.capture_frame()
        self.assertNotEqual(frame_before.dhash, frame_after.dhash)

        masked_frame = drv.capture_frame(region=BBoxPx(100, 100, 200, 150), exclude_apps=["NotesCMS"])
        self.assertEqual((masked_frame.width, masked_frame.height), (200, 150))
        with Image.open(io.BytesIO(masked_frame.jpeg_bytes)) as im:
            self.assertEqual(im.getpixel((50, 50)), (0, 0, 0))

        # 5. Drive mode held-key tracking & release_all_inputs
        drv.act_drive(Command(verb="press", keys=("ctrl", "shift"), meta={"hold": True}))
        self.assertEqual(drv.held_keys, {"ctrl", "shift"})
        drv.release_all_inputs()
        self.assertEqual(drv.held_keys, set())

        # 6. Physical takeover & double-Esc kill switch
        drv.act_drive(Command(verb="move", x=500, y=500))
        self.assertEqual(drv.cursor_pos, (500, 500))
        drv.trigger_human_mouse_move(6, 0)
        self.assertFalse(drv.poll_physical_takeover())
        drv.trigger_human_mouse_move(25, 0)
        self.assertTrue(drv.poll_physical_takeover())

        self.assertFalse(drv.trigger_esc_press(now=1.0))
        self.assertFalse(drv.poll_kill_switch())
        self.assertTrue(drv.trigger_esc_press(now=1.4))
        self.assertTrue(drv.poll_kill_switch())
        self.assertFalse(drv.poll_kill_switch())


class MacOSDriverTests(unittest.TestCase):
    def test_jxa_ax_parser_and_exclude_app_filtering(self) -> None:
        jxa_payload = json.dumps(
            {
                "app": "Notes",
                "window": "Drafts",
                "pid": 888,
                "elements": [
                    {
                        "role": "AXTextField",
                        "name": "Tit\u200ble",
                        "value": "Hello",
                        "position": [120, 80],
                        "size": [400, 32],
                        "enabled": True,
                        "focused": True,
                    },
                    {
                        "role": "AXButton",
                        "title": "Publish",
                        "position": [540, 80],
                        "size": [110, 32],
                        "enabled": True,
                        "focused": False,
                    },
                ],
            }
        )

        calls: list[list[str]] = []

        def fake_runner(args: list[str], timeout: float = 0.4) -> subprocess.CompletedProcess[str]:
            calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, stdout=jxa_payload, stderr="")

        drv = MacOSDriver(subprocess_runner=fake_runner, jxa_timeout_s=0.4)
        nodes = drv.read_ax_tree(exclude_apps=["1Password", "Keychain"])
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0].role, "textbox")
        self.assertEqual(nodes[0].label, "Title")
        self.assertTrue(nodes[0].editable)
        self.assertEqual(nodes[1].role, "button")
        self.assertEqual(nodes[1].label, "Publish")
        self.assertIn("osascript", calls[0][0])

        # Excluded app returns empty
        pw_payload = json.dumps({"app": "1Password 8", "window": "Vault", "pid": 99, "elements": [{"role": "AXButton", "name": "Unlock", "position": [10, 10], "size": [80, 30]}]})
        self.assertEqual(MacOSDriver.parse_jxa_ax_json(pw_payload, exclude_apps=["1password"]), [])

    def test_macos_screencapture_and_background_jxa_actuation(self) -> None:
        def fake_runner(args: list[str], timeout: float = 0.4) -> subprocess.CompletedProcess[str]:
            if args[0] == "screencapture":
                out_path = Path(args[-1])
                out_path.write_bytes(_make_jpeg_bytes(320, 240, (20, 80, 140)))
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            if args[0] == "osascript":
                return subprocess.CompletedProcess(args, 0, stdout='{"ok": true, "detail": "ax_press"}', stderr="")
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="unknown")

        drv = MacOSDriver(subprocess_runner=fake_runner)
        frame = drv.capture_frame(region=BBoxPx(10, 20, 320, 240))
        self.assertEqual((frame.width, frame.height), (320, 240))
        self.assertTrue(frame.jpeg_bytes.startswith(b"\xff\xd8"))

        btn = SceneNode(
            id="e_pub",
            role="button",
            raw_role="AXButton",
            label="Publish",
            norm_box=(500, 500, 100, 40),
            bbox_px=BBoxPx(540, 80, 110, 32),
        )
        ok, detail = drv.act_background(btn, Command(verb="click", target_id="e_pub"))
        self.assertTrue(ok)
        self.assertEqual(detail, "ax_press")


class WindowsDriverTests(unittest.TestCase):
    def test_uia_json_parser_and_exclude_apps(self) -> None:
        uia_json = json.dumps(
            [
                {
                    "ControlType": "ControlType.Edit",
                    "Name": "Search",
                    "AutomationId": "searchBox",
                    "BoundingRectangle": {"X": 100, "Y": 50, "Width": 300, "Height": 36},
                    "IsEnabled": True,
                    "HasKeyboardFocus": True,
                    "Value": "sky",
                },
                {
                    "ControlType": "ControlType.Button",
                    "Name": "Save",
                    "AutomationId": "saveBtn",
                    "BoundingRectangle": {"Left": 420, "Top": 50, "Right": 520, "Bottom": 86},
                    "IsEnabled": True,
                    "HasKeyboardFocus": False,
                    "Value": "",
                },
            ]
        )

        def fake_ps(script: str, timeout: float = 1.5) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(["powershell"], 0, stdout=uia_json, stderr="")

        drv = WindowsDriver(ps_runner=fake_ps)
        nodes = drv.read_ax_tree(exclude_apps=["KeePass"])
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0].role, "textbox")
        self.assertEqual(nodes[0].automation_id, "searchBox")
        self.assertTrue(nodes[0].editable)
        self.assertEqual(nodes[1].role, "button")
        self.assertEqual(nodes[1].bbox_px, BBoxPx(420, 50, 100, 36))

        self.assertEqual(
            WindowsDriver.parse_uia_json(uia_json, app_name="1Password.exe", exclude_apps=["1password"]),
            [],
        )

    def test_windows_privacy_rect_masking_and_sky_extra_info_tag(self) -> None:
        base_img = Image.new("RGB", (800, 600), (200, 210, 220))

        def grabber(bbox: tuple[int, int, int, int] | None) -> Image.Image:
            return base_img.crop(bbox) if bbox else base_img.copy()

        def win_enum() -> list[dict[str, object]]:
            return [
                {"app_name": "notepad.exe", "window_title": "Notes", "bbox": BBoxPx(0, 0, 400, 600)},
                {"app_name": "1Password.exe", "window_title": "1Password", "bbox": BBoxPx(100, 100, 200, 200)},
            ]

        drv = WindowsDriver(image_grabber=grabber, window_enumerator=win_enum)
        # Full capture masks (100..300, 100..300)
        full_frame = drv.capture_frame(exclude_apps=["1Password"])
        with Image.open(io.BytesIO(full_frame.jpeg_bytes)) as im:
            self.assertEqual(im.getpixel((150, 150)), (0, 0, 0))
            self.assertNotEqual(im.getpixel((500, 500)), (0, 0, 0))

        # Cropped capture at (150, 150, 300, 300) masks overlapping part (0..150, 0..150)
        roi_frame = drv.capture_frame(region=BBoxPx(150, 150, 300, 300), exclude_apps=["1Password"])
        with Image.open(io.BytesIO(roi_frame.jpeg_bytes)) as im:
            self.assertEqual(im.getpixel((40, 40)), (0, 0, 0))
            self.assertNotEqual(im.getpixel((250, 250)), (0, 0, 0))

        # Verify SendInput struct tags SKY_EXTRA_INFO
        inp = drv._make_mouse_input(dx=10, dy=20, flags=0)
        self.assertEqual(inp.type, INPUT_MOUSE)
        self.assertEqual(inp.mi.dwExtraInfo, SKY_EXTRA_INFO)

    def test_windows_open_app_and_scoped_background_act(self) -> None:
        opened: list[str] = []
        captured_scripts: list[str] = []

        def fake_ps(script: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
            captured_scripts.append(script)
            return subprocess.CompletedProcess(["powershell"], 0, stdout='{"ok":true,"detail":"invoked"}', stderr="")

        drv = WindowsDriver(ps_runner=fake_ps, app_opener=opened.append)
        ok_calc, detail_calc = drv.act_drive(Command(verb="open_app", text="Calculator"))
        self.assertTrue(ok_calc, detail_calc)
        ok_url, detail_url = drv.act_drive(Command(verb="open_app", text="https://maps.google.com"))
        self.assertTrue(ok_url, detail_url)
        ok_empty, _ = drv.act_drive(Command(verb="open_app", text="   "))
        self.assertFalse(ok_empty)
        self.assertEqual(opened, ["calc.exe", "https://maps.google.com"])

        btn = SceneNode(
            id="e_ok",
            role="button",
            label="OK",
            norm_box=(100, 100, 80, 32),
            bbox_px=BBoxPx(100, 100, 80, 32),
            native_handle="okBtn",
        )
        ok_bg, detail_bg = drv.act_background(btn, Command(verb="click", target_id="e_ok"))
        self.assertTrue(ok_bg, detail_bg)
        self.assertIn("$scopeRoot.FindAll", captured_scripts[0])
        self.assertNotIn("RootElement", captured_scripts[0])
        diag = drv.uia_diagnostics()
        self.assertEqual(diag["last_op"], "act_background:invoke")
        self.assertEqual(diag["last_error"], "")

        # Verify act_drive supports `fill` (click + ctrl+a + unicode text) without touching live SendInput
        drv._user32 = None
        ok_fill, detail_fill = drv.act_drive(Command(verb="fill", x=300, y=200, text="Hello 淵野辺"))
        self.assertTrue(ok_fill, detail_fill)
        self.assertIn("Filled at (300, 200)", detail_fill)


class LinuxOmarchyDriverTests(unittest.TestCase):
    def test_hyprctl_json_parsing_grim_region_and_privacy_masking(self) -> None:
        monitors_json = json.dumps(
            [{"id": 0, "name": "eDP-1", "width": 2880, "height": 1800, "scale": 1.5, "focused": True}]
        )
        activewin_json = json.dumps(
            {
                "address": "0xabc1",
                "at": [20, 40],
                "size": [1000, 900],
                "class": "obsidian",
                "title": "Project Notes",
                "pid": 1234,
                "workspace": {"id": 1, "name": "1"},
            }
        )
        clients_json = json.dumps(
            [
                {
                    "address": "0xabc1",
                    "mapped": True,
                    "hidden": False,
                    "at": [20, 40],
                    "size": [1000, 900],
                    "workspace": {"id": 1, "name": "1"},
                    "class": "obsidian",
                    "title": "Project Notes",
                    "pid": 1234,
                },
                {
                    "address": "0xsec2",
                    "mapped": True,
                    "hidden": False,
                    "at": [150, 150],
                    "size": [300, 250],
                    "workspace": {"id": 1, "name": "1"},
                    "class": "1password",
                    "title": "1Password",
                    "pid": 5678,
                },
            ]
        )

        recorded_cmds: list[list[str]] = []

        def fake_runner(
            args: list[str],
            timeout: float = 0.8,
            text: bool = True,
        ) -> subprocess.CompletedProcess[object]:
            recorded_cmds.append(list(args))
            if args[:3] == ["hyprctl", "-j", "monitors"]:
                return subprocess.CompletedProcess(args, 0, stdout=monitors_json, stderr="")
            if args[:3] == ["hyprctl", "-j", "activewindow"]:
                return subprocess.CompletedProcess(args, 0, stdout=activewin_json, stderr="")
            if args[:3] == ["hyprctl", "-j", "clients"]:
                return subprocess.CompletedProcess(args, 0, stdout=clients_json, stderr="")
            if args[0] == "grim":
                return subprocess.CompletedProcess(args, 0, stdout=_make_jpeg_bytes(400, 300, (120, 180, 90)), stderr=b"")
            if args[:2] == ["hyprctl", "dispatch"]:
                return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")
            if args[0] == "wtype":
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="not mocked")

        drv = LinuxOmarchyDriver(
            env={"HYPRLAND_INSTANCE_SIGNATURE": "omarchy-1", "WAYLAND_DISPLAY": "wayland-1"},
            subprocess_runner=fake_runner,
            which_fn=lambda name: f"/usr/bin/{name}" if name in {"grim", "wtype", "ydotool"} else None,
        )
        self.assertEqual(drv.backend, "hyprland")
        self.assertEqual(drv.get_screen_size(), (1920, 1200))
        self.assertEqual(drv.get_active_window()["app_name"], "obsidian")

        # AX fallback returns non-excluded Hyprland client landmarks
        ax = drv.read_ax_tree(exclude_apps=["1Password"])
        self.assertEqual(len(ax), 1)
        self.assertEqual(ax[0].app_name, "obsidian")

        # Capture with region verifies `grim -t jpeg -g "100,120 400x300" -` and masks 1Password rect
        frame = drv.capture_frame(region=BBoxPx(100, 120, 400, 300), exclude_apps=["1Password"])
        grim_cmds = [c for c in recorded_cmds if c[0] == "grim"]
        self.assertEqual(grim_cmds[0], ["grim", "-t", "jpeg", "-g", "100,120 400x300", "-"])
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as im:
            # Excluded rect (150, 150, 300, 250) relative to region (100, 120) starts at (50, 30)
            self.assertEqual(im.getpixel((100, 100)), (0, 0, 0))
            self.assertNotEqual(im.getpixel((10, 10)), (0, 0, 0))

        # Drive mode tracks held keys and clears on release_all_inputs
        ok, _ = drv.act_drive(Command(verb="press", keys=("ctrl", "k"), meta={"hold": True}))
        self.assertTrue(ok)
        self.assertEqual(drv._held_keys, {"ctrl", "k"})
        drv.release_all_inputs()
        self.assertEqual(drv._held_keys, set())


class OverlayHUDTests(unittest.IsolatedAsyncioTestCase):
    def test_draw_commands_and_window_title(self) -> None:
        hud = OverlayHUD(enable_tk=False)
        self.assertEqual(hud.window_title, "SkyGravity Overlay")
        self.assertFalse(hud.allow_mcp_auto_confirm)
        self.assertFalse(OverlayHUD.allow_mcp_auto_confirm)

        box = BBoxPx(370, 750, 220, 52)
        ann_circle = hud.apply_draw_command(Command(verb="circle", radius=32, ttl_ms=2500), target_box=box, now=100.0)
        self.assertIsInstance(ann_circle, OverlayAnnotation)
        self.assertEqual(ann_circle.x, 480)
        self.assertEqual(ann_circle.y, 776)
        self.assertEqual(ann_circle.radius, 32)

        hud.apply_draw_command(Command(verb="step", step_num=2, text="Click Publish", ttl_ms=2500), target_box=box, now=100.5)
        self.assertEqual(len(hud.active_annotations(now=101.0)), 2)
        # Expired after TTL
        self.assertEqual(len(hud.active_annotations(now=104.0)), 0)

        hud.apply_draw_command(Command(verb="box"), target_box=box, now=105.0)
        self.assertEqual(len(hud.active_annotations(now=105.1)), 1)
        hud.apply_draw_command(Command(verb="clear"), now=105.2)
        self.assertEqual(hud.annotations, [])

    async def test_request_confirmation_fail_closed_invariants(self) -> None:
        hud = OverlayHUD(enable_tk=False)

        # 1. Headless (responder=None) MUST fail closed
        self.assertFalse(
            await hud.request_confirmation("cmd_1", "Publish post", "External side effect", responder=None)
        )

        # 2. Timeout MUST fail closed
        async def slow_responder() -> bool:
            await asyncio.sleep(0.2)
            return True

        self.assertFalse(
            await hud.request_confirmation(
                "cmd_2", "Delete note", "Irreversible", timeout_s=0.02, responder=slow_responder
            )
        )

        # 3. Responder exception MUST fail closed
        async def broken_responder() -> bool:
            raise RuntimeError("UI error")

        self.assertFalse(
            await hud.request_confirmation(
                "cmd_3", "Send email", "External", responder=broken_responder
            )
        )

        # 4. Explicit human confirmation callbacks succeed or reject cleanly
        async def approve() -> bool:
            return True

        async def reject() -> bool:
            return False

        self.assertTrue(await hud.request_confirmation("cmd_4", "Publish", "Review", responder=approve))
        self.assertFalse(await hud.request_confirmation("cmd_5", "Publish", "Review", responder=reject))

        # 5. Even if instance attribute is tampered with, fails closed
        hud.allow_mcp_auto_confirm = True  # type: ignore[misc]
        self.assertFalse(await hud.request_confirmation("cmd_6", "Publish", "Review", responder=approve))


if __name__ == "__main__":
    unittest.main()

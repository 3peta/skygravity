"""Unit tests for skygravity.perception."""

from __future__ import annotations

import asyncio
import io
import unittest

from PIL import Image, ImageDraw

from skygravity.core.contracts import (
    BBoxPx,
    Command,
    DecisionAnswer,
    Frame,
    RawAXNode,
    SceneNode,
)
from skygravity.perception import (
    CANONICAL_ROLES,
    FrameRingBuffer,
    PIDQueryLimiter,
    ResolvedTarget,
    SceneGraph,
    TargetResolver,
    canonicalize_role,
    classify_node_risk,
    compute_dhash,
    compute_diff_box,
    crop_frame,
    hamming_distance,
    make_stable_node_id,
)


def _make_jpeg_bytes(
    width: int = 320,
    height: int = 180,
    bg: tuple[int, int, int] = (20, 30, 40),
    rect: tuple[int, int, int, int] | None = None,
    rect_color: tuple[int, int, int] = (240, 220, 40),
    gradient: bool = False,
) -> bytes:
    img = Image.new("RGB", (width, height), color=bg)
    draw = ImageDraw.Draw(img)
    if gradient:
        for x in range(width):
            c = int((x / max(1, width - 1)) * 255)
            draw.line([(x, 0), (x, height - 1)], fill=(c, 255 - c, c // 2))
    if rect is not None:
        x0, y0, x1, y1 = rect
        draw.rectangle([x0, y0, x1, y1], fill=rect_color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class RoleAndRiskTests(unittest.TestCase):
    def test_canonicalize_role_cross_platform(self) -> None:
        cases = [
            # macOS
            ("AXButton", ("button", False)),
            ("AXTextField", ("textbox", True)),
            ("AXTextArea", ("textbox", True)),
            ("AXSearchField", ("searchbox", True)),
            ("AXCheckBox", ("checkbox", False)),
            ("AXComboBox", ("combobox", False)),
            ("AXLink", ("link", False)),
            ("AXMenuItem", ("menuitem", False)),
            ("AXTab", ("tab", False)),
            ("AXHeading", ("heading", False)),
            ("AXStaticText", ("static", False)),
            # Windows UIA
            ("ButtonControl", ("button", False)),
            ("EditControl", ("textbox", True)),
            ("DocumentControl", ("textbox", True)),
            ("ComboBoxControl", ("combobox", False)),
            ("CheckBoxControl", ("checkbox", False)),
            ("HyperlinkControl", ("link", False)),
            ("MenuItemControl", ("menuitem", False)),
            ("TabItemControl", ("tab", False)),
            # Linux AT-SPI2
            ("push button", ("button", False)),
            ("text", ("textbox", True)),
            ("entry", ("textbox", True)),
            ("password text", ("textbox", True)),
            ("combo box", ("combobox", False)),
            ("check box", ("checkbox", False)),
            ("link", ("link", False)),
            ("menu item", ("menuitem", False)),
            ("page tab", ("tab", False)),
        ]
        for raw, expected in cases:
            role, editable = canonicalize_role(raw)
            self.assertIn(role, CANONICAL_ROLES)
            self.assertEqual((role, editable), expected, f"Failed for {raw}")

    def test_classify_node_risk_en_ja_and_safe_backout(self) -> None:
        # High-impact English + zero-width bypass defense
        self.assertEqual(classify_node_risk("Se\u200bnd", "button"), "confirm")
        self.assertEqual(classify_node_risk("Publish", "button"), "confirm")
        self.assertEqual(classify_node_risk("Deploy to Prod", "menuitem"), "confirm")
        self.assertEqual(classify_node_risk("Delete", "button"), "confirm")
        self.assertEqual(classify_node_risk("Checkout now", "link"), "confirm")

        # High-impact Japanese
        for ja_label in ("公開", "投稿", "送信", "削除", "消去", "購入", "決済", "支払", "承認"):
            self.assertEqual(classify_node_risk(ja_label, "button"), "confirm", f"Failed for {ja_label}")

        # Dialog context triggers confirm for generic confirm button
        self.assertEqual(
            classify_node_risk("OK", "button", dialog_context="Delete this workspace?"),
            "confirm",
        )

        # Safe back-out / draft overrides even inside dangerous dialog
        for backout in ("Cancel", "キャンセル", "戻る", "Close", "閉じる", "Save Draft", "下書き"):
            self.assertNotEqual(
                classify_node_risk(backout, "button", dialog_context="Delete account permanently?"),
                "confirm",
                f"Should not require confirm for {backout}",
            )

        # Mutating vs safe
        self.assertEqual(classify_node_risk("Preferences", "button"), "mutating")
        self.assertEqual(classify_node_risk("Docs", "link"), "mutating")
        self.assertEqual(classify_node_risk("Copy", "menuitem"), "mutating")
        self.assertEqual(classify_node_risk("Send message", "textbox"), "safe")
        self.assertEqual(classify_node_risk("General", "tab"), "safe")
        self.assertEqual(classify_node_risk("Delete files?", "static"), "safe")


class SceneGraphTests(unittest.TestCase):
    def test_window_title_change_emits_diff_even_without_node_changes(self) -> None:
        sg = SceneGraph()
        first = sg.ingest_ax([], (320, 200), app_name="Editor", window_title="Draft A", now=1.0)
        renamed = sg.ingest_ax([], (320, 200), app_name="Editor", window_title="Draft B", now=1.05)
        self.assertFalse(renamed.is_empty())
        self.assertEqual((renamed.prev_rev, renamed.rev), (first.rev, first.rev + 1))
        self.assertEqual(renamed.to_wire_dict()["window"], "Draft B")

        same = sg.ingest_ax([], (320, 200), app_name="Editor", window_title="Draft B", now=1.10)
        self.assertTrue(same.is_empty())
        self.assertEqual(same.rev, renamed.rev)

    def test_window_title_change_is_not_debounced_as_scroll(self) -> None:
        sg = SceneGraph()
        node = RawAXNode(role="button", raw_role="button", window_id="editor", label="Next page", bbox_px=BBoxPx(10, 10, 40, 20))
        sg.ingest_ax([node], (320, 200), app_name="Editor", window_title="Draft A", now=1.0)
        node.bbox_px = BBoxPx(10, 20, 40, 20)
        renamed = sg.ingest_ax([node], (320, 200), app_name="Editor", window_title="Draft B", now=1.04)
        self.assertFalse(renamed.is_empty())
        self.assertEqual(renamed.to_wire_dict()["window"], "Draft B")
        self.assertEqual(len(renamed.updated), 1)

    def test_stable_ids_persist_across_toast_insertion_and_disambiguate_duplicates(self) -> None:
        sg = SceneGraph()
        save_raw = RawAXNode(
            window_id="win1",
            role="AXButton",
            raw_role="AXButton",
            bbox_px=BBoxPx(100, 100, 80, 32),
            label="Save",
            automation_id="btn_save",
        )
        title_raw = RawAXNode(
            window_id="win1",
            role="AXTextField",
            raw_role="AXTextField",
            bbox_px=BBoxPx(100, 50, 200, 28),
            label="Title",
            automation_id="txt_title",
            focused=True,
        )
        d1 = sg.ingest_ax([title_raw, save_raw], (1920, 1080), app_name="Notes", window_title="Doc", now=1.0)
        self.assertEqual(d1.transition, "initial")
        self.assertEqual(d1.rev, 1)

        save_id_before = make_stable_node_id(save_raw)
        title_id_before = make_stable_node_id(title_raw)
        self.assertIn(save_id_before, sg.nodes)
        self.assertIn(title_id_before, sg.nodes)

        # Insert toast banner and extra duplicate buttons ahead of existing controls
        toast_raw = RawAXNode(
            window_id="win1",
            role="AXStaticText",
            raw_role="AXStaticText",
            bbox_px=BBoxPx(20, 10, 400, 30),
            label="Saved draft automatically",
        )
        dup1 = RawAXNode(
            window_id="win1",
            role="AXButton",
            raw_role="AXButton",
            bbox_px=BBoxPx(300, 200, 60, 24),
            label="Open",
        )
        dup2 = RawAXNode(
            window_id="win1",
            role="AXButton",
            raw_role="AXButton",
            bbox_px=BBoxPx(300, 240, 60, 24),
            label="Open",
        )
        d2 = sg.ingest_ax(
            [toast_raw, dup1, dup2, title_raw, save_raw],
            (1920, 1080),
            app_name="Notes",
            window_title="Doc",
            now=2.0,
        )
        self.assertEqual(d2.transition, "elements_mutated")
        self.assertIn(save_id_before, sg.nodes)
        self.assertIn(title_id_before, sg.nodes)
        dup_base = make_stable_node_id(dup1)
        self.assertIn(dup_base, sg.nodes)
        self.assertIn(f"{dup_base}_2", sg.nodes)

    def test_pruning_sorting_max_nodes_and_partial_delta_patches(self) -> None:
        sg = SceneGraph()
        offscreen = RawAXNode("w", "AXButton", "AXButton", BBoxPx(-100, -100, 50, 20), label="Offscreen")
        zero_area = RawAXNode("w", "AXButton", "AXButton", BBoxPx(10, 10, 0, 20), label="Zero")
        empty_static = RawAXNode("w", "AXStaticText", "AXStaticText", BBoxPx(10, 10, 100, 20), label="")
        heading = RawAXNode("w", "AXHeading", "AXHeading", BBoxPx(10, 10, 200, 30), label="Section")
        btn = RawAXNode("w", "AXButton", "AXButton", BBoxPx(10, 50, 80, 30), label="Run", automation_id="run")
        field = RawAXNode(
            "w",
            "AXTextField",
            "AXTextField",
            BBoxPx(10, 90, 200, 30),
            label="Query",
            value="hello",
            automation_id="q",
            focused=True,
        )

        # max_nodes=3 should keep focused/editable field, interactive btn, and heading; drop static/offscreen/zero
        d1 = sg.ingest_ax(
            [offscreen, zero_area, empty_static, heading, btn, field],
            (1280, 720),
            app_name="App",
            max_nodes=3,
            now=1.0,
        )
        self.assertEqual(d1.transition, "initial")
        self.assertEqual(len(sg.nodes), 3)
        fid = make_stable_node_id(field)
        bid = make_stable_node_id(btn)
        hid = make_stable_node_id(heading)
        self.assertEqual(set(sg.nodes.keys()), {fid, bid, hid})

        # Update only field's value -> partial patch should contain ONLY id and value
        field_updated = RawAXNode(
            "w",
            "AXTextField",
            "AXTextField",
            BBoxPx(10, 90, 200, 30),
            label="Query",
            value="hello world",
            automation_id="q",
            focused=True,
        )
        d2 = sg.ingest_ax([heading, btn, field_updated], (1280, 720), app_name="App", max_nodes=3, now=2.0)
        self.assertEqual(d2.transition, "value_changed")
        self.assertEqual(d2.added, [])
        self.assertEqual(d2.removed, [])
        self.assertEqual(d2.updated, [{"id": fid, "value": "hello world"}])

    def test_scroll_storm_debounce_and_flush(self) -> None:
        sg = SceneGraph()
        btn = RawAXNode("w", "AXButton", "AXButton", BBoxPx(100, 500, 100, 40), label="Item", automation_id="item")
        sg.ingest_ax([btn], (1000, 1000), app_name="Feed", now=10.0, scroll_debounce_s=0.10)

        # Scroll frame 1 within debounce window: returns empty delta, but updates local bbox_px immediately
        btn_s1 = RawAXNode("w", "AXButton", "AXButton", BBoxPx(100, 400, 100, 40), label="Item", automation_id="item")
        d_s1 = sg.ingest_ax([btn_s1], (1000, 1000), app_name="Feed", now=10.03, scroll_debounce_s=0.10)
        self.assertTrue(d_s1.is_empty())
        self.assertEqual(sg.rev, 1)
        nid = make_stable_node_id(btn)
        self.assertEqual(sg.nodes[nid].bbox_px, BBoxPx(100, 400, 100, 40))

        # Scroll frame 2 still within debounce window
        btn_s2 = RawAXNode("w", "AXButton", "AXButton", BBoxPx(100, 300, 100, 40), label="Item", automation_id="item")
        d_s2 = sg.ingest_ax([btn_s2], (1000, 1000), app_name="Feed", now=10.06, scroll_debounce_s=0.10)
        self.assertTrue(d_s2.is_empty())
        self.assertEqual(sg.nodes[nid].bbox_px, BBoxPx(100, 300, 100, 40))

        # Flush settled scroll -> emits scroll_settled with latest norm_box
        d_flush = sg.flush_pending_scroll(now=10.20)
        self.assertEqual(d_flush.transition, "scroll_settled")
        self.assertEqual(d_flush.rev, 2)
        self.assertEqual(d_flush.updated, [{"id": nid, "norm_box": [100, 300, 100, 40]}])

    def test_canvas_blind_spot_and_transitions_and_local_verify(self) -> None:
        sg = SceneGraph()
        field = RawAXNode(
            "w",
            "AXTextField",
            "AXTextField",
            BBoxPx(50, 50, 200, 30),
            label="Name",
            automation_id="name",
        )
        canvas = RawAXNode(
            "w",
            "canvas",
            "canvas",
            BBoxPx(50, 100, 600, 400),
            label="Viewport",
            automation_id="canvas",
        )
        sg.ingest_ax([field, canvas], (1000, 1000), app_name="Editor", now=1.0)

        # Canvas blind-spot: no AX changes, but canvas_dirty_rect provided
        dirty = BBoxPx(120, 180, 90, 90)
        d_canvas = sg.ingest_ax(
            [field, canvas],
            (1000, 1000),
            app_name="Editor",
            now=2.0,
            canvas_dirty_rect=dirty,
        )
        self.assertEqual(d_canvas.transition, "canvas_updated")
        self.assertEqual(d_canvas.canvas_dirty_rect, dirty)
        self.assertEqual(d_canvas.rev, 2)

        # Local verification for fill
        prev_nodes = dict(sg.nodes)
        prev_focused = sg.focused_id
        fid = make_stable_node_id(field)
        field_filled = RawAXNode(
            "w",
            "AXTextField",
            "AXTextField",
            BBoxPx(50, 50, 200, 30),
            label="Name",
            value="SkyGravity",
            automation_id="name",
            focused=True,
        )
        sg.ingest_ax([field_filled, canvas], (1000, 1000), app_name="Editor", now=3.0)
        verdict = sg.verify_effect_locally(
            prev_nodes,
            prev_focused,
            Command(verb="fill", target_id=fid, text="SkyGravity"),
        )
        self.assertIsNotNone(verdict)
        assert verdict is not None
        self.assertEqual(verdict.status, "confirmed")

        # Modal open / close transitions + click verification
        prev_nodes = dict(sg.nodes)
        modal_btn = RawAXNode(
            "w",
            "AXButton",
            "AXButton",
            BBoxPx(400, 400, 80, 30),
            label="Delete",
            dialog_context="Delete item?",
            automation_id="del",
        )
        d_modal = sg.ingest_ax([field_filled, canvas, modal_btn], (1000, 1000), app_name="Editor", now=4.0)
        self.assertEqual(d_modal.transition, "modal_opened")

        prev_nodes_modal = dict(sg.nodes)
        d_closed = sg.ingest_ax([field_filled, canvas], (1000, 1000), app_name="Editor", now=5.0)
        self.assertEqual(d_closed.transition, "modal_closed")
        click_verdict = sg.verify_effect_locally(
            prev_nodes_modal,
            sg.focused_id,
            Command(verb="click", target_id=make_stable_node_id(modal_btn)),
        )
        self.assertIsNotNone(click_verdict)
        assert click_verdict is not None
        self.assertEqual(click_verdict.status, "confirmed")

        # App switch
        other = RawAXNode("w2", "AXButton", "AXButton", BBoxPx(20, 20, 80, 30), label="New")
        d_app = sg.ingest_ax([other], (1000, 1000), app_name="Terminal", now=6.0)
        self.assertEqual(d_app.transition, "app_switched")

        # Snapshot
        obs = sg.snapshot(dhash=42, timestamp=100.0)
        self.assertEqual(obs.scene_revision, sg.rev)
        self.assertEqual(obs.dhash, 42)
        self.assertEqual(obs.app_name, "Terminal")

    def test_visual_node_purge_does_not_false_confirm_click_verification(self) -> None:
        sg = SceneGraph()
        win_ax = RawAXNode(
            "w_chrome",
            "AXWindow",
            "AXWindow",
            BBoxPx(0, 0, 1728, 1080),
            label="e-Campus - Google Chrome",
            automation_id="win_chrome",
        )
        sg.ingest_ax([win_ax], (1728, 1080), app_name="google-chrome", window_title="e-Campus", now=1.0)
        # Inject ephemeral visual-grounder node v_*
        vis = SceneNode(
            id="v_0112103a",
            role="button",
            label="翌日",
            norm_box=(800, 760, 860, 795),
            bbox_px=BBoxPx(1380, 820, 100, 38),
            source="visual",
            window_title="e-Campus",
            app_name="google-chrome",
        )
        sg.nodes[vis.id] = vis
        prev_nodes = dict(sg.nodes)
        prev_focused = sg.focused_id

        # Simulate missed click: AX tree is unchanged, visual node purged
        sg.nodes.pop(vis.id, None)
        sg.ingest_ax([win_ax], (1728, 1080), app_name="google-chrome", window_title="e-Campus", now=2.0)

        verdict = sg.verify_effect_locally(
            prev_nodes,
            prev_focused,
            Command(verb="click", target_id=vis.id, target_query="翌日"),
        )
        self.assertIsNone(verdict)


class CaptureTests(unittest.TestCase):
    def test_dhash_hamming_and_fallback(self) -> None:
        img_a = _make_jpeg_bytes(320, 180, gradient=True)
        img_b = _make_jpeg_bytes(320, 180, gradient=True, rect=(10, 10, 20, 20))
        img_c = _make_jpeg_bytes(320, 180, bg=(255, 255, 255), rect=(0, 0, 160, 180), rect_color=(0, 0, 0))

        ha = compute_dhash(img_a)
        hb = compute_dhash(img_b)
        hc = compute_dhash(img_c)
        self.assertEqual(hamming_distance(ha, ha), 0)
        self.assertLessEqual(hamming_distance(ha, hb), 8)
        self.assertGreater(hamming_distance(ha, hc), 10)

        # Raw non-image fallback should be deterministic and not raise
        raw_h1 = compute_dhash(b"not-a-jpeg-frame-1")
        raw_h2 = compute_dhash(b"not-a-jpeg-frame-1")
        raw_h3 = compute_dhash(b"not-a-jpeg-frame-2")
        self.assertEqual(raw_h1, raw_h2)
        self.assertNotEqual(raw_h1, raw_h3)
        self.assertEqual(compute_dhash(b""), 0)

    def test_diff_box_crop_frame_and_ring_buffer(self) -> None:
        base = _make_jpeg_bytes(640, 360, bg=(20, 20, 20), rect=(10, 10, 100, 60), rect_color=(180, 180, 180))
        # Add a bright second rectangle in the center region
        img = Image.open(io.BytesIO(base))
        ImageDraw.Draw(img).rectangle([300, 150, 420, 250], fill=(250, 250, 250))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=92)
        changed = buf.getvalue()

        frac_same, box_same = compute_diff_box(base, base)
        self.assertEqual(frac_same, 0.0)
        self.assertIsNone(box_same)

        frac, box = compute_diff_box(base, changed)
        self.assertGreater(frac, 0.03)
        self.assertLess(frac, 0.20)
        self.assertIsNotNone(box)
        assert box is not None
        self.assertLessEqual(box.x, 310)
        self.assertGreaterEqual(box.x + box.w, 410)
        self.assertLessEqual(box.y, 160)
        self.assertGreaterEqual(box.y + box.h, 240)

        frame = Frame(jpeg_bytes=changed, width=640, height=360, timestamp=1.0, seq=1)
        cropped = crop_frame(frame, BBoxPx(300, 150, 120, 100), pad=24)
        self.assertIsNotNone(cropped.crop_box)
        assert cropped.crop_box is not None
        self.assertEqual(cropped.crop_box, BBoxPx(276, 126, 168, 148))
        self.assertEqual(cropped.width, 168)
        self.assertEqual(cropped.height, 148)
        self.assertNotEqual(cropped.dhash, 0)

        ring = FrameRingBuffer(capacity=2)
        f1 = Frame(jpeg_bytes=base, width=640, height=360, timestamp=1.0, seq=1)
        f2 = Frame(jpeg_bytes=changed, width=640, height=360, timestamp=2.0, seq=2)
        f3 = Frame(jpeg_bytes=changed, width=640, height=360, timestamp=3.0, seq=3)
        _, frac1, box1 = ring.push(f1)
        self.assertEqual(frac1, 1.0)
        self.assertIsNone(box1)
        self.assertNotEqual(f1.dhash, 0)

        _, frac2, box2 = ring.push(f2)
        self.assertGreater(frac2, 0.0)
        self.assertIsNotNone(box2)

        _, frac3, box3 = ring.push(f3)
        self.assertEqual(frac3, 0.0)
        self.assertIsNone(box3)
        self.assertEqual(len(ring), 2)
        self.assertIs(ring.newest(), f3)


class ResolverAndLimiterTests(unittest.TestCase):
    def test_pid_query_limiter_rate_and_circuit_breaker(self) -> None:
        limiter = PIDQueryLimiter(max_hz=4.0, timeout_s=0.15, trip_after_timeouts=3, cooldown_s=10.0)
        pid = 999

        # Rate limit at 4 Hz (0.25s interval)
        self.assertTrue(limiter.allow_query(pid, now=1.0))
        self.assertFalse(limiter.allow_query(pid, now=1.10))
        self.assertTrue(limiter.allow_query(pid, now=1.25))

        # 3 consecutive timeouts trip circuit breaker for 10s
        limiter.record_timeout(pid, now=2.0)
        self.assertTrue(limiter.allow_query(pid, now=2.5))
        limiter.record_timeout(pid, now=2.6)
        self.assertTrue(limiter.allow_query(pid, now=3.0))
        limiter.record_timeout(pid, now=3.1)

        self.assertFalse(limiter.allow_query(pid, now=5.0))
        self.assertFalse(limiter.allow_query(pid, now=13.09))
        # After cooldown (3.1 + 10.0 = 13.1), probe allowed; success resets breaker
        self.assertTrue(limiter.allow_query(pid, now=13.1))
        limiter.record_success(pid, elapsed_s=0.02, now=13.12)
        self.assertTrue(limiter.allow_query(pid, now=13.5))

    def test_three_tier_target_resolver(self) -> None:
        sg = SceneGraph()
        b1 = RawAXNode("w", "AXButton", "AXButton", BBoxPx(10, 10, 80, 30), label="Save", automation_id="b1")
        b2 = RawAXNode("w", "AXButton", "AXButton", BBoxPx(10, 60, 80, 30), label="Export", automation_id="b2")
        s1 = RawAXNode("w", "AXSearchField", "AXSearchField", BBoxPx(10, 110, 200, 30), label="Search files", automation_id="s1")
        sg.ingest_ax([b1, b2, s1], (1000, 1000), app_name="Finder", now=1.0)

        class MockDecider:
            def __init__(self) -> None:
                self.calls = 0

            async def decide(self, questions):
                self.calls += 1
                self.last_questions = questions
                return [DecisionAnswer(name="pick", choice="2", probability=0.9)]

        class MockGrounder:
            def __init__(self) -> None:
                self.calls = 0

            async def locate(self, query: str, frame: Frame):
                self.calls += 1
                return (555, 444)

        decider = MockDecider()
        grounder = MockGrounder()
        resolver = TargetResolver(sg, decider=decider, grounder=grounder)

        async def run_all() -> None:
            # Tier 1a: Exact ID with leading '#'
            id_b1 = make_stable_node_id(b1)
            r1 = await resolver.resolve(target_id=f"#{id_b1}")
            self.assertIsNotNone(r1)
            assert r1 is not None
            self.assertEqual(r1.via, "scene_id")
            self.assertEqual((r1.x, r1.y), (50, 25))

            # Tier 1b: Fuzzy + ordinal + EN/JA role hint
            r2 = await resolver.resolve(query="second button")
            self.assertIsNotNone(r2)
            assert r2 is not None
            self.assertEqual(r2.via, "scene_fuzzy")
            self.assertEqual(r2.label, "Export")

            r3 = await resolver.resolve(query="検索欄")
            self.assertIsNotNone(r3)
            assert r3 is not None
            self.assertEqual(r3.via, "scene_fuzzy")
            self.assertEqual(r3.label, "Search files")

            # Tier 2: Ambiguous/semantic query falls through to decider
            r4 = await resolver.resolve(query="share document externally")
            self.assertIsNotNone(r4)
            assert r4 is not None
            self.assertEqual(r4.via, "decider_choice")
            self.assertEqual(r4.label, "Export")
            self.assertEqual(decider.calls, 1)

            # Tier 3: When decider returns empty/none, fall through to vision grounder
            class EmptyDecider:
                async def decide(self, questions):
                    return [DecisionAnswer(name="pick", choice="")]

            resolver_v = TargetResolver(sg, decider=EmptyDecider(), grounder=grounder)
            frame = Frame(jpeg_bytes=_make_jpeg_bytes(1000, 1000), width=1000, height=1000, timestamp=1.0, seq=1)
            r5 = await resolver_v.resolve(query="canvas play icon", frame=frame)
            self.assertIsNotNone(r5)
            assert r5 is not None
            self.assertEqual(r5.via, "vision_grounder")
            self.assertEqual((r5.x, r5.y), (555, 444))
            self.assertIsNotNone(r5.node)
            assert r5.node is not None
            self.assertTrue(r5.node.id.startswith("v_"))
            self.assertEqual(r5.node.source, "visual")
            self.assertIn(r5.node.id, sg.nodes)

        asyncio.run(run_all())


if __name__ == "__main__":
    unittest.main()

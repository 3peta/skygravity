"""Unit tests for frozen SkyGravity core contracts and command grammar."""

from __future__ import annotations

import json
import unittest

from skygravity.core import (
    BBoxPx,
    CommandParseError,
    SceneDelta,
    SceneNode,
    clean_ui_text,
    parse_command_batch,
    parse_command_line,
)


class ContractsAndGrammarTests(unittest.TestCase):
    def test_zero_width_stripping_prevents_label_evasion(self) -> None:
        self.assertEqual(clean_ui_text("Se\u200bnd\u200d  Message\nNow"), "Send Message Now")
        self.assertEqual(clean_ui_text("公\ufeff開"), "公開")

    def test_bbox_norm1000_roundtrip(self) -> None:
        box = BBoxPx(480, 270, 240, 108)
        self.assertEqual(box.center, (600, 324))
        self.assertEqual(box.to_norm1000(1920, 1080), (250, 250, 125, 100))
        px, py = BBoxPx.point_from_norm1000(250, 250, 1920, 1080)
        self.assertEqual((px, py), (480, 270))

    def test_scene_delta_compact_wire_json(self) -> None:
        node = SceneNode(
            id="e_title",
            role="textbox",
            label="タイトル",
            norm_box=(200, 150, 500, 40),
            bbox_px=BBoxPx(384, 162, 960, 43),
            editable=True,
            focused=True,
        )
        delta = SceneDelta(
            rev=5,
            prev_rev=4,
            transition="modal_opened",
            app_name="Notes",
            focused_id="e_title",
            added=[node.to_wire_dict()],
            removed=["e_open_btn"],
        )
        parsed = json.loads(delta.to_wire_json())
        self.assertEqual(parsed["rev"], 5)
        self.assertEqual(parsed["added"][0]["id"], "e_title")
        self.assertTrue(parsed["added"][0]["editable"])
        self.assertNotIn("bbox_px", parsed["added"][0])

    def test_command_parser_accepts_stable_ids_and_semantic_queries(self) -> None:
        c1 = parse_command_line("click #e_save")
        self.assertEqual(c1.verb, "click")
        self.assertEqual(c1.target_id, "e_save")
        self.assertFalse(c1.is_read_only_or_prep())

        c2 = parse_command_line('click @"保存ボタン"')
        self.assertEqual(c2.target_query, "保存ボタン")

        c3 = parse_command_line('fill #e_title "Gemini Skydive"')
        self.assertEqual(c3.verb, "fill")
        self.assertEqual(c3.target_id, "e_title")
        self.assertEqual(c3.text, "Gemini Skydive")

        c4 = parse_command_line("circle #e_pub 36")
        self.assertTrue(c4.is_draw_only())
        self.assertTrue(c4.is_read_only_or_prep())
        self.assertEqual(c4.radius, 36)

    def test_command_parser_rejects_raw_pixel_coordinates(self) -> None:
        with self.assertRaises(CommandParseError):
            parse_command_line("click 420 310")

    def test_invalid_circle_radius_is_a_command_parse_error(self) -> None:
        with self.assertRaisesRegex(CommandParseError, "radius must be an integer"):
            parse_command_line("circle #e_example broad")
        self.assertEqual(parse_command_line("circle #e_example").radius, 28)
        self.assertEqual(parse_command_line("circle #e_example 999").radius, 400)

    def test_batch_parser_rejects_oversized_and_non_text_input(self) -> None:
        lines = ["say update"] * 12
        self.assertEqual(len(parse_command_batch([" ", *lines, ""])), 12)
        with self.assertRaisesRegex(CommandParseError, "exceeds 12 commands"):
            parse_command_batch([*lines, "say another update"])
        with self.assertRaisesRegex(CommandParseError, "Each command line must be text"):
            parse_command_batch(["say update", 5])

    def test_batch_parser_handles_markdown_bullets(self) -> None:
        cmds = parse_command_batch("- focus #e_search\n- fill #e_search \"Omarchy\"\n- press enter")
        self.assertEqual([c.verb for c in cmds], ["focus", "fill", "press"])
        self.assertEqual(cmds[2].keys, ("enter",))


if __name__ == "__main__":
    unittest.main()

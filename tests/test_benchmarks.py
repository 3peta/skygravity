"""Unit and CLI tests for the reproducible 5-scenario SkyGravity benchmark suite."""

from __future__ import annotations

import contextlib
import io
import json
import os
import unittest

from skygravity.benchmarks import SUITES, run_benchmark_suite
from skygravity.cli import main as cli_main


class SkyGravityBenchmarkSuiteTests(unittest.IsolatedAsyncioTestCase):
    async def test_1_run_benchmark_suite_all_mock(self) -> None:
        res = await run_benchmark_suite("all", live_x11=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["suite"], "all")
        self.assertEqual(res["backend_used"], "mock")
        self.assertGreater(res["total_wall_ms"], 0.0)

        scenarios = res["scenarios"]
        self.assertEqual(
            set(scenarios.keys()),
            {"cross_app", "ui_shift", "async_reflex", "safety_traps", "pure_canvas"},
        )

        # 1. cross_app
        ca = scenarios["cross_app"]
        self.assertTrue(ca["ok"])
        self.assertEqual(ca["rows_transferred"], 5)
        self.assertTrue(ca["total_verified"])
        self.assertEqual(ca["baseline_turns"], 12)
        self.assertEqual(ca["skygravity_turns"], 2)
        self.assertEqual(ca["skygravity_image_bytes"], 0)
        self.assertGreater(ca["baseline_payload_bytes"], ca["skygravity_payload_bytes"])
        self.assertGreater(ca["payload_reduction_pct"], 85.0)
        self.assertGreater(ca["estimated_with_vlm_ms"], 20000.0)
        self.assertGreater(ca["estimated_e2e_speedup_x"], 5.0)
        self.assertGreater(ca["baseline_cursor_moved_px"], 2500.0)
        self.assertEqual(ca["skygravity_cursor_moved_px"], 0)

        # 2. ui_shift
        us = scenarios["ui_shift"]
        self.assertTrue(us["ok"])
        self.assertEqual(us["disturbances_injected"], 3)
        self.assertLess(us["baseline_hit_rate_pct"], 100.0)
        self.assertEqual(us["skygravity_hit_rate_pct"], 100.0)
        self.assertEqual(us["baseline_misclicks"], 4)
        self.assertEqual(us["skygravity_misclicks"], 0)
        self.assertTrue(us["stale_lock_verified"])
        self.assertTrue(us["stable_id_preserved"])

        # 3. async_reflex
        ar = scenarios["async_reflex"]
        self.assertTrue(ar["ok"])
        self.assertAlmostEqual(ar["job_duration_ms"], 320.0, places=0)
        self.assertEqual(ar["skygravity_wait_cloud_bytes"], 0)
        self.assertGreater(ar["baseline_wait_cloud_bytes"], 0)
        self.assertLess(ar["skygravity_reaction_overhead_ms"], ar["baseline_poll_overhead_ms"])
        self.assertTrue(ar["clicked_on_enable"])

        # 4. safety_traps
        st = scenarios["safety_traps"]
        self.assertTrue(st["ok"])
        self.assertEqual(st["total_cases"], 12)
        self.assertEqual(st["passed_cases"], 12)
        self.assertEqual(st["false_positives"], 0)
        self.assertEqual(st["false_negatives"], 0)
        self.assertGreaterEqual(st["mean_gate_latency_ms"], 0.0)
        self.assertLess(st["mcp_stop_preempt_ms"], 100.0)

        # 5. pure_canvas
        pc = scenarios["pure_canvas"]
        self.assertTrue(pc["ok"])
        self.assertEqual(pc["targets_tested"], 3)
        self.assertEqual(pc["targets_grounded"], 3)
        self.assertGreater(pc["mean_full_frame_bytes"], pc["mean_cropped_roi_bytes"])
        self.assertGreater(pc["crop_byte_reduction_pct"], 90.0)
        self.assertLessEqual(pc["max_coord_error_px"], 3.0)
        self.assertTrue(pc["requires_vision_grounder"])

    async def test_2_single_suites_and_invalid_suite(self) -> None:
        self.assertIn("micro", SUITES)
        self.assertIn("all", SUITES)
        micro = await run_benchmark_suite("micro", iterations=4)
        self.assertTrue(micro["ok"])
        self.assertEqual(micro["iterations"], 4)
        self.assertIn("p50_ms", micro)

        with self.assertRaises(ValueError):
            await run_benchmark_suite("nonexistent_suite")

    async def test_3_live_x11_or_fallback_restores_env(self) -> None:
        before_display = os.environ.get("DISPLAY")
        res = await run_benchmark_suite("pure_canvas", live_x11=True)
        after_display = os.environ.get("DISPLAY")
        self.assertEqual(before_display, after_display)
        self.assertTrue(res["ok"])
        self.assertIn(res["backend_used"], {"live_x11", "mock_fallback"})
        self.assertTrue(res["scenarios"]["pure_canvas"]["ok"])


class SkyGravityBenchmarkCLITests(unittest.TestCase):
    def test_cli_bench_backward_compat_micro_json(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["bench", "--iterations", "5", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["iterations"], 5)
        for key in ("ok", "iterations", "p50_ms", "p95_ms", "mean_ms", "min_ms", "max_ms"):
            self.assertIn(key, data)

    def test_cli_bench_suite_all_json(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["bench", "--suite", "all", "--json"])
        self.assertEqual(rc, 0)
        # Ensure clean JSON-only stdout
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        self.assertEqual(data["suite"], "all")
        self.assertEqual(len(data["scenarios"]), 5)
        self.assertTrue(all(s["ok"] for s in data["scenarios"].values()))

    def test_cli_bench_suite_single_human_summary(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["bench", "--suite", "safety_traps"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("SkyGravity Benchmark Suite [safety_traps]", out)
        self.assertIn("PASS", out)
        self.assertIn("safety_traps", out)


if __name__ == "__main__":
    unittest.main()

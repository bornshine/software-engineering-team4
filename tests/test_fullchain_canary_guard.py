"""Unit tests for run_fullchain_godot.py Canary / stale-wave / reopen guards (Phase 2B C2)."""

from __future__ import annotations

import inspect
import unittest

from tools import run_fullchain_godot as runner


class TestFullchainCanaryAndStaleGuard(unittest.TestCase):
    def test_cli_defaults_and_overrides(self) -> None:
        parser = runner.build_arg_parser()
        default_args = parser.parse_args(["l2l3"])
        self.assertEqual(default_args.max_stale_waves, 3)
        self.assertFalse(default_args.allow_operator_reopen)
        self.assertEqual(default_args.stop_after_groups, "")
        self.assertEqual(default_args.max_waves, 24)
        self.assertEqual(default_args.dag_mode, "api")

        custom_args = parser.parse_args([
            "l2l3",
            "--max-stale-waves", "0",
            "--allow-operator-reopen",
            "--stop-after-groups", "TG-BOOTSTRAP-TECH, TG-M01-A, TG-BOOTSTRAP-TECH",
            "--max-waves", "5",
            "--dag-mode", "off",
        ])
        self.assertEqual(custom_args.max_stale_waves, 0)
        self.assertTrue(custom_args.allow_operator_reopen)
        self.assertEqual(
            runner.parse_stop_after_groups(custom_args.stop_after_groups),
            ["TG-BOOTSTRAP-TECH", "TG-M01-A"],
        )

    def test_stale_wave_guard_stops_at_threshold_and_resets_on_progress(self) -> None:
        guard = runner.StaleWaveGuard(max_stale_waves=3)
        self.assertEqual(guard.record(progressed_groups=False, approved_before=set(), approved_after=set()), (False, 1))
        self.assertEqual(guard.record(progressed_groups=False, approved_before=set(), approved_after=set()), (False, 2))
        # 新任务 APPROVED 重置停滞计数
        self.assertEqual(
            guard.record(progressed_groups=False, approved_before=set(), approved_after={"TG-M01-A/SYS-001"}),
            (False, 0),
        )
        # 连续 3 波无进展触发早停
        self.assertEqual(guard.record(progressed_groups=False, approved_before={"a"}, approved_after={"a"}), (False, 1))
        self.assertEqual(guard.record(progressed_groups=False, approved_before={"a"}, approved_after={"a"}), (False, 2))
        self.assertEqual(guard.record(progressed_groups=False, approved_before={"a"}, approved_after={"a"}), (True, 3))

        # 组激活重置计数
        self.assertEqual(guard.record(progressed_groups=True, approved_before={"a"}, approved_after={"a"}), (False, 0))

    def test_stale_wave_guard_zero_disables_early_stop(self) -> None:
        guard = runner.StaleWaveGuard(max_stale_waves=0)
        for _ in range(10):
            stop, count = guard.record(progressed_groups=False, approved_before=set(), approved_after=set())
            self.assertFalse(stop)
            self.assertEqual(count, 0)

    def test_canary_targets_satisfied_and_approved_snapshot_extraction(self) -> None:
        self.assertFalse(runner.canary_targets_satisfied({"TG-BOOTSTRAP-TECH"}, ""))
        self.assertFalse(
            runner.canary_targets_satisfied({"TG-BOOTSTRAP-TECH"}, "TG-BOOTSTRAP-TECH,TG-M01-A")
        )
        self.assertTrue(
            runner.canary_targets_satisfied({"TG-BOOTSTRAP-TECH", "TG-M01-A"}, "TG-BOOTSTRAP-TECH,TG-M01-A")
        )
        snap = {
            "groups": {
                "TG-M01-A": {
                    "items": {
                        "SYS-001": {"state": "WAITING_DISPOSITION"},
                        "NAR-001": {"state": "APPROVED"},
                    }
                }
            }
        }
        self.assertEqual(runner.approved_task_ids_from_snapshot(snap, ["TG-M01-A"]), {"TG-M01-A/NAR-001"})

    def test_run_l2l3_default_disables_operator_reopen(self) -> None:
        sig = inspect.signature(runner.run_l2l3)
        self.assertEqual(sig.parameters["max_stale_waves"].default, 3)
        self.assertIs(sig.parameters["allow_operator_reopen"].default, False)
        self.assertEqual(sig.parameters["stop_after_groups"].default, ())

    def test_build_roster_producers_have_cross_family_fallbacks_and_l2_arch_budget(self) -> None:
        from pathlib import Path
        from execution_plane.ai import normalize_model_identity, validated_roster

        base = "http://127.0.0.1:3425/v1"
        raw_roster = runner.build_roster(base)
        runner.assert_no_forbidden(raw_roster)
        roster = validated_roster(raw_roster)
        total_qa_norm = normalize_model_identity(roster.total_qa.model)
        for prod in roster.producers:
            self.assertTrue(prod.fallback_model, f"{prod.id} missing fallback_model")
            fb_norm = normalize_model_identity(prod.fallback_model)
            rev_norm = normalize_model_identity(roster.reviewer_for(prod.discipline).model)
            self.assertNotEqual(fb_norm, normalize_model_identity(prod.model))
            self.assertNotEqual(fb_norm, rev_norm)
            self.assertNotEqual(fb_norm, total_qa_norm)

        p = Path(".")
        l2_cfg = runner.build_l2_config(base, p, p, p, p, 8110, dag_mode="api")
        runner.assert_no_forbidden(l2_cfg)
        arch = l2_cfg["dag_architect"]
        self.assertEqual(arch["max_tokens"], 32768)
        self.assertTrue(arch["fallback_model"])
        self.assertNotEqual(arch["fallback_model"], arch["model"])


if __name__ == "__main__":
    unittest.main()

"""Unit tests for tools/test_gate.py LPT scheduling, FAST_EXCLUDE, and --only/--exclude filters."""

from __future__ import annotations

import unittest

from tools import test_gate


class TestTestGateSpeedup(unittest.TestCase):
    def test_fast_exclude_covers_known_hundred_second_suites(self) -> None:
        for mod in (
            "test_total_merger",
            "test_single_chain_release_e2e",
            "test_integ_runtime",
            "test_l3_release_hard_gate",
            "test_autorun_chain",
            "test_qa_final_no_verdict",
        ):
            self.assertIn(mod, test_gate.FAST_EXCLUDE)

    def test_order_modules_lpt_puts_slow_modules_first(self) -> None:
        sample = [
            "test_a_fast",
            "test_autorun_chain",
            "test_b_fast",
            "test_single_chain_release_e2e",
            "test_total_merger",
        ]
        ordered = test_gate.order_modules_lpt(sample)
        self.assertEqual(
            ordered,
            [
                "test_total_merger",
                "test_single_chain_release_e2e",
                "test_autorun_chain",
                "test_a_fast",
                "test_b_fast",
            ],
        )

    def test_filter_modules_only_and_exclude_support_comma_and_repeat(self) -> None:
        modules = [
            "test_sys_scenario_ownership",
            "test_sys_l1_robustness",
            "test_fullchain_canary_guard",
            "test_total_merger",
        ]
        self.assertEqual(
            test_gate.filter_modules(modules, only=["sys_scenario,canary"]),
            ["test_sys_scenario_ownership", "test_fullchain_canary_guard"],
        )
        self.assertEqual(
            test_gate.filter_modules(modules, only=["sys"], exclude=["robustness"]),
            ["test_sys_scenario_ownership"],
        )
        self.assertEqual(
            test_gate.filter_modules(modules, only=["sys_l1", "total_merger"], exclude=["total"]),
            ["test_sys_l1_robustness"],
        )

    def test_parser_accepts_only_and_exclude_for_full_and_fast(self) -> None:
        parser = test_gate.build_parser()
        fast_args = parser.parse_args(["fast", "--only", "sys_scenario", "--exclude", "slow", "--jobs", "4"])
        self.assertEqual(fast_args.only, ["sys_scenario"])
        self.assertEqual(fast_args.exclude, ["slow"])
        self.assertEqual(fast_args.jobs, 4)

        full_args = parser.parse_args(["full", "--only", "a,b", "--only", "c"])
        self.assertEqual(full_args.only, ["a,b", "c"])


if __name__ == "__main__":
    unittest.main()

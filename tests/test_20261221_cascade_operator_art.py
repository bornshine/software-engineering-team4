# -*- coding: utf-8 -*-
"""2026-12-21 续跑实证修复：SYS 级联阶梯预检、美术 intent 几何、运营裁决通道。"""
import unittest

from execution_plane.asset_synth import synthesize_svg_bytes
from execution_plane.service import ExecutionService
from se_contracts.check_registry import parse_svg_structure
from se_contracts.level1 import find_cascade_ladder_rules
from se_contracts.schemas import OrchestratorError


class CascadeLadderTest(unittest.TestCase):
    def test_ladder_detected(self):
        ladder = [
            {"on_input": "IN_RELEASE", "mode": "similar",
             "when_state": {"door_resistance": 1.0},
             "set_state": {"door_resistance": 2.0}},
            {"on_input": "IN_RELEASE", "mode": "similar",
             "when_state": {"door_resistance": 2.0},
             "set_state": {"door_resistance": 3.0}},
        ]
        findings = find_cascade_ladder_rules(ladder)
        self.assertEqual(len(findings), 1)
        self.assertIn("+1", findings[0])

    def test_increment_and_progress_tiers_not_flagged(self):
        self.assertEqual(find_cascade_ladder_rules([
            {"on_input": "IN_RELEASE", "mode": "similar",
             "set_state": {"door_resistance": "+1"}}]), [])
        self.assertEqual(find_cascade_ladder_rules([
            {"on_input": "se_drive", "when_state": {"door_resistance": 1.0},
             "set_state": {"door_progress": "+0.5"}},
            {"on_input": "se_drive", "when_state": {"door_resistance": 2.0},
             "set_state": {"door_progress": "+0.25"}}]), [])


class ArtIntentGeometryTest(unittest.TestCase):
    PALETTE = ["#20242C", "#E8C547", "#D94E4E", "#F5EFE0"]

    def _elements(self, aid, w, h, intent):
        svg = synthesize_svg_bytes(asset_id=aid, width=w, height=h,
                                   palette=self.PALETTE, intent=intent).decode()
        return svg, parse_svg_structure(svg)["elements"]

    def test_frame_panel_rune_distinct(self):
        frame_svg, frame = self._elements(
            "a_01", 256, 384, "极简2D石门门框，粗线条几何轮廓，预留门板滑动空间")
        panel_svg, panel = self._elements(
            "a_02", 200, 360, "极简2D石门门板，带有横向几何凹槽，支持位移")
        rune_svg, rune = self._elements(
            "a_03", 64, 64, "极简几何符文，用于叠加在门板上反馈阻力")
        self.assertIn('fill="none"', frame_svg)          # 门框中空
        self.assertGreaterEqual(panel["line"], 4)          # 门板横向凹槽
        self.assertEqual(rune["polygon"], 1)               # 符文菱形
        self.assertNotEqual(dict(frame), dict(panel))
        self.assertNotEqual(dict(panel), dict(rune))


class OperatorApprovalTest(unittest.TestCase):
    def test_operator_retryround_audit(self):
        mode, source, actor = ExecutionService._approval_audit(
            {"approval_mode": "operator", "approval_source": "boss_limited_attempts"},
            "retryround")
        self.assertEqual((mode, actor), ("operator", "operator_auto_approver"))
        self.assertEqual(source, "boss_limited_attempts")

    def test_operator_requires_source_and_retryround_only(self):
        with self.assertRaises(OrchestratorError):
            ExecutionService._approval_audit(
                {"approval_mode": "operator"}, "retryround")
        with self.assertRaises(OrchestratorError):
            ExecutionService._approval_audit(
                {"approval_mode": "operator", "approval_source": "x"}, "approve")
        with self.assertRaises(OrchestratorError):
            ExecutionService._approval_audit(
                {"approval_mode": "operator", "approval_source": "x"}, "abandongroup")


if __name__ == "__main__":
    unittest.main()


class HarnessCanonicalizeTest(unittest.TestCase):
    def test_equivalent_cd_prefixes_canonicalize_same(self):
        from se_contracts.check_registry import canonicalize_harness_command
        old = "cd game || cd . && godot --headless --script res://tools/scenario_replay.gd"
        new = "{ cd game 2>/dev/null || cd .; } && godot --headless --script res://tools/scenario_replay.gd"
        self.assertEqual(canonicalize_harness_command(old), new)
        self.assertEqual(canonicalize_harness_command(new), new)
        self.assertIsNone(canonicalize_harness_command(None))

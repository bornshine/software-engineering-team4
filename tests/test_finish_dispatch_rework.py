"""真实入口 finish 派发收敛 + QA-FINAL 打回后返工恢复（2026-12-22 batch2）。

实证：batch2 main.gd 通用转移引擎只认 IN_BTN_PRESS/RELEASE
（press×3 tension>=0.8 release->won），发布门 godot_cases 固定
step action="finish" 期望 won、实际 playing；INTEG 生产规则/AC 未
强制 finish 别名，生产者没实现。QA-FINAL 打回联调组后脚本下一轮
STOP mutable=False：reject_total 置 release_rework_receipt 使
mutable=False，须 L2 重派新授权才恢复，旧脚本先判 actionable
后 dispatch，返工生产永远发生不了；--restore-merged 还可能把
已打回组恢复成缺陷旧版再撞同一门。
"""
from __future__ import annotations

import importlib.util
import pathlib
import unittest
from types import SimpleNamespace as NS

from execution_plane.integ_runtime import (
    acceptance_criteria_for,
    integ_params,
    produce_rules_for,
    review_note_for,
    static_violations,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "run_state" / "run_fullchain_godot.py"


def _params(sys_ids=("SYS-001",), engine="godot4-2d"):
    def table(ids):
        return NS(stage_deliverables=[NS(req_id=i) for i in ids])
    bundle = NS(system_requirements=table(sys_ids),
                narrative_requirements=table(()),
                art_requirements=table(()), audio_requirements=table(()),
                gdd_index=NS(modules=[]))
    session = NS(tech_profile=NS(engine_plugin_id=engine), tasks={},
                 state_events=NS(states=[], events=[], inputs=[]))
    return integ_params(session, bundle)


def _godot_files(main_gd, test_gd=None):
    return [
        {"path": "game/project.godot",
         "text": 'config_version=5\nrun/main_scene="res://scenes/main.tscn"\n'},
        {"path": "game/scenes/main.tscn",
         "text": '[gd_scene load_steps=2 format=3]\n'
                 '[ext_resource type="Script" path="res://src/main.gd" id="1"]\n'},
        {"path": "game/src/main.gd", "text": main_gd},
        {"path": "game/tests/integration/runtime_integration.gd",
         "text": test_gd or (
             "extends SceneTree\nfunc _init():\n"
             "\tvar raw = FileAccess.get_file_as_string("
             '"res://src/systems/sys-001/sys-001_system.json")\n'
             "\tvar decl = JSON.parse_string(raw)\n\tquit(0 if decl else 1)\n")},
    ]


DECL = ["game/src/systems/sys-001/sys-001_system.json"]
GENERIC_ENGINE = (
    "extends Node2D\nvar se_state := \"playing\"\n"
    "func se_drive(action):\n\t_advance(action)\n")
FINISH_SEQUENCE = (
    "extends Node2D\nvar se_state := \"playing\"\nvar _tension: float = 0.0\n"
    "func se_drive(action):\n"
    "\tif action == \"finish\":\n"
    "\t\tfor i in 3:\n\t\t\t_advance(\"IN_BTN_PRESS\")\n"
    "\t\t_advance(\"IN_BTN_RELEASE\")\n"
    "\telse:\n\t\t_advance(action)\n"
    "func _advance(action: String) -> void:\n"
    "\t_tension += 1.0 if action == \"IN_BTN_PRESS\" else -1.0\n"
    "\tif action == \"IN_BTN_RELEASE\" and _tension >= 0.8:\n"
    "\t\tse_state = (\"won\" if _tension >= 0.8 else \"playing\")\n")


class TestFinishAliasRules(unittest.TestCase):
    def test_ac_rules_review_require_finish_sequence(self):
        params = _params()
        ac = " ".join(a["text"] for a in acceptance_criteria_for(params))
        rules = produce_rules_for(params)
        review = review_note_for(params)
        for text in (ac, rules, review):
            self.assertIn("finish", text)
            self.assertIn("won", text)
        self.assertIn("IN_BTN_PRESS", rules)
        self.assertIn("IN_BTN_RELEASE", rules)
        self.assertIn("禁止", rules)
        self.assertIn('se_state="won"', rules + ac)
        self.assertIn("真实转移序列", ac)

    def test_finish_rule_also_without_sys_but_not_html(self):
        self.assertIn("finish 别名", produce_rules_for(_params(sys_ids=())))
        html = _params(engine="html5-web")
        self.assertNotIn("finish 别名", produce_rules_for(html))


class TestFinishStaticGate(unittest.TestCase):
    def test_generic_engine_without_finish_rejected(self):
        # batch2 原样：只认声明输入、无 finish 分支 -> 整包拒绝并点名。
        violations = static_violations(
            _godot_files(GENERIC_ENGINE), system_declarations=DECL,
            engine="godot4-2d")
        self.assertTrue(any("finish" in v for v in violations), violations)

    def test_finish_sequence_passes_static_gate(self):
        self.assertEqual(static_violations(
            _godot_files(FINISH_SEQUENCE), system_declarations=DECL,
            engine="godot4-2d"), [])

    def test_finish_only_in_test_does_not_count(self):
        test_gd = ("extends SceneTree\nfunc _init():\n"
                   "\tvar raw = FileAccess.get_file_as_string("
                   '"res://src/systems/sys-001/sys-001_system.json")\n'
                   "\tvar decl = JSON.parse_string(raw)\n"
                   "\tmain.se_drive(\"finish\")\n\tquit(0)\n")
        violations = static_violations(
            _godot_files(GENERIC_ENGINE, test_gd),
            system_declarations=DECL, engine="godot4-2d")
        self.assertTrue(any("finish" in v for v in violations), violations)

    def test_direct_won_cheat_rejected_with_sys(self):
        cheat = FINISH_SEQUENCE.replace(
            '\t\tfor i in 3:\n\t\t\t_advance("IN_BTN_PRESS")\n'
            '\t\t_advance("IN_BTN_RELEASE")\n',
            '\t\tse_state = "won"\n')
        violations = static_violations(
            _godot_files(cheat), system_declarations=DECL,
            engine="godot4-2d")
        self.assertTrue(any("直接写终局" in v for v in violations), violations)
        shared = FINISH_SEQUENCE + (
            "func _x():\n\t_shared_state[\"ST_GAME_STATE\"] = \"won\"\n")
        violations = static_violations(
            _godot_files(shared), system_declarations=DECL,
            engine="godot4-2d")
        self.assertTrue(any("直接写终局" in v for v in violations), violations)

    def test_no_main_text_skips_finish_gate(self):
        # 全文不可知不猜：必备文件门/真实入口运行门兜底，不误放行发布。
        files = _godot_files(FINISH_SEQUENCE)
        files[2] = {"path": "game/src/main.gd"}
        violations = static_violations(
            files, system_declarations=DECL, engine="godot4-2d")
        self.assertFalse(any("finish" in v for v in violations), violations)


def _load_script():
    spec = importlib.util.spec_from_file_location("run_fullchain_godot", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestReworkRecoveryScript(unittest.TestCase):
    def setUp(self):
        if not SCRIPT.is_file():
            self.skipTest(f"local runner script not present: {SCRIPT}")
        self.mod = _load_script()

    def test_rejected_group_needs_redispatch_not_actionable(self):
        grp = {"mutable": False, "delivery": None, "candidate": None,
               "release_rework_receipt": {"rework_id": "r1"},
               "authorization_blocker": "rework_authorization_required",
               "items": {"INTEG-RUNTIME": {"state": "QUEUED"}}}
        self.assertTrue(self.mod.group_needs_rework_redispatch(grp))
        self.assertFalse(self.mod.group_snapshot_actionable(grp))
        # 重派后新授权：mutable 恢复、item QUEUED -> 可返工生产。
        grp2 = dict(grp, mutable=True, release_rework_receipt=None,
                    authorization_blocker=None)
        self.assertFalse(self.mod.group_needs_rework_redispatch(grp2))
        self.assertTrue(self.mod.group_snapshot_actionable(grp2))

    def test_restore_blocked_for_qa_rejected_group(self):
        grp = {"mutable": True, "items": {"INTEG-RUNTIME": {
            "state": "QUEUED",
            "feedback": ["QA-FINAL 阻塞 real_entry_failed：真实入口 "
                         "finish 后状态未达 won"]}}}
        self.assertIsNotNone(self.mod.restore_merged_blocked_reason(
            "TG-INTEG-RUNTIME", grp, {"TG-INTEG-RUNTIME"}))
        # 跨重启：无记账集，feedback 识别同样堵 restore。
        self.assertIsNotNone(self.mod.restore_merged_blocked_reason(
            "TG-INTEG-RUNTIME", grp, set()))
        # 误判 collateral 组（非 QA-FINAL 真缺陷）仍可 restore。
        collateral = {"mutable": True, "items": {"SYS-001": {
            "state": "QUEUED", "feedback": ["reject_total 误判打回恢复"]}}}
        self.assertIsNone(self.mod.restore_merged_blocked_reason(
            "TG-M01", collateral, {"TG-INTEG-RUNTIME"}))

    def test_wave_recovers_dispatch_before_actionable_stop(self):
        src = SCRIPT.read_text(encoding="utf-8")
        recover_at = src.index("recover_dispatch(pending)")
        stop_at = src.index("STOP: 待推进组全不可动")
        self.assertLess(recover_at, stop_at)
        self.assertIn("qa_rejected_groups.add", src)
        self.assertIn("restore_merged_blocked_reason", src)


if __name__ == "__main__":
    unittest.main()

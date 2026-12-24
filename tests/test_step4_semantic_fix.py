from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

from deliberation.adapters.base import AdapterResponse
from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    AuditIssue,
    CanonFactEntry,
    DeliberationStage,
    Step0FormInput,
    Step4AuditReport,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class _StubLeadAdapter:
    """可控的 lead_designer 适配器桩：记录调用并按预设返回补丁。"""

    mode = "mock"
    provider = "stub"
    model = "stub-lead"

    def __init__(self, response: AdapterResponse) -> None:
        self.response = response
        self.calls: list[Dict[str, Any]] = []

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
    ) -> AdapterResponse:
        self.calls.append({"task_kind": task_kind, "system_prompt": system_prompt, "payload": user_payload})
        return self.response


def _ok_patch(payload: Dict[str, Any]) -> AdapterResponse:
    return AdapterResponse(ok=True, payload=payload, provider="stub", model="stub-lead", calls_used=1)


def _failed() -> AdapterResponse:
    return AdapterResponse(ok=False, error_message="simulated lead_designer timeout", provider="stub", model="stub-lead", calls_used=1)


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _drive_to_step3_done(eng: DeliberationEngine, pid: str) -> Any:
    sess = eng.create_project(
        Step0FormInput(
            project_id=pid,
            seed_idea="一键开门 Godot 小游戯：单键点击开门，避开守卫巡逻",
            lead_pillars=["gameplay"],
            ideation_mode="diverge",
        )
    )
    ps = sess.pillar_states[0]
    green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
    sess, fusion = eng.step1_check_fusion(pid, main_card_id=green.card_id, sub_card_ids=[])
    assert fusion.overall == "COMPATIBLE"
    sess = eng.step1_confirm_pillar(pid)
    for p in list(sess.step2.pile_a_proposals):
        action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
        sess = eng.step2_decide_pile_a(pid, proposal_id=p.proposal_id, action=action)
    for c in list(sess.step2.pile_b_conflicts):
        sess = eng.step2_resolve_pile_b(pid, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
    sess = eng.step2_merge_and_verify(pid)
    assert sess.stage == DeliberationStage.STEP2_FROZEN
    return eng.step3_run_tree_fill(pid)


def _inject_semantic_report(eng: DeliberationEngine, pid: str, *, fuse_tripped: bool = False) -> None:
    """伪造一份带语义 issue 的体检报告，模拟真实死循环现场。"""
    sess = eng.get_session(pid)
    sess.canon_entries.append(
        CanonFactEntry(
            canon_id="CANON-SEM-1",
            category="experience",
            name="种子核心体验",
            immutable_facts=["玩家通过单次点击开门推进游戏。"],
        )
    )
    report = Step4AuditReport(
        round_index=len(sess.step4_reports) + 1,
        passed=False,
        fuse_tripped_for_human=fuse_tripped,
        issues=[
            AuditIssue(
                issue_id="ISS-SEM-1",
                layer="4B_EXPERIENCE",
                code="ECHO_CANON_DRIFT",
                severity="BLOCKING",
                target_tree_path="Step3D/understanding_echoes/system",
                message="system.summary 派生出种子不存在的『节奏记忆功能』。",
                suggested_fix="删除节奏记忆功能表述，回到单次点击开门的种子定义。",
            ),
            AuditIssue(
                issue_id="ISS-SEM-2",
                layer="4B_EXPERIENCE",
                code="ECHO_AMBIGUOUS_INTERACTION",
                severity="WARNING",
                target_tree_path="Step3D/understanding_echoes/art",
                message="art.summary 五段情绪可能被误读为多次点击。",
                suggested_fix="明确全程只有一次点击交互，情绪段落只是演出分层。",
            ),
        ],
    )
    sess.step4_reports.append(report)
    eng.store.save_session(sess)


class TestStep4SemanticFix(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="step4_semantic_fix_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_semantic_patch_applied_and_synced(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sem-fix-apply"
        _drive_to_step3_done(eng, pid)
        _inject_semantic_report(eng, pid)

        stub = _StubLeadAdapter(
            _ok_patch(
                {
                    "echo_summaries": {"narrative": "玩家只需一次点击开门，情绪段落为单次点击后的演出分层。"},
                    "canon_facts": {"CANON-SEM-1": ["全程只有一次点击开门交互，无节奏记忆等额外系统。"]},
                    # 未存在的工种 / canon 应被忽略而不是报错
                    "unknown_top_level_key": {"x": 1},
                }
            )
        )
        eng.registry._adapters["lead_designer"] = stub

        sess, report = eng.step4_auto_fix(pid)

        self.assertEqual(len(stub.calls), 1)
        call = stub.calls[0]
        self.assertEqual(call["task_kind"], "step4_semantic_fix")
        sent_codes = {i["code"] for i in call["payload"]["issues"]}
        self.assertEqual(sent_codes, {"ECHO_CANON_DRIFT", "ECHO_AMBIGUOUS_INTERACTION"})
        # echo 补丁落盘，且 reduced_requirements 同步更新（generate_whole_table_echoes 之后应用）
        self.assertEqual(
            sess.step3.understanding_echoes["narrative"].summary,
            "玩家只需一次点击开门，情绪段落为单次点击后的演出分层。",
        )
        self.assertEqual(
            sess.step3.reduced_requirements["narrative"]["understanding_echo"]["summary"],
            "玩家只需一次点击开门，情绪段落为单次点击后的演出分层。",
        )
        entry = next(c for c in sess.canon_entries if c.canon_id == "CANON-SEM-1")
        self.assertEqual(entry.immutable_facts, ["全程只有一次点击开门交互，无节奏记忆等额外系统。"])
        # 补丁后重检：mock 体检员无 issue，报告通过
        self.assertTrue(report.passed)

    def test_semantic_failure_keeps_mechanical_result(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sem-fix-fail"
        sess = _drive_to_step3_done(eng, pid)
        _inject_semantic_report(eng, pid)

        stub = _StubLeadAdapter(_failed())
        eng.registry._adapters["lead_designer"] = stub

        # 模型失败不抛错，正常走完机械修复 + 重检
        sess2, report = eng.step4_auto_fix(pid)
        self.assertEqual(len(stub.calls), 1)
        self.assertTrue(report.passed)
        # echoes 仍是 mock 整表复述产物，未被破坏
        self.assertTrue(all(e.summary.strip() for e in sess2.step3.understanding_echoes.values()))
        entry = next(c for c in sess2.canon_entries if c.canon_id == "CANON-SEM-1")
        self.assertEqual(entry.immutable_facts, ["玩家通过单次点击开门推进游戏。"])

    def test_autofix_cleans_frozen_skeleton_and_all_deliverable_text(self) -> None:
        """冻结骨架与全部交付字段的引擎词必须被机械清洗，语义补丁必须拿到清洗后的骨架。"""
        eng = _make_engine(self._tmp)
        pid = "sem-fix-clean-scope"
        sess = _drive_to_step3_done(eng, pid)
        sk = sess.step2.frozen_skeleton
        assert sk is not None
        sk.milestone_scope = "纯 2D，Godot 4 引擎竖切片"
        sk.root.ten_sec_store_pitch = "用 Unity 做的单键开门小游戏"
        sk.systems[0].brief_goal = "用 Godot 4 引擎执行核心规则"
        sf = next(iter(sess.step3.system_fills.values()))
        sf.entry_trigger = "用 Godot 4 引擎触发本系统"
        sf.experience_intent = "Unity 引擎下的紧张体验"
        sf.system_deliverable.business_rules.append("用 GDScript 写状态机")
        sf.system_deliverable.inputs.append("Godot 4 手柄输入")
        sf.system_deliverable.edge_cases.append("Unity 崩溃时重开")
        if sf.common_deliverables:
            sf.common_deliverables[0].deliverable_spec += " Godot 4 引擎渲染。"
        wf = next(iter(sess.step3.world_fills.values()))
        wf.emotion_beats[0] += "（Godot 4 引擎震动）"
        wf.deliverables[0].deliverable_spec += " Godot 4 引擎演出。"
        eng.store.save_session(sess)
        _inject_semantic_report(eng, pid)

        stub = _StubLeadAdapter(_ok_patch({"echo_summaries": {"system": "单次点击开门，一按即胜。"}}))
        eng.registry._adapters["lead_designer"] = stub

        sess2, report = eng.step4_auto_fix(pid)

        self.assertTrue(report.passed)
        sk2 = sess2.step2.frozen_skeleton
        assert sk2 is not None
        self.assertNotIn("Godot", sk2.milestone_scope)
        self.assertNotIn("Unity", sk2.root.ten_sec_store_pitch)
        self.assertNotIn("Godot", sk2.systems[0].brief_goal)
        self.assertIn("通用表现层", sk2.milestone_scope)
        sf2 = next(iter(sess2.step3.system_fills.values()))
        self.assertNotIn("Godot", sf2.entry_trigger)
        self.assertNotIn("Unity", sf2.experience_intent)
        for field in ("inputs", "business_rules", "edge_cases"):
            joined = " ".join(getattr(sf2.system_deliverable, field))
            self.assertNotIn("Godot", joined)
            self.assertNotIn("GDScript", joined)
            self.assertNotIn("Unity", joined)
        if sf2.common_deliverables:
            self.assertNotIn("Godot", sf2.common_deliverables[0].deliverable_spec)
        wf2 = next(iter(sess2.step3.world_fills.values()))
        self.assertNotIn("Godot", " ".join(wf2.emotion_beats))
        self.assertNotIn("Godot", wf2.deliverables[0].deliverable_spec)
        reduced_dump = repr(sess2.step3.reduced_requirements)
        self.assertNotIn("Godot", reduced_dump)
        self.assertNotIn("Unity", reduced_dump)
        # 语义补丁在清洗后的骨架上运行：不能把旧的 Godot 口径回填给 lead_designer
        self.assertEqual(len(stub.calls), 1)
        payload_sk = stub.calls[0]["payload"]["frozen_skeleton"]
        self.assertNotIn("Godot", payload_sk["milestone_scope"])
        self.assertNotIn("Godot", payload_sk["systems"][0]["brief_goal"])
        self.assertEqual(payload_sk["milestone_scope"], sk2.milestone_scope)

    def test_fuse_relaxed_when_fixable_issues_remain(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sem-fix-fuse"
        _drive_to_step3_done(eng, pid)
        _inject_semantic_report(eng, pid, fuse_tripped=True)

        # 已达原熔断上限 2 轮：旧逻辑直接交人，新逻辑因仍有可修复 issue 继续修补
        sess = eng.get_session(pid)
        sess.step4_patch_rounds = 2
        eng.store.save_session(sess)

        stub = _StubLeadAdapter(_ok_patch({"echo_summaries": {"system": "只保留单次点击开门的种子复述。"}}))
        eng.registry._adapters["lead_designer"] = stub

        sess2, report = eng.step4_auto_fix(pid)
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(sess2.step4_patch_rounds, 3)
        self.assertTrue(report.passed)
        self.assertEqual(
            sess2.step3.understanding_echoes["system"].summary,
            "只保留单次点击开门的种子复述。",
        )

    def test_hard_cap_at_max_rounds_plus_3(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "sem-fix-hardcap"
        _drive_to_step3_done(eng, pid)
        _inject_semantic_report(eng, pid, fuse_tripped=True)

        # 硬顶 max_rounds+3=5：即使仍有可修复 issue 也必须熔断交人
        sess = eng.get_session(pid)
        sess.step4_patch_rounds = 5
        eng.store.save_session(sess)

        stub = _StubLeadAdapter(_ok_patch({"echo_summaries": {"system": "不应被应用"}}))
        eng.registry._adapters["lead_designer"] = stub

        sess2, report = eng.step4_auto_fix(pid)
        self.assertEqual(len(stub.calls), 0)
        self.assertTrue(report.fuse_tripped_for_human)
        self.assertEqual(sess2.stage, DeliberationStage.STEP5_AWAITING_SIGNOFF)
        self.assertEqual(sess2.step4_patch_rounds, 5)


if __name__ == "__main__":
    unittest.main()

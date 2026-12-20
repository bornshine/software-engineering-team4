from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import DeliberationStage, Step0FormInput

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


def _prepare_step2_ready(eng: DeliberationEngine, project_id: str) -> Any:
    sess = eng.create_project(
        Step0FormInput(
            project_id=project_id,
            seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
            lead_pillars=["narrative"],
            ideation_mode="diverge",
        )
    )
    ps = sess.pillar_states[0]
    green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
    sess, fusion = eng.step1_check_fusion(project_id, main_card_id=green.card_id, sub_card_ids=[])
    assert fusion.overall == "COMPATIBLE"
    sess = eng.step1_confirm_pillar(project_id)
    for p in list(sess.step2.pile_a_proposals):
        action = "ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG"
        sess = eng.step2_decide_pile_a(project_id, proposal_id=p.proposal_id, action=action)
    for c in list(sess.step2.pile_b_conflicts):
        sess = eng.step2_resolve_pile_b(
            project_id, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY"
        )
    sess = eng.step2_merge_and_verify(project_id)
    assert sess.stage == DeliberationStage.STEP2_FROZEN
    return sess


class _RecordingAdapter:
    mode = "mock"

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.role = getattr(inner, "role", "recording")
        self.provider = getattr(inner, "provider", "mock")
        self.model = getattr(inner, "model", "recording")
        self.kinds: List[str] = []
        self.prompts: Dict[str, str] = {}
        self.payloads: Dict[str, Any] = {}

    def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> Any:
        self.kinds.append(task_kind)
        self.prompts[task_kind] = system_prompt
        self.payloads[task_kind] = user_payload
        return self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)


class TestL1Copywriting(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="delib_copy_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_step3_generates_actual_copy_after_systems_and_art_are_done(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "copy-flow"
        _prepare_step2_ready(eng, pid)
        recorder_narr = _RecordingAdapter(eng.registry._adapters["specialist:narrative"])
        recorder_art = _RecordingAdapter(eng.registry._adapters["specialist:art"])
        recorder_sys = _RecordingAdapter(eng.registry._adapters["specialist:system"])
        eng.registry._adapters["specialist:narrative"] = recorder_narr
        eng.registry._adapters["specialist:art"] = recorder_art
        eng.registry._adapters["specialist:system"] = recorder_sys

        sess = eng.step3_run_tree_fill(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP3_FILLED)

        # 1) 文案阶段确实在玩法/美术/音频填完之后调用，且提示词明确要求真正写文案而非写条款
        self.assertIn("step3_copywriting", recorder_narr.kinds)
        prompt = recorder_narr.prompts.get("step3_copywriting", "")
        for kw in ("文案主笔", "角色名册", "不是写抽象的叙事需求条款", "LORE_LIGHT", "scene_id", "界面与提示文案"):
            self.assertIn(kw, prompt)
        payload = recorder_narr.payloads.get("step3_copywriting", {})
        self.assertTrue(payload.get("scenes"))
        self.assertTrue(payload.get("systems"))
        self.assertIn("narrative_global_constraints", payload.get("root", {}))
        first_scene = payload["scenes"][0]
        self.assertIn("emotion_beats", first_scene)
        self.assertIn("existing_deliverables", first_scene)
        self.assertTrue(any(d.get("spec_excerpt") for d in first_scene["existing_deliverables"]))

        # 2) 各工种提示词升级为具体写作标准，而不是一句 JSON 模板
        sys_prompts = " ".join(recorder_sys.prompts.values())
        self.assertIn("程序系统纯需求专家", sys_prompts)
        self.assertIn("写作要求", sys_prompts)
        art_prompts = " ".join(recorder_art.prompts.values())
        self.assertIn("美术视觉纯需求专家", art_prompts)
        self.assertIn("玩家一眼能看到什么", art_prompts)

        # 3) 文案并入现有 narrative 需求表格式：全局名册 + 每个场景一份对白与界面文案
        skel = sess.step2.frozen_skeleton
        assert skel is not None
        leaves = [leaf for reg in skel.world_regions for leaf in reg.leaves]
        nar_items = sess.step3.reduced_requirements["narrative"]["stage_deliverables"]
        guide = next(x for x in nar_items if x["req_id"] == "NAR-COPY-GUIDE")
        self.assertIn("角色名册", guide["title"])
        self.assertIn("【角色名册】", guide["deliverable_spec"])
        self.assertTrue(guide["acceptance_criteria"])
        scene_copy_items = [
            x for x in nar_items if str(x["req_id"]).startswith("NAR-COPY-") and x["req_id"] != "NAR-COPY-GUIDE"
        ]
        self.assertEqual(len(scene_copy_items), len(leaves))
        for item in scene_copy_items:
            spec = item["deliverable_spec"]
            self.assertIn("【场景标题】", spec)
            self.assertIn("【开场简报／旁白】", spec)
            self.assertIn("【角色对白】", spec)
            self.assertIn("【界面与提示文案】", spec)
            self.assertTrue(item["acceptance_criteria"])
            for noise in ("ST_", "EVT_", "SYS-", "GDD-", "SCN-", "TBD"):
                self.assertNotIn(noise, spec)
            self.assertEqual(set(item.keys()), {
                "req_id", "tree_path", "title", "linked_gdd_ref", "priority", "size_hint",
                "linked_state_ids", "trigger_event_ids", "canon_refs", "deliverable_spec",
                "acceptance_criteria",
            })
        # 即使原骨架 needs.narrative=false 的场景，也被补上了对白/界面文案
        skipped = next((leaf for leaf in leaves if not leaf.needs.get("narrative", False)), None)
        if skipped is not None:
            wf = sess.step3.world_fills[skipped.scene_id]
            self.assertTrue(any(str(d.req_id).startswith("NAR-COPY-") for d in wf.deliverables))
            self.assertIn("narrative", wf.skipped_disciplines)

        # 4) 主策划案里也能直接读到文案样张；后续体检与冻结交接包仍兼容现有格式
        self.assertIn("全局文案总则", sess.step3.reduced_master_gdd_md)
        self.assertIn("场景文案", sess.step3.reduced_master_gdd_md)
        sess, report = eng.step4_run_audit(pid)
        self.assertTrue(report.passed)
        sess, out_dir, sha = eng.step5_freeze_handoff(pid, approved_by="copy-test")
        self.assertTrue(bool(sha))
        self.assertTrue((Path(out_dir) / "requirements" / "narrative_requirements.yaml").exists())


if __name__ == "__main__":
    unittest.main()

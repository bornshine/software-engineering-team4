from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from deliberation.adapters.base import AdapterResponse
from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    DeliberationStage,
    GameTreeSkeleton,
    Step0FormInput,
)
from deliberation.step2_skeleton import (
    _coerce_merged_skeleton,
    _sanitize_skeleton_dict,
    _skeleton_content_issues,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_engine(tmp_dir: Path) -> DeliberationEngine:
    cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
    cfg["state_root"] = str(tmp_dir / ".deliberation")
    cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
    cfg["handoff_root"] = str(tmp_dir / "handoff")
    return DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)


class _FaultyLeadAdapter:
    """First call returns a broken payload, subsequent calls delegate to the real mock adapter."""

    def __init__(self, inner: Any, task_kind: str, bad_payload: Dict[str, Any]) -> None:
        self.inner = inner
        self.task_kind = task_kind
        self.bad_payload = bad_payload
        self.calls = 0
        self.prompts: List[str] = []
        self.payloads: List[Dict[str, Any]] = []
        self.role = getattr(inner, "role", "lead_designer")
        self.mode = getattr(inner, "mode", "mock")
        self.provider = getattr(inner, "provider", "mock")
        self.model = getattr(inner, "model", "mock-deliberation")

    def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> Any:
        if task_kind == self.task_kind:
            self.calls += 1
            self.prompts.append(system_prompt)
            self.payloads.append(user_payload)
            if self.calls == 1:
                return AdapterResponse(ok=True, payload=self.bad_payload)
        return self.inner.invoke(task_kind, system_prompt, user_payload, **kwargs)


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
        sess = eng.step2_resolve_pile_b(project_id, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
    return sess


class Step2AutoRepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="l1_step2_autorepair_"))

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_sanitize_handles_wrapped_payload_and_bad_field_shapes(self) -> None:
        wrapped = {
            "skeleton": {
                "root": {
                    "commercial_positioning": "x",
                    "ten_sec_store_pitch": "y",
                    "core_experience_promise": "z",
                    "shared_entities": [{"name": "金币"}, {"id": "ENT_2", "name": "恶龙"}],
                },
                "pillar_brief": {"name": "错字段", "description": "多余字段"},
                "systems": {"SYS-001": {"sys_id": "SYS-001", "title": "打工系统"}},
                "world_regions": [{"region_id": "R1", "title": "夜市", "leaves": [{"scene_id": "S1", "title": "开工"}]}],
                "core_loop_overview": "点一下赚一块，攒钱升级，一分钟结算。",
            }
        }
        clean = _sanitize_skeleton_dict(wrapped)
        self.assertEqual(clean["root"]["shared_entities"][0]["entity_id"], "ENT_01")
        self.assertEqual(clean["root"]["shared_entities"][1]["entity_id"], "ENT_2")
        self.assertIsNone(clean["pillar_brief"])
        self.assertEqual(clean["systems"][0]["sys_id"], "SYS-001")
        self.assertEqual(clean["world_regions"][0]["leaves"][0]["scene_id"], "S1")
        skel = GameTreeSkeleton.model_validate(clean)
        self.assertEqual(len(skel.systems), 1)
        self.assertEqual(len(skel.world_regions[0].leaves), 1)

    def test_sanitize_maps_common_llm_field_aliases(self) -> None:
        raw = {
            "root": {
                "positioning": "独立 2D 小游戏",
                "pitch": "一分钟打工变富",
                "core_experience": "越点越富的打工循环",
                "entities": [{"id": "dragon", "name": "穷光蛋恶龙", "description": "主角"}],
                "system_constraints": {"fps": 60},
            },
            "pillar_brief": {
                "name": "项目名占位",
                "description": "描述",
                "design_pillars": ["节奏快", "反馈爽"],
            },
            "symbol_registry": {
                "states": [{"state_id": "ST_COIN", "type": "int", "owner": "SYS-001", "description": "金币"}],
                "events": [{"event_id": "EVT_WORK", "owner": "SYS-001", "description": "开工"}],
                "inputs": [{"input_id": "IN_CLICK", "owner": "SYS-001", "meaning": "点击"}],
            },
            "systems": [
                {"id": "SYS-001", "name": "点击打工", "description": "点击赚金币", "pillar": "gameplay"}
            ],
            "world_regions": [
                {
                    "id": "R1",
                    "name": "夜市工位",
                    "description": "主场景",
                    "scenes": [{"id": "S1", "name": "开工", "description": "开局"}],
                }
            ],
            "core_loop_overview": "点击赚钱、升级工位、一分钟结算。",
        }
        clean = _sanitize_skeleton_dict(raw)
        skel = GameTreeSkeleton.model_validate(clean)
        self.assertEqual(skel.root.ten_sec_store_pitch, "一分钟打工变富")
        self.assertEqual(skel.root.shared_entities[0].entity_id, "dragon")
        self.assertEqual(skel.root.system_global_constraints, {"fps": 60})
        self.assertEqual(skel.pillar_brief.pillar, "gameplay")
        self.assertEqual(skel.pillar_brief.statements, ["节奏快", "反馈爽"])
        self.assertEqual(skel.systems[0].title, "点击打工")
        self.assertEqual(skel.systems[0].brief_goal, "点击赚金币")
        self.assertEqual(skel.world_regions[0].title, "夜市工位")
        self.assertEqual(skel.world_regions[0].leaves[0].title, "开工")
        self.assertEqual(skel.symbol_registry.states[0].id, "ST_COIN")
        self.assertEqual(skel.symbol_registry.events[0].id, "EVT_WORK")
        self.assertEqual(skel.symbol_registry.inputs[0].id, "IN_CLICK")
        self.assertEqual(_skeleton_content_issues(skel), [])

    def test_merge_rewrite_auto_repairs_bad_llm_output(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _prepare_step2_ready(eng, "auto-merge-repair")
        old = sess.step2.current_skeleton
        assert old is not None
        bad = {"root": "不是对象", "systems": [], "world_regions": []}
        lead = _FaultyLeadAdapter(eng.registry._adapters["lead_designer"], "step2_merge_skeleton", bad)
        eng.registry._adapters["lead_designer"] = lead

        sess = eng.step2_merge_and_verify("auto-merge-repair")
        self.assertEqual(sess.stage, DeliberationStage.STEP2_FROZEN)
        self.assertEqual(lead.calls, 2)
        self.assertIn("repair_feedback", lead.payloads[1])
        self.assertIn("上一次合稿输出未通过系统检查", lead.prompts[1])
        self.assertIsNotNone(sess.step2.frozen_skeleton)
        self.assertEqual(sess.step2.last_error, "")

    def test_draft_auto_repairs_empty_skeleton(self) -> None:
        eng = _make_engine(self._tmp)
        pid = "auto-draft-repair"
        sess = eng.create_project(
            Step0FormInput(
                project_id=pid,
                seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原被篡改的往事",
                lead_pillars=["narrative"],
                ideation_mode="diverge",
            )
        )
        ps = sess.pillar_states[0]
        green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
        sess, fusion = eng.step1_check_fusion(pid, main_card_id=green.card_id, sub_card_ids=[])
        self.assertEqual(fusion.overall, "COMPATIBLE")
        empty_payload = {
            "root": {
                "commercial_positioning": "空壳",
                "ten_sec_store_pitch": "空壳",
                "core_experience_promise": "空壳",
                "shared_entities": [],
            },
            "core_loop_overview": "",
            "systems": [],
            "world_regions": [],
        }
        lead = _FaultyLeadAdapter(eng.registry._adapters["lead_designer"], "step2_draft_skeleton", empty_payload)
        eng.registry._adapters["lead_designer"] = lead
        sess = eng.step1_confirm_pillar(pid)
        self.assertEqual(sess.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
        self.assertEqual(lead.calls, 2)
        self.assertIn("repair_feedback", lead.payloads[1])
        skel = sess.step2.current_skeleton
        assert skel is not None
        self.assertTrue(skel.systems)
        self.assertTrue(skel.world_regions)
        self.assertTrue(any(r.leaves for r in skel.world_regions))

    def test_empty_old_skeleton_allows_adding_nodes_but_nonempty_still_rejects_loss(self) -> None:
        eng = _make_engine(self._tmp)
        sess = _prepare_step2_ready(eng, "empty-old-coerce")
        full = sess.step2.current_skeleton
        assert full is not None and sess.boundary is not None
        empty_raw = full.model_dump(mode="json")
        empty_raw["systems"] = []
        empty_raw["world_regions"] = []
        empty_raw["core_loop_overview"] = ""
        empty = GameTreeSkeleton.model_validate(empty_raw)
        merged = _coerce_merged_skeleton(full.model_dump(mode="json"), empty, "v1", sess.boundary)
        self.assertTrue(merged.systems)
        self.assertTrue(merged.world_regions)

        broken = full.model_dump(mode="json")
        broken["systems"] = broken["systems"][:-1]
        with self.assertRaises(ValueError):
            _coerce_merged_skeleton(broken, full, "v2", sess.boundary)


if __name__ == "__main__":
    unittest.main()

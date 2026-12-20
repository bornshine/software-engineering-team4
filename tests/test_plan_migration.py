"""旧批次计划迁移定向回归（2026-12-20 Godot 全链路实证缺口）。

- 显式输入 ID 原样登记，不再派生 IN_IN_* 双前缀；
- 发布契约 superseded 清单承认旧授权 graph 摘要，空清单不改变旧 identity；
- 检查配置写域上限排除 L2-only XINTEG 任务，L2/L3 两侧摘要一致；
- 采用投影计划图时清掉会话残留 XINTEG 镜像任务。
"""
from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from execution_plane.release_contract import ReleaseContract
from se_contracts.check_registry import build_project_check_config
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.hashing import stable_json_sha256
from se_contracts.handoff import load_handoff_bundle
from se_contracts.release_plan import adopt_published_plan_graph
from se_contracts.schemas import SessionState, TaskKind, TaskRecord, TechProfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _contract(**over):
    base = {
        "project_id": "p", "spec_version": "v1", "approval_id": "a",
        "plan_sha256": "a" * 64, "scenario_files": {},
        "scenario_sha256": stable_json_sha256({}),
        "required_groups": ["TG-M01"], "engine": "godot4-2d",
        "godot_cases": [{"id": "outcome", "steps": [
            {"id": "finish", "action": "finish", "before": "playing",
             "after": "won", "outcome": "win"}]}],
        "godot_executable": "/bin/true",
    }
    base.update(over)
    return ReleaseContract.model_validate(base)


class PlanMigrationTest(unittest.TestCase):
    def test_explicit_input_ids_registered_verbatim(self):
        bundle = load_handoff_bundle(FIXTURE)
        contract, _ = build_state_events_contract(bundle)
        for inp in contract.inputs:
            self.assertFalse(inp.id.startswith("IN_IN_"), inp)

    def test_superseded_empty_keeps_identity_and_list_binds(self):
        plain = _contract()
        migrated = _contract(superseded_plan_sha256s=["b" * 64])
        self.assertNotIn("superseded_plan_sha256s", plain.model_dump(mode="json"))
        self.assertIn("superseded_plan_sha256s", migrated.model_dump(mode="json"))
        self.assertNotEqual(plain.identity, migrated.identity)

    def test_check_config_excludes_xinteg_ceilings(self):
        bundle = load_handoff_bundle(FIXTURE)
        session = SessionState(
            project_id=bundle.manifest.project_id,
            spec_version=bundle.manifest.spec_version,
            canonical_sha256=bundle.manifest.canonical_sha256, scope_tier=bundle.manifest.scope_tier, handoff_dir=str(FIXTURE),
            tech_profile=TechProfile(engine_plugin_id="html5-web"),
            tasks={
                "SYS-001": TaskRecord(task_id="SYS-001", title="s", kind=TaskKind.SYS, dev_stage="DEV_STAGE_3", role="ROLE_TECH_LEAD",
                                      writable_paths=["game/src/"]),
                "XINTEG-M01-M02": TaskRecord(task_id="XINTEG-M01-M02", title="x", dev_stage="DEV_STAGE_3", role="ROLE_TECH_LEAD",
                                             kind=TaskKind.INTEG, writable_paths=[]),
            })
        cfg = build_project_check_config(session, bundle, {}, ROOT)
        ceilings = cfg["thresholds"]["write_scope_ceilings"]
        self.assertIn("SYS-001", ceilings)
        self.assertNotIn("XINTEG-M01-M02", ceilings)

    def test_adopt_projected_graph_drops_stale_xinteg(self):
        session = SimpleNamespace(tasks={
            "SYS-001": TaskRecord(task_id="SYS-001", title="s", kind=TaskKind.SYS, dev_stage="DEV_STAGE_3", role="ROLE_TECH_LEAD"),
            "XINTEG-M01-M02": TaskRecord(task_id="XINTEG-M01-M02", title="x", dev_stage="DEV_STAGE_3", role="ROLE_TECH_LEAD",
                                         kind=TaskKind.INTEG, depends_on=["SYS-001"]),
        }, tech_profile=TechProfile(engine_plugin_id="html5-web"),
            canonical_sha256="c" * 64, project_id="p", spec_version="v1")
        plan = {"task_edges": {"SYS-001": []}}
        adopt_published_plan_graph(session, plan, validate=False)
        self.assertNotIn("XINTEG-M01-M02", session.tasks)


if __name__ == "__main__":
    unittest.main()

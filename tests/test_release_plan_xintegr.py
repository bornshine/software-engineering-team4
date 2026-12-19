"""dispatch 409 回归：L2 arch 的 XINTEG 检查点与发布计划任务图。

根因（Godot 全链路 fullchain13）：architecture_compiler 把 XINTEG-*
注入 L2 session、QA-FINAL 额外等它们；e1_planner 把整图抄进
task_edges、publish_plan 原样发布；exec 镜像 session 从 handoff 重建、
没有 XINTEG，validate_published_plan 严格等值比较必 409。arch 开启
（LLM 或确定性回退）即触发，与引擎无关。

口径：发布图按 L3 可见投影（剔 XINTEG）；已落盘旧计划带 XINTEG 边
由校验兼容；arch 给生产任务加的硬依赖只许加不许减、须无环、跨组
依赖须体现在组 depends_on。
"""

from copy import deepcopy
from types import SimpleNamespace as NS
import unittest

from orchestrator.e1_planner import build_e1_plan
from se_contracts.hashing import stable_json_sha256
from se_contracts.release_plan import (
    l3_task_edges,
    publish_plan,
    runtime_task,
    validate_published_plan,
)
from se_contracts.schemas import OrchestratorError, TaskKind, TaskRecord


def _task(tid, kind, deps=(), gdd_ref=None):
    return TaskRecord(task_id=tid, title=tid, kind=kind,
                      dev_stage="DEV_STAGE_2", role="ROLE_SYS_DEV",
                      depends_on=list(deps), gdd_ref=gdd_ref)


def _exec_session():
    """exec 镜像口径：handoff 基线图，无 XINTEG。"""
    tasks = {
        "TECH-001": _task("TECH-001", TaskKind.TECH),
        "SYS-001": _task("SYS-001", TaskKind.SYS, ["TECH-001"], "GDD-M01"),
        "SYS-002": _task("SYS-002", TaskKind.SYS, ["TECH-001"], "GDD-M02"),
        "INTEG-GDD-M01": _task("INTEG-GDD-M01", TaskKind.INTEG, ["SYS-001"]),
        "INTEG-GDD-M02": _task("INTEG-GDD-M02", TaskKind.INTEG, ["SYS-002"]),
        "INTEG-RUNTIME": runtime_task(["SYS-001", "SYS-002"], engine="godot4-2d"),
        "QA-FINAL": _task("QA-FINAL", TaskKind.QA_FINAL,
                          ["INTEG-GDD-M01", "INTEG-GDD-M02", "INTEG-RUNTIME"]),
    }
    return NS(project_id="p", spec_version="v1", canonical_sha256="h" * 64,
              tech_profile=NS(engine_plugin_id="godot4-2d"), tasks=tasks)


def _groups(sys002_deps=("TG-BOOTSTRAP-TECH",)):
    return {
        "TG-BOOTSTRAP-TECH": {"group_id": "TG-BOOTSTRAP-TECH", "required": True,
                              "task_ids": ["TECH-001"], "depends_on": []},
        "TG-M01": {"group_id": "TG-M01", "required": True,
                   "task_ids": ["SYS-001"], "depends_on": ["TG-BOOTSTRAP-TECH"]},
        "TG-M02": {"group_id": "TG-M02", "required": True,
                   "task_ids": ["SYS-002"], "depends_on": sorted(sys002_deps)},
        "TG-INTEG-RUNTIME": {"group_id": "TG-INTEG-RUNTIME", "required": True,
                             "task_ids": ["INTEG-RUNTIME"],
                             "depends_on": ["TG-M01", "TG-M02"]},
    }


def _edges(session):
    return {tid: sorted(t.depends_on) for tid, t in session.tasks.items()}


def _published(session, edges, groups=None):
    plan = {"revision_seq": 1, "groups": groups or _groups(), "task_edges": edges}
    return publish_plan(session, plan)


def _resign(published):
    """绕过 publish 投影、模拟已落盘旧计划：改边后重算 plan_sha。"""
    out = deepcopy(published)
    out["plan_sha256"] = stable_json_sha256(
        {k: v for k, v in out.items() if k != "plan_sha256"})
    return out


class TestXintegrPublishedPlan(unittest.TestCase):
    def setUp(self):
        self.session = _exec_session()

    def test_legacy_plan_with_xintegr_validates(self):
        # fullchain13 实况：旧发布计划含 XINTEG 键 + QA 多等 XINTEG。
        edges = _edges(self.session)
        edges["XINTEG-M01-M02"] = ["SYS-001", "SYS-002"]
        edges["QA-FINAL"] = sorted(edges["QA-FINAL"] + ["XINTEG-M01-M02"])
        legacy = _resign({**_published(self.session, _edges(self.session)),
                          "task_edges": edges})
        self.assertEqual(validate_published_plan(self.session, legacy), legacy)


    def test_l3_task_edges_projection(self):
        self.assertEqual(
            l3_task_edges({"QA-FINAL": ["INTEG-RUNTIME", "XINTEG-A"],
                           "XINTEG-A": ["SYS-001"]}),
            {"QA-FINAL": ["INTEG-RUNTIME"]})


    def test_arch_hard_dep_accepted_when_group_dep_present(self):
        edges = _edges(self.session)
        edges["SYS-002"] = ["SYS-001", "TECH-001"]  # arch 新增硬依赖
        published = _published(
            self.session, edges,
            groups=_groups(sys002_deps=("TG-BOOTSTRAP-TECH", "TG-M01")))
        validate_published_plan(self.session, published)

    def test_arch_hard_dep_without_group_dep_rejected(self):
        edges = _edges(self.session)
        edges["SYS-002"] = ["SYS-001", "TECH-001"]
        published = _published(self.session, edges)  # TG-M02 未等 TG-M01
        with self.assertRaises(OrchestratorError):
            validate_published_plan(self.session, published)

    def test_dropping_baseline_dep_rejected(self):
        for tid, deps in (("SYS-001", []),
                          ("INTEG-RUNTIME", ["SYS-001"]),
                          ("QA-FINAL", ["INTEG-RUNTIME"])):
            edges = _edges(self.session)
            edges[tid] = deps
            with self.assertRaises(OrchestratorError, msg=tid):
                validate_published_plan(
                    self.session, _published(self.session, edges))

    def test_production_dep_on_xintegr_rejected(self):
        edges = _edges(self.session)
        edges["XINTEG-M01-M02"] = ["SYS-001"]
        edges["SYS-002"] = ["TECH-001", "XINTEG-M01-M02"]
        legacy = _resign({**_published(self.session, _edges(self.session)),
                          "task_edges": edges})
        with self.assertRaises(OrchestratorError):
            validate_published_plan(self.session, legacy)

    def test_cycle_rejected(self):
        edges = _edges(self.session)
        edges["SYS-001"] = ["SYS-002", "TECH-001"]
        edges["SYS-002"] = ["SYS-001", "TECH-001"]
        published = _published(
            self.session, edges,
            groups={**_groups(sys002_deps=("TG-BOOTSTRAP-TECH", "TG-M01")),
                    "TG-M01": {"group_id": "TG-M01", "required": True,
                               "task_ids": ["SYS-001"],
                               "depends_on": ["TG-BOOTSTRAP-TECH", "TG-M02"]}})
        with self.assertRaises(OrchestratorError):
            validate_published_plan(self.session, published)

    def test_unknown_extra_task_and_bad_xintegr_trigger_rejected(self):
        for extra in ({"BOGUS-001": ["SYS-001"]},
                      {"XINTEG-X": ["INTEG-RUNTIME"]},
                      {"XINTEG-X": []}):
            edges = {**_edges(self.session), **extra}
            legacy = _resign({**_published(self.session, _edges(self.session)),
                              "task_edges": edges})
            with self.assertRaises(OrchestratorError, msg=str(extra)):
                validate_published_plan(self.session, legacy)


if __name__ == "__main__":
    unittest.main()

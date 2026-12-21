# -*- coding: utf-8 -*-
"""2026-12-21 reject_total 全组停滞两处机制修复的定向测试。

1. scoped reject：显式判责（rejected_task_ids/group_ids）只重开命名组，
   不沿 task_edges 下游闭包推倒全部已合流组（TECH 是 DAG 根，旧闭包
   把 8 组全打回 QUEUED）；无显式判责保持保守全闭包。
2. Godot TECH L1：package.json 不是 Godot 骨架必需件（SSOT
   required_files），无条件要求与 Godot AC 矛盾、触发同指纹硬闸
   死循环；web/html 引擎仍必需。
"""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from execution_plane.rework import release_rework
from se_contracts.deliverable_specs import engine_requires_package_json
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    SessionState,
    TaskKind,
    TaskRecord,
    TechProfile,
)


def _plan_session():
    plan = {
        "groups": {
            "TG-BOOTSTRAP-TECH": {"task_ids": ["TECH-001"], "depends_on": [],
                                  "external_tasks": []},
            "TG-M01": {"task_ids": ["SYS-001"], "depends_on": ["TG-BOOTSTRAP-TECH"],
                       "external_tasks": ["TECH-001"]},
            "TG-INTEG-RUNTIME": {"task_ids": ["INTEG-RUNTIME"],
                                 "depends_on": ["TG-M01"],
                                 "external_tasks": ["SYS-001"]},
        },
        "task_edges": {"SYS-001": ["TECH-001"], "INTEG-RUNTIME": ["SYS-001"]},
        "dispatched": {
            gid: {"items": {tid: {"downstream_intra": []}
                            for tid in entry["task_ids"]}}
            for gid, entry in [
                ("TG-BOOTSTRAP-TECH", {"task_ids": ["TECH-001"]}),
                ("TG-M01", {"task_ids": ["SYS-001"]}),
                ("TG-INTEG-RUNTIME", {"task_ids": ["INTEG-RUNTIME"]}),
            ]
        },
    }
    session = SimpleNamespace(tasks={
        tid: SimpleNamespace(depends_on=deps)
        for tid, deps in plan["task_edges"].items()
    })
    session.tasks["TECH-001"] = SimpleNamespace(depends_on=[])
    return plan, session


class ScopedReleaseReworkTest(unittest.TestCase):
    def test_scoped_root_reject_reopens_only_named_group(self):
        plan, session = _plan_session()
        direct, affected, rebuild_all, source_ids, reset = release_rework(
            plan, session, {"TECH-001", "INTEG-RUNTIME"}, scoped=True)
        self.assertEqual(direct, {"TECH-001", "INTEG-RUNTIME"})
        self.assertEqual(affected, {"TG-BOOTSTRAP-TECH", "TG-INTEG-RUNTIME"})
        self.assertEqual(rebuild_all, set())
        self.assertEqual(reset, {"TECH-001", "INTEG-RUNTIME"})

    def test_unscoped_reject_keeps_full_downstream_closure(self):
        plan, session = _plan_session()
        _direct, affected, rebuild_all, _src, _reset = release_rework(
            plan, session, {"TECH-001"})
        self.assertEqual(affected,
                         {"TG-BOOTSTRAP-TECH", "TG-M01", "TG-INTEG-RUNTIME"})
        self.assertTrue(rebuild_all)

    def test_scoped_unknown_task_affects_nothing(self):
        plan, session = _plan_session()
        _direct, affected, _rb, _src, _reset = release_rework(
            plan, session, {"QA-FINAL"}, scoped=True)
        self.assertEqual(affected, set())


def _tech_report(engine_id, files):
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        manifest_files = []
        for rel, text in files.items():
            path = workdir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            manifest_files.append(
                ArtifactFile(path=rel, sha256=compute_file_sha256(path)))
        session = SessionState(
            project_id="p1", spec_version="v1.0.0", canonical_sha256="0" * 64,
            scope_tier="S", handoff_dir="handoff",
            tech_profile=TechProfile(engine_plugin_id=engine_id),
        )
        task = TaskRecord(
            task_id="TECH-001", title="tech", kind=TaskKind.TECH,
            dev_stage="DEV_STAGE_1", role="tech",
            writable_paths=["game/"],
        )
        manifest = ArtifactManifest(task_id="TECH-001", attempt=1,
                                    files=manifest_files)
        return run_level1_checks(
            session, SimpleNamespace(), task, manifest, workdir,
            [f.path for f in manifest_files], is_mock_mode=False)


GODOT_FILES = {
    "game/project.godot": (
        'config_version=5\n[application]\n'
        'run/main_scene="res://scenes/main.tscn"\n'),
    "game/scenes/main.tscn": '[gd_scene format=3]\n[node name="Main" type="Node2D"]\n',
    "game/src/main.gd": (
        "extends Node2D\nvar se_state: String = \"playing\"\n"
        "func _ready() -> void:\n\tpass\n"
        "func se_drive(action: String) -> void:\n\tse_state = \"won\"\n"
        + "# substantive skeleton padding\n" * 8),
    "game/tools/scenario_replay.gd": "extends SceneTree\n",
    "game/tools/run_unit_tests.gd": "extends SceneTree\n",
    "game/tools/perf_probe.gd": "extends SceneTree\n",
    "game/tools/save_load_check.gd": "extends SceneTree\n",
}


class GodotTechPackageJsonTest(unittest.TestCase):
    def test_engine_requires_package_json_ssot(self):
        self.assertFalse(engine_requires_package_json("godot4-2d"))
        self.assertTrue(engine_requires_package_json("html5-web"))
        self.assertTrue(engine_requires_package_json("web-canvas-ts"))
        self.assertTrue(engine_requires_package_json("unknown-engine"))

    def test_godot_tech_without_package_json_passes_l1(self):
        report = _tech_report("godot4-2d", GODOT_FILES)
        self.assertNotIn("TECH-001 缺少 game/package.json 工程骨架。",
                         report.failed_checks)
        by_id = {rec.check_id: rec for rec in report.check_records}
        self.assertEqual(by_id["TASK.REQUIRED.OUTPUTS"].result, "PASS")
        self.assertTrue(report.passed, report.failed_checks)

    def test_html_tech_without_package_json_still_fails(self):
        report = _tech_report("html5-web", {
            "game/index.html": '<script src="./src/main.js"></script>\n',
            "game/src/main.js": "export const x = 1;\n" * 20,
        })
        self.assertIn("TECH-001 缺少 game/package.json 工程骨架。",
                      report.failed_checks)
        self.assertFalse(report.passed)


if __name__ == "__main__":
    unittest.main()

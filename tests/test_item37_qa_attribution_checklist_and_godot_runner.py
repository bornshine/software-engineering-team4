"""Item 37 regression tests:

1. QA-FINAL L2 finding attribution:
   - path normalization strips ``res://``, ``::symbol`` and ``:line``;
   - suspect upstream task + its write domain wins (``game/src/main.gd`` +
     ``INTEG-RUNTIME`` -> ``TG-INTEG-RUNTIME``), never intercepted by the
     bootstrap group's broad ``game/`` scope;
   - a path outside the suspect's write domain (``game/tools/run_unit_tests.gd``)
     follows real path ownership to ``TG-BOOTSTRAP-TECH``;
   - non-skeleton groups outrank skeleton groups and results are stable/deduped.
2. QA-FINAL rework checklist keeps all findings (up to >= 12) with full
   detail/suggested_fix and a complete text payload, and the complete checklist
   is injected into both rework production and single-group review context.
3. The generic Godot 4 ``game/tools/run_unit_tests.gd`` template discovers and
   executes ``tests/systems`` + ``tests/integration`` scripts (SceneTree via
   headless child process, RefCounted via run()/test_*()), and real Godot
   headless runs return exit 0 for all-pass and non-zero for a failing test.
"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from execution_plane.service import ExecutionService
from execution_plane._service_produce import (
    QA_FINAL_REWORK_CHECKLIST_TITLE,
    _compose_previous_feedback,
    _qa_final_checklist_feedback_entry,
)
from execution_plane._service_review import _item_previous_feedback_with_checklist
from execution_plane._service_total import (
    QA_FINAL_REWORK_CHECKLIST_FINDINGS_MAX,
    QA_FINAL_REWORK_CHECKLIST_LIMIT,
    build_qa_final_rework_checklist,
)
from execution_plane.total_merger import TotalMerger, _projection_norm_rel
from se_contracts.hashing import stable_json_sha256  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
BOOT = "TG-BOOTSTRAP-TECH"
INTEG = "TG-INTEG-RUNTIME"
PROJECT = "proj-item37"
SPEC = "v1.0.0"


def _published_plan():
    return {
        "published_plan": {
            "plan_sha256": "p" * 64,
            "groups": {
                BOOT: {
                    "group_id": BOOT,
                    "group_kind": "bootstrap",
                    "task_ids": ["TECH-001"],
                    "item_policies": {
                        "TECH-001": {
                            "task_id": "TECH-001",
                            "write_scope": ["game/"],
                        }
                    },
                },
                INTEG: {
                    "group_id": INTEG,
                    "group_kind": "integration",
                    "task_ids": ["INTEG-RUNTIME"],
                    "item_policies": {
                        "INTEG-RUNTIME": {
                            "task_id": "INTEG-RUNTIME",
                            "write_scope": [
                                "game/project.godot",
                                "game/scenes/",
                                "game/scripts/",
                                "game/src/main.gd",
                                "game/tests/integration/",
                            ],
                        }
                    },
                },
            },
        }
    }


def _qa_report(findings):
    return {
        "schema_version": "qa_final_report/v2",
        "project_id": PROJECT,
        "spec_version": SPEC,
        "passed": False,
        "release_eligible": False,
        "blocking_reasons": ["l2_qa_failed"],
        "release_blockers": [],
        "verification_mode": "real",
        "rework_generation": 11,
        "l2_report": {
            "decision": "FAIL",
            "reviewer_model": "reviewer-item37",
            "summary": "QA-FINAL 终检未通过",
            "notes": ["终检发现 4 条缺陷"],
            "findings": findings,
        },
    }


class QaFinalFindingAttributionTest(unittest.TestCase):
    def _project(self, findings):
        plan = _published_plan()
        with tempfile.TemporaryDirectory(prefix="item37-attr-") as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda pid, spec: plan,
            )
            row = {
                "project_id": PROJECT,
                "spec_version": SPEC,
                "qa_final_report": _qa_report(findings),
                "rework_generation": 11,
                "expected_groups": [BOOT, INTEG],
            }
            return merger._project_qa_summary(row)

    def test_path_normalization_strips_res_symbol_and_line(self) -> None:
        self.assertEqual(
            _projection_norm_rel("res://game/src/main.gd::_render_hud"),
            "game/src/main.gd",
        )
        self.assertEqual(
            _projection_norm_rel("game\\src\\main.gd:42"),
            "game/src/main.gd",
        )
        self.assertEqual(
            _projection_norm_rel("./game/src/main.gd:42:7"),
            "game/src/main.gd",
        )

    def test_suspect_write_domain_and_path_owner_attribution(self) -> None:
        findings = [
            {
                "ac_id": "QA-FINAL-AC1",
                "failure_category": "STATE_INDISTINCT",
                "failing_symbol_or_path": "game/src/main.gd::_render_hud",
                "evidence": "待机提示未在 PLAYING 清除",
                "fix_hint": "仅在 READY 显示提示",
                "suspect_upstream_task_id": "INTEG-RUNTIME",
            },
            {
                "ac_id": "QA-FINAL-AC1",
                "failure_category": "OTHER",
                "failing_symbol_or_path": "res://game/src/main.gd:88::_process",
                "evidence": "帧序号未推进",
                "fix_hint": "由 6~8fps 节拍推进帧序号",
                "suspect_upstream_task_id": "INTEG-RUNTIME",
            },
            {
                "ac_id": "QA-FINAL-AC1",
                "failure_category": "AUDIO_TIMING_OR_CLIP",
                "failing_symbol_or_path": "game/src/main.gd::_render_audio",
                "evidence": "未接入音频反馈模块",
                "fix_hint": "接入独立音频通路并实现闪避",
                "suspect_upstream_task_id": "INTEG-RUNTIME",
            },
            {
                "ac_id": "QA-FINAL-AC1",
                "failure_category": "SCENARIO_ASSERT",
                "failing_symbol_or_path": "game/tools/run_unit_tests.gd",
                "evidence": "单元测试入口未执行系统测试",
                "fix_hint": "发现并执行全部系统与集成测试",
                "suspect_upstream_task_id": "INTEG-RUNTIME",
            },
        ]
        qa = self._project(findings)
        self.assertIsNotNone(qa)
        got = qa.get("l2_findings") or []
        self.assertEqual(len(got), 4)
        self.assertEqual(
            [f["path"] for f in got[:3]],
            ["game/src/main.gd", "game/src/main.gd", "game/src/main.gd"],
        )
        self.assertEqual(
            [f["group_id"] for f in got[:3]],
            [INTEG, INTEG, INTEG],
        )
        self.assertEqual(got[3]["path"], "game/tools/run_unit_tests.gd")
        self.assertEqual(got[3]["group_id"], BOOT)
        self.assertEqual(
            qa.get("suggested_reject_groups"),
            [INTEG, BOOT],
        )

    def test_non_skeleton_group_not_intercepted_by_bootstrap_prefix(self) -> None:
        qa = self._project(
            [
                {
                    "ac_id": "AC-1",
                    "failure_category": "ENTRY",
                    "failing_symbol_or_path": "game/src/main.gd",
                    "evidence": "入口逻辑缺失",
                    "fix_hint": "修复入口",
                    "suspect_upstream_task_id": "",
                }
            ]
        )
        findings = qa.get("l2_findings") or []
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["group_id"], INTEG)
        self.assertEqual(qa.get("suggested_reject_groups"), [INTEG])


def _long_finding(index: int, detail_len: int = 480, fix_len: int = 180):
    detail = f"第{index}条终检缺陷：" + ("甲" * detail_len)
    fix = f"第{index}条修复建议：" + ("乙" * fix_len)
    return {
        "group_id": INTEG,
        "ac_id": f"QA-FINAL-AC{index}",
        "category": f"CAT_{index}",
        "path": f"game/src/main.gd::_func_{index}",
        "detail": detail,
        "suggested_fix": fix,
    }


class QaFinalReworkChecklistTest(unittest.TestCase):
    def test_four_long_findings_are_fully_kept_without_truncation(self) -> None:
        source = [_long_finding(i) for i in range(1, 5)]
        checklist = build_qa_final_rework_checklist(
            INTEG, 11, "终检 4 条缺陷必须同时修复", source
        )
        findings = checklist["l2_findings"]
        self.assertEqual(len(findings), 4)
        for got, want in zip(findings, source):
            self.assertEqual(got["ac_id"], want["ac_id"])
            self.assertEqual(got["category"], want["category"])
            self.assertEqual(got["path"], want["path"])
            self.assertEqual(got["detail"], want["detail"])
            self.assertEqual(got["suggested_fix"], want["suggested_fix"])
            self.assertIn(want["detail"], checklist["text"])
            self.assertIn(want["suggested_fix"], checklist["text"])
        self.assertGreater(len(checklist["text"]), 2000)
        self.assertLessEqual(
            len(json.dumps(checklist, ensure_ascii=False)),
            QA_FINAL_REWORK_CHECKLIST_LIMIT,
        )

    def test_findings_cap_is_at_least_twelve_with_full_text(self) -> None:
        self.assertGreaterEqual(QA_FINAL_REWORK_CHECKLIST_FINDINGS_MAX, 12)
        source = [_long_finding(i, 500, 200) for i in range(1, 15)]
        checklist = build_qa_final_rework_checklist(
            INTEG, 12, "超过 12 条终检缺陷", source
        )
        findings = checklist["l2_findings"]
        self.assertEqual(len(findings), QA_FINAL_REWORK_CHECKLIST_FINDINGS_MAX)
        self.assertGreaterEqual(len(findings), 12)
        for want in source[: len(findings)]:
            self.assertIn(want["detail"], checklist["text"])
            self.assertIn(want["suggested_fix"], checklist["text"])
        self.assertGreater(len(checklist["text"]), 6000)

    def test_checklist_injected_fully_into_production_and_single_group_review(self) -> None:
        source = [_long_finding(i) for i in range(1, 5)]
        checklist = build_qa_final_rework_checklist(
            INTEG, 11, "终检 4 条缺陷必须同时修复", source
        )
        item = {
            "task_id": "INTEG-RUNTIME",
            "source_task_id": "INTEG-RUNTIME",
            "versions": [],
            "feedback": ["单组退回原因"],
            "qa_final_rework_checklist": checklist,
        }
        prev_fb, _rejection = _compose_previous_feedback(item, {})
        joined = "\n".join(str(entry) for entry in prev_fb)
        self.assertTrue(str(prev_fb[0]).startswith(QA_FINAL_REWORK_CHECKLIST_TITLE))
        self.assertIn(checklist["text"], joined)
        for want in source:
            self.assertIn(want["detail"], joined)
            self.assertIn(want["suggested_fix"], joined)

        review_fb = _item_previous_feedback_with_checklist(item)
        review_joined = "\n".join(str(entry) for entry in review_fb)
        self.assertIn(checklist["text"], review_joined)
        for want in source:
            self.assertIn(want["detail"], review_joined)
            self.assertIn(want["suggested_fix"], review_joined)
        self.assertIn(
            QA_FINAL_REWORK_CHECKLIST_TITLE,
            _qa_final_checklist_feedback_entry(item),
        )

    def test_reject_total_persists_all_four_findings_for_group(self) -> None:
        plan = {
            "rework_generation": 11,
            "groups": {INTEG: {"group_id": INTEG, "task_ids": ["INTEG-RUNTIME"]}},
            "dispatched": {
                INTEG: {
                    "group_id": INTEG,
                    "delivery": None,
                    "items": {
                        "INTEG-RUNTIME": {
                            "task_id": "INTEG-RUNTIME",
                            "source_task_id": "INTEG-RUNTIME",
                            "state": "QUEUED",
                            "feedback": ["单组退回"],
                        }
                    },
                }
            },
        }
        service = object.__new__(ExecutionService)
        service._emit = lambda *args, **kwargs: None
        service.remote = None
        source = [_long_finding(i) for i in range(1, 5)]
        result = {
            "action": "reject_total",
            "status": "REWORK",
            "integration": {
                "rework_generation": 11,
                "qa_final": {
                    "l2_findings": [
                        {**f, "group_id": INTEG, "ac_id": f["ac_id"]}
                        for f in source
                    ]
                },
            },
            "rework": {
                "rework_id": "rw-11",
                "rework_generation": 11,
                "affected_groups": [INTEG],
                "task_ids": ["INTEG-RUNTIME"],
            },
        }
        service._apply_total_project_result(
            None,
            (PROJECT, SPEC),
            plan,
            "reject_total",
            {
                "reason": "终检 4 条缺陷必须同时修复",
                "rejected_by": "human_director",
                "audit_id": "audit-11",
                "rejected_tasks": {"INTEG-RUNTIME"},
            },
            result,
            set(),
        )
        saved = plan["dispatched"][INTEG]["items"]["INTEG-RUNTIME"][
            "qa_final_rework_checklist"
        ]
        self.assertEqual(len(saved["l2_findings"]), 4)
        for got, want in zip(saved["l2_findings"], source):
            self.assertEqual(got["detail"], want["detail"])
            self.assertEqual(got["suggested_fix"], want["suggested_fix"])
            self.assertIn(want["detail"], saved["text"])


GODOT_CANDIDATES = (
    Path(r"D:\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64_console.exe"),
)


def _find_godot() -> str:
    for candidate in GODOT_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    for name in ("godot4", "godot", "godot.exe", "godot4.exe"):
        found = shutil.which(name)
        if found:
            return found
    return ""


class GodotUnitTestRunnerTemplateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plugin = importlib.import_module("plugins.engines.godot4-2d.plugin")
        cls.template = cls.plugin.UNIT_TEST_TEMPLATE

    def test_template_discovers_and_executes_tests_not_minimal_smoke(self) -> None:
        template = self.template
        self.assertNotIn("Minimal deterministic smoke test", template)
        for needle in (
            "res://tests/systems",
            "res://tests/integration",
            "OS.execute",
            "OS.get_executable_path",
            '"--headless"',
            '"--script"',
            "run()",
            "test_",
            "discovered",
            "quit(0",
        ):
            self.assertIn(needle, template, needle)
        self.assertIn("game/tools/run_unit_tests.gd", self.plugin.TOOL_FILES)
        self.assertEqual(
            self.plugin.TOOL_FILES["game/tools/run_unit_tests.gd"], template
        )

    @unittest.skipUnless(_find_godot(), "local Godot 4 console executable not available")
    def test_real_godot_headless_exit_codes_for_pass_and_fail(self) -> None:
        godot = _find_godot()
        with tempfile.TemporaryDirectory(prefix="item37-godot-") as tmp:
            root = Path(tmp) / "game"
            (root / "scenes").mkdir(parents=True)
            (root / "src").mkdir(parents=True)
            (root / "tools").mkdir(parents=True)
            (root / "tests" / "systems").mkdir(parents=True)
            (root / "tests" / "integration").mkdir(parents=True)
            (root / "project.godot").write_text(
                'config_version=5\n\n[application]\n\nconfig/name="Item37Mini"\n'
                'run/main_scene="res://scenes/main.tscn"\n'
                'config/features=PackedStringArray("4.2", "GL Compatibility")\n',
                encoding="utf-8",
            )
            (root / "scenes" / "main.tscn").write_text(
                '[gd_scene format=3]\n\n[node name="Main" type="Node2D"]\n',
                encoding="utf-8",
            )
            (root / "src" / "main.gd").write_text(
                "extends Node2D\n", encoding="utf-8"
            )
            (root / "tools" / "run_unit_tests.gd").write_text(
                self.template, encoding="utf-8"
            )
            # SceneTree test runs through an isolated headless child process.
            (root / "tests" / "systems" / "test_pass.gd").write_text(
                'extends SceneTree\n\nfunc _initialize() -> void:\n'
                '\tprint("PASS scene tree test")\n\tquit(0)\n',
                encoding="utf-8",
            )
            # RefCounted test runs in-process via run().
            (root / "tests" / "integration" / "logic_test.gd").write_text(
                'extends RefCounted\n\nfunc run() -> Dictionary:\n'
                '\treturn {"passed": true, "errors": []}\n',
                encoding="utf-8",
            )
            cmd = [
                godot, "--headless", "--no-header", "--path", str(root),
                "--script", "res://tools/run_unit_tests.gd",
            ]
            passed = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=90,
            )
            out = (passed.stdout or "") + "\n" + (passed.stderr or "")
            self.assertEqual(passed.returncode, 0, out[-3000:])
            self.assertIn("discovered=2", out)
            self.assertIn("passed=2", out)
            self.assertIn('"passed":true', out.replace(" ", ""))

            # Add a deliberately failing test: runner must execute it and exit non-zero.
            (root / "tests" / "systems" / "test_fail.gd").write_text(
                'extends RefCounted\n\nfunc test_math() -> bool:\n\treturn false\n',
                encoding="utf-8",
            )
            failed = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=90,
            )
            out2 = (failed.stdout or "") + "\n" + (failed.stderr or "")
            self.assertNotEqual(failed.returncode, 0, out2[-3000:])
            self.assertIn("discovered=3", out2)
            self.assertIn("failed=1", out2)
            self.assertIn("test_fail.gd", out2)


if __name__ == "__main__":
    unittest.main()

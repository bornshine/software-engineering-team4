"""Item 44 / Item 45 Track B regression tests.

Covers:
1. Bounded cross-round rework constraint ledger (INV-5): bounded rounds/chars,
   head+tail clipped assertion summaries, latest passed-test list, two-section
   previous_feedback output and complete total-rejection text retention.
2. Total-merge rejection fingerprints + convergence gate (INV-6): same-failure
   fingerprint twice hard-stops, A->B->A->B oscillation hard-stops on the 4th,
   2-cycle detection in convergence_gate.
3. Level-3 human reject parks with explicit blocking kind
   ``total_rework_exhausted`` and refuses auto ``retryround``.
4. Custom ``retryround`` reason is prefixed and never drops prior failure
   details.
5. Scenario diagnostic classification only counts structurally failed
   scenario cases/gates; ``E8_BUILD_SMOKE_FAILED`` classifies as build_smoke.
6. QA-FINAL rework checklist includes ``release_gate_error`` and appends the
   ledger round.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from execution_plane import StandaloneExecutionRuntime
from execution_plane.service import ExecutionService
from execution_plane._service_review import (
    _check_scenario_signal,
    _overwrite_item_feedback,
    build_item_diagnostic_summary,
)
from execution_plane._service_produce import (
    _compose_previous_feedback,
    _render_qa_final_checklist_from_fields,
)
from execution_plane._service_total import build_qa_final_rework_checklist
from execution_plane.rework import (
    CONVERGENCE_OSCILLATION_WINDOW,
    HARD_PARKED_KINDS,
    convergence_gate,
    failure_fingerprint,
    total_rejection_constraint_entry,
)
from se_contracts.rework_ledger import (
    REWORK_LEDGER_CURRENT_TITLE,
    REWORK_LEDGER_HISTORY_TITLE,
    REWORK_LEDGER_KEY,
    REWORK_LEDGER_MAX_CHARS,
    REWORK_LEDGER_MAX_ROUNDS,
    REWORK_LEDGER_SUMMARY_MAX_CHARS,
    append_round,
    get_passed_tests,
    get_rounds,
    render_history_section,
    summarize_failure,
)
from se_contracts.schemas import OrchestratorError

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
V2_TPL = ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"
BOOT = "TG-BOOTSTRAP-TECH"
TASK = "TECH-001"


def _smoke_failure(code, failed_file, passed_files=(), assertion="assertion failed"):
    test_results = [
        {"file": failed_file, "passed": False, "exit_code": 1},
        *[
            {"file": name, "passed": True, "exit_code": 0}
            for name in passed_files
        ],
    ]
    return {
        "code": code,
        "detail": (
            f"构建冒烟失败: {failed_file}: 测试执行失败 (exit=1) ✖ {assertion}"
        ),
        "evidence": {
            "build_smoke": {
                "evidence": {
                    "error": (
                        f"smoke exit=1: {failed_file}: 测试执行失败 (exit=1) "
                        f"✖ {assertion}"
                    )
                }
            },
            "test_results": test_results,
        },
    }


class ReworkLedgerPureTests(unittest.TestCase):
    def test_ledger_is_bounded_keeps_head_tail_and_drops_old_rounds(self):
        item = {}
        long_summary = (
            "HEAD_ASSERT_" + ("middle-filler " * 200) + "_TAIL_ASSERT"
        )
        for index in range(1, 7):
            append_round(
                item,
                round_no=index,
                kind="screen_rejected",
                failure_category=f"CHECK_{index}",
                failed_tests=[f"tests/test_{index}.test.mjs"],
                assertion_summary=f"HEAD_{index} " + long_summary + f" TAIL_{index}",
                passed_tests=[f"tests/pass_{index}.test.mjs"],
            )
        rounds = get_rounds(item)
        self.assertLessEqual(len(rounds), REWORK_LEDGER_MAX_ROUNDS)
        self.assertEqual(rounds[-1]["round"], 6)
        self.assertEqual(rounds[0]["round"], 6 - len(rounds) + 1)
        self.assertNotIn(1, [entry["round"] for entry in rounds])
        latest_summary = rounds[-1]["assertion_summary"]
        self.assertLessEqual(len(latest_summary), REWORK_LEDGER_SUMMARY_MAX_CHARS)
        self.assertIn("HEAD_6", latest_summary)
        self.assertIn("TAIL_6", latest_summary)
        self.assertTrue(latest_summary.startswith("HEAD_6"))
        self.assertTrue(latest_summary.endswith("TAIL_6"))
        self.assertIn("…", latest_summary)
        self.assertLessEqual(
            len(json.dumps(item[REWORK_LEDGER_KEY], ensure_ascii=False)),
            REWORK_LEDGER_MAX_CHARS,
        )
        self.assertEqual(
            get_passed_tests(item), ["tests/pass_6.test.mjs"]
        )

    def test_history_section_contains_prior_constraints_and_last_passed_tests(self):
        item = {}
        append_round(
            item,
            round_no=1,
            kind="total_reject",
            failure_category="E8_BUILD_SMOKE_FAILED",
            failed_tests=[
                "tests/integration/runtime_integration.test.mjs",
                "tests/integration/main_dom_smoke.test.mjs",
            ],
            assertion_summary="round1 assertion failed",
            passed_tests=["tests/replay.test.mjs"],
        )
        append_round(
            item,
            round_no=2,
            kind="total_reject",
            failure_category="E8_BUILD_SMOKE_FAILED",
            failed_tests=["tests/replay.test.mjs"],
            assertion_summary="round2 replay assertion failed",
            passed_tests=[
                "tests/integration/runtime_integration.test.mjs",
                "tests/integration/main_dom_smoke.test.mjs",
            ],
        )
        history = render_history_section(item, exclude_latest=True)
        self.assertTrue(history.startswith(REWORK_LEDGER_HISTORY_TITLE))
        self.assertIn("第1轮", history)
        self.assertIn("tests/integration/runtime_integration.test.mjs", history)
        self.assertIn("main_dom_smoke.test.mjs", history)
        self.assertIn("上一轮已通过的测试/门", history)
        self.assertIn("runtime_integration.test.mjs", history)
        self.assertIn("main_dom_smoke.test.mjs", history)
        self.assertNotIn("第2轮", history)
        self.assertNotIn("round2 replay assertion failed", history)

    def test_summarize_failure_distinguishes_failing_test_and_keeps_edges(self):
        failure_a = _smoke_failure(
            "E8_BUILD_SMOKE_FAILED",
            "tests/integration/runtime_integration.test.mjs",
            ["tests/replay.test.mjs"],
            "HEAD_ASSERT_A " + ("detail " * 120) + "TAIL_ASSERT_A",
        )
        failure_b = _smoke_failure(
            "E8_BUILD_SMOKE_FAILED",
            "tests/replay.test.mjs",
            ["tests/integration/runtime_integration.test.mjs"],
            "HEAD_ASSERT_B " + ("detail " * 120) + "TAIL_ASSERT_B",
        )
        summary_a = summarize_failure(failure_a)
        summary_b = summarize_failure(failure_b)
        self.assertIn(
            "tests/integration/runtime_integration.test.mjs",
            summary_a["failed_tests"],
        )
        self.assertIn("tests/replay.test.mjs", summary_b["failed_tests"])
        self.assertNotEqual(
            summary_a["fingerprint_message"], summary_b["fingerprint_message"]
        )
        entry_a = total_rejection_constraint_entry(failure_a)
        entry_b = total_rejection_constraint_entry(failure_b)
        self.assertNotEqual(
            entry_a["failure_fingerprint"], entry_b["failure_fingerprint"]
        )
        self.assertIn("tests/replay.test.mjs", summary_a["passed_tests"])
        self.assertIn("HEAD_ASSERT_A", summary_a["assertion_summary"])
        self.assertIn("TAIL_ASSERT_A", summary_a["assertion_summary"])

    def test_convergence_gate_detects_oscillation_and_same_fingerprint(self):
        fp_a = failure_fingerprint(
            error_code="SCREEN_REJECTED",
            failed_check_ids=["AI.REVIEW.v1"],
            message="reason A",
        )
        fp_b = failure_fingerprint(
            error_code="SCREEN_REJECTED",
            failed_check_ids=["AI.REVIEW.v1"],
            message="reason B",
        )
        records = [
            {"fingerprint": fp_a, "artifact_sha256": "1" * 64},
            {"fingerprint": fp_b, "artifact_sha256": "2" * 64},
            {"fingerprint": fp_a, "artifact_sha256": "3" * 64},
            {"fingerprint": fp_b, "artifact_sha256": "4" * 64},
        ]
        self.assertEqual(CONVERGENCE_OSCILLATION_WINDOW, 4)
        gate = convergence_gate(records)
        self.assertIsNotNone(gate)
        self.assertEqual(gate["gate"], "oscillation_2cycle")
        self.assertIsNone(convergence_gate(records[:3]))
        same_records = [
            {"fingerprint": fp_a, "artifact_sha256": "1" * 64},
            {"fingerprint": fp_a, "artifact_sha256": "2" * 64},
        ]
        same_gate = convergence_gate(same_records)
        self.assertEqual(same_gate["gate"], "same_failure_fingerprint")

    def test_server_hard_parked_kinds_uses_shared_rework_constant(self):
        from execution_plane import rework as rework_mod
        from execution_plane import server as server_mod

        self.assertIs(server_mod._HARD_PARKED_KINDS, rework_mod.HARD_PARKED_KINDS)
        self.assertEqual(
            tuple(server_mod._HARD_PARKED_KINDS), tuple(rework_mod.HARD_PARKED_KINDS)
        )
        for kind in (
            "convergence_gate",
            "no_verdict",
            "retry_exhausted",
            "internal_error",
            "total_rework_exhausted",
        ):
            self.assertIn(kind, server_mod._HARD_PARKED_KINDS)
        # total_rework_exhausted 挂起必须被自动波次视为不可再 claim 的硬挂起。
        for kind in ("internal_error", "total_rework_exhausted"):
            item = {
                "task_id": "TECH-001",
                "state": "WAITING_DISPOSITION",
                "blocking": {"kind": kind, "reason": "review required"},
            }
            self.assertTrue(server_mod._is_item_retry_exhausted(item, 3), kind)


class ComposePreviousFeedbackTests(unittest.TestCase):
    def test_two_rounds_a_then_b_third_prompt_has_history_passed_and_new_failure(self):
        failure_a = _smoke_failure(
            "E8_BUILD_SMOKE_FAILED",
            "tests/integration/runtime_integration.test.mjs",
            ["tests/replay.test.mjs"],
            "A_ASSERT failed",
        )
        failure_b = _smoke_failure(
            "E8_BUILD_SMOKE_FAILED",
            "tests/replay.test.mjs",
            [
                "tests/integration/runtime_integration.test.mjs",
                "tests/integration/main_dom_smoke.test.mjs",
            ],
            "B_ASSERT failed",
        )
        item = {"task_id": "INTEG-RUNTIME", "feedback": [], "versions": []}
        _overwrite_item_feedback(
            item,
            failure_a["detail"],
            ledger_entry=total_rejection_constraint_entry(failure_a),
        )
        _overwrite_item_feedback(
            item,
            failure_b["detail"],
            ledger_entry=total_rejection_constraint_entry(failure_b),
        )
        self.assertIn(REWORK_LEDGER_KEY, item)
        group = {
            "last_total_rejection": {
                "status": "TECH_REJECTED",
                "failure": failure_b,
            }
        }
        prev_fb, _rejection = _compose_previous_feedback(
            item, group, is_integ_runtime=True
        )
        joined = "\n".join(str(entry) for entry in prev_fb)
        self.assertIn(REWORK_LEDGER_HISTORY_TITLE, joined)
        self.assertIn("历史已修约束", joined)
        self.assertIn("严禁回归", joined)
        self.assertIn("上一轮已通过的测试/门", joined)
        self.assertIn("tests/integration/runtime_integration.test.mjs", joined)
        self.assertIn("tests/integration/main_dom_smoke.test.mjs", joined)
        self.assertIn(REWORK_LEDGER_CURRENT_TITLE, joined)
        self.assertIn("本轮新失败", joined)
        self.assertIn("B_ASSERT failed", joined)
        self.assertIn("A_ASSERT failed", joined)
        self.assertTrue(
            any(REWORK_LEDGER_CURRENT_TITLE in str(entry) for entry in prev_fb)
        )

    def test_more_complete_total_rejection_text_is_not_dropped(self):
        item = {
            "task_id": "INTEG-RUNTIME",
            "feedback": ["runtime_integration 失败摘要"],
            "versions": [],
        }
        rejection = {
            "status": "TECH_REJECTED",
            "failure": {
                "code": "E8_BUILD_SMOKE_FAILED",
                "detail": (
                    "完整断言头 HEAD_COMPLETE：runtime_integration 失败摘要 "
                    "… FULL_TAIL_ASSERT"
                ),
                "evidence": {},
            },
        }
        prev_fb, _ = _compose_previous_feedback(
            item, {"last_total_rejection": rejection}, is_integ_runtime=True
        )
        joined = "\n".join(str(entry) for entry in prev_fb)
        self.assertIn("FULL_TAIL_ASSERT", joined)
        self.assertIn("HEAD_COMPLETE", joined)
        self.assertIn("总合流退回", joined)

    def test_retryround_custom_reason_prefixes_and_keeps_original_details(self):
        item = {
            "task_id": "TECH-001",
            "feedback": ["原失败明细：断言尾 TAIL_ASSERT"],
            "reject_round": 1, "round_rejects": 4,
            "autorun_retry_count": 1, "machine_failure_streak": 0,
            "failure_fingerprints": [{"fingerprint": "x"}],
            "blocking": {
                "block_id": "BLK-OLD", "kind": "convergence_gate", "round": 2,
            },
        }
        # Only the feedback/ledger contract is exercised here; the service-level
        # retryround path is covered by test_customer_disposition_backend.
        _overwrite_item_feedback(
            item,
            ["自定义说明：先修入口导出", "原失败明细：断言尾 TAIL_ASSERT"],
            ledger_entry={
                "kind": "human_retryround",
                "failure_category": "human_retryround",
                "failed_tests": [],
                "passed_tests": [],
                "assertion_summary": "自定义说明：先修入口导出",
            },
        )
        self.assertEqual(item["feedback"][0], "自定义说明：先修入口导出")
        self.assertIn("原失败明细：断言尾 TAIL_ASSERT", item["feedback"])
        rounds = get_rounds(item)
        self.assertTrue(any("原失败明细" in r["assertion_summary"] for r in rounds))


class QaFinalChecklistAndLedgerTests(unittest.TestCase):
    def test_checklist_includes_release_gate_error_reason_and_renders(self):
        release_gate_error = {
            "reason": "real_entry_failed",
            "detail": "入口断言 click-game-start 期望 playing 实际 ready",
            "evidence": {"stage": "real_entry"},
        }
        checklist = build_qa_final_rework_checklist(
            "TG-INTEG-RUNTIME",
            12,
            "人工终检打回原因",
            [],
            release_gate_error=release_gate_error,
        )
        self.assertIsInstance(checklist.get("release_gate_error"), dict)
        self.assertEqual(
            checklist["release_gate_error"]["reason"], "real_entry_failed"
        )
        self.assertIn("终检前置门失败", checklist["text"])
        self.assertIn("real_entry_failed", checklist["text"])
        self.assertIn("入口断言", checklist["text"])
        rendered = _render_qa_final_checklist_from_fields(checklist)
        self.assertIn("real_entry_failed", rendered)

    def test_reject_total_writes_release_gate_checklist_and_ledger(self):
        plan = {
            "rework_generation": 11,
            "groups": {
                "TG-INTEG-RUNTIME": {
                    "group_id": "TG-INTEG-RUNTIME",
                    "task_ids": ["INTEG-RUNTIME"],
                }
            },
            "dispatched": {
                "TG-INTEG-RUNTIME": {
                    "group_id": "TG-INTEG-RUNTIME",
                    "delivery": None,
                    "items": {
                        "INTEG-RUNTIME": {
                            "task_id": "INTEG-RUNTIME",
                            "source_task_id": "INTEG-RUNTIME",
                            "state": "QUEUED",
                            "feedback": ["旧反馈"],
                        }
                    },
                }
            },
        }
        service = object.__new__(ExecutionService)
        service._emit = lambda *args, **kwargs: None
        service.remote = None
        result = {
            "action": "reject_total",
            "status": "REWORK",
            "integration": {
                "rework_generation": 12,
                "qa_final": {
                    "release_gate_error": {
                        "reason": "real_entry_failed",
                        "detail": "入口点击未到达 won",
                    },
                    "l2_findings": [],
                },
            },
            "rework": {
                "rework_id": "rw-12",
                "rework_generation": 12,
                "affected_groups": ["TG-INTEG-RUNTIME"],
                "task_ids": ["INTEG-RUNTIME"],
            },
        }
        service._apply_total_project_result(
            None,
            ("proj", "v1.0.0"),
            plan,
            "reject_total",
            {
                "reason": "终检前置门失败，需返工",
                "rejected_by": "human_director",
                "audit_id": "audit-12",
                "rejected_tasks": {"INTEG-RUNTIME"},
            },
            result,
            set(),
        )
        item = plan["dispatched"]["TG-INTEG-RUNTIME"]["items"]["INTEG-RUNTIME"]
        checklist = item["qa_final_rework_checklist"]
        self.assertEqual(
            checklist["release_gate_error"]["reason"], "real_entry_failed"
        )
        self.assertIn("real_entry_failed", checklist["text"])
        rounds = get_rounds(item)
        self.assertTrue(
            any(round_["kind"] == "qa_final" for round_ in rounds), rounds
        )


class DiagnosticClassificationTests(unittest.TestCase):
    def test_passed_scenario_case_name_does_not_flip_category(self):
        passed_phrase = (
            "通过用例名 authoritative scenario replay harness returns expected shape"
        )
        item = {
            "task_id": "INTEG-RUNTIME",
            "versions": [],
            "blocking": {"reason": passed_phrase + "；失败用例 runtime_integration.test.mjs"},
        }
        failed_check = {
            "check_id": "AI.REVIEW.v1",
            "result": "FAIL",
            "detail": passed_phrase,
            "evidence": {
                "failed_checks": ["runtime_integration.test.mjs 断言失败"],
            },
        }
        self.assertFalse(_check_scenario_signal([failed_check], item))

        build_rejection = {
            "failure": {
                "code": "E8_BUILD_SMOKE_FAILED",
                "detail": "smoke failed: " + passed_phrase,
                "evidence": {
                    "build_smoke": {
                        "evidence": {
                            "error": (
                                "tests/integration/runtime_integration.test.mjs: "
                                "测试执行失败 ✖ assertion failed\n" + passed_phrase
                            )
                        }
                    }
                },
            }
        }
        summary = build_item_diagnostic_summary(
            item, group_rejection=build_rejection
        )
        self.assertEqual(summary["category"], "build_smoke")
        self.assertNotIn("冻结场景", summary["headline_zh"])

        other_rejection = {
            "failure": {
                "code": "E8_L2_QA_FAILED",
                "detail": passed_phrase,
                "evidence": {},
            }
        }
        summary_other = build_item_diagnostic_summary(
            item, group_rejection=other_rejection
        )
        self.assertNotEqual(summary_other["category"], "scenario_replay")

    def test_real_structured_scenario_failure_still_classified(self):
        checks = [{
            "check_id": "SYS.SCENARIO.REPLAY",
            "result": "FAIL",
            "detail": "场景回放失败",
            "evidence": {
                "per_scenario_results": [{
                    "scenario_id": "SC-02",
                    "passed": False,
                    "errors": ["SC-02: 期望 x 实际 y"],
                }],
            },
        }]
        item = {"task_id": "T", "versions": [{"checks": checks}]}
        self.assertEqual(
            build_item_diagnostic_summary(item)["category"], "scenario_replay"
        )

    def test_failed_names_list_only_counts_explicit_failures(self):
        item = {
            "task_id": "T",
            "versions": [{
                "checks": [{
                    "check_id": "SYS.L1.v1",
                    "result": "FAIL",
                    "detail": "shared check",
                    "evidence": {
                        "failed_tests": ["tests/unit/foo.test.mjs"],
                        "test_results": [
                            {"file": "scenario replay passed name", "passed": True},
                            {"file": "tests/unit/foo.test.mjs", "passed": False},
                        ],
                    },
                }]
            }],
        }
        self.assertFalse(_check_scenario_signal(item["versions"][0]["checks"], item))


class _RuntimeFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="se-item44-trackb-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _runtime(self):
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.tmp / "state"),
                "execution_templates": [str(V2_TPL)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        session = rt.load_handoff(
            FIXTURE, engine_plugin_id="html5-web", _persist=False
        )
        return rt, session.project_id

    def _dispatch_boot(self, rt, project):
        snap = rt.get_snapshot(project)
        return rt.apply_command(
            project,
            "dispatch",
            {
                "spec_version": snap["spec_version"],
                "group_id": BOOT,
                "plan_revision": snap["plan"]["revision_seq"],
                "command_id": str(uuid4()),
            },
            allow_live=False,
        )

    def _mutate_plan(self, rt, project, mutate):
        with rt._lock:
            session, _bundle = rt._require_project(project)
            key = (session.project_id, session.spec_version)
            with closing(rt.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = rt.service._load(db, key)
                mutate(plan)
                rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(project)
        return rt.get_snapshot(project)

    def _seed_total_reject_candidate(self, rt, project, failure, round_no):
        version_sha = f"{round_no:02d}" * 32
        package_sha = f"{round_no + 20:02d}" * 32

        def _mut(plan):
            grp = plan["dispatched"][BOOT]
            item = grp["items"][TASK]
            versions = list(item.get("versions") or [])
            versions.append({
                "version": len(versions) + 1,
                "sha256": version_sha,
                "files": [{
                    "path": "game/src/main.js",
                    "sha256": "b" * 64,
                    "text": "console.log(1);\n",
                }],
                "checks": [],
            })
            item["versions"] = versions
            grp["candidate"] = {
                "candidate_id": f"cand-{round_no}",
                "package_sha256": package_sha,
                "items": {
                    TASK: {
                        "version": len(versions),
                        "sha256": version_sha,
                        "files": ["game/src/main.js"],
                    }
                },
            }
            grp["delivery"] = {
                "status": "TECH_REJECTED",
                "candidate_id": f"cand-{round_no}",
                "package_sha256": package_sha,
                "failure": failure,
            }
            grp["last_total_rejection"] = {
                "status": "TECH_REJECTED",
                "failure": failure,
                "package_sha256": package_sha,
            }

        self._mutate_plan(rt, project, _mut)

    def _run_total_reject(self, rt, project, failure, *, reason="总合流构建冒烟失败"):
        with rt._lock:
            session, _bundle = rt._require_project(project)
            key = (session.project_id, session.spec_version)
            with closing(rt.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = rt.service._load(db, key)
                grp = plan["dispatched"][BOOT]
                body = {
                    "expected_revision": grp["state_revision"],
                    "reason": reason,
                    "candidate_id": grp["candidate"]["candidate_id"],
                    "package_sha256": grp["candidate"]["package_sha256"],
                    "scope": "item",
                    "target_task_id": TASK,
                    "confidence": 0.95,
                    "failure_code": failure.get("code"),
                    "actor": "deterministic_mock",
                }
                rt.service._rework_action(
                    db, key, plan, grp, session, "total_reject", body
                )
                rt.service._save(db, key, plan)
                db.commit()
        rt.invalidate_snapshot_cache(project)
        return rt.get_snapshot(project)

    def _item(self, snap):
        return snap["groups"][BOOT]["items"][TASK]


class ServiceTotalRejectConvergenceTests(_RuntimeFixture):
    def test_same_fingerprint_total_reject_twice_hard_stops(self):
        rt, project = self._runtime()
        self._dispatch_boot(rt, project)
        failure = _smoke_failure(
            "E8_BUILD_SMOKE_FAILED",
            "tests/integration/runtime_integration.test.mjs",
            ["tests/replay.test.mjs"],
            "repeat assertion failed",
        )
        self._seed_total_reject_candidate(rt, project, failure, 1)
        snap1 = self._run_total_reject(rt, project, failure)
        item1 = self._item(snap1)
        self.assertEqual(item1["state"], "REJECTED_BY_GOD")
        self.assertEqual(len(item1["failure_fingerprints"]), 1)

        self._seed_total_reject_candidate(rt, project, failure, 2)
        snap2 = self._run_total_reject(rt, project, failure)
        item2 = self._item(snap2)
        self.assertEqual(item2["state"], "WAITING_DISPOSITION")
        self.assertEqual(item2["blocking"]["kind"], "convergence_gate")
        self.assertEqual(
            item2["blocking"]["gate"]["gate"], "same_failure_fingerprint"
        )
        self.assertEqual(len(item2["failure_fingerprints"]), 2)
        fingerprints = [e["fingerprint"] for e in item2["failure_fingerprints"]]
        self.assertEqual(fingerprints[0], fingerprints[1])

    def test_abab_oscillation_total_reject_hard_stops_on_fourth(self):
        rt, project = self._runtime()
        self._dispatch_boot(rt, project)
        failure_a = _smoke_failure(
            "E8_BUILD_SMOKE_FAILED",
            "tests/integration/runtime_integration.test.mjs",
            ["tests/replay.test.mjs"],
            "A assertion failed",
        )
        failure_b = _smoke_failure(
            "E8_BUILD_SMOKE_FAILED",
            "tests/replay.test.mjs",
            ["tests/integration/runtime_integration.test.mjs"],
            "B assertion failed",
        )
        sequence = [failure_a, failure_b, failure_a, failure_b]
        for index, failure in enumerate(sequence, 1):
            self._seed_total_reject_candidate(rt, project, failure, index)
            snap = self._run_total_reject(rt, project, failure)
            item = self._item(snap)
            if index < 4:
                self.assertEqual(
                    item["state"], "REJECTED_BY_GOD", (index, item.get("blocking"))
                )
            else:
                self.assertEqual(item["state"], "WAITING_DISPOSITION")
                self.assertEqual(item["blocking"]["kind"], "convergence_gate")
                self.assertEqual(
                    item["blocking"]["gate"]["gate"], "oscillation_2cycle"
                )
                fingerprints = [
                    entry["fingerprint"] for entry in item["failure_fingerprints"]
                ]
                self.assertEqual(len(fingerprints), 4)
                self.assertEqual(fingerprints[0], fingerprints[2])
                self.assertEqual(fingerprints[1], fingerprints[3])
                self.assertNotEqual(fingerprints[0], fingerprints[1])

    def test_level3_reject_kind_total_rework_exhausted_blocks_auto_retryround(self):
        rt, project = self._runtime()
        self._dispatch_boot(rt, project)
        session, _bundle = rt._require_project(project)
        key = (session.project_id, session.spec_version)
        self._mutate_plan(
            rt, project,
            lambda plan: plan["dispatched"][BOOT]["items"][TASK].update({
                "round_rejects": 6,
                "god_reject_count": 6,
                "feedback": ["第 7 次人工打回原因"],
            }),
        )
        with rt._lock:
            with closing(rt.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = rt.service._load(db, key)
                grp = plan["dispatched"][BOOT]
                item = grp["items"][TASK]
                rt.service._record_human_reject(db, key, plan, grp, session, item)
                rt.service._save(db, key, plan)
                db.commit()
        rt.invalidate_snapshot_cache(project)
        snap = rt.get_snapshot(project)
        item = self._item(snap)
        self.assertEqual(item["state"], "WAITING_DISPOSITION")
        self.assertEqual(item["blocking"]["kind"], "total_rework_exhausted")
        self.assertIn("total_rework_exhausted", HARD_PARKED_KINDS)
        grp = snap["groups"][BOOT]
        body = {
            "spec_version": snap["spec_version"],
            "group_id": BOOT,
            "authorization_id": grp["manifest"]["authorization_id"],
            "task_id": TASK,
            "expected_revision": grp["state_revision"],
            "block_id": item["blocking"]["block_id"],
            "reason": "auto retryround should be blocked",
            "approval_mode": "auto",
            "approval_source": "explicit_request:approve_pending",
            "command_id": str(uuid4()),
        }
        with self.assertRaises(OrchestratorError):
            rt.apply_command(project, "retryround", body, allow_live=False)

    def test_retryround_custom_reason_keeps_original_failure_details(self):
        rt, project = self._runtime()
        self._dispatch_boot(rt, project)

        def _mut(plan):
            grp = plan["dispatched"][BOOT]
            item = grp["items"][TASK]
            item["state"] = "WAITING_DISPOSITION"
            item["claim"] = None
            item["feedback"] = ["旧失败明细：断言尾 TAIL_ASSERT"]
            item["blocking"] = {
                "block_id": "BLK-TRACKB-1",
                "task_id": TASK,
                "kind": "convergence_gate",
                "verdict": "REJECT",
                "level": 3,
                "round": 2,
                "round_rejects": 4,
                "reason": "连续返工未收敛，请人工裁决",
                "task_blocked": True,
                "blocked_since": "2026-12-29T00:00:00Z",
                "affected_items": [TASK],
                "affected_tasks": [],
                "affected_groups": [BOOT],
            }
            item["state_revision"] = int(item.get("state_revision") or 0) + 1
            grp["state_revision"] = int(grp.get("state_revision") or 0) + 1

        snap = self._mutate_plan(rt, project, _mut)
        grp = snap["groups"][BOOT]
        out = rt.apply_command(
            project,
            "retryround",
            {
                "spec_version": snap["spec_version"],
                "group_id": BOOT,
                "authorization_id": grp["manifest"]["authorization_id"],
                "task_id": TASK,
                "expected_revision": grp["state_revision"],
                "block_id": "BLK-TRACKB-1",
                "reason": "自定义说明：先修入口导出",
                "command_id": str(uuid4()),
            },
            allow_live=False,
        )
        item = out["groups"][BOOT]["items"][TASK]
        self.assertEqual(item["feedback"][0], "自定义说明：先修入口导出")
        self.assertIn("旧失败明细：断言尾 TAIL_ASSERT", item["feedback"])
        rounds = get_rounds(item)
        self.assertTrue(
            any("旧失败明细" in r["assertion_summary"] for r in rounds), rounds
        )
        self.assertTrue(
            any("自定义说明" in r["assertion_summary"] for r in rounds), rounds
        )


if __name__ == "__main__":
    unittest.main()

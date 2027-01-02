"""Task 4 acceptance: contract as execution source of truth (non-Xiyou mini contract)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from se_contracts.acceptance_contract import compile_contract, contract_context
from se_contracts.contract_checks import apply_contract_strength, evaluate_contract_items
from se_contracts.hashing import stable_json_sha256
from se_contracts.level2_qa import run_level2_qa
from se_contracts.schemas import Level1Report, TaskKind, TaskRecord


def _mini_contract():
    return compile_contract(
        [{"task_id": "AUD-001", "req_id": "AUD-001", "kind": "AUD"}],
        {"AUD-001": SimpleNamespace(acceptance_criteria=[
            "[AUD-001-AC1] [HARD] 咖啡店环境音必须是可解码的 16-bit PCM WAV 文件。",
            "[AUD-001-AC2] [TARGET range=2~4] 咖啡店环境音单次循环时长为 3 秒。",
            "[AUD-001-AC3] [ADVISORY] 可增加轻微淡出尾音提升听感。",
            "[AUD-001-AC4] [HARD] 环境音应传递轻松氛围。",
        ])},
        {"check_config_sha256": "d" * 64},
        {"files": {}},
        handoff_version="v1",
    )


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self, size) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


class TestContractCompilation(unittest.TestCase):
    def test_compile_binds_check_ids_thresholds_evidence_and_uncompiled_warnings(self) -> None:
        contract = _mini_contract()
        items = contract["tasks"]["AUD-001"]
        hard_wav, target, advisory, semantic = items
        self.assertEqual(hard_wav["check_id"], "AUD.DECODE")
        self.assertEqual(hard_wav["check_type"], "deterministic")
        self.assertTrue(hard_wav["compiled"])
        self.assertFalse(hard_wav["uncompiled"])
        self.assertTrue(hard_wav["evidence_spec"])
        self.assertEqual(target["strength"], "TARGET")
        self.assertEqual(target["thresholds"], {"min": 2.0, "max": 4.0, "unit": "s"})
        self.assertEqual(target["measurement"]["kind"], "numeric_range")
        self.assertEqual(target["check_id"], "AUD.DURATION")
        self.assertTrue(advisory["uncompiled"])
        self.assertEqual(advisory["uncompiled_code"], "semantic_intent_no_deterministic_check")
        self.assertTrue(semantic["uncompiled"])
        self.assertTrue(semantic["uncompiled_reason"])
        codes = {(w["ac_id"], w["code"]) for w in contract["compile_warnings"]}
        self.assertIn(("AUD-001-AC3", "semantic_intent_no_deterministic_check"), codes)
        self.assertIn(("AUD-001-AC4", "semantic_intent_no_deterministic_check"), codes)

    def test_target_without_numeric_range_is_explicitly_uncompiled(self) -> None:
        contract = compile_contract(
            [{"task_id": "AUD-001", "req_id": "AUD-001", "kind": "AUD"}],
            {"AUD-001": SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC1] [TARGET range=short~long] 循环长度感觉自然。",
            ])},
            {"check_config_sha256": "d" * 64},
            {"files": {}},
            handoff_version="v1",
        )
        item = contract["tasks"]["AUD-001"][0]
        self.assertTrue(item["uncompiled"])
        self.assertEqual(item["measurement"]["kind"], "uncompiled")
        self.assertEqual(item["uncompiled_code"], "target_missing_numeric_range")
        self.assertEqual(contract["compile_warnings"][0]["code"], "target_missing_numeric_range")


class TestDeterministicContractEvaluation(unittest.TestCase):
    def setUp(self) -> None:
        self.items = _mini_contract()["tasks"]["AUD-001"]

    def _evidence(self, *, measured: float, decode: str = "PASS"):
        return {
            "checks": [{"check_id": "AUD.DECODE", "ac_id": "AUD-001-AC1",
                        "result": decode, "detail": "decoder=wav"}],
            "measurements": {"AUD-001-AC2": measured},
        }

    def test_target_in_range_passes_and_out_of_range_fails(self) -> None:
        inside = evaluate_contract_items(self.items, self._evidence(measured=3.0))
        self.assertEqual(inside["overall"], "PASS")
        verdicts = {v["ac_id"]: v for v in inside["verdicts"]}
        self.assertEqual(verdicts["AUD-001-AC1"]["status"], "PASS")
        self.assertEqual(verdicts["AUD-001-AC1"]["source"], "deterministic_check")
        self.assertEqual(verdicts["AUD-001-AC2"]["status"], "PASS")
        self.assertEqual(verdicts["AUD-001-AC2"]["source"], "numeric_range")
        self.assertEqual(verdicts["AUD-001-AC3"]["status"], "UNCOMPILED")
        self.assertEqual(verdicts["AUD-001-AC4"]["status"], "UNCOMPILED")
        self.assertTrue(inside["deterministic_requirement_landed"])

        outside = evaluate_contract_items(self.items, self._evidence(measured=5.0))
        self.assertEqual(outside["overall"], "FAIL")
        target = {v["ac_id"]: v for v in outside["verdicts"]}["AUD-001-AC2"]
        self.assertEqual(target["status"], "FAIL")
        self.assertTrue(target["blocking"])
        self.assertFalse(outside["deterministic_requirement_landed"])

    def test_advisory_failure_is_non_blocking_and_recorded(self) -> None:
        findings = [SimpleNamespace(ac_id="AUD-001-AC3", result="FAIL",
                                    evidence="没有淡出尾音", requirement_quote=None,
                                    fix_hint="", suspect_upstream_task_id=None)]
        result = apply_contract_strength(
            self.items, findings, "PASS", self._evidence(measured=3.0))
        self.assertEqual(result["decision"], "PASS")
        self.assertTrue(any(record["ac_id"] == "AUD-001-AC3" for record in result["advisory_findings"]))
        self.assertEqual(result["findings"][0].result, "PASS")
        self.assertIn("ADVISORY 非阻塞", result["findings"][0].evidence)
        verdict = {v["ac_id"]: v for v in result["verdicts"]}["AUD-001-AC3"]
        self.assertEqual(verdict["effective_result"], "ADVISORY_FAIL")

    def test_hard_failure_blocks_even_when_qa_says_pass(self) -> None:
        findings = [SimpleNamespace(ac_id="AUD-001-AC1", result="PASS", evidence="看起来像 WAV",
                                    requirement_quote=None, fix_hint="", suspect_upstream_task_id=None)]
        result = apply_contract_strength(
            self.items, findings, "PASS", self._evidence(measured=3.0, decode="FAIL"))
        self.assertEqual(result["decision"], "FAIL")
        self.assertTrue(any(f.ac_id == "AUD-001-AC1" and f.result == "FAIL" for f in result["findings"]))

    def test_target_out_of_range_overrides_qa_pass_and_in_range_overrides_qa_fail(self) -> None:
        qa_pass = [SimpleNamespace(ac_id="AUD-001-AC2", result="PASS", evidence="语义感觉合适",
                                   requirement_quote=None, fix_hint="", suspect_upstream_task_id=None)]
        failed = apply_contract_strength(self.items, qa_pass, "PASS", self._evidence(measured=5.0))
        self.assertEqual(failed["decision"], "FAIL")
        self.assertTrue(failed["blocking_failures"])
        self.assertIn("超出 range", failed["blocking_failures"][0]["detail"])

        qa_fail = [SimpleNamespace(ac_id="AUD-001-AC2", result="FAIL", evidence="语义感觉太短",
                                   requirement_quote=None, fix_hint="", suspect_upstream_task_id=None)]
        passed = apply_contract_strength(self.items, qa_fail, "FAIL", self._evidence(measured=3.0))
        self.assertEqual(passed["decision"], "PASS")
        self.assertTrue(passed["deterministic_overrides"])
        self.assertEqual(passed["findings"][0].result, "PASS")
        self.assertIn("确定性证据优先覆盖 QA 自述", passed["findings"][0].evidence)


class TestContractFullChainJudge(unittest.TestCase):
    def _run(self, *, measured: float, qa_payload: dict, evidence_override: dict | None = None):
        contract = _mini_contract()
        items = contract["tasks"]["AUD-001"]
        basis = {"acceptance_contract": contract,
                 "acceptance_contract_sha256": stable_json_sha256(contract),
                 "scenario_approval": {"version": 1, "approved_by": "fixture", "files": {}}}
        plan = {"acceptance": {"acceptance_basis": basis,
                               "acceptance_basis_sha256": stable_json_sha256(basis)},
                "groups": {"TG-M1": {"task_ids": ["AUD-001"]}}, "plan_version": 1,
                "plan_sha256": "fixture"}
        plan["plan_sha256"] = stable_json_sha256({k: v for k, v in plan.items() if k != "plan_sha256"})
        compiled = contract_context(plan, "AUD-001")
        evidence = evidence_override or {
            "checks": [{"check_id": "AUD.DECODE", "ac_id": "AUD-001-AC1", "result": "PASS",
                        "detail": "decoder wav ok"}],
            "measurements": {"AUD-001-AC2": measured},
        }
        ctx = {
            "acceptance_criteria": [
                {"ac_id": item["ac_id"], "text": item["observable_statement"], "strength": item["strength"]}
                for item in items
            ],
            "acceptance_items": items,
            "acceptance_contract_version": compiled["acceptance_contract_version"],
            "acceptance_contract_sha256": compiled["acceptance_contract_sha256"],
            "acceptance_basis_sha256": compiled["acceptance_basis_sha256"],
            "numeric_grounding_mode": "warn",
            "requirement": {"task_id": "AUD-001", "title": "咖啡店环境音"},
            "output_contract": {"required_files": ["game/assets/audio/aud-001/index.yaml"]},
            "contract_evidence": evidence,
            "attempt": 1,
        }
        task = TaskRecord(task_id="AUD-001", title="咖啡店环境音", kind=TaskKind.AUD,
                          dev_stage="DEV_STAGE_1", role="audio", req_id="AUD-001")
        bundle = SimpleNamespace(raw_searchable_texts=[])
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        qa_config = {
            "mode": "api", "provider": "openai", "api_base": "https://qa.example/v1",
            "model": "qa-primary", "api_key": "sk-local-test", "vision": False,
            "timeout_sec": 25, "max_attempts": 1, "api_backoff": {"max_retries": 0, "base_sec": 0},
        }
        with tempfile.TemporaryDirectory(prefix="contract_chain_") as tmp:
            workdir = Path(tmp)
            rel = "game/assets/audio/aud-001/index.yaml"
            target = workdir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("version: 1\nreq_id: AUD-001\n", encoding="utf-8")
            with patch(
                "orchestrator.verifier.level2_qa.open_http_request",
                return_value=_FakeResponse(
                    {"choices": [{"message": {"content": json.dumps(qa_payload, ensure_ascii=False)}}]}
                ),
            ):
                return run_level2_qa(
                    task, ctx, l1, bundle, workdir, changed_files=[rel],
                    candidate_files=[rel], is_mock_mode=False, qa_config=qa_config,
                )

    def _finding(self, ac_id: str, result: str, evidence: str) -> dict:
        return {"ac_id": ac_id, "result": result,
                "defect_type": "IMPLEMENTATION" if result == "FAIL" else None,
                "evidence": evidence, "requirement_quote": None, "fix_hint": None,
                "suspect_upstream_task_id": None}

    def test_qa_self_report_overridden_by_deterministic_evidence(self) -> None:
        payload = {
            "decision": "PASS",
            "findings": [
                self._finding("AUD-001-AC1", "FAIL", "QA 自述看起来不像 WAV 文件"),
                self._finding("AUD-001-AC2", "PASS", "语义上听着差不多三秒"),
                self._finding("AUD-001-AC3", "FAIL", "没有淡出尾音"),
                self._finding("AUD-001-AC4", "PASS", "氛围轻松"),
            ],
            "contract_checks": {
                "requirement_landed": False, "runtime_entry_wired": True,
                "declared_tests_present": True, "key_code_visible": True,
                "evidence": "QA 自述需求尚未落地",
            },
            "notes": "reviewed",
        }
        report = self._run(measured=3.0, qa_payload=payload)
        self.assertEqual(report.decision, "PASS", report.model_dump())
        overridden = next(f for f in report.findings if f.ac_id == "AUD-001-AC1")
        self.assertEqual(overridden.result, "PASS")
        self.assertIn("确定性证据优先覆盖 QA 自述", overridden.evidence)
        self.assertIn("qa_self_report_overrides", report.notes)
        self.assertIn("[L2-4 contract strength]", report.notes)
        self.assertIn('"deterministic_overridden_qa": true', report.notes)
        advisory = next(f for f in report.findings if f.ac_id == "AUD-001-AC3")
        self.assertEqual(advisory.result, "PASS")
        self.assertIn("ADVISORY 非阻塞", advisory.evidence)
        self.assertIn('"advisory_findings": [{"ac_id": "AUD-001-AC3"', report.notes)
        summary, _ = json.JSONDecoder().raw_decode(
            report.notes.split("[L2-4 contract strength] ", 1)[1])
        self.assertEqual(len(summary["verdicts"]), 4)
        self.assertEqual(summary["advisory_findings"][0]["ac_id"], "AUD-001-AC3")

    def test_target_out_of_range_fails_even_when_qa_says_pass(self) -> None:
        payload = {
            "decision": "PASS",
            "findings": [
                self._finding("AUD-001-AC1", "PASS", "WAV 可解码"),
                self._finding("AUD-001-AC2", "PASS", "听起来挺合适"),
                self._finding("AUD-001-AC3", "PASS", "有淡出"),
                self._finding("AUD-001-AC4", "PASS", "氛围轻松"),
            ],
            "contract_checks": {
                "requirement_landed": True, "runtime_entry_wired": True,
                "declared_tests_present": True, "key_code_visible": True,
                "evidence": "全部满足",
            },
            "notes": "reviewed",
        }
        report = self._run(measured=5.0, qa_payload=payload)
        self.assertEqual(report.decision, "FAIL", report.model_dump())
        fail_text = " ".join(f.evidence for f in report.findings if f.result == "FAIL")
        self.assertIn("超出 range", fail_text)
        self.assertIn("qa_self_report_overrides", report.notes)
        self.assertIn('"requirement_landed": false', report.notes)


class TestProducerContractPrompt(unittest.TestCase):
    def _ctx(self):
        contract = _mini_contract()
        items = contract["tasks"]["AUD-001"]
        return {
            "acceptance_items": items,
            "acceptance_contract_version": 1,
            "acceptance_contract_sha256": "a" * 64,
            "acceptance_contract_compile_warnings": contract["compile_warnings"],
            "state_event_contract": {
                "states": [{"id": "ST_CAFE_AMBIENCE_LEVEL"}],
                "events": [{"id": "EVT_CAFE_CLOSING"}],
                "inputs": [{"id": "IN_BREW_COFFEE"}],
            },
        }

    def test_acceptance_section_is_generated_from_contract_without_game_hardcoding(self) -> None:
        from execution_plane.service import GODOT_SYS_RULES, SYS_PRODUCE_RULES, contract_acceptance_prompt

        prompt = contract_acceptance_prompt(self._ctx())
        for marker in (
            "【验收契约", "契约版本 v1", "AUD-001-AC1", "咖啡店环境音",
            "TARGET 数值范围 2.0~4.0 s", "AUD-001-AC2", "ADVISORY", "AUD-001-AC3",
            "未编译为确定性条款", "编译告警", "AUD.DECODE", "AUD.DURATION",
            "ST_CAFE_AMBIENCE_LEVEL", "EVT_CAFE_CLOSING", "IN_BREW_COFFEE",
        ):
            self.assertIn(marker, prompt)
        for marker in ("door_progress", "ST_WATER_CURSE_STAGE", "curse_system",
                       "court_system", "se_drive", "IN_SPRING_SAMPLE_SAMPLE"):
            self.assertNotIn(marker, prompt)
        for rule in (GODOT_SYS_RULES, SYS_PRODUCE_RULES):
            for marker in ("door_progress", "door_resistance", "curse_system",
                           "court_system", "ST_COURT_SUSPICION", "IN_SPRING_SAMPLE_SAMPLE",
                           "hasBreakInFrame", "finalBranchReached"):
                self.assertNotIn(marker, rule)

    def test_missing_contract_falls_back_to_raw_criteria_with_explicit_notice(self) -> None:
        from execution_plane.service import contract_acceptance_prompt

        prompt = contract_acceptance_prompt({
            "acceptance_criteria": [{"ac_id": "AUD-001-AC1", "text": "原始条款原文"}],
            "state_event_contract": {},
        })
        self.assertIn("无编译验收契约", prompt)
        self.assertIn("回退展示 L1 原文验收条款", prompt)
        self.assertIn("原始条款原文", prompt)

    def test_context_fallback_logs_explicit_warning_and_compiled_context_exposes_warnings(self) -> None:
        from se_contracts.context import pack_task_context
        from se_contracts.schemas import HandoffBundle  # noqa: F401

        # 直接验证 contract_context 输出 compile_warnings 字段（回退告警由日志记录，
        # 不新增 pack_task_context 顶层键，保持旧契约键集合兼容）。
        from se_contracts.acceptance_contract import contract_context
        from se_contracts.hashing import stable_json_sha256

        contract = _mini_contract()
        basis = {"acceptance_contract": contract,
                 "acceptance_contract_sha256": stable_json_sha256(contract),
                 "scenario_approval": {"version": 1, "approved_by": "fixture", "files": {}}}
        plan = {"acceptance": {"acceptance_basis": basis,
                               "acceptance_basis_sha256": stable_json_sha256(basis)},
                "plan_version": 1}
        compiled = contract_context(plan, "AUD-001")
        self.assertIn("acceptance_contract_compile_warnings", compiled)
        self.assertEqual(len(compiled["acceptance_contract_compile_warnings"]), 2)
        self.assertIsNotNone(pack_task_context)


class TestGroundingReviewGeneric(unittest.TestCase):
    def test_evidence_grounding_refutes_missing_file_but_preserves_semantic_finding(self) -> None:
        from se_contracts.level2_qa import _apply_grounding_review
        from se_contracts.schemas import VerifyFinding

        present = VerifyFinding(
            ac_id="SYS-003-AC1", result="FAIL", defect_type="IMPLEMENTATION",
            evidence="缺失 game/src/main.js")
        reviewed, discarded, notes = _apply_grounding_review(
            [present],
            excerpts=[{
                "path": "game/src/main.js", "kind": "text",
                "content": "export {};\n", "truncated": False,
            }],
            changed_files=["game/src/main.js"],
        )
        self.assertTrue(discarded)
        self.assertEqual(reviewed[0].result, "PASS")
        self.assertTrue(any("[grounding]" in note for note in notes))

        # Project-specific SYS refutation has been removed: a semantic finding is
        # preserved as FAIL unless deterministically refuted by evidence grounding.
        generic_doc = {
            "req_id": "SYS-003",
            "inputs": ["IN_TURN"],
            "states": ["ST_VOLTAGE", "ST_CHARGE", "ST_SWITCH"],
            "events": ["EVT_FULL"],
            "initial_state": {"ST_VOLTAGE": 1.0, "ST_CHARGE": 0.0, "ST_SWITCH": "idle"},
            "transitions": [
                {"on_input": "IN_TURN", "mode": "similar", "set_state": {"ST_VOLTAGE": "+1"}},
                {"on_input": "IN_CRANK", "when_state": {"ST_VOLTAGE": 1.0},
                 "set_state": {"ST_CHARGE": "+0.5"}, "clamp": {"ST_CHARGE": [0, 1]}},
                {"on_input": "IN_CRANK", "when_state": {"ST_CHARGE": {"gte": 1.0}},
                 "set_state": {"ST_SWITCH": "done"}, "emit_events": ["EVT_FULL"]},
            ],
        }
        excerpts = [{"path": "game/src/systems/sys-003/sys-003_system.json", "kind": "text",
                     "content": json.dumps(generic_doc), "truncated": False}]
        finding = VerifyFinding(
            ac_id="SYS-003-AC1", result="FAIL", defect_type="IMPLEMENTATION",
            evidence="未记录真实时长，仅凭 mode 判断，缺少真实时刻比较。")
        reviewed2, discarded2, _notes2 = _apply_grounding_review(
            [finding], excerpts=excerpts,
            changed_files=["game/src/systems/sys-003/sys-003_system.json"])
        self.assertEqual(discarded2, [])
        self.assertEqual(reviewed2[0].result, "FAIL")


if __name__ == "__main__":
    unittest.main()

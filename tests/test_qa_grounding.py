"""L2 QA grounding review & E8 harness-injection file-list consistency tests."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.verifier.level2_qa import (
    build_l2_review_messages,
    collect_artifact_excerpts,
    run_level2_qa,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
BOOT = "TG-BOOTSTRAP-TECH"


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


class TestL2QAGrounding(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="qa_grounding_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.task = TaskRecord(
            task_id="TECH-001",
            title="工程骨架",
            kind=TaskKind.TECH,
            dev_stage="DEV_STAGE_2",
            role="ROLE_TECH_DEV",
            req_id="TECH-001",
            priority="P0",
            depends_on=[],
            writable_paths=["game/"],
        )
        self.ctx = {
            "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "满足工程骨架验收"}],
            "attempt": 1,
        }
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.qa_config = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://qa.example/v1",
            "model": "qa-primary",
            "api_key": "sk-local-test",
            "vision": False,
            "timeout_sec": 25,
            "max_attempts": 1,
            "api_backoff": {"max_retries": 0, "base_sec": 0},
        }

    def _write(self, rel: str, text: str) -> str:
        path = self.workdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return rel

    def _run_api(self, changed_files: list[str], content: dict) -> Level2Report:
        with patch(
            "orchestrator.verifier.level2_qa.open_http_request",
            return_value=_FakeResponse(
                {"choices": [{"message": {"content": json.dumps(content, ensure_ascii=False)}}]}
            ),
        ):
            return run_level2_qa(
                self.task,
                self.ctx,
                self.l1,
                self.bundle,
                self.workdir,
                changed_files=changed_files,
                is_mock_mode=False,
                qa_config=self.qa_config,
            )

    def _fake_qa_response(self, evidence: str, *, decision: str = "FAIL") -> dict:
        return {
            "decision": decision,
            "findings": [
                {
                    "ac_id": "TECH-001-AC1",
                    "result": "FAIL",
                    "defect_type": "IMPLEMENTATION",
                    "evidence": evidence,
                    "requirement_quote": None,
                    "fix_hint": "修复后重交。",
                    "suspect_upstream_task_id": None,
                }
            ],
            "notes": "reviewed",
        }

    def test_art_review_scope_and_production(self):
        from execution_plane.service import ART_PRODUCTION_PROMPT

        self.assertIn("极简几何 SVG", ART_PRODUCTION_PROMPT)
        self.task.kind = TaskKind.ART
        prompt = build_l2_review_messages(
            self.task, self.ctx, self.l1, self.workdir, [], vision_enabled=False,
        )[0]["content"]
        for term in ("文件存在", "格式", "尺寸", "index.yaml", "req 覆盖", "状态变体", "REVIEW_REQUIRED"):
            self.assertIn(term, prompt)
        self.assertNotIn("风格违背", prompt)

    def test_art_subjective_rejection_is_review_only(self):
        path = self._write("game/icon.svg", "<svg/>")
        evidence = "尺寸正确，极简风格统一性不足，缺少负空间，视觉节奏混乱"
        response = self._fake_qa_response(evidence)
        self.assertEqual(self._run_api([path], response).decision, "FAIL")
        self.task.kind = TaskKind.ART
        report = self._run_api([path], response)
        self.assertEqual(report.decision, "PASS")
        self.assertEqual(report.findings[0].result, "PASS")
        self.assertIsNone(report.findings[0].defect_type)
        self.assertIn("REVIEW_REQUIRED", report.notes)
        self.assertIn(evidence, report.notes)
        self.assertEqual(self._run_api(["game/absent.svg"], response).decision, "FAIL")

    def test_art_objective_defects_still_block(self):
        self.task.kind = TaskKind.ART
        path = self._write("game/icon.svg", '<svg width="12"/>')
        defect = '尺寸错误，要求 24，实际 width="12"'
        response = self._fake_qa_response("视觉节奏不佳，缺少状态变体 pressed")
        self.assertEqual(self._run_api([path], response).decision, "FAIL")
        response = self._fake_qa_response("负空间不足，" + defect)
        self.assertEqual(self._run_api([path], response).decision, "FAIL")
        response = self._fake_qa_response("视觉节奏不佳")
        response["findings"].extend(self._fake_qa_response(defect)["findings"])
        report = self._run_api([path], response)
        self.assertEqual(report.decision, "FAIL")
        self.assertIn("REVIEW_REQUIRED", report.notes)

    def test_package_script_hallucination_is_discarded_against_excerpt(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "type": "module",
                    "private": True,
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs src/generated/canonical_replay.json",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        build_rel = self._write("game/tools/build_check.mjs", "// build check\n")
        evidence = (
            "[TECH-001] game/package.json 中声明了 `perf`、`saveload-check`、`preview`、`start` 四个脚本，"
            "分别指向 `tools/perf_probe.mjs`、`tools/save_load_check.mjs`、`tools/render_preview.mjs`、"
            "`tools/serve.mjs`，但这四个文件既不在 l1_report.changed_files 的 2 个产出文件中，也不在 "
            "artifact_excerpts 中。`game/tools/build_check.mjs` 自身第 4 项检查会校验 package.json scripts "
            "指向的本地 node 脚本必须存在，因此执行 `npm run build` 会因悬空脚本目标失败，工程骨架不可构建。"
        )
        rep = self._run_api([pkg_rel, build_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(rep.findings, rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertIn("[grounding]", rep.notes)
        self.assertIn("discarded_findings", rep.notes)
        self.assertIn("perf", rep.notes)

    def test_real_dangling_script_still_fails(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "type": "module",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "perf": "node tools/missing.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        build_rel = self._write("game/tools/build_check.mjs", "// build check\n")
        evidence = (
            "game/package.json 声明了 `perf` 脚本指向 `tools/missing.mjs`，"
            "但 `tools/missing.mjs` 不存在，也不在 changed_files 与 artifact_excerpts 中，构成真实悬空脚本。"
        )
        rep = self._run_api([pkg_rel, build_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())
        self.assertTrue(
            any("tools/missing.mjs" in f.evidence for f in rep.findings if f.result == "FAIL"),
            rep.model_dump(),
        )
        self.assertNotIn("discarded_findings", rep.notes)

    def test_real_code_defect_finding_still_fails(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export function createInitialState() { return { inspected: [] }; }\n"
            "export function validateSideEvidence(event) { return event.inspectedFragments.length > 0; }\n",
        )
        evidence = (
            "`game/src/systems/state_reducer.js` 中 `validateSideEvidence` 仅读取 `event.inspectedFragments`，"
            "未与已观察碎片集合比对，调用方可伪造前置，与 SYS-001-AC1 要求不符。"
        )
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())
        self.assertIn("validateSideEvidence", " ".join(f.evidence for f in rep.findings))
        self.assertNotIn("discarded_findings", rep.notes)

    def test_mixed_finding_drops_hallucinated_clause_keeps_real_defect(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export function validateSideEvidence(event) { return event.inspectedFragments.length > 0; }\n",
        )
        evidence = (
            "1) game/package.json 声明 scripts: perf/saveload-check/preview/start 分别指向 "
            "tools/perf_probe.mjs、tools/save_load_check.mjs、tools/render_preview.mjs、tools/serve.mjs，"
            "但 changed_files 与 artifact_excerpts 中均无这些文件，工程骨架悬空。"
            "2) game/src/systems/state_reducer.js 的 validateSideEvidence 只读取 event.inspectedFragments，"
            "未与系统实际观察状态比对，与 SYS-001-AC1 要求不符。"
        )
        rep = self._run_api([pkg_rel, code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        kept_evidence = " ".join(f.evidence for f in fail_findings)
        self.assertIn("state_reducer.js", kept_evidence)
        self.assertIn("validateSideEvidence", kept_evidence)
        self.assertNotIn("perf_probe.mjs", kept_evidence)
        self.assertIn("discarded_findings", rep.notes)

    def test_state_reducer_enum_value_defect_not_discarded_as_missing_file(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = {\n"
            "  ST_PROCESS_STAGE: 'NONE',\n"
            "  ST_VERIFIED_ANCHORS: [false, false, false, false, false],\n"
            "};\n",
        )
        evidence = (
            "但 state_reducer.js 中初始值为 \"ST_PROCESS_STAGE: 'NONE',\"，'NONE' 不在契约枚举内。"
        )
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        kept_evidence = " ".join(f.evidence for f in fail_findings)
        self.assertIn("state_reducer.js", kept_evidence)
        self.assertIn("ST_PROCESS_STAGE", kept_evidence)
        self.assertIn("不在契约枚举内", kept_evidence)
        self.assertNotIn("discarded_findings", rep.notes)

    def test_mixed_field_value_defect_and_hallucinated_package_scripts(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "version": "1.0.0",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = {\n  ST_PROCESS_STAGE: 'NONE',\n};\n",
        )
        evidence = (
            "1) game/package.json 声明了 `perf`、`saveload-check` 两个脚本，分别指向 "
            "`tools/perf_probe.mjs`、`tools/save_load_check.mjs`，但 changed_files 与 "
            "artifact_excerpts 中均无这些文件，工程骨架悬空。"
            "2) 但 state_reducer.js 中初始值为 \"ST_PROCESS_STAGE: 'NONE',\"，'NONE' 不在契约枚举内。"
        )
        rep = self._run_api([pkg_rel, code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        kept_evidence = " ".join(f.evidence for f in fail_findings)
        self.assertIn("state_reducer.js", kept_evidence)
        self.assertIn("ST_PROCESS_STAGE", kept_evidence)
        self.assertIn("不在契约枚举内", kept_evidence)
        self.assertNotIn("perf_probe.mjs", kept_evidence)
        self.assertIn("discarded_findings", rep.notes)

    def test_filename_mention_without_missing_wording_is_not_discarded(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export function validateSideEvidence(event) { return event.inspectedFragments.length > 0; }\n",
        )
        evidence = (
            "game/src/systems/state_reducer.js 中 validateSideEvidence 仅检查 event.inspectedFragments 长度，"
            "未与已观察碎片集合比对，与 SYS-001-AC1 要求不符。"
        )
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        fail_findings = [f for f in rep.findings if f.result == "FAIL"]
        self.assertTrue(fail_findings, rep.model_dump())
        self.assertIn("validateSideEvidence", " ".join(f.evidence for f in fail_findings))
        self.assertNotIn("discarded_findings", rep.notes)

    def test_explicit_missing_file_claim_about_existing_file_is_discarded(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = { ST_PROCESS_STAGE: 'NONE' };\n",
        )
        evidence = "`game/src/systems/state_reducer.js` 不存在，未出现在 changed_files 中。"
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertIn("discarded_findings", rep.notes)
        self.assertIn("state_reducer.js", rep.notes)

    def test_literal_content_hallucination_is_discarded_against_excerpt(self) -> None:
        code_rel = self._write(
            "game/src/systems/state_reducer.js",
            "export const INITIAL_STATE = { ST_PROCESS_STAGE: 'NONE' };\n",
        )
        evidence = "`game/src/systems/state_reducer.js` 包含 \"NOT_A_REAL_TOKEN\"，与实现描述不符。"
        rep = self._run_api([code_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertIn("discarded_findings", rep.notes)

    def test_negative_script_claim_is_not_refuted_as_hallucination(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "job-archive-game",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        evidence = "game/package.json 的 scripts 未包含 `perf` 脚本，无法执行性能验收。"
        rep = self._run_api([pkg_rel], self._fake_qa_response(evidence))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())
        self.assertNotIn("discarded_findings", rep.notes)

    def test_prompt_requires_verbatim_excerpt_evidence(self) -> None:
        pkg_rel = self._write(
            "game/package.json",
            json.dumps(
                {
                    "name": "demo",
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "perf": "node tools/missing.mjs",
                    },
                }
            )
            + "\n",
        )
        build_rel = self._write("game/tools/build_check.mjs", "// build\n")
        msgs = build_l2_review_messages(
            self.task,
            self.ctx,
            self.l1,
            self.workdir,
            [pkg_rel, build_rel],
            vision_enabled=False,
        )
        sys_prompt = msgs[0]["content"]
        self.assertIn("必须逐字引用 artifact_excerpts 或文件清单中的对应片段作为证据", sys_prompt)
        self.assertIn("无法在提供的摘录中直接看到的，只能写入 notes，不得作为 FAIL 依据", sys_prompt)
        self.assertIn("不得臆测未提供的文件内容", sys_prompt)
        payload = json.loads(msgs[1]["content"])
        checks = payload.get("deterministic_checks") or []
        by_script = {item["script"]: item for item in checks if item.get("package_json") == "game/package.json"}
        self.assertTrue(by_script["build"]["target_exists"], by_script)
        self.assertFalse(by_script["perf"]["target_exists"], by_script)
        self.assertIn("game/package.json", [item["path"] for item in payload["artifact_excerpts"]])


_SYS002_SYSTEM = {
    "schema_version": "system/v1",
    "req_id": "SYS-002",
    "inputs": ["IN_PRESS", "IN_RELEASE", "se_drive"],
    "states": ["door_resistance", "door_progress", "se_state"],
    "events": ["EVT_RHYTHM_PENALTY", "EVT_DOOR_OPENED"],
    "initial_state": {"door_resistance": 1.0, "door_progress": 0.0, "se_state": "playing"},
    "transitions": [
        {"on_input": "IN_PRESS", "set_state": {}},
        {"on_input": "IN_RELEASE", "mode": "similar",
         "set_state": {"door_resistance": "+1"}, "emit_events": ["EVT_RHYTHM_PENALTY"]},
        {"on_input": "IN_RELEASE", "mode": "dissimilar", "set_state": {}, "emit_events": []},
        {"on_input": "se_drive", "when_state": {"door_resistance": 1.0},
         "set_state": {"door_progress": "+0.5"}, "clamp": {"door_progress": [0, 1]}},
        {"on_input": "se_drive", "when_state": {"door_resistance": 2.0},
         "set_state": {"door_progress": "+0.25"}, "clamp": {"door_progress": [0, 1]}},
        {"on_input": "se_drive", "when_state": {"door_resistance": {"gte": 3.0}},
         "set_state": {"door_progress": "+0.125"}, "clamp": {"door_progress": [0, 1]}},
        {"on_input": "se_drive", "when_state": {"door_progress": 1.0},
         "set_state": {"se_state": "won"}, "emit_events": ["EVT_DOOR_OPENED"]},
    ],
}


class TestSysContractGrounding(unittest.TestCase):
    """SYS 契约口径反驳：与 sys_guidance 明文矛盾的误杀 clause 剔除，
    真缺陷（未触发/数值不符/无 mode 规则/未冻结覆盖）保留 FAIL。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sys_qa_grounding_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.task = TaskRecord(
            task_id="SYS-002", title="石门系统", kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2", role="ROLE_SYS_DEV", req_id="SYS-002",
            priority="P0", depends_on=[], writable_paths=["game/"],
        )
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.qa_config = {
            "mode": "api", "provider": "openai",
            "api_base": "https://qa.example/v1", "model": "qa-primary",
            "api_key": "sk-local-test", "vision": False,
            "timeout_sec": 25, "max_attempts": 1,
            "api_backoff": {"max_retries": 0, "base_sec": 0},
        }

    def _write_system(self, doc: dict) -> str:
        rel = "game/src/systems/sys-002/sys-002_system.json"
        path = self.workdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return rel

    def _run(self, evidence_by_ac: dict, *, doc=None, numeric_mode="warn",
             replay_passed=True, frozen=True) -> Level2Report:
        rel = self._write_system(doc or _SYS002_SYSTEM)
        ctx = {
            "acceptance_criteria": [
                {"ac_id": ac, "text": "验收"} for ac in evidence_by_ac
            ],
            "attempt": 1,
        }
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={
            "numeric_grounding": {"mode": numeric_mode, "passed": True, "findings": []},
            "sys_replay": {
                "run_mode": "REAL",
                "errors": [] if replay_passed else ["replay failed"],
                "per_scenario_results": [
                    {"scenario_id": "SC-1", "passed": replay_passed, "covers": []}
                ],
            },
        })
        content = {
            "decision": "FAIL",
            "findings": [
                {"ac_id": ac, "result": "FAIL", "defect_type": "IMPLEMENTATION",
                 "evidence": evidence, "requirement_quote": None,
                 "fix_hint": "修复后重交。", "suspect_upstream_task_id": None}
                for ac, evidence in evidence_by_ac.items()
            ],
            "notes": "reviewed",
        }
        with patch(
            "orchestrator.verifier.level2_qa.open_http_request",
            return_value=_FakeResponse(
                {"choices": [{"message": {"content": json.dumps(content, ensure_ascii=False)}}]}
            ),
        ):
            return run_level2_qa(
                self.task, ctx, l1, self.bundle, self.workdir,
                changed_files=[rel], is_mock_mode=False,
                qa_config=self.qa_config, approved_scenarios_frozen=frozen,
            )

    def test_log_miskill_findings_are_refuted(self) -> None:
        # 2026-12-21 resume3b 现场五条 finding 原文（节录）：时长/mode、
        # 约定数值硬编码、se_drive 覆盖/未达 1.0 三类误杀全部剔除。
        report = self._run({
            "SYS-002-AC1": "transitions 的 IN_RELEASE 触发规则未正确记录按压时长。需在 IN_PRESS 时记录起始时间，在 IN_RELEASE 时计算时长。但当前系统仅通过 mode=similar 判断，未实现时长记录逻辑。",
            "SYS-002-AC2": "虽然 transitions 中存在 mode=similar 时触发 EVT_RHYTHM_PENALTY，但该机制依赖于输入模式而非真实时长比较。系统未实现对按压时长的数值记录与比较逻辑，属于虚假触发，违反了业务规则。",
            "SYS-002-AC3": "door_progress 增量（+0.5, +0.25, +0.125）为硬编码常量（0.5, 0.25, 0.125），且未在契约数值注册表中声明。此类数值必须从单一事实源获取，否则视为作弊。此外，因缺乏真实时长判断，整体逻辑链断裂。",
            "SYS-002-AC4": "door_progress 被设置为 +0.5、+0.25、+0.125，但最终状态始终为 0.0。这表明 door_progress 没有达到 1.0 的临界点，因此 se_state 无法切换至 'won'。根本原因在于：1) 推进量过小（最大仅 0.5）；2) 未实现持续推进逻辑（se_drive 输入未被正确循环调用）；3) 缺少对 door_progress 达到 1.0 的检测和状态变更规则。",
            "SYS-002-AC5": "se_drive 输入被用于推进 door_progress，但其行为未与外部接口功能对齐。当前系统未验证其是否真实接收或处理该信号。测试场景均未包含 se_drive 的实际输入动作，导致该 AC 无法被有效覆盖。此外，module_binding.json 未绑定 se_drive 输入，说明接口未完整集成。",
        })
        self.assertEqual(report.decision, "PASS", report.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in report.findings))
        self.assertIn("discarded_findings", report.notes)

    def test_wave31_history_sequence_miskill_is_refuted(self) -> None:
        # 2026-12-21 波31 现场 finding 原文：历史按压序列/跨动作节奏判断
        # 由场景 mode 编码承载；推进量描述与约定一致却被判不符合契约规范。
        report = self._run({
            "SYS-002-AC2": "该逻辑缺失，仅凭 mode=similar 无法保证满足‘连续相似按压’的条件。 此外，系统未维护历史按压序列，无法实现跨动作的节奏判断。",
            "SYS-002-AC3": "sys-002_system.json 中 se_drive 输入的推进量分别为 +0.5、+0.25、+0.125，分别对应 door_resistance=1.0、2.0、≥3.0。 因此，推进量逻辑虽存在，但不符合契约规范。",
        })
        self.assertEqual(report.decision, "PASS", report.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in report.findings))

    def test_wave33_reworded_miskill_is_refuted(self) -> None:
        report = self._run({
            "SYS-002-AC2": "sys-002_system.json 中 IN_RELEASE 仅在 mode=similar 时增加阻力，但未定义‘相似’的判定逻辑。",
            "SYS-002-AC3": "阻力系数变化未影响推进量，违背‘石门开启速度随阻力变化’的要求。",
            "SYS-002-AC4": "sys-002_system.json 中 when_state: {door_progress: 1.0} 触发 se_state 变为 won 并 emit EVT_DOOR_OPENED，但 scenario_replay.gd 在所有测试中 final_state 的 door_progress 均为 0.0，说明系统未实际推进进度。最终状态未达 1.0，无法触发胜利状态。",
        })
        self.assertEqual(report.decision, "PASS", report.model_dump())

    def test_wave34_reworded_miskill_is_refuted(self) -> None:
        report = self._run({
            "SYS-002-AC1": "实际为模式匹配而非真实节奏分析。",
            "SYS-002-AC3": "更严重的是：resistance=1.0 时推进量为 0.5，但未说明如何从 1.0 变为 2.0，且未体现‘进度随阻力变化’的动态反馈。 最终 state 显示 door_progress 仍为 0.0，表明推进未发生。",
            "SYS-002-AC4": "更重要的是，当前 transitions 中无任何路径使 door_progress 从 0.0 升至 1.0，因为 resistance=1.0 时只加 0.5，resistance=2.0 时加 0.25，resistance=3 时加 0.125，三者相加最多 0.875，无法达到 1.0。 因此，door_progress 永远无法达 1.0，状态 won 不可能触发。",
            "SYS-002-AC5": "se_drive 仅在特定 resistance 条件下推进 progress，但未处理 se_state 的状态流转。 此外，module_binding.json 中绑定事件为 EVT_DOOR_OPENED 和 EVT_RHYTHM_PENALTY，但 sys-002_system.json 中并未在 se_state 变为 \"won\" 时发出 EVT_DOOR_OPENED，而是通过 when_state: {door_progress: 1.0} 触发。 然而，由于 door_progress 无法达到 1.0，该事件永不触发。 同时，se_state 仅在 door_progress=1.0 时变为 \"won\"，但未在其他路径中定义，导致接口不一致。",
        })
        self.assertEqual(report.decision, "PASS", report.model_dump())

    def test_wave35_reworded_miskill_is_refuted(self) -> None:
        report = self._run({
            "SYS-002-AC3": "此外，阻力系数从 1.0 到 2.0 时推进量从 0.5 降至 0.25，但未说明如何处理中间状态（如 1.5），导致行为不明确。",
            "SYS-002-AC4": "sys-002_system.json 中 transitions 最后一条规则为当 door_progress=1.0 时设置 se_state=\"won\" 并触发 EVT_DOOR_OPENED。 这表明 AC4 的验证场景设计缺陷，但更重要的是，系统本身未在 door_progress 达到 1.0 时自动完成状态切换，除非有 se_drive 输入，而 se_drive 本应是外部驱动信号，不应依赖用户输入来完成最终进度。",
            "SYS-002-AC5": "根据 requirement，se_drive 是一个输入，但在 transitions 中仅用于推进 door_progress，未定义其语义。 同时，scenario-S05 的 expect.final_state 显示 door_resistance=2.0，但 se_state 仍为 \"playing\"，而 se_drive 本应是控制播放状态的接口，但当前系统中它被用作推进门进度的通用驱动，与 se_state 的管理逻辑冲突。",
        })
        self.assertEqual(report.decision, "PASS", report.model_dump())

    def test_real_penalty_defect_still_fails(self) -> None:
        report = self._run({
            "SYS-002-AC2": "mode=similar 时未触发 EVT_RHYTHM_PENALTY，且 door_resistance 未增加。未记录按压时长。",
        })
        self.assertEqual(report.decision, "FAIL", report.model_dump())
        kept = " ".join(f.evidence for f in report.findings if f.result == "FAIL")
        self.assertIn("未触发", kept)

    def test_wrong_increment_still_fails(self) -> None:
        doc = json.loads(json.dumps(_SYS002_SYSTEM))
        doc["transitions"][3]["set_state"]["door_progress"] = "+0.7"
        report = self._run(
            {"SYS-002-AC3": "se_drive 推进量为 0.7，与约定不符，且为硬编码常量无出处。"},
            doc=doc,
        )
        self.assertEqual(report.decision, "FAIL", report.model_dump())

    def test_duration_claim_kept_without_mode_rule(self) -> None:
        doc = json.loads(json.dumps(_SYS002_SYSTEM))
        doc["transitions"] = [
            t for t in doc["transitions"] if t.get("mode") != "similar"
        ]
        report = self._run(
            {"SYS-002-AC1": "未实现时长记录逻辑，仅通过 mode=similar 判断。"},
            doc=doc,
        )
        self.assertEqual(report.decision, "FAIL", report.model_dump())

    def test_coverage_claim_kept_without_frozen_or_replay(self) -> None:
        evidence = {"SYS-002-AC5": "测试场景均未包含 se_drive 的实际输入动作，导致该 AC 无法被有效覆盖。"}
        self.assertEqual(self._run(evidence, frozen=False).decision, "FAIL")
        self.assertEqual(self._run(evidence, replay_passed=False).decision, "FAIL")
        self.assertEqual(self._run(evidence).decision, "PASS")

    def test_warn_numeric_provenance_not_fail_basis_but_fail_mode_is(self) -> None:
        evidence = {"SYS-002-AC3": "惩罚量 7 为硬编码常量，未在契约数值注册表中声明。"}
        self.assertEqual(self._run(evidence, numeric_mode="warn").decision, "PASS")
        self.assertEqual(self._run(evidence, numeric_mode="fail").decision, "FAIL")

    def test_mixed_finding_keeps_real_defect_clause(self) -> None:
        report = self._run({
            "SYS-002-AC1": "未记录按压时长，仅通过 mode=similar 判断。IN_RELEASE 后 se_state 状态转移错误，提前进入 won。",
        })
        self.assertEqual(report.decision, "FAIL", report.model_dump())
        kept = " ".join(f.evidence for f in report.findings if f.result == "FAIL")
        self.assertIn("状态转移错误", kept)
        self.assertNotIn("未记录按压时长", kept)


class TestE8HarnessInjectionConsistency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e8_injection_consistency_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _build_boot_delivery(self, auth_id: str) -> tuple[dict, dict]:
        files_raw = {
            "game/package.json": json.dumps(
                {
                    "name": PROJECT,
                    "version": "1.0.0",
                    "type": "module",
                    "private": True,
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            "game/index.html": "<!doctype html><html><body><script type=\"module\" src=\"./src/main.js\"></script></body></html>\n",
            "game/styles.css": "body { margin: 0; }\n",
            "game/src/main.js": "export const GAME_BOOT = true;\n" * 40,
            "game/tools/build_check.mjs": "console.log('delivery build');\n",
            "game/tools/run_smoke_tests.mjs": "console.log('delivery test');\n",
            "game/tools/scenario_replay.mjs": "console.log('delivery replay');\n",
        }
        entries = []
        file_hashes = {}
        for rel, text in files_raw.items():
            raw = text.encode("utf-8")
            sha = hashlib.sha256(raw).hexdigest()
            file_hashes[rel] = sha
            entries.append({"path": rel, "sha256": sha, "text": text})
        item_sha = stable_json_sha256(file_hashes)
        artifacts = {
            "TECH-001": {
                "artifact_id": "TECH-001",
                "version": 1,
                "sha256": item_sha,
                "files": entries,
            }
        }
        package = {
            "items": {"TECH-001": {"artifact_version": 1, "sha256": item_sha, "files": file_hashes}},
            "bindings": [],
            "baseline": "injection-consistency-baseline",
            "manifest_sha256": stable_json_sha256({"group_id": BOOT, "files": file_hashes}),
        }
        payload = {
            "group_id": BOOT,
            "authorization_id": auth_id,
            "candidate_id": "cand-boot-injection",
            "package_sha256": stable_json_sha256(package),
            "items": package["items"],
            "bindings": package["bindings"],
            "baseline": package["baseline"],
            "manifest_sha256": package["manifest_sha256"],
            "status": "DELIVERED",
        }
        return payload, artifacts

    def test_post_injection_qa_files_include_injected_tools_and_rewritten_package_json(self) -> None:
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        config = {
            "state_root": str(self.root / "state"),
            "workspace_root": str(self.root / "workspace"),
            "policy": {"max_attempts": 3, "human_spot_check": []},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
            "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        }
        engine = OrchestratorEngine(config, base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator")
        engine.load_project(FIXTURE, engine_plugin_id="html5-web")
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm", "engine_plugin_id": "html5-web"})
        engine.dispatch_ready_groups(PROJECT)
        auth_id = channel.sent_events[-1]["event"]["payload"]["authorization_id"]
        payload, artifacts = self._build_boot_delivery(auth_id)
        channel.push_from_execution(
            PROJECT, "v1.0.0", "task_package_delivered", payload, attachment={"artifacts": artifacts}
        )
        engine.sync_execution(PROJECT)

        captured: dict = {}

        def _fake_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
            changed = list(kwargs.get("changed_files") or [])
            excerpts, _ = collect_artifact_excerpts(workdir_arg, changed)
            messages = build_l2_review_messages(
                task, ctx, l1, workdir_arg, changed, vision_enabled=False
            )
            captured["changed_files"] = changed
            captured["l1_changed_files"] = list((l1.details or {}).get("changed_files") or [])
            captured["excerpts"] = excerpts
            captured["messages"] = messages
            return Level2Report(
                decision="PASS",
                reviewer_model="qa-primary",
                findings=[VerifyFinding(ac_id="TECH-001-AC1", result="PASS", evidence="ok")],
            )

        with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=_fake_qa):
            accepted = engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(accepted["verdict"], "TECH_ACCEPTED", accepted)
        injected_expected = {
            "game/package.json",
            "game/tools/scenario_replay.mjs",
            "game/tools/build_check.mjs",
            "game/tools/run_smoke_tests.mjs",
            "game/tools/perf_probe.mjs",
            "game/tools/save_load_check.mjs",
            "game/tools/render_preview.mjs",
            "game/tools/serve.mjs",
        }
        changed_set = set(captured["changed_files"])
        self.assertTrue(injected_expected.issubset(changed_set), sorted(injected_expected - changed_set))
        self.assertTrue(injected_expected.issubset(set(captured["l1_changed_files"])))
        excerpt_by_path = {item["path"]: item for item in captured["excerpts"]}
        self.assertTrue(injected_expected.issubset(set(excerpt_by_path)), sorted(set(excerpt_by_path)))
        pkg_excerpt = excerpt_by_path["game/package.json"]
        self.assertEqual(pkg_excerpt["kind"], "text")
        pkg_obj = json.loads(pkg_excerpt["content"])
        self.assertTrue(
            {"build", "test", "replay", "perf", "saveload-check", "preview", "start"}.issubset(
                set(pkg_obj["scripts"])
            ),
            pkg_obj,
        )
        payload_obj = json.loads(captured["messages"][1]["content"])
        checks = payload_obj.get("deterministic_checks") or []
        pkg_checks = [item for item in checks if item.get("package_json") == "game/package.json"]
        self.assertTrue(pkg_checks, checks)
        self.assertTrue(all(item.get("target_exists") for item in pkg_checks), pkg_checks)
        self.assertTrue(
            {"perf", "saveload-check", "preview", "start"}.issubset({item["script"] for item in pkg_checks}),
            pkg_checks,
        )


class TestTotalVerifyDiscardedFindingNotFailure(unittest.TestCase):
    """2026-12-21 TG-M05 现场：grounding 全部反驳转 PASS 的 finding，
    其剔除记录 evidence 不得被 total_verify 计入 l2_failures 误杀整组；
    真 FAIL（未反驳 clause）仍保留。"""

    # 日志 resume3d_20261221_0918.log 01:34/01:55 原文形态（节录）。
    _DISCARDED = (
        "原 FAIL finding 经程序化复核判定为 ungrounded，已从 FAIL 依据中剔除："
        "按压时长分支靠 mode=similar 区分是 SYS 契约明文约定"
        "（回放器不提供真实时刻/时长），且产物 transitions 确有 "
        "mode=similar 规则；以未记录/未比较真实时长判 FAIL 与约定矛盾；"
        "按压时长分支靠 mode=similar 区分是 SYS 契约明文约定"
        "（回放器不提供真实时刻/时长），且产物 transitions 确有 "
        "mode=similar 规则；以未记录/未比较真实时长判 FAIL 与约定矛盾"
    )

    def _run_group(self, report: Level2Report) -> dict:
        from types import SimpleNamespace

        from execution_plane.total_verify import run_l2_group_reviews

        task = TaskRecord(
            task_id="SYS-002", title="石门系统", kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2", role="ROLE_SYS_DEV", req_id="SYS-002",
            priority="P0", depends_on=[], writable_paths=["game/"],
        )
        session = SimpleNamespace(tasks={"SYS-002": task}, demo_faults={})
        with tempfile.TemporaryDirectory(prefix="total_verify_l2_") as tmp, patch(
            "execution_plane.total_verify.run_level2_qa", return_value=report
        ):
            return run_l2_group_reviews(
                session, None, {"task_ids": ["SYS-002"]},
                {"SYS-002": {"files": [
                    {"path": "game/src/systems/sys-002/sys-002_system.json"}
                ]}},
                Path(tmp),
                {"SYS-002": Level1Report(
                    passed=True, failed_checks=[], manual_required=[], details={}
                ).model_dump(mode="json")},
                is_mock_mode=False, qa_config={},
            )

    def test_discarded_pass_record_not_counted_real_fail_kept(self) -> None:
        report = Level2Report(
            decision="FAIL", reviewer_model="qa-primary",
            findings=[
                VerifyFinding(ac_id="SYS-002-AC1", result="PASS",
                              evidence=self._DISCARDED),
                VerifyFinding(ac_id="SYS-002-AC2", result="FAIL",
                              defect_type="IMPLEMENTATION",
                              evidence="mode=similar 时未触发 EVT_RHYTHM_PENALTY。"),
            ],
            notes="[grounding] discarded_findings=[...]",
        )
        result = self._run_group(report)
        self.assertEqual(len(result["failures"]), 1, result)
        self.assertIn("未触发 EVT_RHYTHM_PENALTY", result["failures"][0])
        self.assertNotIn("ungrounded", " ".join(result["failures"]))
        self.assertNotIn("已从 FAIL 依据中剔除", " ".join(result["failures"]))

    def test_all_refuted_pass_produces_no_failure(self) -> None:
        report = Level2Report(
            decision="PASS", reviewer_model="qa-primary",
            findings=[VerifyFinding(ac_id="SYS-002-AC1", result="PASS",
                                    evidence=self._DISCARDED)],
            notes="[grounding] 原 decision=FAIL 仅基于 ungrounded findings，"
                  "程序化复核后改判 PASS。",
        )
        result = self._run_group(report)
        self.assertEqual(result["failures"], [], result)
        self.assertEqual(result["requirement_defects"], [], result)

    def test_partial_refute_keeps_only_unrefuted_clause(self) -> None:
        # 部分反驳后 finding 仍 FAIL、evidence 只剩未反驳 clause（level2_qa
        # 已剥离被反驳子句）；同组另一条全反驳 PASS 记录不进 failures。
        report = Level2Report(
            decision="FAIL", reviewer_model="qa-primary",
            findings=[
                VerifyFinding(ac_id="SYS-002-AC1", result="PASS",
                              evidence=self._DISCARDED),
                VerifyFinding(ac_id="SYS-002-AC1", result="FAIL",
                              defect_type="IMPLEMENTATION",
                              evidence="IN_RELEASE 后 se_state 状态转移错误，提前进入 won。"),
            ],
            notes="reviewed",
        )
        result = self._run_group(report)
        self.assertEqual(len(result["failures"]), 1, result)
        self.assertIn("状态转移错误", result["failures"][0])
        self.assertNotIn("未记录/未比较真实时长", result["failures"][0])

    def test_fail_decision_without_fail_finding_still_blocks(self) -> None:
        # 不降标准：decision=FAIL 却无 FAIL finding（判定不一致）仍记 failure。
        report = Level2Report(
            decision="FAIL", reviewer_model="qa-primary",
            findings=[VerifyFinding(ac_id="SYS-002-AC1", result="PASS",
                                    evidence="QA 审阅通过。")],
            notes="模型判定不一致",
        )
        result = self._run_group(report)
        self.assertEqual(len(result["failures"]), 1, result)
        self.assertIn("L2 QA 判定失败", result["failures"][0])


if __name__ == "__main__":
    unittest.main()

"""L2-4 回归：组级 L2 QA 不得凭旧骨架/声明放行未落地需求。

覆盖：
- 完整运行时联调包 + QA 结构化 contract_checks 全 true → PASS；
- 旧骨架（残留字样）即使 QA 判 PASS → 确定性 FAIL；
- 声明测试文件不在候选清单 / 在清单但盘上缺失 → FAIL；
- 运行时入口未接线（index.html 未引 ./src/main.js）、集成测试内嵌自造声明 → FAIL；
- 关键代码被摘录预算截断 → FAIL；
- QA 缺失 contract_checks / 非布尔值 → NO_VERDICT，自述 false 却判 PASS → FAIL；
- QA payload 必须带完整 candidate_files 与 contract_grounding 摘要；
- SYS 任务仅声明旧骨架（无 transitions / 未覆盖本任务输入、状态、事件）→ FAIL，完整规则 → PASS。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_plane import integ_runtime
from se_contracts.handoff import load_handoff_bundle
from se_contracts.level2_qa import (
    build_l2_review_messages,
    evaluate_l2_contract_grounding,
    run_level2_qa,
)
from se_contracts.schemas import OrchestratorError, Level1Report, TaskKind, TaskRecord

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"

MAIN_JS = (
    "import { createRuntime as sharedCreateRuntime } from './platform/rule_runtime.mjs';\n"
    "export { sharedCreateRuntime };\n"
    "export function createRuntime({ systems, state }) {\n"
    "  let seq = 0;\n"
    "  function processInput(input) {\n"
    "    seq += 1;\n"
    "    return systems.reduce((acc, sys) => sys.apply(acc, { input, seq }), state);\n"
    "  }\n"
    "  return { state, processInput };\n"
    "}\n"
    "export function startGame() {\n"
    "  const btn = typeof document !== 'undefined' && document.querySelector"
    " ? document.querySelector('[data-testid=\"game-start\"]') : null;\n"
    "  const stateEl = typeof document !== 'undefined' && document.querySelector"
    " ? document.querySelector('[data-testid=\"game-state\"]') : null;\n"
    "  let progress = 0;\n"
    "  if (btn && stateEl) {\n"
    "    btn.addEventListener('click', () => {\n"
    "      progress += 1;\n"
    "      stateEl.dataset.gameState = progress >= 1 ? 'won' : 'playing';\n"
    "    });\n"
    "  }\n"
    "  return { ready: true };\n"
    "}\n"
)
INDEX_HTML = (
    "<!doctype html><html><body><div id=\"app\"></div>"
    "<button data-testid=\"game-start\" type=\"button\">开始</button>"
    "<output data-testid=\"game-state\" data-game-state=\"playing\"></output>"
    "<script type=\"module\" src=\"./src/main.js\"></script></body></html>\n"
)
RUNTIME_TEST = (
    "import assert from 'node:assert/strict';\n"
    "import { readFileSync } from 'node:fs';\n"
    "const sys001 = JSON.parse(readFileSync(new URL('../../src/systems/sys-001/sys-001_system.json', import.meta.url), 'utf8'));\n"
    "const sys002 = JSON.parse(readFileSync(new URL('../../src/systems/sys-002/sys-002_system.json', import.meta.url), 'utf8'));\n"
    "assert.ok(Array.isArray(sys001.transitions));\n"
    "assert.ok(sys002.transitions.length > 0);\n"
)
DOM_SMOKE_TEST = (
    "import assert from 'node:assert/strict';\n"
    "export const smokeReady = true;\n"
    "assert.equal(smokeReady, true);\n"
)

GOOD_PACKAGE = {
    "game/src/main.js": MAIN_JS,
    "game/index.html": INDEX_HTML,
    "game/tests/integration/runtime_integration.test.mjs": RUNTIME_TEST,
    "game/tests/integration/main_dom_smoke.test.mjs": DOM_SMOKE_TEST,
}
ALL_INTEG_FILES = list(GOOD_PACKAGE)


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


class _GateBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l24_contract_gate_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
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

    def _write_package(self, package: dict) -> list[str]:
        return [self._write(rel, text) for rel, text in package.items()]

    def _integ_ctx(self) -> dict:
        ctx = {
            "acceptance_criteria": [
                {
                    "ac_id": "INTEG-RUNTIME-AC1",
                    "text": "运行时联调包真实接线 main.js/index.html 与两个集成测试。",
                }
            ],
            "requirement": {"task_id": "INTEG-RUNTIME", "title": "运行时联调"},
        }
        # session=None：仅注入联调需求/AC 与 output_contract（生产里 pack_task_context
        # 对 req_id=None 的 SYS 只给占位契约，enrich_context 会覆盖）。
        integ_runtime.enrich_context(ctx, None, None)
        # 测试只需一条 AC 即可覆盖同一门逻辑；裁成 1 条让 QA fake 逐条给出 finding。
        ctx["acceptance_criteria"] = ctx["acceptance_criteria"][:1]
        return ctx

    def _run_api(
        self,
        task: TaskRecord,
        ctx: dict,
        files: list[str],
        content: dict,
        *,
        candidate_files: list[str] | None = None,
    ):
        with patch(
            "se_contracts.level2_qa.open_http_request",
            return_value=_FakeResponse(
                {"choices": [{"message": {"content": json.dumps(content, ensure_ascii=False)}}]}
            ),
        ):
            return run_level2_qa(
                task,
                ctx,
                self.l1,
                self.bundle,
                self.workdir,
                changed_files=list(files),
                candidate_files=list(candidate_files) if candidate_files is not None else None,
                is_mock_mode=False,
                qa_config=self.qa_config,
            )


class TestIntegRuntimeContractGate(_GateBase):
    def _qa_pass(self, ac_id: str = "INTEG-RUNTIME-AC1", checks: dict | None = None) -> dict:
        payload = {
            "decision": "PASS",
            "findings": [
                {
                    "ac_id": ac_id,
                    "result": "PASS",
                    "defect_type": None,
                    "evidence": "候选清单、摘录与确定性预检均满足。",
                    "requirement_quote": None,
                    "fix_hint": None,
                    "suspect_upstream_task_id": None,
                }
            ],
            "notes": "reviewed",
        }
        if checks is not None:
            payload["contract_checks"] = checks
        return payload

    def _all_true(self) -> dict:
        return {
            "requirement_landed": True,
            "runtime_entry_wired": True,
            "declared_tests_present": True,
            "key_code_visible": True,
            "evidence": "main.js 真实接线、index.html 引用入口、两个集成测试均在候选清单。",
        }

    def test_complete_runtime_package_passes_with_all_checks_true(self) -> None:
        files = self._write_package(GOOD_PACKAGE)
        rep = self._run_api(
            integ_runtime.build_task(["SYS-001", "SYS-002"]),
            self._integ_ctx(),
            files,
            self._qa_pass(checks=self._all_true()),
        )
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertIn("[L2-4 contract gate]", rep.notes)
        self.assertIn('"deterministic_violations": 0', rep.notes)

    def test_old_skeleton_package_is_rejected_even_when_qa_says_pass(self) -> None:
        package = dict(GOOD_PACKAGE)
        package["game/src/main.js"] = "// SKELETON placeholder 未实现 TODO\nexport {};\n"
        files = self._write_package(package)
        rep = self._run_api(
            integ_runtime.build_task(["SYS-001", "SYS-002"]),
            self._integ_ctx(),
            files,
            self._qa_pass(checks=self._all_true()),
        )
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("game/src/main.js", evidence)
        self.assertIn("骨架残留", evidence)

    def test_missing_declared_test_file_in_candidate_list_is_rejected(self) -> None:
        task = integ_runtime.build_task(["SYS-001", "SYS-002"])
        ctx = self._integ_ctx()
        # 场景 A：盘上有测试文件，但它不在候选清单中（声明测试未随本轮交付）。
        self._write_package(GOOD_PACKAGE)
        without_declared = [p for p in ALL_INTEG_FILES if "main_dom_smoke" not in p]
        rep = self._run_api(task, ctx, without_declared, self._qa_pass(checks=self._all_true()))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("main_dom_smoke.test.mjs", evidence)
        self.assertIn("不在候选文件清单", evidence)
        # 场景 B：测试在候选清单里被声明，但盘上根本没交付。
        self.workdir = self.root / "workdir_b"
        self.workdir.mkdir(parents=True, exist_ok=True)
        package = dict(GOOD_PACKAGE)
        package.pop("game/tests/integration/main_dom_smoke.test.mjs")
        self._write_package(package)
        rep_b = self._run_api(task, ctx, ALL_INTEG_FILES, self._qa_pass(checks=self._all_true()))
        self.assertEqual(rep_b.decision, "FAIL", rep_b.model_dump())
        evidence_b = " ".join(f.evidence for f in rep_b.findings if f.result == "FAIL")
        self.assertIn("main_dom_smoke.test.mjs", evidence_b)
        self.assertIn("缺失", evidence_b)

    def test_unwired_runtime_entry_is_rejected(self) -> None:
        package = dict(GOOD_PACKAGE)
        package["game/index.html"] = "<!doctype html><html><body><div id=\"app\"></div></body></html>\n"
        files = self._write_package(package)
        rep = self._run_api(
            integ_runtime.build_task(["SYS-001", "SYS-002"]),
            self._integ_ctx(),
            files,
            self._qa_pass(checks=self._all_true()),
        )
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("未引用 ./src/main.js", evidence)

    def test_runtime_integration_test_with_embedded_declaration_is_rejected(self) -> None:
        package = dict(GOOD_PACKAGE)
        package["game/tests/integration/runtime_integration.test.mjs"] = (
            RUNTIME_TEST
            + "const fake = { transitions: [{ on_input: 'IN_CONCEAL_DISGUISE', emit_events: [] }] };\n"
            + "assert.ok(fake);\n"
        )
        files = self._write_package(package)
        rep = self._run_api(
            integ_runtime.build_task(["SYS-001", "SYS-002"]),
            self._integ_ctx(),
            files,
            self._qa_pass(checks=self._all_true()),
        )
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("内嵌自造系统声明", evidence)
        self.assertIn("runtime_integration.test.mjs", evidence)

    def test_truncated_key_file_is_rejected(self) -> None:
        package = dict(GOOD_PACKAGE)
        package["game/src/main.js"] = MAIN_JS + ("// runtime wiring line for truncation probe\n" * 2000)
        self.assertGreater(len(package["game/src/main.js"]), 60000)
        files = self._write_package(package)
        rep = self._run_api(
            integ_runtime.build_task(["SYS-001", "SYS-002"]),
            self._integ_ctx(),
            files,
            self._qa_pass(checks=self._all_true()),
        )
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("game/src/main.js", evidence)
        self.assertIn("截断", evidence)

    def test_qa_missing_or_non_boolean_or_false_contract_checks_fail_closed(self) -> None:
        files = self._write_package(GOOD_PACKAGE)
        task = integ_runtime.build_task(["SYS-001", "SYS-002"])
        ctx = self._integ_ctx()
        self.assertEqual(
            evaluate_l2_contract_grounding(task, ctx, self.workdir, files)["violations"], []
        )
        # 缺失或格式错误仅挂起，不判生产缺陷。明确 false 仍拒绝。
        bad = self._all_true()
        bad["requirement_landed"] = "true"
        for response in (self._qa_pass(), self._qa_pass(checks=bad)):
            with self.assertRaises(OrchestratorError) as failure:
                self._run_api(task, ctx, files, response)
            self.assertEqual(failure.exception.code, "ERR_L2_QA_MODEL_FAILED")
            self.assertEqual(failure.exception.details["verdict"], "NO_VERDICT")
        # (c) QA 自述运行时入口未接线却判 PASS → 强制 FAIL。
        false_checks = self._all_true()
        false_checks["runtime_entry_wired"] = False
        rep = self._run_api(task, ctx, files, self._qa_pass(checks=false_checks))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("runtime_entry_wired", evidence)

    def test_review_payload_exposes_complete_manifest_and_grounding(self) -> None:
        files = self._write_package(GOOD_PACKAGE)
        messages = build_l2_review_messages(
            integ_runtime.build_task(["SYS-001", "SYS-002"]),
            self._integ_ctx(),
            self.l1,
            self.workdir,
            list(files),
            candidate_files=list(files),
        )
        payload = json.loads(messages[1]["content"])
        self.assertEqual(payload["candidate_files"], files)
        grounding = payload["contract_grounding"]
        self.assertTrue(grounding["gate_active"])
        self.assertEqual(
            grounding["runtime_entry_files"], ["game/src/main.js", "game/index.html"]
        )
        self.assertEqual(
            sorted(grounding["declared_test_files"]),
            sorted(integ_runtime.REQUIRED_TEST_FILES),
        )
        self.assertEqual(grounding["violations"], [])
        status = {s["path"]: s for s in grounding["key_file_excerpt_status"]}
        for rel in integ_runtime.REQUIRED_FILES:
            self.assertTrue(status[rel]["in_candidate_files"], rel)
            self.assertEqual(status[rel]["excerpt_kind"], "text", rel)
            self.assertFalse(status[rel]["truncated"], rel)
        system_prompt = messages[0]["content"]
        self.assertIn("contract_checks", system_prompt)
        self.assertIn("declared_tests_present", system_prompt)


class TestSysContractGate(_GateBase):
    SYS_PATH = "game/src/systems/sys-002/sys-002_system.json"

    def setUp(self) -> None:
        super().setUp()
        self.task = TaskRecord(
            task_id="SYS-002",
            title="法庭疑心系统",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS_DEV",
            req_id="SYS-002",
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/systems/sys-002/"],
        )
        self.ctx = {
            "acceptance_criteria": [{"ac_id": "SYS-002-AC1", "text": "法庭疑心按规则表推进并最终暴露。"}],
            "requirement": {"task_id": "SYS-002", "title": "法庭疑心系统"},
            "output_contract": {
                "required_files": [self.SYS_PATH],
                "notes": "必须交付可执行规则表。",
            },
            "allowed_contract_ids": {
                "states": ["ST_A"],
                "events": ["EVT_A", "EVT_B"],
                "inputs": ["IN_A", "IN_B"],
            },
            "state_event_contract": {
                "states": [{"id": "ST_A", "owner_req": "SYS-002"}],
                "events": [
                    {"id": "EVT_A", "owner_req": "SYS-001"},
                    {"id": "EVT_B", "owner_req": "SYS-002"},
                ],
                "inputs": [
                    {"id": "IN_A", "req_id": "SYS-002"},
                    {"id": "IN_B", "req_id": "SYS-001"},
                ],
            },
        }

    def _qa_pass(self, checks: dict | None = None) -> dict:
        payload = {
            "decision": "PASS",
            "findings": [
                {
                    "ac_id": "SYS-002-AC1",
                    "result": "PASS",
                    "defect_type": None,
                    "evidence": "transitions 覆盖本任务输入、状态与事件。",
                    "requirement_quote": None,
                    "fix_hint": None,
                    "suspect_upstream_task_id": None,
                }
            ],
            "notes": "reviewed",
        }
        if checks is not None:
            payload["contract_checks"] = checks
        return payload

    def _checks(self) -> dict:
        return {
            "requirement_landed": True,
            "declared_tests_present": True,
            "key_code_visible": True,
            "evidence": "规则表已覆盖 IN_A/ST_A/EVT_B。",
        }

    def test_complete_transitions_pass(self) -> None:
        artifact = {
            "states": ["ST_A"],
            "inputs": ["IN_A"],
            "transitions": [
                {
                    "on_input": "IN_A",
                    "when_state": {"ST_A": 0},
                    "set_state": {"ST_A": 1},
                    "clamp": {"ST_A": [0, 3]},
                    "emit_events": ["EVT_B"],
                }
            ],
        }
        files = [self._write(self.SYS_PATH, json.dumps(artifact, ensure_ascii=False))]
        rep = self._run_api(self.task, self.ctx, files, self._qa_pass(checks=self._checks()))
        self.assertEqual(rep.decision, "PASS", rep.model_dump())

    def test_declaration_only_old_skeleton_is_rejected(self) -> None:
        artifact = {
            "states": ["ST_A"],
            "inputs": ["IN_A"],
            "declarations": {"IN_A": "handled", "EVT_B": "exposed"},
        }
        files = [self._write(self.SYS_PATH, json.dumps(artifact, ensure_ascii=False))]
        rep = self._run_api(self.task, self.ctx, files, self._qa_pass(checks=self._checks()))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("transitions", evidence)

    def test_rules_not_covering_owned_input_state_or_event_are_rejected(self) -> None:
        artifact = {
            "states": ["ST_A"],
            "inputs": ["IN_A"],
            "transitions": [
                {
                    "on_input": "IN_B",
                    "when_state": {"ST_A": 0},
                    "set_state": {"ST_A": 1},
                    "emit_events": ["EVT_A"],
                }
            ],
        }
        files = [self._write(self.SYS_PATH, json.dumps(artifact, ensure_ascii=False))]
        rep = self._run_api(self.task, self.ctx, files, self._qa_pass(checks=self._checks()))
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        evidence = " ".join(f.evidence for f in rep.findings if f.result == "FAIL")
        self.assertIn("IN_A", evidence)
        self.assertIn("EVT_B", evidence)


class ContractExcerptBudgetTests(unittest.TestCase):
    def test_contract_budget_exceeds_default_and_covers_integ_file(self):
        # 2026-12-21 真跑：联调集成测试 10115 字节被 10000 预算截断，
        # L2 QA 连续两版以无法核验打回。契约预算必须真放大。
        from se_contracts.level2_qa import _l2_excerpt_budget
        budget = _l2_excerpt_budget({"output_contract": {}})
        self.assertGreater(budget["max_chars_per_file"], 12000)
        self.assertGreater(budget["max_total_chars"], 60000)
        self.assertGreaterEqual(budget["max_chars_per_file"], 10115)

    def test_build_l2_review_messages_accepts_extra_image_attachments(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entry = root / "game" / "src" / "main.js"
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text(MAIN_JS, encoding="utf-8")
            task = TaskRecord(
                task_id="QA-FINAL",
                title="终检",
                kind=TaskKind.QA_FINAL,
                dev_stage="DEV_STAGE_4",
                role="ROLE_QA_INTEG",
            )
            l1 = Level1Report(passed=True, check_records=[], details={"changed_files": ["game/src/main.js"]})
            ctx = {"requirement": {}, "acceptance_criteria": [{"ac_id": "QA-AC1", "text": "ok"}]}
            plain = build_l2_review_messages(task, ctx, l1, root, ["game/src/main.js"], vision_enabled=True)
            self.assertIsInstance(plain[1]["content"], str)
            with_img = build_l2_review_messages(
                task,
                ctx,
                l1,
                root,
                ["game/src/main.js"],
                vision_enabled=True,
                extra_image_attachments=[
                    {
                        "label": "01_ready",
                        "state": "ready",
                        "width": 16,
                        "height": 16,
                        "data_url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                    }
                ],
            )
            self.assertIsInstance(with_img[1]["content"], list)
            self.assertEqual(with_img[1]["content"][1]["type"], "image_url")


if __name__ == "__main__":
    unittest.main()

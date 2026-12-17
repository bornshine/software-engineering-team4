"""L2 QA AC coverage contract tests: every ac_id must yield exactly one finding (PASS or FAIL)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.verifier.level2_qa import build_l2_review_messages, run_level2_qa
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import Level1Report, Level2Report, TaskKind, TaskRecord

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


class TestL2QaAcCoverageContract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l2qa_ac_coverage_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.task = TaskRecord(
            task_id="AUD-001",
            title="音频验收",
            kind=TaskKind.AUD,
            dev_stage="DEV_STAGE_2",
            role="ROLE_AUD_DEV",
            req_id="REQ-AUD-001",
            priority="P0",
            depends_on=[],
            writable_paths=["game/"],
        )
        self.acs = [
            {"ac_id": "AUD-001-AC1", "text": "第一条验收"},
            {"ac_id": "AUD-001-AC2", "text": "第二条验收"},
            {"ac_id": "AUD-001-AC3", "text": "第三条验收"},
        ]
        self.ctx = {"acceptance_criteria": self.acs, "attempt": 1}
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.aud_rel = "game/assets/audio/index.yaml"
        aud_path = self.workdir / self.aud_rel
        aud_path.parent.mkdir(parents=True, exist_ok=True)
        aud_path.write_text("items:\n  - id: aud_001\n", encoding="utf-8")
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

    def _messages(self) -> list[dict]:
        return build_l2_review_messages(
            self.task,
            self.ctx,
            self.l1,
            self.workdir,
            [self.aud_rel],
            vision_enabled=False,
        )

    def _run_api(self, content: dict) -> Level2Report:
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
                changed_files=[self.aud_rel],
                is_mock_mode=False,
                qa_config=self.qa_config,
            )

    def test_prompt_requires_one_finding_per_ac_including_pass(self) -> None:
        msgs = self._messages()
        sys_prompt = msgs[0]["content"]
        self.assertIn("必须在 findings 数组里输出恰好一条 finding（result 为 PASS 或 FAIL）", sys_prompt)
        self.assertIn("不允许省略通过的条款，也不允许只写进 notes", sys_prompt)
        self.assertIn("缺任何 ac_id 视为审阅结构不完整", sys_prompt)
        self.assertIn("notes 只放额外说明，不能替代 findings", sys_prompt)
        self.assertIn('"result":"PASS"', sys_prompt)
        self.assertIn('"defect_type":"NONE"', sys_prompt)

        payload = json.loads(msgs[1]["content"])
        self.assertEqual(
            payload.get("required_ac_ids"),
            ["AUD-001-AC1", "AUD-001-AC2", "AUD-001-AC3"],
        )
        self.assertEqual(
            [ac["ac_id"] for ac in payload.get("acceptance_criteria", [])],
            ["AUD-001-AC1", "AUD-001-AC2", "AUD-001-AC3"],
        )
        self.assertIn("findings 必须为 required_ac_ids 中每一个 ac_id 输出恰好一条 finding", payload.get("ac_coverage_requirement", ""))

    def test_prompt_forbids_out_of_contract_ids_and_scopes_requirement_defect(self) -> None:
        sys_prompt = self._messages()[0]["content"]
        self.assertIn("不得要求契约外 ID", sys_prompt)
        self.assertIn("REQUIREMENT_DEFECT 仅用于契约不可表达", sys_prompt)
        self.assertIn("CONTRACT.ID.CLOSED", sys_prompt)
        self.assertIn("mode", sys_prompt)
        self.assertIn("when_state", sys_prompt)
        self.assertIn("set_state", sys_prompt)
        self.assertIn("不得据此判 IMPLEMENTATION FAIL", sys_prompt)
        # 结构严格逻辑不得放宽
        self.assertIn("缺任何 ac_id 视为审阅结构不完整", sys_prompt)
        self.assertIn("notes 只放额外说明，不能替代 findings", sys_prompt)

    def test_missing_ac_still_fails_and_reports_missing_ids(self) -> None:
        content = {
            "decision": "PASS",
            "findings": [
                {
                    "ac_id": "AUD-001-AC1",
                    "result": "PASS",
                    "defect_type": None,
                    "evidence": "已核对",
                    "requirement_quote": None,
                    "fix_hint": None,
                    "suspect_upstream_task_id": None,
                }
            ],
            "notes": "AC2、AC3 基本满足要求",
        }
        rep = self._run_api(content)
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertIn("findings 未覆盖全部验收条款", rep.notes)
        self.assertIn("AUD-001-AC2", rep.notes)
        self.assertIn("AUD-001-AC3", rep.notes)
        missed = [f for f in rep.findings if f.ac_id == "AUD-001-AC2" and f.result == "FAIL"]
        self.assertTrue(missed, rep.model_dump())
        self.assertIn("AUD-001-AC2", missed[0].fix_hint)
        self.assertIn("AUD-001-AC3", missed[0].fix_hint)

    def test_full_pass_findings_pass_cleanly(self) -> None:
        findings = [
            {
                "ac_id": ac["ac_id"],
                "result": "PASS",
                "defect_type": "NONE",
                "evidence": "与摘录一致",
                "requirement_quote": ac["text"],
                "fix_hint": None,
                "suspect_upstream_task_id": None,
            }
            for ac in self.acs
        ]
        rep = self._run_api({"decision": "PASS", "findings": findings, "notes": "全部通过"})
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertEqual(sorted(f.ac_id for f in rep.findings), ["AUD-001-AC1", "AUD-001-AC2", "AUD-001-AC3"])
        self.assertTrue(all(f.result == "PASS" for f in rep.findings))
        self.assertNotIn("findings 未覆盖全部验收条款", rep.notes)


if __name__ == "__main__":
    unittest.main()

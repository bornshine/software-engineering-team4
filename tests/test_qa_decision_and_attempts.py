"""Tests for QA decision normalization, E8 failure attempt attribution and contract-boundary prompts."""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_plane.service import REVIEW_INSTRUCTIONS
from orchestrator.engine import (
    OrchestratorEngine,
    _e8_attributable_failed_task_ids,
)
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.verifier.level2_qa import (
    build_l2_review_messages,
    run_level2_qa,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import (
    DecisionKind,
    Level1Report,
    TaskKind,
    TaskRecord,
    TaskStatus,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
GROUP = "TG-GDD-M01"


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


class TestL2QaDecisionConsistency(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="qa_decision_")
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
            "acceptance_criteria": [
                {"ac_id": "TECH-001-AC1", "text": "满足工程骨架验收一"},
                {"ac_id": "TECH-001-AC2", "text": "满足工程骨架验收二"},
            ],
            "attempt": 1,
        }
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.rel = "game/package.json"
        path = self.workdir / self.rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"name": "demo", "scripts": {"build": "echo ok"}}, ensure_ascii=False),
            encoding="utf-8",
        )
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

    def _run_api(self, content: dict):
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
                changed_files=[self.rel],
                is_mock_mode=False,
                qa_config=self.qa_config,
            )

    def _pass_findings(self) -> list[dict]:
        return [
            {
                "ac_id": ac["ac_id"],
                "result": "PASS",
                "defect_type": "NONE",
                "evidence": "与摘录一致",
                "requirement_quote": None,
                "fix_hint": None,
                "suspect_upstream_task_id": None,
            }
            for ac in self.ctx["acceptance_criteria"]
        ]

    def test_decision_fail_with_all_pass_findings_is_normalized_to_pass(self) -> None:
        rep = self._run_api(
            {"decision": "FAIL", "findings": self._pass_findings(), "notes": "findings 全部 PASS"}
        )
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertIn("[decision]", rep.notes)
        self.assertIn("规范化为 PASS", rep.notes)

    def test_fail_finding_with_decision_pass_still_fails(self) -> None:
        findings = self._pass_findings()
        findings[0].update(
            {
                "result": "FAIL",
                "defect_type": "IMPLEMENTATION",
                "evidence": "逻辑未实现",
                "fix_hint": "补齐逻辑",
            }
        )
        rep = self._run_api({"decision": "PASS", "findings": findings, "notes": "模型误写 PASS"})
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())
        self.assertIn("[decision]", rep.notes)
        self.assertIn("规范化为 FAIL", rep.notes)

    def test_missing_decision_empty_findings_and_missed_ac_still_fail(self) -> None:
        valid_findings = self._pass_findings()
        cases = (
            {"findings": valid_findings, "notes": "缺少 decision"},
            {"decision": "PASS", "findings": [], "notes": "空 findings"},
            {
                "decision": "PASS",
                "findings": valid_findings[:1],
                "notes": "遗漏 TECH-001-AC2",
            },
        )
        for content in cases:
            with self.subTest(content=content.get("notes")):
                rep = self._run_api(content)
                self.assertEqual(rep.decision, "FAIL", rep.model_dump())
                self.assertTrue(any(f.result == "FAIL" for f in rep.findings), rep.model_dump())

    def test_requirement_defect_still_routes_to_suspended_req_defect(self) -> None:
        quote = next(
            txt.strip() for txt in self.bundle.raw_searchable_texts if txt and txt.strip()
        )[:40].strip()
        self.assertTrue(quote, self.bundle.raw_searchable_texts[:1])
        findings = self._pass_findings()
        findings[0].update(
            {
                "result": "FAIL",
                "defect_type": "REQUIREMENT_DEFECT",
                "evidence": "冻结契约无法表达该 AC 的行为",
                "requirement_quote": quote,
                "fix_hint": "走 G3 澄清需求",
            }
        )
        rep = self._run_api(
            {"decision": "FAIL", "findings": findings, "notes": "发现需求缺陷"}
        )
        self.assertEqual(rep.decision, "FAIL", rep.model_dump())
        self.assertEqual(rep.findings[0].defect_type, "REQUIREMENT_DEFECT", rep.model_dump())

        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        engine = OrchestratorEngine(
            {
                "state_root": str(self.root / "state"),
                "workspace_root": str(self.root / "workspace"),
                "policy": {"max_attempts": 3, "human_spot_check": []},
                "budget": {
                    "project_cost_cap": 50.0,
                    "project_call_cap": 2000,
                    "per_attempt_call_cap": 40,
                },
                "test_mode": {
                    "all_workers_mock": True,
                    "allow_mock_verification_for_tests": True,
                },
            },
            base_dir=ROOT,
            force_mock=True,
            channel=channel,
        )
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        engine.dispatch_ready_groups(PROJECT)
        auth_id = engine.get_execution_overview(PROJECT)["dispatched"][BOOT]["authorization_id"]
        payload, artifacts = _build_boot_delivery(auth_id)
        channel.push_from_execution(
            PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts}
        )
        engine.sync_execution(PROJECT)
        with patch("orchestrator.e8_receiver.run_level2_qa", return_value=rep):
            receipt = engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["verdict"], "SUSPENDED_REQ_DEFECT", receipt)
        task = engine.get_session(PROJECT).tasks["TECH-001"]
        self.assertEqual(task.state, TaskStatus.WAITING_DECISION)
        self.assertEqual(task.decision_kind, DecisionKind.REQUIREMENT_DEFECT)

    def test_prompts_state_contract_boundary_and_decision_consistency(self) -> None:
        messages = build_l2_review_messages(
            self.task,
            self.ctx,
            self.l1,
            self.workdir,
            changed_files=[self.rel],
            vision_enabled=False,
        )
        l2_prompt = messages[0]["content"]
        for phrase in (
            "只在冻结契约",
            "可表达的范围内做 IMPLEMENTATION 判定",
            "不得据此判 IMPLEMENTATION FAIL",
            "REQUIREMENT_DEFECT finding",
            "仍对契约内可表达但未实现/实现错误的行为判 FAIL",
            "决策一致性",
            "若所有 findings 都是 PASS，decision 必须为 PASS",
            "只要有一条 FAIL，decision 必须为 FAIL；decision 必须与 findings 一致",
        ):
            self.assertIn(phrase, l2_prompt)
        for phrase in (
            "只在冻结契约",
            "可表达的范围内做 IMPLEMENTATION 判定",
            "不得据此判 IMPLEMENTATION FAIL",
            "按设计标注 REQUIREMENT_DEFECT",
            "仍对契约内可表达但未实现/实现错误的行为判 FAIL",
            "绕过 de-dup",
            "越界写域",
        ):
            self.assertIn(phrase, REVIEW_INSTRUCTIONS)


def _build_boot_delivery(auth_id: str) -> tuple[dict, dict]:
    files_raw = {
        "game/package.json": json.dumps(
            {"name": PROJECT, "version": "1.0.0", "scripts": {"build": "echo ok"}}, indent=2
        )
        + "\n",
        "game/src/main.ts": "export const GAME_BOOT = true;\n",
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
        "baseline": "decision-attempts-baseline",
        "manifest_sha256": stable_json_sha256({"group_id": BOOT, "files": file_hashes}),
    }
    payload = {
        "group_id": BOOT,
        "authorization_id": auth_id,
        "candidate_id": "cand-decision-attempts",
        "package_sha256": stable_json_sha256(package),
        "items": package["items"],
        "bindings": package["bindings"],
        "baseline": package["baseline"],
        "manifest_sha256": package["manifest_sha256"],
        "status": "DELIVERED",
    }
    return payload, artifacts


def _make_engine(root: Path, *, max_attempts: int) -> OrchestratorEngine:
    channel = InMemoryExecutionChannel(blob_root=root / "blobs")
    return OrchestratorEngine(
        {
            "state_root": str(root / "state"),
            "workspace_root": str(root / "workspace"),
            "policy": {"max_attempts": max_attempts, "human_spot_check": []},
            "budget": {
                "project_cost_cap": 50.0,
                "project_call_cap": 2000,
                "per_attempt_call_cap": 40,
            },
            "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        },
        base_dir=ROOT,
        force_mock=True,
        channel=channel,
    )


def _prepare_three_task_group(engine: OrchestratorEngine) -> tuple[str, list[str]]:
    engine.load_project(FIXTURE)
    engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
    session = engine.get_session(PROJECT)
    bundle = engine._get_bundle(session)
    state = engine._load_e1_e8_state(session, bundle)
    tids = ["SYS-001", "NAR-001", "ART-001"]
    entry = state["plan"]["groups"][GROUP]
    entry["task_ids"] = list(tids)
    state["dispatched"][GROUP] = {
        "group_id": GROUP,
        "group_kind": entry.get("group_kind", "production"),
        "gdd_ref": entry.get("gdd_ref"),
        "authorization_id": "auth-e8-attempts",
        "revision_seq": state["plan"]["revision_seq"],
        "status": "DELIVERED",
        "task_ids": list(tids),
    }
    for tid in tids:
        session.tasks[tid].attempts_failed = 0
    engine._save_e1_e8_state(PROJECT, state)
    engine.store.save_session(session)
    return GROUP, tids


def _group_payload(group_id: str, auth_id: str) -> tuple[dict, dict]:
    items = {tid: {"artifact_version": 1, "sha256": "0" * 64, "files": {}} for tid in ("SYS-001", "NAR-001", "ART-001")}
    package = {
        "items": items,
        "bindings": [],
        "baseline": "group-baseline",
        "manifest_sha256": stable_json_sha256({"group_id": group_id}),
    }
    payload = {
        "group_id": group_id,
        "authorization_id": auth_id,
        "candidate_id": f"cand-{group_id}",
        "package_sha256": stable_json_sha256(package),
        "items": package["items"],
        "bindings": package["bindings"],
        "baseline": package["baseline"],
        "manifest_sha256": package["manifest_sha256"],
        "status": "DELIVERED",
    }
    artifacts = {tid: {"files": []} for tid in items}
    return payload, artifacts


def _rejected_receipt(group_id: str, payload: dict, failure: dict) -> dict:
    return {
        "verdict": "TECH_REJECTED",
        "group_id": group_id,
        "candidate_id": payload.get("candidate_id"),
        "package_sha256": payload.get("package_sha256"),
        "failure": failure,
    }


class TestE8AttemptAttribution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e8_attempts_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_helper_attribution_sources(self) -> None:
        group = {"task_ids": ["SYS-001", "NAR-001", "ART-001"]}
        self.assertEqual(
            _e8_attributable_failed_task_ids(
                group,
                {
                    "detail": "组级构建失败",
                    "evidence": {
                        "l2_reports": {
                            "SYS-001": {
                                "decision": "FAIL",
                                "findings": [{"result": "FAIL", "ac_id": "SYS-001-AC1"}],
                            },
                            "NAR-001": {
                                "decision": "PASS",
                                "findings": [{"result": "PASS", "ac_id": "NAR-001-AC1"}],
                            },
                        }
                    },
                },
            ),
            {"SYS-001"},
        )
        self.assertEqual(
            _e8_attributable_failed_task_ids(
                group, {"detail": "[ART-001] 缺入口文件", "evidence": {}}
            ),
            {"ART-001"},
        )
        self.assertEqual(
            _e8_attributable_failed_task_ids(
                group,
                {"detail": "x; [NAR-001] 失败; [SYS-001] 失败", "evidence": {}},
            ),
            {"NAR-001", "SYS-001"},
        )
        self.assertEqual(
            _e8_attributable_failed_task_ids(
                group, {"detail": "E8 构建冒烟失败", "evidence": {"build_smoke": {"detail": "exit 1"}}}
            ),
            set(),
        )

    def test_only_attributable_failed_task_gets_attempt_increment(self) -> None:
        engine = _make_engine(self.root / "attributable", max_attempts=2)
        group_id, tids = _prepare_three_task_group(engine)
        session = engine.get_session(PROJECT)
        for tid in tids:
            session.tasks[tid].state = (
                TaskStatus.WAITING_VERIFY if tid == "SYS-001" else TaskStatus.SUCCEEDED
            )
            session.tasks[tid].attempts_failed = 0
        engine.store.save_session(session)
        payload, artifacts = _group_payload(group_id, "auth-e8-attempts")
        failure = {
            "code": "E8_L2_QA_FAILED",
            "detail": "[SYS-001] L2 QA 发现实现缺陷",
            "evidence": {
                "l2_failures": ["[SYS-001] L2 QA 发现实现缺陷"],
                "l2_reports": {
                    "SYS-001": {
                        "decision": "FAIL",
                        "findings": [{"ac_id": "SYS-001-AC1", "result": "FAIL"}],
                    },
                    "NAR-001": {
                        "decision": "PASS",
                        "findings": [{"ac_id": "NAR-001-AC1", "result": "PASS"}],
                    },
                    "ART-001": {
                        "decision": "PASS",
                        "findings": [{"ac_id": "ART-001-AC1", "result": "PASS"}],
                    },
                },
            },
        }
        receipt = _rejected_receipt(group_id, payload, failure)

        def _fake_receive(*args, **kwargs):
            return copy.deepcopy(receipt)

        with patch("orchestrator.engine.receive_e8_package", side_effect=_fake_receive):
            engine.receive_e8_package(
                PROJECT, group_id, delivery_payload=payload, artifacts=artifacts
            )
        session = engine.get_session(PROJECT)
        failed_task = session.tasks["SYS-001"]
        self.assertEqual(failed_task.attempts_failed, 1)
        self.assertEqual(failed_task.state, TaskStatus.FAILED)
        for tid in ("NAR-001", "ART-001"):
            approved_task = session.tasks[tid]
            self.assertEqual(approved_task.attempts_failed, 0, tid)
            self.assertEqual(approved_task.state, TaskStatus.SUCCEEDED, tid)

        # 再次同任务失败才达到 max_attempts：仅该任务挂起，其余任务仍不变。
        with patch("orchestrator.engine.receive_e8_package", side_effect=_fake_receive):
            engine.receive_e8_package(
                PROJECT, group_id, delivery_payload=payload, artifacts=artifacts
            )
        session = engine.get_session(PROJECT)
        failed_task = session.tasks["SYS-001"]
        self.assertEqual(failed_task.attempts_failed, 2)
        self.assertEqual(failed_task.state, TaskStatus.WAITING_DECISION)
        self.assertEqual(failed_task.decision_kind, DecisionKind.RETRY_EXHAUSTED)
        for tid in ("NAR-001", "ART-001"):
            approved_task = session.tasks[tid]
            self.assertEqual(approved_task.attempts_failed, 0, tid)
            self.assertEqual(approved_task.state, TaskStatus.SUCCEEDED, tid)

    def test_group_level_failure_uses_group_counter_until_retry_exhausted(self) -> None:
        engine = _make_engine(self.root / "group-level", max_attempts=2)
        group_id, tids = _prepare_three_task_group(engine)
        session = engine.get_session(PROJECT)
        for tid in tids:
            session.tasks[tid].state = TaskStatus.WAITING_VERIFY
            session.tasks[tid].attempts_failed = 0
        engine.store.save_session(session)
        payload, artifacts = _group_payload(group_id, "auth-e8-attempts")
        failure = {
            "code": "E8_BUILD_SMOKE_FAILED",
            "detail": "E8 构建冒烟失败: exit 1",
            "evidence": {"build_smoke": {"result": "FAIL", "detail": "exit 1"}},
        }
        receipt = _rejected_receipt(group_id, payload, failure)

        def _fake_receive(*args, **kwargs):
            return copy.deepcopy(receipt)

        with patch("orchestrator.engine.receive_e8_package", side_effect=_fake_receive):
            engine.receive_e8_package(
                PROJECT, group_id, delivery_payload=payload, artifacts=artifacts
            )
        session = engine.get_session(PROJECT)
        bundle = engine._get_bundle(session)
        state = engine._load_e1_e8_state(session, bundle)
        rec = state["dispatched"][group_id]
        self.assertEqual(rec.get("attempts_failed"), 1)
        self.assertFalse(rec.get("retry_exhausted"))
        for tid in tids:
            self.assertEqual(session.tasks[tid].attempts_failed, 0, tid)

        with patch("orchestrator.engine.receive_e8_package", side_effect=_fake_receive):
            engine.receive_e8_package(
                PROJECT, group_id, delivery_payload=payload, artifacts=artifacts
            )
        session = engine.get_session(PROJECT)
        bundle = engine._get_bundle(session)
        state = engine._load_e1_e8_state(session, bundle)
        rec = state["dispatched"][group_id]
        self.assertEqual(rec.get("attempts_failed"), 2)
        self.assertIs(rec.get("retry_exhausted"), True)
        self.assertEqual(rec.get("status"), "REWORK_REQUESTED")
        for tid in tids:
            task = session.tasks[tid]
            self.assertEqual(task.attempts_failed, 0, tid)
            self.assertNotEqual(task.state, TaskStatus.WAITING_DECISION, tid)
            self.assertIsNone(task.decision_kind, tid)


if __name__ == "__main__":
    unittest.main()

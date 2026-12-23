"""Targeted resilience tests for L2 QA / L3 execution model timeouts, retries and fault isolation."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from pydantic import ValidationError

from execution_plane import Calls, MockWorker, Model, Roster, StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from orchestrator.e8_receiver import run_l2_group_reviews
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.verifier.level2_qa import resolve_l2_qa_call_settings, run_level2_qa
from orchestrator.verifier.qa_client import QaModelRegistry
from se_contracts.budget import BudgetGuard
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    OrchestratorError,
    TaskKind,
    TaskRecord,
    TaskStatus,
    VerifyFinding,
)
from se_contracts.state_owner import force_rmtree
from se_llm.http_client import HttpLlmClient

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
FIRST_PILOT = "TG-GDD-M01-PILOT"
XIYOU_TPL = ROOT / "examples" / "execution" / "xiyou.yaml"


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, size) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> bool:
        return False


def _l2_config(root: Path, *, extra: dict | None = None) -> dict:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }
    if extra:
        cfg.update(extra)
    return cfg


def _build_tech_delivery(auth_id: str) -> tuple[dict, dict]:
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
        "baseline": "resilience-baseline",
        "manifest_sha256": stable_json_sha256({"group_id": BOOT, "files": file_hashes}),
    }
    payload = {
        "group_id": BOOT,
        "authorization_id": auth_id,
        "candidate_id": "cand-boot-resilience",
        "package_sha256": stable_json_sha256(package),
        "items": package["items"],
        "bindings": package["bindings"],
        "baseline": package["baseline"],
        "manifest_sha256": package["manifest_sha256"],
        "status": "DELIVERED",
    }
    return payload, artifacts


class TestL2QAModelResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="l2_l3_resilience_")
        self.addCleanup(self._tmp_dir.cleanup)
        self.root = Path(self._tmp_dir.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.task = TaskRecord(
            task_id="SYS-001",
            title="系统需求",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS_DEV",
            req_id="SYS-001",
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/systems/sys-001/"],
        )
        self.ctx = {
            "acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "满足需求"}],
            "attempt": 1,
        }
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        self.workdir = self.root / "workdir"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.sys_rel = "game/src/systems/sys-001/sys-001_system.json"
        sys_file = self.workdir / self.sys_rel
        sys_file.parent.mkdir(parents=True, exist_ok=True)
        sys_file.write_text(
            json.dumps(
                {
                    "req_id": "SYS-001",
                    "transitions": [{"on_input": "IN_TEST", "set_state": {"ST_SYS_001": 1}}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def _qa_config(self, **overrides) -> dict:
        cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://qa.example/v1",
            "model": "qa-primary",
            "api_key": "sk-local-test",
            "vision": False,
            "timeout_sec": 25,
            "max_attempts": 2,
            "api_backoff": {"max_retries": 5, "base_sec": 0},
        }
        cfg.update(overrides)
        return cfg

    def test_stream_partial_body_and_format_repair(self) -> None:
        def event(delta):
            return b"data: " + json.dumps(
                {"choices": [{"delta": delta}]}, ensure_ascii=False
            ).encode() + b"\r\n\r\n"

        first = _FakeResponse({})
        first.read = Mock(side_effect=[event({"content": '{"decision":'}) + b"data: [DONE]\n", b""])
        body = (
            b": heartbeat\n\ndata: {\"choices\":[]}\n\n"
            + event({"reasoning_content": "忽略推理"})
            + event({"content": '{"decision":"PASS","findings":['})
            + event({"content": '{"ac_id":"SYS-001-AC1","result":"PASS","evidence":"满足需求"}]}'})
            + b'data: {"cho'
        )
        repaired = _FakeResponse({})
        repaired.read = Mock(side_effect=IncompleteRead(body))
        with patch("orchestrator.verifier.level2_qa.open_http_request",
                   side_effect=[first, repaired]) as request:
            report = run_level2_qa(
                self.task, self.ctx, self.l1, self.bundle, self.workdir,
                changed_files=[self.sys_rel], is_mock_mode=False,
                qa_config=self._qa_config(stream=True),
            )
        self.assertEqual(report.decision, "PASS")
        self.assertEqual(request.call_count, 2)
        for call in request.call_args_list:
            self.assertIs(json.loads(call.args[0].data)["stream"], True)

    def test_non_stream_request_preserves_json_path(self) -> None:
        from se_contracts.level2_qa import _call_l2_qa_model

        payload = {"choices": [{"message": {"content": "ok"}}]}
        for options in ({}, {"stream": False}):
            with self.subTest(options=options), patch(
                "orchestrator.verifier.level2_qa.open_http_request"
            ) as request:
                response = request.return_value.__enter__.return_value
                response.read.side_effect = IncompleteRead(json.dumps(payload).encode())
                result = _call_l2_qa_model(
                    "qa-primary", api_base="https://qa.example/v1", api_key="test",
                    messages=[], timeout_sec=10, attempts=1, base_sec=0, **options,
                )
                self.assertEqual(result, (payload, 1))
                self.assertNotIn("stream", json.loads(request.call_args.args[0].data))

    def test_stream_done_and_empty_partial(self) -> None:
        from se_contracts.level2_qa import _read_l2_qa_response

        resp = Mock()
        resp.read.side_effect = [
            b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n'
            b'data: [DONE]\n\ndata: {"error":"ignored"}\n', b""
        ]
        choice = _read_l2_qa_response(resp, stream=True)["choices"][0]
        self.assertEqual(choice, {"message": {"content": "ok"}, "finish_reason": "stop"})
        resp.read.side_effect = IncompleteRead(b"")
        with self.assertRaises(IncompleteRead):
            _read_l2_qa_response(resp, stream=True)

    def test_timeout_is_bounded_by_max_attempts_and_logged(self) -> None:
        timeouts: list[float] = []

        def _timeout(req, *, timeout):
            timeouts.append(timeout)
            raise TimeoutError("simulated hung L2 QA model")

        with patch("orchestrator.verifier.level2_qa.open_http_request", side_effect=_timeout):
            with self.assertLogs("orchestrator.level2_qa", level="WARNING") as logs:
                with self.assertRaises(OrchestratorError) as raised:
                    run_level2_qa(
                        self.task,
                        self.ctx,
                        self.l1,
                        self.bundle,
                        self.workdir,
                        changed_files=[self.sys_rel],
                        is_mock_mode=False,
                        qa_config=self._qa_config(),
                    )
        err = raised.exception
        self.assertEqual(err.code, "ERR_L2_QA_MODEL_FAILED")
        self.assertEqual(err.details["attempts"], 2)
        self.assertEqual(err.details["timeout_sec"], 25.0)
        self.assertEqual(err.details["model"], "qa-primary")
        self.assertEqual(err.details["reason"], "timeout")
        self.assertEqual(timeouts, [25.0, 25.0])
        self.assertTrue(any("L2 QA" in line for line in logs.output))

    def test_call_settings_hard_cap_timeout_and_attempts(self) -> None:
        settings = resolve_l2_qa_call_settings(
            {"timeout_sec": 9999, "max_attempts": 99, "api_backoff": {"max_retries": 9, "base_sec": 0}}
        )
        self.assertEqual(settings["timeout_sec"], 180.0)
        self.assertEqual(settings["attempts"], 4)
        self.assertEqual(settings["max_retries"], 3)
        one = resolve_l2_qa_call_settings({"max_attempts": 1, "api_backoff": {"max_retries": 3, "base_sec": 0}})
        self.assertEqual(one["attempts"], 1)

    def test_fallback_model_used_after_primary_timeout(self) -> None:
        seen_models: list[str] = []
        timeouts: list[float] = []

        def _open(req, *, timeout):
            payload = json.loads(req.data.decode("utf-8"))
            self.assertIs(payload["stream"], True)
            seen_models.append(payload["model"])
            timeouts.append(timeout)
            if payload["model"] == "qa-primary":
                raise TimeoutError("simulated hang")
            return _FakeResponse(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "decision": "PASS",
                                        "findings": [
                                            {
                                                "ac_id": "SYS-001-AC1",
                                                "result": "PASS",
                                                "defect_type": None,
                                                "evidence": "fallback qa ok",
                                            }
                                        ],
                                        "notes": "qa fallback ok",
                                    }
                                )
                            }
                        }
                    ]
                }
            )

        qa_config = self._qa_config(
            stream=True, timeout_sec=17, max_attempts=1, fallback_model="qa-backup", api_backoff={"max_retries": 3, "base_sec": 0}
        )
        with patch("orchestrator.verifier.level2_qa.open_http_request", side_effect=_open):
            report = run_level2_qa(
                self.task,
                self.ctx,
                self.l1,
                self.bundle,
                self.workdir,
                changed_files=[self.sys_rel],
                is_mock_mode=False,
                qa_config=qa_config,
            )
        self.assertEqual(report.decision, "PASS")
        self.assertEqual(report.reviewer_model, "qa-backup")
        self.assertIn("备用模型", report.notes)
        self.assertEqual(seen_models, ["qa-primary", "qa-backup"])
        self.assertEqual(timeouts, [17.0, 17.0])

    def test_qa_registry_persists_fallback_and_limits(self) -> None:
        state_root = self.root / "qa_state"
        cfg = {
            "qa_verifier": {
                "mode": "api",
                "provider": "openai",
                "model": "qa-primary",
                "api_key": "sk-local-test",
                "timeout_sec": 30,
                "max_attempts": 2,
                "fallback_model": "qa-backup",
            }
        }
        reg = QaModelRegistry(cfg, state_root=state_root)
        spec = reg.get_qa_spec()
        self.assertEqual(spec["timeout_sec"], 30)
        self.assertEqual(spec["max_attempts"], 2)
        self.assertEqual(spec["fallback_model"], "qa-backup")
        snap = reg.apply_settings(
            {"qa_verifier": {"timeout_sec": 45, "max_attempts": 9, "fallback_model": "qa-backup-2"}}
        )
        self.assertEqual(snap["qa_verifier"]["timeout_sec"], 45)
        self.assertEqual(snap["qa_verifier"]["max_attempts"], 4)  # hard cap
        self.assertEqual(snap["qa_verifier"]["fallback_model"], "qa-backup-2")
        reloaded = QaModelRegistry(cfg, state_root=state_root)
        self.assertEqual(reloaded.get_qa_spec()["fallback_model"], "qa-backup-2")
        clamped = reg.apply_settings({"qa_verifier": {"timeout_sec": 9999}})
        self.assertEqual(clamped["qa_verifier"]["timeout_sec"], 180)

    def test_qa_final_model_failure_persists_error_and_can_retry(self) -> None:
        channel = InMemoryExecutionChannel(blob_root=self.root / "qafinal_blobs")
        engine = OrchestratorEngine(_l2_config(self.root / "qafinal"), base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator")
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        timeout_error = OrchestratorError(
            "ERR_L2_QA_MODEL_FAILED",
            "L2 QA 模型 qa-primary 调用失败（timeout）",
            {"reason": "timeout", "attempts": 2, "timeout_sec": 180.0, "model": "qa-primary"},
        )
        with patch.object(engine, "_task_satisfied", return_value=True):
            with patch("orchestrator.engine.run_level1_checks", return_value=self.l1), patch(
                "orchestrator.engine.run_level2_qa", side_effect=timeout_error
            ):
                failed = engine.run_qa_final(PROJECT)
            self.assertFalse(failed["passed"])
            self.assertEqual(failed["l2_error"]["error_code"], "ERR_L2_QA_MODEL_FAILED")
            self.assertEqual(failed["report"]["l2_error"]["details"]["reason"], "timeout")
            # L2-6: 终检 QA-FINAL 失败后项目进入明确终态 QA_FAILED，不再停留 RUNNING。
            self.assertEqual(failed["project_state"], "QA_FAILED")
            session = engine.get_session(PROJECT)
            self.assertEqual(session.tasks["QA-FINAL"].state, TaskStatus.FAILED)
            types = [ev["event_type"] for ev in engine.store.read_events(PROJECT)]
            self.assertIn("QA_FINAL_L2_MODEL_FAILED", types)
            self.assertIn("QA_FINAL_COMPLETED", types)

            ok_report = Level2Report(decision="PASS", reviewer_model="qa-primary", findings=[], notes="ok")
            with patch("orchestrator.engine.run_level1_checks", return_value=self.l1), patch(
                "orchestrator.engine.run_level2_qa", return_value=ok_report
            ):
                recovered = engine.run_qa_final(PROJECT)
            # 重试成功后 L2 QA 错误已清除，但显式 mock 模式的 QA-FINAL 仍不得判 passed / 可发布。
            self.assertIs(recovered["passed"], False, recovered)
            self.assertEqual(recovered["report"].get("verification_mode"), "mock", recovered["report"])
            self.assertIs(recovered["report"].get("release_eligible"), False, recovered["report"])
            self.assertTrue(recovered["report"].get("blocking_reasons"), recovered["report"])
            self.assertEqual(recovered["project_state"], "QA_FAILED")
            self.assertNotIn("l2_error", recovered)
            self.assertEqual(recovered["report"]["l2_report"]["decision"], "PASS")


class TestL2E8Isolation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="l2_e8_resilience_")
        self.addCleanup(self._tmp_dir.cleanup)
        self.root = Path(self._tmp_dir.name)

    def _new_engine(self) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        engine = OrchestratorEngine(
            _l2_config(self.root), base_dir=ROOT, force_mock=True, channel=channel,
integration_owner="orchestrator")
        return engine, channel

    def test_single_qa_member_failure_isolated_in_group_reviews(self) -> None:
        engine, _ = self._new_engine()
        session, _ = engine.load_project(FIXTURE)
        bundle = engine._get_bundle(session)
        workdir = self.root / "review_work"
        workdir.mkdir(parents=True, exist_ok=True)
        group_entry = {"task_ids": ["SYS-001", "NAR-001"]}
        artifacts = {
            "SYS-001": {"files": [{"path": "game/src/systems/sys-001/index.json"}]},
            "NAR-001": {"files": [{"path": "game/data/narrative/nar-001/index.yaml"}]},
        }
        l1_reports = {
            tid: Level1Report(passed=True, failed_checks=[], manual_required=[], details={}).model_dump(
                mode="json"
            )
            for tid in ("SYS-001", "NAR-001")
        }

        def _fake_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
            if task.task_id == "SYS-001":
                raise OrchestratorError(
                    "ERR_L2_QA_MODEL_FAILED",
                    "L2 QA 模型 qa-primary 调用失败（timeout）",
                    {"reason": "timeout", "attempts": 2, "timeout_sec": 180.0},
                )
            return Level2Report(
                decision="PASS",
                reviewer_model="fake-qa",
                findings=[VerifyFinding(ac_id="NAR-001-AC1", result="PASS", evidence="ok")],
            )

        with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=_fake_qa):
            review = run_l2_group_reviews(
                session,
                bundle,
                group_entry,
                artifacts,
                workdir,
                l1_reports,
                is_mock_mode=False,
                qa_config={"model": "qa-primary"},
            )
        self.assertEqual(review["reports"]["NAR-001"]["decision"], "PASS")
        self.assertEqual(review["reports"]["SYS-001"]["decision"], "ERROR")
        self.assertEqual(review["errors"]["SYS-001"]["error_code"], "ERR_L2_QA_MODEL_FAILED")
        self.assertEqual(review["errors"]["SYS-001"]["error_type"], "OrchestratorError")
        self.assertNotIn("SYS-001", review["feedback"])
        self.assertEqual(review["errors"]["SYS-001"]["category"], "qa_transport_error")
        self.assertEqual(review["failures"], [])
        self.assertEqual(review["requirement_defects"], [])

    def test_e8_qa_timeout_not_consuming_attempts_and_receive_retry_succeeds(self) -> None:
        engine, channel = self._new_engine()
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        engine.dispatch_ready_groups(PROJECT)
        auth_id = channel.sent_events[-1]["event"]["payload"]["authorization_id"]
        payload, artifacts = _build_tech_delivery(auth_id)
        channel.push_from_execution(
            PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts}
        )
        engine.sync_execution(PROJECT)

        timeout_error = OrchestratorError(
            "ERR_L2_QA_MODEL_FAILED",
            "L2 QA 模型 qa-primary 调用失败（timeout）",
            {"reason": "timeout", "attempts": 2, "timeout_sec": 180.0, "model": "qa-primary"},
        )
        with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=timeout_error):
            failed = engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(failed["verdict"], "TECH_REJECTED", failed)
        self.assertEqual(failed["failure"]["code"], "E8_L2_QA_MODEL_FAILED")
        self.assertTrue(failed.get("retryable"))
        evidence = failed["failure"]["evidence"]
        self.assertIn("TECH-001", evidence["l2_errors"])
        self.assertEqual(evidence["l2_reports"]["TECH-001"]["decision"], "ERROR")
        session = engine.get_session(PROJECT)
        task = session.tasks["TECH-001"]
        self.assertEqual(task.state, TaskStatus.WAITING_VERIFY)
        self.assertEqual(task.attempts_failed, 0)
        events = engine.store.read_events(PROJECT)
        types = [ev["event_type"] for ev in events]
        self.assertIn("E8_TECH_REJECTED", types)
        self.assertIn("E8_L2_QA_MODEL_FAILED", types)

        ok_report = Level2Report(
            decision="PASS",
            reviewer_model="qa-primary",
            findings=[VerifyFinding(ac_id="TECH-001-AC1", result="PASS", evidence="ok")],
        )
        with patch("orchestrator.e8_receiver.run_level2_qa", return_value=ok_report):
            accepted = engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(accepted["verdict"], "TECH_ACCEPTED", accepted)
        self.assertEqual(accepted["l2_reports"]["TECH-001"]["decision"], "PASS")
        task = engine.get_session(PROJECT).tasks["TECH-001"]
        self.assertEqual(task.attempts_failed, 0)
        self.assertEqual(task.state, TaskStatus.WAITING_VERIFY)


class TestL3ModelResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="l3_resilience_")
        self.addCleanup(self._tmp_dir.cleanup)
        self.root = Path(self._tmp_dir.name)
        self._env = patch.dict(os.environ, {"SE_L3_RESILIENCE_KEY": "local-test-key"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _spec(self, **overrides) -> Model:
        payload = dict(
            provider="compatible",
            model="primary",
            api_base="https://gateway.example/v1",
            api_key_env="SE_L3_RESILIENCE_KEY",
            timeout_sec=12,
            max_attempts=2,
        )
        payload.update(overrides)
        return Model(**payload)

    def test_record_usage_never_holds_budget_lock_while_waiting_on_db(self) -> None:
        """Regression for the v6.7 autorun `database is locked` deadlock.

        `_command_impl` holds a SQLite write transaction and calls `_capacity`,
        which takes `_budget_lock`. `record_usage` must therefore take the DB
        write lock BEFORE `_budget_lock`; taking `_budget_lock` first forms a
        cycle and eventually surfaces `OperationalError` that masks the real
        AI error. This test holds a DB write transaction, starts
        `record_usage`, and asserts the budget lock is still acquirable while
        that call waits on SQLite.
        """
        runtime = StandaloneExecutionRuntime(
            {
                "state_root": str(self.root / "lock_order_state"),
                "execution_templates": [str(XIYOU_TPL)],
                "integration_owner": "orchestrator",
            },
            base_dir=ROOT,
            force_mock=True,
        )
        session = runtime.load_handoff(FIXTURE)
        service = runtime.service
        write_held = threading.Event()
        release_write = threading.Event()
        writer_errors: list[BaseException] = []

        def hold_write_transaction() -> None:
            try:
                with closing(service._connect()) as db:
                    db.execute("BEGIN IMMEDIATE")
                    write_held.set()
                    release_write.wait(10)
                    db.rollback()
            except BaseException as exc:  # pragma: no cover - surfaced below
                writer_errors.append(exc)
                write_held.set()

        writer = threading.Thread(target=hold_write_transaction, daemon=True)
        writer.start()
        self.assertTrue(write_held.wait(5), "writer could not take the SQLite write lock")

        result: dict = {}

        def record() -> None:
            try:
                result["ok"] = service.record_usage(session, calls=1, cost=0.0)
            except BaseException as exc:  # pragma: no cover - asserted below
                result["error"] = exc

        recorder = threading.Thread(target=record, daemon=True)
        recorder.start()
        # Let record_usage reach its wait for the SQLite write lock.
        time.sleep(0.35)
        acquired = service._budget_lock.acquire(timeout=0.5)
        if acquired:
            service._budget_lock.release()
        release_write.set()
        writer.join(5)
        recorder.join(10)

        self.assertEqual(writer_errors, [])
        self.assertNotIn("error", result, result.get("error"))
        self.assertTrue(
            acquired,
            "record_usage held _budget_lock while waiting on SQLite: "
            "lock-order inversion with _command_impl -> _capacity",
        )
        self.assertTrue(result.get("ok"))

    def test_timeout_bounded_attempts_and_error_recorded(self) -> None:
        opener = Mock()
        opener.open.side_effect = TimeoutError("simulated hang")
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = self._spec()
        with self.assertLogs("execution_plane.ai", level="WARNING"):
            with self.assertRaises(OrchestratorError) as raised:
                calls.call(spec, "Return JSON.", {})
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(err.details["reason"], "timeout")
        self.assertEqual(err.details["attempts"], 2)
        self.assertEqual(err.details["timeout_seconds"], 12.0)
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual([call.kwargs["timeout"] for call in opener.open.call_args_list], [12.0, 12.0])
        self.assertEqual(calls.count, 2)
        self.assertIsNotNone(calls.last_error)
        self.assertEqual(calls.last_error["attempts"], 2)
        self.assertEqual(calls.last_error["model"], "primary")
        self.assertNotIn("local-test-key", json.dumps(calls.last_error))

    def test_timeout_and_attempt_caps_are_enforced_by_schema(self) -> None:
        from execution_plane.ai import MAX_CALL_TIMEOUT

        with self.assertRaises(ValidationError):
            self._spec(max_attempts=4)
        with self.assertRaises(ValidationError):
            self._spec(timeout_sec=MAX_CALL_TIMEOUT + 1)
        with self.assertRaises(ValidationError):
            self._spec(max_attempts=0)

    def test_fallback_model_used_after_primary_timeout(self) -> None:
        seen: list[tuple[str, float]] = []

        def _open(request, timeout=None):
            payload = json.loads(request.data.decode("utf-8"))
            seen.append((payload["model"], timeout))
            if payload["model"] == "primary":
                raise TimeoutError("simulated hang")
            return BytesIO(
                json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": '{"ping":"ok"}'}}]}
                ).encode()
            )

        opener = Mock()
        opener.open.side_effect = _open
        calls = Calls(BudgetGuard({}), opener=opener)
        spec = self._spec(fallback_model="backup", timeout_sec=9)
        with self.assertLogs("execution_plane.ai", level="WARNING"):
            result = calls.call(spec, "Return JSON.", {})
        self.assertEqual(result, {"ping": "ok"})
        self.assertEqual([name for name, _ in seen], ["primary", "primary", "backup"])
        self.assertTrue(all(float(timeout) == 9 for _, timeout in seen))
        self.assertEqual(calls.count, 3)
        self.assertTrue(calls.last_used_fallback)
        self.assertEqual(calls.last_model_used, "backup")
        self.assertIsNone(calls.last_error)

    def test_l3_autorun_isolates_item_failure_and_retries_recoverably(self) -> None:
        runtime = StandaloneExecutionRuntime(
            {
                "state_root": str(self.root / "l3_state"),
                "execution_templates": [str(XIYOU_TPL)],
                # This test asserts the legacy E8 receive gate semantics. Under
                # the default owner=execution (e843e4c) submit goes to the total
                # merger, which rejects the intentionally mock total_qa before
                # E8 is reached; the orchestrator-owned receive path is what the
                # test fixtures below patch and assert.
                "integration_owner": "orchestrator",
            },
            base_dir=ROOT,
            force_mock=False,
        )
        session = runtime.load_handoff(FIXTURE)
        session.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        session.tasks["TECH-001"].last_commit = "a" * 40
        roster = Roster.defaults().model_dump()
        roster["mode"] = "api"
        for agent in roster["producers"]:
            agent.update(provider="magpie", model="fake-producer")
        for agent in roster["reviewers"].values():
            agent.update(provider="magpie", model="fake-reviewer")
        for role in ("dispatch", "merge"):
            roster[role].update(provider="magpie", model=f"fake-{role}")
        revision = runtime.ai_settings(PROJECT)["revision"]
        runtime.ai_settings(PROJECT, {"revision": revision, "roster": roster})

        # Deterministic dispatch only (skip separate dispatch-model call; live AI starts at submit).
        runtime.service.command(
            session,
            runtime._bundles[PROJECT],
            "dispatch",
            {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": FIRST_PILOT},
            prepare_ai=False,
        )

        state = {"sys_fail": True}

        def _fake_call(self, spec, instructions, context):
            self.count += 1
            self.last_used_fallback = False
            self.last_model_used = spec.model
            if "独立核对" in instructions:
                return {"passed": True, "reason": "验收通过。"}
            if "集成顺序" in instructions:
                items = context.get("items") or {}
                order: list[str] = []
                while len(order) < len(items):
                    for tid, item in items.items():
                        if tid not in order and set(item.get("depends_on") or []) <= set(order):
                            order.append(tid)
                return {"order": order, "summary": "按依赖合流。"}
            if "运行时索引" in instructions:
                return {"summary": "运行时索引接入说明。"}
            tid = context.get("task_id")
            if tid == "SYS-001" and state["sys_fail"]:
                self.last_error = {
                    "error_code": "ERR_EXEC_AI_PROVIDER",
                    "message": "模型在 12 秒内未响应。",
                    "model": spec.model,
                    "attempts": 1,
                    "timeout_seconds": 12,
                }
                raise OrchestratorError(
                    "ERR_EXEC_AI_PROVIDER",
                    "模型在 12 秒内未响应。",
                    {"reason": "timeout", "timeout_seconds": 12, "attempts": 1, "model": spec.model},
                )
            with tempfile.TemporaryDirectory() as directory:
                worker_root = Path(directory)
                manifest = MockWorker("test").run(context, worker_root, 10).manifest
                files = [
                    {
                        "path": entry.path,
                        "base64": base64.b64encode((worker_root / entry.path).read_bytes()).decode("ascii"),
                    }
                    for entry in manifest.files
                ]
                return {"files": files}

        with patch.object(Calls, "call", new=_fake_call), self.assertLogs("execution_plane", level="WARNING"):
            first = runtime.autorun_group(PROJECT, group_id=FIRST_PILOT, approve_pending=True, allow_live=True)
        self.assertTrue(first["errors"], first)
        self.assertEqual(first["errors"][0]["action"], "submit")
        self.assertEqual(first["errors"][0]["task_id"], "SYS-001")
        self.assertEqual(first["errors"][0]["error_code"], "ERR_EXEC_AI_PROVIDER", first["errors"])
        group = runtime.get_snapshot(PROJECT)["groups"][FIRST_PILOT]
        sys_item = group["items"]["SYS-001"]
        self.assertEqual(sys_item["state"], "QUEUED")
        self.assertIsNone(sys_item["claim"])
        self.assertTrue(sys_item["can_claim"])
        self.assertEqual(sys_item["last_ai_error"]["error_code"], "ERR_EXEC_AI_PROVIDER")
        self.assertEqual(sys_item["last_ai_error"]["details"]["reason"], "timeout")
        nar_item = group["items"]["NAR-001"]
        self.assertIsNotNone(nar_item.get("artifact"))
        self.assertNotEqual(nar_item["state"], "QUEUED")
        events = runtime.list_events(PROJECT)
        self.assertTrue(
            any(
                ev["event_type"] == "ai_call_failed"
                and ev["payload"].get("task_id") == "SYS-001"
                and ev["payload"].get("error_code") == "ERR_EXEC_AI_PROVIDER"
                for ev in events
            )
        )
        self.assertTrue(
            any(
                ev["event_type"] == "artifact_state_changed"
                and ev["payload"].get("task_id") == "SYS-001"
                and ev["payload"].get("to_state") == "QUEUED"
                and ev["payload"].get("reason") == "ai_call_failed_no_verdict"
                for ev in events
            )
        )

        state["sys_fail"] = False
        with patch.object(Calls, "call", new=_fake_call):
            second = runtime.autorun_group(PROJECT, group_id=FIRST_PILOT, approve_pending=True, allow_live=True)
        self.assertEqual(second["errors"], [], second)
        self.assertTrue(second["delivered"], second)
        recovered = runtime.get_snapshot(PROJECT)["groups"][FIRST_PILOT]["items"]["SYS-001"]
        self.assertIsNotNone(recovered.get("artifact"))
        self.assertNotEqual(recovered["state"], "QUEUED")


class TestL3ClaimLeaseResilience(unittest.TestCase):
    """SUP-09：长模型调用超过 claim 有效期导致 submit 误报「被抢占」。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.runtime = StandaloneExecutionRuntime(
            {"state_root": str(self.root / "l3_state"), "execution_templates": [str(XIYOU_TPL)]},
            base_dir=ROOT,
            force_mock=False,
        )
        self.session = self.runtime.load_handoff(FIXTURE)
        self.session.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        self.session.tasks["TECH-001"].last_commit = "a" * 40
        self.bundle = self.runtime._bundles[PROJECT]
        self.runtime.service.command(
            self.session,
            self.bundle,
            "dispatch",
            {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": FIRST_PILOT},
            prepare_ai=False,
        )

    def tearDown(self) -> None:
        force_rmtree(Path(self._tmp.name))
        self._tmp.cleanup()

    def _group(self) -> dict:
        return self.runtime.get_snapshot(PROJECT)["groups"][FIRST_PILOT]

    def _claim(self, task_id: str = "SYS-001") -> dict:
        group = self._group()
        item = group["items"][task_id]
        self.runtime.service.command(
            self.session,
            self.bundle,
            "claim",
            {
                "command_id": str(uuid4()),
                "spec_version": SPEC,
                "group_id": FIRST_PILOT,
                "authorization_id": group["manifest"]["authorization_id"],
                "task_id": task_id,
                "expected_revision": item["state_revision"],
            },
            prepare_ai=False,
        )
        return self._group()["items"][task_id]

    def _submit_body(self, item: dict, *, token: str | None = None) -> dict:
        return {
            "command_id": str(uuid4()),
            "spec_version": SPEC,
            "group_id": FIRST_PILOT,
            "authorization_id": self._group()["manifest"]["authorization_id"],
            "task_id": item["task_id"],
            "expected_revision": item["state_revision"],
            "generation": item["claim"]["generation"],
            "claim_token": token if token is not None else item["claim"]["token"],
        }

    def test_claim_lease_covers_worst_case_model_calls(self) -> None:
        from execution_plane.ai import MAX_CALL_TIMEOUT
        from execution_plane.service import CLAIM_SECONDS

        self.assertGreaterEqual(CLAIM_SECONDS, MAX_CALL_TIMEOUT * 2)

    def test_renew_claim_extends_expiry_and_rejects_wrong_token(self) -> None:
        item = self._claim()
        key = (PROJECT, SPEC)
        with closing(self.runtime.service._connect()) as db:
            plan = self.runtime.service._load(db, key)
        claim = plan["dispatched"][FIRST_PILOT]["items"]["SYS-001"]["claim"]
        old_expiry = claim["expires_at"]
        claim["expires_at"] = old_expiry - 100
        with closing(self.runtime.service._connect()) as db, db:
            self.runtime.service._save(db, key, plan)

        body = self._submit_body(item)
        self.assertTrue(self.runtime.service._renew_claim(self.session, body))
        with closing(self.runtime.service._connect()) as db:
            renewed = self.runtime.service._load(db, key)["dispatched"][FIRST_PILOT]["items"]["SYS-001"]["claim"]
        self.assertGreater(renewed["expires_at"], old_expiry - 100)
        self.assertEqual(renewed["token"], claim["token"])

        # 旧 token 不得续租（已被替换）。
        self.assertFalse(self.runtime.service._renew_claim(self.session, {**body, "claim_token": "stale"}))

    def test_submit_distinguishes_replaced_from_expired_claim(self) -> None:
        item = self._claim()
        key = (PROJECT, SPEC)

        # 1) 被他人抢占：token 不匹配 → claim_replaced
        with self.assertRaises(OrchestratorError) as replaced:
            self.runtime.service.command(
                self.session, self.bundle, "submit", self._submit_body(item, token="someone-else"), prepare_ai=False
            )
        self.assertEqual(replaced.exception.code, "ERR_EXEC_CONFLICT")
        self.assertEqual(replaced.exception.details["reason"], "claim_replaced")

        # 2) 自身超时：token 匹配但已过期 → claim_expired
        with closing(self.runtime.service._connect()) as db:
            plan = self.runtime.service._load(db, key)
        plan["dispatched"][FIRST_PILOT]["items"]["SYS-001"]["claim"]["expires_at"] = 1.0
        with closing(self.runtime.service._connect()) as db, db:
            self.runtime.service._save(db, key, plan)
        with self.assertRaises(OrchestratorError) as expired:
            self.runtime.service.command(
                self.session, self.bundle, "submit", self._submit_body(item), prepare_ai=False
            )
        self.assertEqual(expired.exception.code, "ERR_EXEC_CONFLICT")
        self.assertEqual(expired.exception.details["reason"], "claim_expired")


class TestHttpLlmClientResilience(unittest.TestCase):
    def test_http_client_bounds_timeout_attempts_and_ping(self) -> None:
        timeouts: list[float] = []

        def _timeout(req, *, timeout):
            timeouts.append(timeout)
            raise TimeoutError("hang")

        client = HttpLlmClient(
            provider="compatible",
            model="m",
            api_base="https://gateway.example/v1",
            api_key="sk-local-test",
            max_retries=9,
            backoff_base_sec=0,
        )
        self.assertEqual(client.max_retries, 4)
        with patch("se_llm.http_client.open_http_request", side_effect=_timeout):
            with self.assertLogs("se_llm.http_client", level="WARNING"):
                with self.assertRaises(TimeoutError):
                    client.call_json("sys", "user", timeout_sec=9999, max_attempts=2)
        self.assertEqual(timeouts, [180.0, 180.0])
        self.assertIsNotNone(client.last_error)
        self.assertEqual(client.last_error["attempts"], 2)
        self.assertEqual(client.last_error["timeout_sec"], 180.0)
        self.assertEqual(client.last_error["reason"], "timeout")

        timeouts.clear()
        ping_client = HttpLlmClient(
            provider="compatible",
            model="m",
            api_base="https://gateway.example/v1",
            api_key="sk-local-test",
            max_retries=3,
            backoff_base_sec=0,
        )
        with patch("se_llm.http_client.open_http_request", side_effect=_timeout):
            result = ping_client.ping(timeout_sec=35)
        self.assertFalse(result["ok"])
        self.assertEqual(len(timeouts), 1)  # connection test is single-shot bounded

    def test_clamp_http_timeout_rejects_invalid_and_clamps(self) -> None:
        from se_llm.http_client import clamp_http_timeout

        self.assertEqual(clamp_http_timeout(0), 90.0)
        self.assertEqual(clamp_http_timeout("bad"), 90.0)
        self.assertEqual(clamp_http_timeout(1), 5.0)
        self.assertEqual(clamp_http_timeout(9999), 180.0)
        self.assertEqual(clamp_http_timeout(42), 42.0)


class TestL2QANoFalseGreenCriteria(unittest.TestCase):
    """缺陷2：L2 QA 空 AC / 空 finding / 缺 result 不得默认 PASS（mock 与 API 分支皆然）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l2_qa_no_false_green_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.task = TaskRecord(
            task_id="SYS-001",
            title="系统需求",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS_DEV",
            req_id="SYS-001",
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/systems/sys-001/"],
        )
        self.ctx = {
            "acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "满足需求"}],
            "attempt": 1,
        }
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        self.workdir = self.root / "workdir"
        self.rel = "game/src/systems/sys-001/sys-001_system.json"
        fpath = self.workdir / self.rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(
            json.dumps({"req_id": "SYS-001", "transitions": [{"on_input": "IN_A", "set_state": {"ST_X": 1}}]}),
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

    def _run(self, ctx: dict, *, is_mock_mode: bool, qa_config: dict | None = None) -> Level2Report:
        return run_level2_qa(
            self.task,
            ctx,
            self.l1,
            self.bundle,
            self.workdir,
            changed_files=[self.rel],
            is_mock_mode=is_mock_mode,
            qa_config=qa_config,
        )

    def _api_response(self, content: dict):
        return _FakeResponse(
            {"choices": [{"message": {"content": json.dumps(content, ensure_ascii=False)}}]}
        )

    def test_mock_empty_acceptance_criteria_never_passes(self) -> None:
        for bad_acs in ([], None, [{}], [{"ac_id": ""}], [{"text": "缺少 ac_id"}]):
            with self.subTest(acceptance_criteria=bad_acs):
                ctx = {"acceptance_criteria": bad_acs, "attempt": 1}
                rep = self._run(ctx, is_mock_mode=True)
                self.assertEqual(rep.decision, "FAIL", rep.model_dump())
                self.assertTrue(rep.findings, rep.model_dump())
                self.assertTrue(all(f.result == "FAIL" for f in rep.findings), rep.model_dump())
                self.assertIn("insufficient_criteria", rep.notes, rep.model_dump())
                self.assertIn("mock", rep.reviewer_model.lower(), rep.model_dump())

    def test_api_empty_finding_dict_or_missing_result_fails(self) -> None:
        # 空对象 {} / 缺 result / 空 result 都不得默认 PASS；同时保留缺 decision/空 findings/未覆盖 AC 硬失败。
        cases = (
            {"decision": "PASS", "findings": [{}]},
            {"decision": "PASS", "findings": [{"ac_id": "SYS-001-AC1"}]},
            {"decision": "PASS", "findings": [{"ac_id": "SYS-001-AC1", "result": ""}]},
            {"findings": []},
            {"decision": "PASS", "findings": []},
            {"decision": "PASS", "findings": [{"ac_id": "WRONG-AC", "result": "PASS"}]},
        )
        for content in cases:
            with self.subTest(content=content):
                with patch(
                    "orchestrator.verifier.level2_qa.open_http_request",
                    side_effect=lambda *args, **kwargs: self._api_response(content),
                ) as request:
                    with self.assertRaises(OrchestratorError) as raised:
                        self._run(self.ctx, is_mock_mode=False, qa_config=self.qa_config)
                self.assertEqual(request.call_count, 3)
                self.assertEqual(raised.exception.code, "ERR_L2_QA_MODEL_FAILED")
                self.assertEqual(raised.exception.details["error_type"], "qa_transport_error")

    def test_invalid_json_then_empty_then_valid(self):
        for result in ("PASS", "FAIL"):
            good = {"decision": result, "findings": [
                {"ac_id": "SYS-001-AC1", "result": result, "evidence": "qa review"}
            ]}
            with patch("se_contracts.level2_qa.open_http_request", side_effect=[
                _FakeResponse({"choices": [{"message": {"content": "{broken"}}]}),
                self._api_response({"decision": "PASS", "findings": []}),
                self._api_response(good),
            ]) as request:
                rep = self._run(self.ctx, is_mock_mode=False, qa_config=self.qa_config)
            self.assertEqual(rep.decision, result)
            for call in request.call_args_list[1:]:
                prompt = json.loads(call.args[0].data)["messages"][-1]["content"]
                self.assertIn("SYS-001-AC1", prompt)
                self.assertIn("findings", prompt)

    def test_valid_pass(self):
        # 对照：模型显式给出覆盖 AC 的 PASS finding 时仍可 PASS（证明失败不是恒假）。
        good = {
            "decision": "PASS",
            "findings": [
                {"ac_id": "SYS-001-AC1", "result": "PASS", "defect_type": None, "evidence": "qa ok"}
            ],
            "notes": "ok",
        }
        with patch(
            "orchestrator.verifier.level2_qa.open_http_request",
            return_value=self._api_response(good),
        ):
            rep_ok = self._run(self.ctx, is_mock_mode=False, qa_config=self.qa_config)
        self.assertEqual(rep_ok.decision, "PASS", rep_ok.model_dump())
        self.assertEqual(rep_ok.reviewer_model, "qa-primary", rep_ok.model_dump())

    def test_mock_valid_file_and_ac_still_passes(self) -> None:
        rep = self._run(self.ctx, is_mock_mode=True)
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        self.assertTrue(rep.findings, rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())
        self.assertEqual([f.ac_id for f in rep.findings], ["SYS-001-AC1"], rep.model_dump())


if __name__ == "__main__":
    unittest.main()

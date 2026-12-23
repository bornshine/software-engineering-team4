"""L2-6 回归测试：返工轮次上限 / 无进展检测 / 终检失败明确终态与人工升级。

覆盖：
- 纯编排规划：轮次计数持久化（收件记录内）、达到 max_rounds 停止、失败签名 + 失败任务
  文件内容连续 N 轮无变化提前停止、有任一实质进展继续、单任务尝试穷尽保持旧语义；
- 引擎端到端（真实 dispatch/sync/receive 状态机）：不断返工到上限 → BLOCKED + 人工升级事件；
  重复失败 + 文件无变化 → 提前 NO_PROGRESS 停止；有进展继续；人工 resume 重置预算；
- 传统 QA-FINAL 失败 → 项目 QA_FAILED，原因/升级可查，人工 resume 恢复；
- 委托执行层（integration_owner=execution）时从 L3 只读快照同步 QA-FINAL 失败 → L2 QA_FAILED，
  同一失败幂等、人工 ack 后不立即打回、新的失败轮次再次升级。
"""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.engine import (
    DEFAULT_REWORK_MAX_ROUNDS,
    DEFAULT_REWORK_NO_PROGRESS_ROUNDS,
    REWORK_STOP_NO_PROGRESS,
    REWORK_STOP_ROUNDS_EXHAUSTED,
    REWORK_STOP_TASK_ATTEMPTS,
    OrchestratorEngine,
    _e8_delivery_file_fingerprint,
    _e8_failure_signature,
    _rework_convergence_config,
)
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.protocol import IntegrationError
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    OrchestratorError,
    ProjectState,
    TaskStatus,
    VerifyFinding,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


def _l2_config(root: Path, rework: dict | None = None) -> dict:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }
    if rework is not None:
        cfg["rework_convergence"] = dict(rework)
    return cfg


def _artifacts(files_by_task: dict) -> dict:
    """files_by_task: {task_id: {path: content_text}} -> E8 artifacts 结构（含 sha256）。"""
    out = {}
    for tid, files in files_by_task.items():
        out[tid] = {
            "artifact_id": tid,
            "files": [
                {"path": path, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}
                for path, content in sorted(files.items())
            ],
        }
    return out


def _evidence(ac_by_task: dict, *, defect: str = "IMPLEMENTATION") -> dict:
    reports = {}
    feedback = {}
    for tid, acs in ac_by_task.items():
        reports[tid] = {
            "task_id": tid,
            "decision": "FAIL",
            "findings": [
                {
                    "ac_id": ac,
                    "result": "FAIL",
                    "defect_type": defect,
                    "evidence": "未通过",
                    "fix_hint": f"修复 {ac}",
                }
                for ac in acs
            ],
        }
        feedback[tid] = [f"[{tid}] {ac}: {defect}" for ac in acs]
    return {"l2_reports": reports, "l2_feedback": feedback, "failed_task_ids": sorted(ac_by_task)}


class TestReworkConvergencePlanner(unittest.TestCase):
    """`_plan_rework_convergence` 纯规划逻辑（不启动工作区/通道）。"""

    def _session(self, failed_attempts: dict | None = None, state: ProjectState = ProjectState.RUNNING):
        failed_attempts = failed_attempts or {}
        tasks = {
            tid: SimpleNamespace(attempts_failed=int(failed_attempts.get(tid, 0)), state=TaskStatus.FAILED)
            for tid in ("T1", "T2")
        }
        return SimpleNamespace(project_state=state, tasks=tasks)

    def _plan(
        self,
        session,
        rec,
        evidence,
        artifacts,
        *,
        max_rounds: int,
        no_progress_rounds: int,
        max_attempts: int = 9,
        failure_code: str = "E8_L2_QA_FAILED",
    ):
        return OrchestratorEngine._plan_rework_convergence(
            SimpleNamespace(),
            session=session,
            rec_entry=rec,
            group_entry={"task_ids": ["T1", "T2"]},
            evidence=evidence,
            artifacts=artifacts,
            failure_code=failure_code,
            failed_task_ids=sorted(evidence["failed_task_ids"]),
            max_attempts=max_attempts,
            cfg={"max_rounds": max_rounds, "no_progress_rounds": no_progress_rounds},
            group_id="TG-T",
            now_iso="2026-12-19T00:00:00Z",
        )

    def test_config_defaults_and_clamping(self) -> None:
        self.assertEqual(
            _rework_convergence_config(None),
            {"max_rounds": DEFAULT_REWORK_MAX_ROUNDS, "no_progress_rounds": DEFAULT_REWORK_NO_PROGRESS_ROUNDS},
        )
        self.assertEqual(DEFAULT_REWORK_MAX_ROUNDS, 3)
        self.assertEqual(DEFAULT_REWORK_NO_PROGRESS_ROUNDS, 2)
        clamped = _rework_convergence_config(
            {"policy": {"rework_convergence": {"max_rounds": 0, "no_progress_rounds": "bad"}}}
        )
        self.assertEqual(clamped, {"max_rounds": 1, "no_progress_rounds": DEFAULT_REWORK_NO_PROGRESS_ROUNDS})
        top = _rework_convergence_config({"rework_convergence": {"max_rounds": 999, "no_progress_rounds": 99}})
        self.assertEqual(top, {"max_rounds": 100, "no_progress_rounds": 50})

    def test_round_cap_stops_rework_even_when_every_round_progresses(self) -> None:
        session = self._session()
        rec: dict = {}
        artifacts = _artifacts({"T1": {"game/a.json": "v1"}})
        plans = []
        for round_no in (1, 2, 3):
            evidence = _evidence({"T1": [f"T1-AC{round_no}"]})
            plan = self._plan(session, rec, evidence, artifacts, max_rounds=3, no_progress_rounds=5)
            plans.append(plan)
        # 前两轮：签名变化视为进展，不停止。
        for idx in (0, 1):
            self.assertIsNone(plans[idx]["stop"])
            self.assertTrue(plans[idx]["summary"]["progress"])
            self.assertEqual(plans[idx]["summary"]["round"], idx + 1)
            self.assertEqual(plans[idx]["summary"]["stall_streak"], 0)
        # 第三轮：达到轮次上限，明确停止 + BLOCKED。
        stop = plans[2]["stop"]
        self.assertIsNotNone(stop)
        self.assertEqual(stop["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED)
        self.assertEqual(stop["reason"], "max_rounds")
        self.assertTrue(stop["block_project"])
        self.assertEqual(stop["project_state"], ProjectState.BLOCKED.value)
        self.assertEqual(stop["round"], 3)
        self.assertTrue(plans[2]["summary"]["stopped"])
        self.assertEqual(rec["rework_stop"]["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED)
        conv = rec["rework_convergence"]
        self.assertEqual(conv["round"], 3)
        self.assertEqual(len(conv["history"]), 3)
        self.assertTrue(conv["stopped"])
        # 停止后再收到旧交付：不再计数、不再重复升级。
        again = self._plan(session, rec, _evidence({"T1": ["T1-AC1"]}), artifacts, max_rounds=3, no_progress_rounds=5)
        self.assertTrue(again["already_stopped"])
        self.assertEqual(again["round"], 3)
        self.assertEqual(len(rec["rework_convergence"]["history"]), 3)

    def test_repeated_failure_signature_and_unchanged_files_stop_early(self) -> None:
        session = self._session()
        rec: dict = {}
        artifacts = _artifacts({"T1": {"game/a.json": "v1"}})
        evidence = _evidence({"T1": ["T1-AC1"]})
        first = self._plan(session, rec, evidence, artifacts, max_rounds=10, no_progress_rounds=2)
        self.assertIsNone(first["stop"])
        self.assertTrue(first["summary"]["progress"])
        second = self._plan(session, rec, evidence, artifacts, max_rounds=10, no_progress_rounds=2)
        self.assertIsNone(second["stop"])
        self.assertFalse(second["summary"]["progress"])
        self.assertEqual(second["summary"]["stall_streak"], 1)
        self.assertEqual(second["summary"]["changed_files"], [])
        third = self._plan(session, rec, evidence, artifacts, max_rounds=10, no_progress_rounds=2)
        stop = third["stop"]
        self.assertIsNotNone(stop)
        self.assertEqual(stop["stop_code"], REWORK_STOP_NO_PROGRESS)
        self.assertEqual(stop["reason"], "no_progress")
        self.assertTrue(stop["block_project"])
        self.assertEqual(stop["project_state"], ProjectState.BLOCKED.value)
        self.assertEqual(stop["round"], 3)
        self.assertEqual(stop["stall_streak"], 2)
        self.assertIn("无实质进展", stop["detail"])
        self.assertEqual(stop["changed_files"], [])
        self.assertEqual(third["summary"]["stop_code"], REWORK_STOP_NO_PROGRESS)
        # 失败签名稳定：同一失败（同 AC/任务/缺陷类型）的摘要两轮一致。
        self.assertEqual(
            first["summary"]["failure_signature_digest"], second["summary"]["failure_signature_digest"]
        )
        self.assertEqual(first["summary"]["files_digest"], second["summary"]["files_digest"])

    def test_progress_by_file_content_or_failure_signature_keeps_rework_going(self) -> None:
        session = self._session()
        rec: dict = {}
        ev_ac1 = _evidence({"T1": ["T1-AC1"]})
        ev_ac2 = _evidence({"T1": ["T1-AC2"]})
        self.assertNotEqual(
            _e8_failure_signature(ev_ac1, ["T1"], "E8_L2_QA_FAILED"),
            _e8_failure_signature(ev_ac2, ["T1"], "E8_L2_QA_FAILED"),
        )
        self.assertEqual(
            _e8_failure_signature(ev_ac1, ["T1"], "E8_L2_QA_FAILED"),
            _e8_failure_signature(_evidence({"T1": ["T1-AC1"]}), ["T1"], "E8_L2_QA_FAILED"),
        )
        sequence = [
            (ev_ac1, _artifacts({"T1": {"game/a.json": "v1"}})),  # r1 基线
            (ev_ac1, _artifacts({"T1": {"game/a.json": "v2"}})),  # r2 文件内容变化 → 进展
            (ev_ac1, _artifacts({"T1": {"game/a.json": "v2"}})),  # r3 无变化 → 停滞 1
            (ev_ac2, _artifacts({"T1": {"game/a.json": "v2"}})),  # r4 失败签名变化 → 进展
            (ev_ac2, _artifacts({"T1": {"game/a.json": "v2"}})),  # r5 无变化 → 停滞 1
            (ev_ac2, _artifacts({"T1": {"game/a.json": "v2"}})),  # r6 无变化 → 停滞 2 → 停止
        ]
        progress_flags = []
        stop_codes = []
        for evidence, artifacts in sequence:
            plan = self._plan(session, rec, evidence, artifacts, max_rounds=20, no_progress_rounds=2)
            progress_flags.append(plan["summary"]["progress"])
            stop_codes.append((plan["stop"] or {}).get("stop_code"))
        self.assertEqual(progress_flags, [True, True, False, True, False, False])
        self.assertEqual(stop_codes, [None, None, None, None, None, REWORK_STOP_NO_PROGRESS])
        history = rec["rework_convergence"]["history"]
        self.assertEqual(history[1]["changed_files"], ["T1:game/a.json"])
        self.assertNotEqual(history[0]["files_digest"], history[1]["files_digest"])
        self.assertNotEqual(history[2]["signature_digest"], history[3]["signature_digest"])
        self.assertEqual(rec["rework_convergence"]["round"], 6)

    def test_sibling_task_churn_is_not_progress_for_failed_task(self) -> None:
        session = self._session()
        rec: dict = {}
        evidence = _evidence({"T1": ["T1-AC1"]})
        plans = []
        for content in ("a", "b", "c"):
            artifacts = _artifacts({"T1": {"game/a.json": "fixed"}, "T2": {"game/b.json": content}})
            plans.append(self._plan(session, rec, evidence, artifacts, max_rounds=9, no_progress_rounds=2))
        fp = _e8_delivery_file_fingerprint(
            _artifacts({"T1": {"game/a.json": "fixed"}, "T2": {"game/b.json": "zzz"}}), ["T1"]
        )
        self.assertEqual(fp["scope"], "failed_tasks")
        self.assertEqual(list(fp["files"]), ["T1:game/a.json"])
        self.assertIsNone(plans[1]["stop"])
        self.assertFalse(plans[1]["summary"]["progress"])
        self.assertIsNotNone(plans[2]["stop"])
        self.assertEqual(plans[2]["stop"]["stop_code"], REWORK_STOP_NO_PROGRESS)

    def test_single_task_attempt_exhaustion_keeps_legacy_non_blocking_semantics(self) -> None:
        session = self._session({"T1": 1})
        rec: dict = {}
        plan = self._plan(
            session,
            rec,
            _evidence({"T1": ["T1-AC1"]}),
            _artifacts({"T1": {"game/a.json": "v1"}}),
            max_rounds=20,
            no_progress_rounds=5,
            max_attempts=2,
        )
        stop = plan["stop"]
        self.assertIsNotNone(stop)
        self.assertEqual(stop["stop_code"], REWORK_STOP_TASK_ATTEMPTS)
        self.assertFalse(stop["block_project"])
        self.assertEqual(stop["project_state"], ProjectState.RUNNING.value)


class TestReworkConvergenceEngine(unittest.TestCase):
    """真实 L2 状态机（orchestrator-owned + InMemory 通道）端到端回归。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l26_conv_engine_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _bootstrap(self, *, rework: dict, max_attempts: int = 3):
        try:
            from tests.test_decoupled_architecture import _produce_group_artifacts_with_l3_mock
        except ImportError:  # unittest discover -s tests
            from test_decoupled_architecture import _produce_group_artifacts_with_l3_mock

        cfg = _l2_config(self.root, rework)
        cfg["policy"]["max_attempts"] = max_attempts
        cfg["policy"]["oversized_task_hours"] = 16
        cfg["qa_verifier"] = {"mode": "mock", "vision": True, "timeout_sec": 60}
        cfg["estimation"] = {"mode": "baseline", "rework_ratio": 0.5}
        cfg["execution_templates"] = [str(ROOT / "examples" / "execution" / "xiyou_v2_full.yaml")]
        cfg["test_mode"] = {"all_workers_mock": True, "allow_mock_verification_for_tests": True}
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        engine = OrchestratorEngine(
            cfg, base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator"
        )
        engine.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
        engine.apply_gate_decision(PROJECT, "G1", {"note": "approve"})
        first = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(first["dispatched_groups"], ["TG-BOOTSTRAP-TECH"], first)
        payload, artifacts = _produce_group_artifacts_with_l3_mock(
            engine, PROJECT, "TG-BOOTSTRAP-TECH", blob_store=channel.blob_store
        )
        channel.push_from_execution(
            PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts}
        )
        engine.sync_execution(PROJECT)
        boot = engine.receive_e8_package(PROJECT, "TG-BOOTSTRAP-TECH")
        self.assertEqual(boot["verdict"], "TECH_ACCEPTED", boot)
        engine.activate_milestone(PROJECT, "TG-BOOTSTRAP-TECH")
        second = engine.dispatch_ready_groups(PROJECT)
        gid = "TG-GDD-M01-CORE"
        self.assertIn(gid, second["dispatched_groups"], second)
        task_ids = list(engine.get_execution_overview(PROJECT)["plan"]["groups"][gid]["task_ids"])
        self.assertGreaterEqual(len(task_ids), 2, task_ids)
        return cfg, channel, engine, gid, task_ids, _produce_group_artifacts_with_l3_mock

    def _reject_one_round(self, engine, channel, produce, gid, task_ids, round_no: int, *, ac_suffix=None, defect="IMPLEMENTATION"):
        if round_no > 1:
            # 返工轮次由 L2 重新派发（第一轮在 bootstrap 中已派发）。
            dispatched = engine.dispatch_ready_groups(PROJECT)
            self.assertIn(gid, dispatched["dispatched_groups"], dispatched)
        payload, artifacts = produce(engine, PROJECT, gid, blob_store=channel.blob_store)
        channel.push_from_execution(
            PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts}
        )
        engine.sync_execution(PROJECT)
        tid = task_ids[0]
        ac = f"{tid}-AC{ac_suffix if ac_suffix is not None else round_no}"
        evidence = _evidence({tid: [ac]}, defect=defect)
        error = IntegrationError("E8_L2_QA_FAILED", f"L2 QA FAILED round {round_no}", evidence)
        with patch("orchestrator.engine.receive_e8_package", side_effect=error):
            receipt = engine.receive_e8_package(PROJECT, gid)
        return receipt

    def _events(self, engine):
        return list(engine.store.read_events(PROJECT))

    def test_round_cap_blocks_project_escalates_and_human_resume_resets_budget(self) -> None:
        cfg, channel, engine, gid, task_ids, produce = self._bootstrap(
            rework={"max_rounds": 3, "no_progress_rounds": 5}
        )
        failed_tid = task_ids[0]
        for round_no in (1, 2):
            receipt = self._reject_one_round(engine, channel, produce, gid, task_ids, round_no)
            self.assertEqual(receipt["verdict"], "TECH_REJECTED", receipt)
            self.assertEqual(receipt["failure"]["code"], "E8_L2_QA_FAILED")
            conv = receipt["rework_convergence"]
            self.assertEqual(conv["round"], round_no)
            self.assertFalse(conv["stopped"])
            self.assertTrue(conv["progress"])
            self.assertNotIn("rework_stop", receipt)
            self.assertNotIn("project_state", receipt)
            session = engine.get_session(PROJECT)
            self.assertEqual(session.project_state, ProjectState.RUNNING)
            self.assertEqual(session.tasks[failed_tid].state, TaskStatus.FAILED)
            self.assertEqual(session.tasks[failed_tid].attempts_failed, round_no)
            types = [ev["event_type"] for ev in self._events(engine)]
            self.assertNotIn("REWORK_CONVERGENCE_STOPPED", types)
            self.assertNotIn("HUMAN_ESCALATION_REQUIRED", types)
        # 第 3 轮：达到上限 → 停止 + BLOCKED + 人工升级。
        receipt = self._reject_one_round(engine, channel, produce, gid, task_ids, 3)
        self.assertEqual(receipt["verdict"], "TECH_REJECTED", receipt)
        stop = receipt["rework_stop"]
        self.assertEqual(stop["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED)
        self.assertEqual(stop["reason"], "max_rounds")
        self.assertEqual(stop["round"], 3)
        self.assertTrue(stop["block_project"])
        self.assertEqual(receipt["project_state"], ProjectState.BLOCKED.value)
        self.assertEqual(receipt["rework_convergence"]["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED)
        session = engine.get_session(PROJECT)
        self.assertEqual(session.project_state, ProjectState.BLOCKED)
        self.assertEqual(session.tasks[failed_tid].state, TaskStatus.WAITING_DECISION)
        self.assertEqual(session.tasks[failed_tid].decision_kind.value, "RETRY_EXHAUSTED")
        # 停止后不再持有可自动重试的返工范围。
        state = engine._load_e1_e8_state(session, engine._get_bundle(session))
        rec = state["dispatched"][gid]
        self.assertNotIn("rework_task_ids", rec)
        self.assertEqual(rec["rework_convergence"]["round"], 3)
        self.assertEqual(rec["rework_convergence"]["stop"]["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED)
        self.assertEqual(rec["rework_stop"]["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED)
        # 事件与可查询的升级原因（SSE 监听者/HTTP 状态都能看到）。
        events = self._events(engine)
        types = [ev["event_type"] for ev in events]
        self.assertIn("REWORK_CONVERGENCE_STOPPED", types)
        self.assertIn("HUMAN_ESCALATION_REQUIRED", types)
        self.assertIn("PROJECT_STATE_CHANGED", types)
        esc_events = [ev for ev in events if ev["event_type"] == "HUMAN_ESCALATION_REQUIRED"]
        esc_payload = esc_events[-1].get("payload") or {}
        self.assertEqual(esc_payload.get("kind"), "rework_convergence")
        self.assertEqual(esc_payload.get("stop_code"), REWORK_STOP_ROUNDS_EXHAUSTED)
        self.assertEqual(esc_payload.get("project_state"), "BLOCKED")
        self.assertTrue(esc_payload.get("requires_human"))
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["project_state"], "BLOCKED")
        overview = status["rework_convergence"]
        self.assertIn(gid, overview["stopped_groups"])
        group_view = overview["groups"][gid]
        self.assertEqual(group_view["round"], 3)
        self.assertEqual(group_view["max_rounds"], 3)
        self.assertTrue(group_view["stopped"])
        self.assertEqual(group_view["stop"]["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED)
        self.assertTrue(any(e.get("kind") == "rework_convergence" for e in status["escalations"]))
        self.assertEqual(status["last_escalation"]["kind"], "rework_convergence")
        self.assertEqual(status["last_escalation"]["project_state"], "BLOCKED")
        # 重新加载引擎（持久化证据）：轮次计数、停止原因、升级记录都还在。
        engine2 = OrchestratorEngine(
            cfg, base_dir=ROOT, force_mock=True, channel=InMemoryExecutionChannel(blob_root=self.root / "blobs2"),
            integration_owner="orchestrator",
        )
        status2 = engine2.get_runtime_status(PROJECT)
        self.assertEqual(status2["project_state"], "BLOCKED")
        self.assertEqual(status2["rework_convergence"]["groups"][gid]["round"], 3)
        self.assertEqual(
            status2["rework_convergence"]["groups"][gid]["stop"]["stop_code"], REWORK_STOP_ROUNDS_EXHAUSTED
        )
        # BLOCKED 下不再派发新组。
        with self.assertRaises(OrchestratorError) as cm:
            engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(cm.exception.code, "ERR_PROJECT_NOT_RUNNING")
        self.assertIn("BLOCKED", cm.exception.message)
        # 人工 resume：项目恢复 RUNNING，组返工预算重置（保留历史）。
        engine.control(PROJECT, "resume", actor="human_director")
        resumed = engine.get_session(PROJECT)
        self.assertEqual(resumed.project_state, ProjectState.RUNNING)
        state = engine._load_e1_e8_state(resumed, engine._get_bundle(resumed))
        rec = state["dispatched"][gid]
        self.assertNotIn("rework_stop", rec)
        self.assertFalse(rec["rework_convergence"]["stopped"])
        self.assertEqual(rec["rework_convergence"]["round"], 0)
        self.assertEqual(rec["rework_convergence"]["stall_streak"], 0)
        self.assertEqual(len(rec["rework_convergence"]["history"]), 3)

    def test_repeated_failure_and_unchanged_files_stop_as_no_progress(self) -> None:
        cfg, channel, engine, gid, task_ids, produce = self._bootstrap(
            rework={"max_rounds": 9, "no_progress_rounds": 2}, max_attempts=9
        )
        failed_tid = task_ids[0]
        first = self._reject_one_round(engine, channel, produce, gid, task_ids, 1, ac_suffix=1)
        self.assertIsNone(first["rework_convergence"]["stop_code"])
        self.assertTrue(first["rework_convergence"]["progress"])
        second = self._reject_one_round(engine, channel, produce, gid, task_ids, 2, ac_suffix=1)
        self.assertNotIn("rework_stop", second)
        self.assertFalse(second["rework_convergence"]["progress"])
        self.assertEqual(second["rework_convergence"]["stall_streak"], 1)
        self.assertEqual(second["rework_convergence"]["changed_files"], [])
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)
        third = self._reject_one_round(engine, channel, produce, gid, task_ids, 3, ac_suffix=1)
        stop = third["rework_stop"]
        self.assertEqual(stop["stop_code"], REWORK_STOP_NO_PROGRESS, third)
        self.assertEqual(stop["reason"], "no_progress")
        self.assertTrue(stop["block_project"])
        self.assertEqual(stop["stall_streak"], 2)
        self.assertEqual(stop["round"], 3)
        self.assertEqual(stop["changed_files"], [])
        self.assertIn("无实质进展", stop["detail"])
        self.assertEqual(third["project_state"], "BLOCKED")
        session = engine.get_session(PROJECT)
        self.assertEqual(session.project_state, ProjectState.BLOCKED)
        self.assertEqual(session.tasks[failed_tid].state, TaskStatus.WAITING_DECISION)
        # 证据：停止原因 + 人工升级事件都可查。
        state = engine._load_e1_e8_state(session, engine._get_bundle(session))
        rec = state["dispatched"][gid]
        self.assertEqual(rec["rework_convergence"]["stall_streak"], 2)
        self.assertEqual(rec["rework_convergence"]["stop"]["stop_code"], REWORK_STOP_NO_PROGRESS)
        history = rec["rework_convergence"]["history"]
        self.assertEqual([h["round"] for h in history], [1, 2, 3])
        self.assertEqual(
            history[0]["signature_digest"], history[1]["signature_digest"], "同一失败签名应可比较"
        )
        self.assertEqual(history[0]["files_digest"], history[1]["files_digest"])
        self.assertEqual(history[2]["stop_code"], REWORK_STOP_NO_PROGRESS)
        events = self._events(engine)
        stop_events = [ev for ev in events if ev["event_type"] == "REWORK_CONVERGENCE_STOPPED"]
        self.assertTrue(stop_events)
        payload = stop_events[-1].get("payload") or {}
        self.assertEqual(payload.get("stop_code"), REWORK_STOP_NO_PROGRESS)
        self.assertEqual(payload.get("reason"), "no_progress")
        self.assertEqual(payload.get("project_state"), "BLOCKED")
        self.assertTrue(payload.get("requires_human"))
        self.assertTrue(any(ev["event_type"] == "HUMAN_ESCALATION_REQUIRED" for ev in events))
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["project_state"], "BLOCKED")
        self.assertEqual(status["last_escalation"]["stop_code"], REWORK_STOP_NO_PROGRESS)
        self.assertEqual(status["last_escalation"]["reason"], "no_progress")

    def test_progress_keeps_rework_running_beyond_no_progress_window(self) -> None:
        cfg, channel, engine, gid, task_ids, produce = self._bootstrap(
            rework={"max_rounds": 9, "no_progress_rounds": 2}, max_attempts=9
        )
        failed_tid = task_ids[0]
        for round_no in (1, 2, 3):
            # 每轮失败签名不同（新 AC）→ 视为有进展，即使 max_rounds/no_progress 都还远？
            # 这里专门验证：若按“重复即停滞”的错误实现，第 2/3 轮会提前停；正确实现继续 RUNNING。
            receipt = self._reject_one_round(engine, channel, produce, gid, task_ids, round_no)
            self.assertNotIn("rework_stop", receipt)
            conv = receipt["rework_convergence"]
            self.assertTrue(conv["progress"])
            self.assertEqual(conv["stall_streak"], 0)
            self.assertFalse(conv["stopped"])
            session = engine.get_session(PROJECT)
            self.assertEqual(session.project_state, ProjectState.RUNNING)
            self.assertEqual(session.tasks[failed_tid].state, TaskStatus.FAILED)
            self.assertEqual(session.tasks[failed_tid].attempts_failed, round_no)
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["project_state"], "RUNNING")
        self.assertEqual(status["rework_convergence"]["groups"][gid]["stopped"], False)
        self.assertEqual(status["rework_convergence"]["groups"][gid]["round"], 3)


class TestQaFinalTerminalState(unittest.TestCase):
    """传统 QA-FINAL 失败：L2 明确 QA_FAILED + 原因/人工升级可查 + 人工 resume 恢复。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l26_qafinal_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})

    def test_qa_final_failure_moves_project_to_qa_failed_and_escalates(self) -> None:
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        engine = OrchestratorEngine(
            _l2_config(self.root), base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator"
        )
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        fail_report = Level2Report(
            decision="FAIL",
            reviewer_model="fake-qa",
            findings=[VerifyFinding(ac_id="SYS-001-AC1", result="FAIL", defect_type="IMPLEMENTATION", evidence="bad")],
            notes="FAIL",
        )
        with patch.object(engine, "_task_satisfied", return_value=True):
            with patch("orchestrator.engine.run_level1_checks", return_value=self.l1), patch(
                "orchestrator.engine.run_level2_qa", return_value=fail_report
            ):
                failed = engine.run_qa_final(PROJECT)
        self.assertIs(failed["passed"], False)
        self.assertEqual(failed["project_state"], "QA_FAILED")
        session = engine.get_session(PROJECT)
        self.assertEqual(session.project_state, ProjectState.QA_FAILED)
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["project_state"], "QA_FAILED")
        failure = status["qa_final_failure"]
        self.assertIsNotNone(failure)
        self.assertEqual(failure["reason"], "qa_final_failed")
        self.assertTrue(failure["requires_human"])
        self.assertEqual(failure["project_state"], "QA_FAILED")
        self.assertTrue(failure["blocking_reasons"])
        self.assertEqual(status["last_escalation"]["kind"], "qa_final_failure")
        self.assertEqual(status["last_escalation"]["project_state"], "QA_FAILED")
        self.assertTrue(any(e.get("kind") == "qa_final_failure" for e in status["escalations"]))
        types = [ev["event_type"] for ev in engine.store.read_events(PROJECT)]
        self.assertIn("QA_FINAL_FAILED", types)
        self.assertIn("HUMAN_ESCALATION_REQUIRED", types)
        self.assertIn("PROJECT_STATE_CHANGED", types)
        # 人工 resume 后恢复 RUNNING 并清除失败标记（可重新触发 QA-FINAL）。
        engine.control(PROJECT, "resume", actor="human_director")
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["project_state"], "RUNNING")
        self.assertIsNone(status["qa_final_failure"])
        # 再次失败：从 RUNNING 仍能进入 QA_FAILED。
        with patch.object(engine, "_task_satisfied", return_value=True):
            with patch("orchestrator.engine.run_level1_checks", return_value=self.l1), patch(
                "orchestrator.engine.run_level2_qa", return_value=fail_report
            ):
                failed_again = engine.run_qa_final(PROJECT)
        self.assertEqual(failed_again["project_state"], "QA_FAILED")


class _SnapshotInMemoryChannel(InMemoryExecutionChannel):
    """InMemory 通道 + L3 只读快照接口（模拟 integration_owner=execution 的 HTTP 快照）。"""

    mode = "http"

    def __init__(self, snapshot: dict, **kwargs) -> None:
        super().__init__(**kwargs)
        self.snapshot = snapshot
        self.snapshot_calls = 0

    def _request(self, method: str, path: str, body=None):  # noqa: ANN001
        if method == "GET" and path == f"/projects/{PROJECT}/execution":
            self.snapshot_calls += 1
            return self.snapshot
        raise AssertionError(f"unexpected channel request: {method} {path}")


def _l3_snapshot(*, passed: bool, verified_at: str, rework_generation: int = 2) -> dict:
    return {
        "project_id": PROJECT,
        "spec_version": SPEC,
        "integration_owner": "execution",
        "groups": [],
        "integration": {
            "owner": "execution",
            "state": "COLLECTING",
            "available": True,
            "head_commit": "a" * 40,
            "head_commit_short": "aaaaaaa",
            "rework_generation": rework_generation,
            "qa_final": {
                "schema_version": "1.0",
                "head_commit": "b" * 40,
                "head_tree": "c" * 40,
                "passed": passed,
                "release_eligible": False,
                "verification_mode": "real",
                "rework_generation": rework_generation,
                "blocking_reasons": [] if passed else ["L2 QA failed: SYS-001-AC1"],
                "release_blockers": [] if passed else ["qa_final_failed"],
                "verified_at": verified_at,
            },
        },
    }


from tests.test_acceptance_basis import bind_snapshot_basis


class TestL3SnapshotQaSync(unittest.TestCase):
    """integration_owner=execution：L3 终检 FAILED 回流 COLLECTING 时，L2 不能仍显示 RUNNING。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l26_l3_sync_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _new_engine(self, channel):
        engine = OrchestratorEngine(
            _l2_config(self.root), base_dir=ROOT, force_mock=True, channel=channel,
            integration_owner="execution",
        )
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        bind_snapshot_basis(engine, channel.snapshot)
        return engine

    def test_l3_qa_final_failed_snapshot_moves_l2_to_qa_failed_idempotently(self) -> None:
        channel = _SnapshotInMemoryChannel(_l3_snapshot(passed=False, verified_at="2026-12-19T08:00:00Z"), blob_root=self.root / "blobs")
        engine = self._new_engine(channel)
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)

        first = engine.sync_execution(PROJECT)
        self.assertEqual(first["l3_qa_sync"]["failed"], True)
        self.assertEqual(first["l3_qa_sync"]["changed"], True)
        self.assertEqual(first["project_state"], "QA_FAILED")
        self.assertEqual(channel.snapshot_calls, 1)
        session = engine.get_session(PROJECT)
        self.assertEqual(session.project_state, ProjectState.QA_FAILED)
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["project_state"], "QA_FAILED")
        self.assertEqual(status["l3_integration"]["state"], "COLLECTING")
        self.assertTrue(status["l3_integration"]["qa_final_failed"])
        failure = status["qa_final_failure"]
        self.assertEqual(failure["reason"], "qa_final_failed_in_execution_plane")
        self.assertEqual(failure["source"], "l3_execution_snapshot")
        self.assertEqual(failure["integration_state"], "COLLECTING")
        self.assertTrue(failure["requires_human"])
        self.assertEqual(failure["project_state"], "QA_FAILED")
        self.assertEqual(failure["blocking_reasons"], ["L2 QA failed: SYS-001-AC1"])
        self.assertEqual(status["last_escalation"]["kind"], "qa_final_failure")
        self.assertEqual(status["last_escalation"]["source"], "l3_execution_snapshot")
        types = [ev["event_type"] for ev in engine.store.read_events(PROJECT)]
        self.assertIn("QA_FINAL_FAILED", types)
        self.assertIn("HUMAN_ESCALATION_REQUIRED", types)
        self.assertIn("PROJECT_STATE_CHANGED", types)
        esc_count = len([e for e in engine.get_runtime_status(PROJECT)["escalations"] if e.get("kind") == "qa_final_failure"])
        self.assertEqual(esc_count, 1)

        # 同一 L3 失败快照重复同步：保持 QA_FAILED，不重复升级。
        second = engine.sync_execution(PROJECT)
        self.assertEqual(second["l3_qa_sync"]["failed"], True)
        self.assertEqual(second["l3_qa_sync"]["changed"], False)
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.QA_FAILED)
        esc_count2 = len([e for e in engine.get_runtime_status(PROJECT)["escalations"] if e.get("kind") == "qa_final_failure"])
        self.assertEqual(esc_count2, 1)

        # 人工 resume → RUNNING；同一失败被 ack，不会立刻把项目打回 QA_FAILED。
        engine.control(PROJECT, "resume", actor="human_director")
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)
        ack_sync = engine.sync_execution(PROJECT)
        self.assertEqual(ack_sync["l3_qa_sync"]["failed"], True)
        self.assertEqual(ack_sync["l3_qa_sync"]["changed"], False)
        self.assertTrue(ack_sync["l3_qa_sync"].get("acknowledged"))
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)

        # L3 出现新的终检失败轮次（verified_at/代次变化）→ 再次升级为 QA_FAILED。
        channel.snapshot = _l3_snapshot(passed=False, verified_at="2026-12-19T09:30:00Z", rework_generation=3)
        bind_snapshot_basis(engine, channel.snapshot)
        third = engine.sync_execution(PROJECT)
        self.assertEqual(third["l3_qa_sync"]["changed"], True)
        self.assertEqual(third["project_state"], "QA_FAILED")
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.QA_FAILED)
        esc_count3 = len([e for e in engine.get_runtime_status(PROJECT)["escalations"] if e.get("kind") == "qa_final_failure"])
        self.assertEqual(esc_count3, 2)

    def test_snapshot_with_passed_qa_or_stale_spec_does_not_fail_project(self) -> None:
        channel = _SnapshotInMemoryChannel(_l3_snapshot(passed=True, verified_at="2026-12-19T08:00:00Z"), blob_root=self.root / "blobs_ok")
        engine = self._new_engine(channel)
        res = engine.sync_execution(PROJECT)
        self.assertEqual(res["l3_qa_sync"]["failed"], False)
        self.assertEqual(res["project_state"], "RUNNING")
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)
        self.assertIsNone(engine.get_runtime_status(PROJECT)["qa_final_failure"])
        stale = _l3_snapshot(passed=False, verified_at="2026-12-19T08:00:00Z")
        stale["spec_version"] = "v0.0.1-stale"
        channel.snapshot = stale
        res2 = engine.sync_execution(PROJECT)
        self.assertIsNone(res2.get("l3_qa_sync"))
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)
        self.assertIsNone(engine.get_runtime_status(PROJECT)["qa_final_failure"])


if __name__ == "__main__":
    unittest.main()

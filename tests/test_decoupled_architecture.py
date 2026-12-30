"""Comprehensive verification suite for the strictly decoupled L1 / L2 / L3 architecture."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import yaml

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from execution_plane import (
    MockWorker,
    StandaloneExecutionRuntime,
    artifact_file,
    materialize,
)
from execution_plane.server import ExecutionHTTPServer
from orchestrator.engine import OrchestratorEngine, OrchestratorError
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.server import MAX_REQUEST_BODY_BYTES, OrchestratorHTTPServer
from se_contracts.context import pack_task_context
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import canonical_file_bytes, compute_file_sha256, stable_json_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.protocol import ArtifactBlobStore, IntegrationError, externalize_package_artifacts
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    DecisionKind,
    Level2Report,
    ProjectState,
    TaskKind,
    TaskStatus,
    VerifyFinding,
)
from studio.server import StudioHTTPServer

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
FIXTURE_V2 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"
XIYOU_V2_TPL = REPO_ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload=None,
    origin: str | None = None,
    extra_headers: dict[str, str] | None = None,
):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if origin:
        headers["Origin"] = origin
    if extra_headers:
        headers.update(extra_headers)
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except Exception:
            return exc.code, {"raw": body}


def _produce_group_artifacts_with_l3_mock(
    engine: OrchestratorEngine,
    project_id: str,
    group_id: str,
    *,
    blob_store: ArtifactBlobStore | None = None,
) -> tuple[dict, dict]:
    """Simulate independent L3 producing a group from E1 dispatch and returning E8 payload + artifacts."""
    sess = engine.get_session(project_id)
    bundle = load_handoff_bundle(Path(sess.handoff_dir))
    overview = engine.get_execution_overview(project_id)
    entry = overview["plan"]["groups"][group_id]

    artifacts = {}
    items_index = {}
    landing_sources = [
        tid
        for tid in entry["task_ids"]
        if ((entry.get("item_policies") or {}).get(tid) or {}).get("landing") == "required"
    ]
    with tempfile.TemporaryDirectory(prefix="l3-sim-") as tmp:
        root = Path(tmp)
        for tid in entry["task_ids"]:
            task = sess.tasks[tid]
            ctx = pack_task_context(sess, bundle, task)
            ctx["attempt"] = 1
            ctx["injected_faults"] = []
            res = MockWorker(task.role).run(ctx, root, 30)
            assert res.ok and res.manifest is not None, f"MockWorker failed for {tid}: {res.error_message}"
            files = []
            fmap = {}
            for af in res.manifest.files:
                raw = canonical_file_bytes(root / af.path)
                sha = compute_file_sha256(root / af.path)
                files.append(artifact_file(af.path, sha, raw, blob_store=blob_store, force_external=bool(blob_store)))
                fmap[af.path] = sha
            artifacts[tid] = {
                "artifact_id": tid,
                "version": 1,
                "sha256": stable_json_sha256(fmap),
                "files": files,
                "bindings": [],
                "checks": [{"check_id": "L3.ITEM.L1", "result": "PASS"}],
                "producer": "l3_mock",
            }
            items_index[tid] = {"artifact_version": 1, "sha256": artifacts[tid]["sha256"], "files": fmap}
        for source_tid in landing_sources:
            landing_tid = f"SYS-LND-{source_tid}"
            rel = f"game/data/landings/{source_tid.lower()}/landing.json"
            raw = json.dumps({source_tid: 1}, ensure_ascii=False, sort_keys=True).encode("utf-8")
            sha = hashlib.sha256(raw).hexdigest()
            files = [artifact_file(rel, sha, raw, blob_store=blob_store, force_external=bool(blob_store))]
            fmap = {rel: sha}
            artifacts[landing_tid] = {
                "artifact_id": landing_tid,
                "version": 1,
                "sha256": stable_json_sha256(fmap),
                "files": files,
                "bindings": [{"source_task_id": source_tid, "artifact_id": landing_tid}],
                "checks": [{"check_id": "L3.LANDING", "result": "PASS"}],
                "producer": "l3_mock",
            }
            items_index[landing_tid] = {
                "artifact_version": 1,
                "sha256": artifacts[landing_tid]["sha256"],
                "files": fmap,
            }

    if blob_store is not None:
        artifacts = externalize_package_artifacts({"items": artifacts}, blob_store, force_external=True)["items"]

    package = {
        "items": items_index,
        "bindings": [],
        "baseline": "sim-baseline",
        "manifest_sha256": stable_json_sha256({"items": items_index}),
    }
    package_sha = stable_json_sha256(package)
    auth_id = str((overview.get("dispatched", {}).get(group_id) or {}).get("authorization_id") or "")
    delivery_payload = {
        "group_id": group_id,
        "authorization_id": auth_id,
        "candidate_id": f"cand-{group_id}",
        "package_sha256": package_sha,
        "items": items_index,
        "bindings": package["bindings"],
        "baseline": package["baseline"],
        "manifest_sha256": package["manifest_sha256"],
        "status": "DELIVERED",
    }
    return delivery_payload, artifacts


class TestDecoupledArchitecture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="se-decoupled-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_l2_engine(
        self,
        *,
        cost_cap: float = 50.0,
        call_cap: int = 2000,
        max_attempts: int = 3,
        templates: list[str] | None = None,
    ) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        blob_root = self.tmp / "blobs"
        channel = InMemoryExecutionChannel(blob_root=blob_root)
        cfg = {
            "state_root": str(self.tmp / "l2_state"),
            "workspace_root": str(self.tmp / "l2_workspace"),
            "ingest": {"auxiliary_files": "compat"},
            "qa_verifier": {"mode": "mock", "vision": True, "timeout_sec": 60},
            "policy": {"max_attempts": max_attempts, "human_spot_check": [], "oversized_task_hours": 16},
            "budget": {"project_cost_cap": cost_cap, "project_call_cap": call_cap, "per_attempt_call_cap": 40},
            "estimation": {"mode": "baseline", "rework_ratio": 0.5},
            "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        }
        if templates is not None:
            cfg["execution_templates"] = templates
        engine = OrchestratorEngine(cfg, base_dir=REPO_ROOT, force_mock=True, channel=channel, integration_owner="orchestrator")
        return engine, channel

    def test_01_strict_static_layer_isolation(self) -> None:
        self.assertFalse((REPO_ROOT / "orchestrator" / "workers").exists(), "orchestrator/workers/ must be removed")
        for forbidden in (
            "execution.py",
            "execution_ai.py",
            "execution_artifacts.py",
            "execution_capacity.py",
            "execution_config.py",
            "execution_evidence.py",
            "execution_integration.py",
            "execution_plan.py",
            "execution_remote.py",
            "execution_revision.py",
            "execution_rework.py",
        ):
            self.assertFalse((REPO_ROOT / "orchestrator" / forbidden).exists(), f"orchestrator/{forbidden} must be removed")

        orch_files = list((REPO_ROOT / "orchestrator").rglob("*.py"))
        for fp in orch_files:
            if "__pycache__" in fp.parts:
                continue
            text = fp.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"^\s*(from|import)\s+(execution_plane|deliberation)\b", text, re.M),
                f"Forbidden cross-layer import in {fp}",
            )

        exec_files = list((REPO_ROOT / "execution_plane").rglob("*.py")) + [REPO_ROOT / "execution_app.py"]
        for fp in exec_files:
            if "__pycache__" in fp.parts:
                continue
            text = fp.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"^\s*(from|import)\s+(orchestrator|deliberation)\b", text, re.M),
                f"Forbidden cross-layer import in {fp}",
            )

        delib_files = list((REPO_ROOT / "deliberation").rglob("*.py"))
        for fp in delib_files:
            if "__pycache__" in fp.parts:
                continue
            text = fp.read_text(encoding="utf-8")
            self.assertIsNone(
                re.search(r"^\s*(from|import)\s+(orchestrator|execution_plane)\b", text, re.M),
                f"Forbidden cross-layer import in {fp}",
            )

    def test_02_full_decoupled_lifecycle_bootstrap_4_disciplines_and_g4_release(self) -> None:
        engine, channel = self._make_l2_engine(templates=[str(XIYOU_V2_TPL)])
        sess, mode = engine.load_project(FIXTURE_V1, engine_plugin_id="web-canvas-ts")
        self.assertEqual(mode, "NEW")
        self.assertEqual(sess.project_state, ProjectState.AWAITING_TECH_CONFIRM)

        # G1 confirms tech profile & locks contracts
        sess = engine.apply_gate_decision("xiyou-nverguo", "G1", {"note": "approve"})
        self.assertEqual(sess.project_state, ProjectState.RUNNING)

        # Step 1: Only BOOTSTRAP (TECH-001) should be dispatched first (Option 1A)
        d1 = engine.dispatch_ready_groups("xiyou-nverguo")
        self.assertEqual(d1["dispatched_groups"], ["TG-BOOTSTRAP-TECH"])
        self.assertEqual(engine.get_session("xiyou-nverguo").tasks["TECH-001"].state, TaskStatus.RUNNING)

        # L3 produces TECH-001 and delivers via ArtifactBlobStore external refs
        payload, artifacts = _produce_group_artifacts_with_l3_mock(
            engine, "xiyou-nverguo", "TG-BOOTSTRAP-TECH", blob_store=channel.blob_store
        )
        channel.push_from_execution("xiyou-nverguo", "v1.0.0", "task_package_delivered", payload, attachment={"artifacts": artifacts})
        synced = engine.sync_execution("xiyou-nverguo")
        self.assertEqual(synced["received_deliveries"], ["TG-BOOTSTRAP-TECH"])

        receipt = engine.receive_e8_package("xiyou-nverguo", "TG-BOOTSTRAP-TECH")
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED")
        # Option 4A: authoritative scenario_replay.mjs must be injected into candidate tree
        self.assertIn("game/tools/scenario_replay.mjs", receipt["tree_files"])

        ms = engine.activate_milestone("xiyou-nverguo", "TG-BOOTSTRAP-TECH")
        self.assertEqual(ms["status"], "MILESTONE_ACTIVE")
        self.assertEqual(engine.get_session("xiyou-nverguo").tasks["TECH-001"].state, TaskStatus.SUCCEEDED)
        self.assertTrue((engine.workspace_mgr.main_workspace("xiyou-nverguo") / "game/tools/scenario_replay.mjs").is_file())

        # Step 2: M01 split into two subgroups (CORE: SYS+NAR, MEDIA: ART+AUD)
        d2 = engine.dispatch_ready_groups("xiyou-nverguo")
        self.assertEqual(sorted(d2["dispatched_groups"]), ["TG-GDD-M01-CORE", "TG-GDD-M01-MEDIA"])

        # Complete CORE first -> INTEG-GDD-M01 must NOT yet be SUCCEEDED until MEDIA also completes!
        for gid, expect_m01_done in [("TG-GDD-M01-CORE", False), ("TG-GDD-M01-MEDIA", True)]:
            p, arts = _produce_group_artifacts_with_l3_mock(engine, "xiyou-nverguo", gid, blob_store=channel.blob_store)
            channel.push_from_execution("xiyou-nverguo", "v1.0.0", "task_package_delivered", p, attachment={"artifacts": arts})
            engine.sync_execution("xiyou-nverguo")
            rec = engine.receive_e8_package("xiyou-nverguo", gid)
            self.assertEqual(rec["verdict"], "TECH_ACCEPTED", rec)
            # Option 2B: deterministic module_binding.json generated without any Worker
            self.assertIn("game/src/modules/gdd-m01/module_binding.json", rec["tree_files"])
            engine.activate_milestone("xiyou-nverguo", gid)
            integ_state = engine.get_session("xiyou-nverguo").tasks["INTEG-GDD-M01"].state
            if expect_m01_done:
                self.assertEqual(integ_state, TaskStatus.SUCCEEDED)
            else:
                self.assertNotEqual(integ_state, TaskStatus.SUCCEEDED)

        # Step 3: M02 split subgroups (CORE + MEDIA)
        d3 = engine.dispatch_ready_groups("xiyou-nverguo")
        self.assertEqual(sorted(d3["dispatched_groups"]), ["TG-GDD-M02-CORE", "TG-GDD-M02-MEDIA"])
        for gid in ["TG-GDD-M02-CORE", "TG-GDD-M02-MEDIA"]:
            p, arts = _produce_group_artifacts_with_l3_mock(engine, "xiyou-nverguo", gid, blob_store=channel.blob_store)
            channel.push_from_execution("xiyou-nverguo", "v1.0.0", "task_package_delivered", p, attachment={"artifacts": arts})
            engine.sync_execution("xiyou-nverguo")
            rec = engine.receive_e8_package("xiyou-nverguo", gid)
            self.assertEqual(rec["verdict"], "TECH_ACCEPTED", rec)
            engine.activate_milestone("xiyou-nverguo", gid)
        self.assertEqual(engine.get_session("xiyou-nverguo").tasks["INTEG-GDD-M02"].state, TaskStatus.SUCCEEDED)

        # Step 3b: P0 runtime integration is a real E1 group (L2-1) and must
        # finish before QA-FINAL: it wires every production module into the
        # real entry.  The old template's five groups are extended by it.
        d4 = engine.dispatch_ready_groups("xiyou-nverguo")
        self.assertEqual(d4["dispatched_groups"], ["TG-INTEG-RUNTIME"])
        p, arts = _produce_group_artifacts_with_l3_mock(
            engine, "xiyou-nverguo", "TG-INTEG-RUNTIME", blob_store=channel.blob_store
        )
        channel.push_from_execution("xiyou-nverguo", "v1.0.0", "task_package_delivered", p, attachment={"artifacts": arts})
        engine.sync_execution("xiyou-nverguo")
        rec = engine.receive_e8_package("xiyou-nverguo", "TG-INTEG-RUNTIME")
        self.assertEqual(rec["verdict"], "TECH_ACCEPTED", rec)
        engine.activate_milestone("xiyou-nverguo", "TG-INTEG-RUNTIME")
        self.assertEqual(engine.get_session("xiyou-nverguo").tasks["INTEG-RUNTIME"].state, TaskStatus.SUCCEEDED)

        # Step 4: Built-in QA-FINAL（零 Worker）在显式 mock 模式下如实标记 mock；
        # mock 调试允许 passed=true，但 release_eligible 恒为 false，G4 必须明确拒绝发布。
        qa_res = engine.run_qa_final("xiyou-nverguo")
        report = qa_res["report"]
        self.assertEqual(report.get("verification_mode"), "mock", report)
        self.assertEqual((report.get("build_smoke") or {}).get("result"), "NOT_RUN", report)
        self.assertIn("mock", str((report.get("l2_report") or {}).get("reviewer_model", "")).lower())
        self.assertIs(qa_res["passed"], True, f"mock 调试链路应可通过 QA-FINAL: {qa_res}")
        self.assertIs(report.get("release_eligible"), False, f"mock 验收不得 release_eligible=true: {report}")
        self.assertIn("mock_mode_not_release_eligible", report.get("release_blockers", []), report)
        self.assertEqual(qa_res.get("project_state"), "AWAITING_RELEASE", qa_res)
        self.assertTrue(engine.get_session("xiyou-nverguo").qa_final_report_ref)
        with self.assertRaises(OrchestratorError) as ctx:
            engine.apply_gate_decision("xiyou-nverguo", "G4", {"action": "approve_release"})
        self.assertEqual(ctx.exception.code, "ERR_RELEASE_REQUIRES_REAL_VERIFICATION")
        self.assertNotEqual(
            engine.get_session("xiyou-nverguo").project_state,
            ProjectState.RELEASED,
            "mock 验收报告不得被 G4 发布为 RELEASED",
        )

    def test_03_e1_control_e12_budget_pause_and_delta_upgrade(self) -> None:
        engine, channel = self._make_l2_engine(cost_cap=1.0)
        engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision("xiyou-nverguo", "G1", {})
        engine.dispatch_ready_groups("xiyou-nverguo")

        # Manual pause/resume emit E1_CONTROL
        engine.control("xiyou-nverguo", "pause")
        ctrl_events = [e["event"]["payload"]["action"] for e in channel.sent_events if e["event"]["event_type"] == "execution_control"]
        self.assertIn("PAUSE", ctrl_events)
        engine.control("xiyou-nverguo", "resume")
        ctrl_events = [e["event"]["payload"]["action"] for e in channel.sent_events if e["event"]["event_type"] == "execution_control"]
        self.assertIn("RESUME", ctrl_events)

        # E12 status report reporting over-budget cost triggers automatic PAUSE + E1_CONTROL(PAUSE)
        channel.push_from_execution(
            "xiyou-nverguo",
            "v1.0.0",
            "execution_status_report",
            {"capacity": {"budget": {"calls_used": 50, "cost_used": 2.5}}},
        )
        engine.sync_execution("xiyou-nverguo")
        self.assertEqual(engine.get_session("xiyou-nverguo").project_state, ProjectState.PAUSED)

        # Delta upgrade v1.0.0 -> v1.1.0 emits E1_CONTROL(REVOKE_SPEC)
        sess_v2, mode = engine.load_project(FIXTURE_V2)
        self.assertEqual(mode, "UPGRADE")
        self.assertEqual(sess_v2.spec_version, "v1.1.0")
        ctrl_events = [e["event"]["payload"]["action"] for e in channel.sent_events if e["event"]["event_type"] == "execution_control"]
        self.assertIn("REVOKE_SPEC", ctrl_events)

    def test_04_e8_requirement_defect_escalates_to_g3_not_l3_rework(self) -> None:
        engine, channel = self._make_l2_engine()
        engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision("xiyou-nverguo", "G1", {})
        engine.dispatch_ready_groups("xiyou-nverguo")
        p, arts = _produce_group_artifacts_with_l3_mock(engine, "xiyou-nverguo", "TG-BOOTSTRAP-TECH")
        channel.push_from_execution("xiyou-nverguo", "v1.0.0", "task_package_delivered", p, attachment={"artifacts": arts})
        engine.sync_execution("xiyou-nverguo")

        fake_defect = Level2Report(
            task_id="TECH-001",
            attempt=1,
            decision="FAIL",
            findings=[
                VerifyFinding(
                    ac_id="TECH-001-AC1",
                    result="FAIL",
                    defect_type="REQUIREMENT_DEFECT",
                    note="需求文档存在矛盾定义",
                    requirement_quote="女儿国",
                )
            ],
            summary="发现需求缺陷",
        )
        with patch("orchestrator.e8_receiver.run_level2_qa", return_value=fake_defect):
            rec = engine.receive_e8_package("xiyou-nverguo", "TG-BOOTSTRAP-TECH")
        self.assertEqual(rec["verdict"], "SUSPENDED_REQ_DEFECT")
        task = engine.get_session("xiyou-nverguo").tasks["TECH-001"]
        self.assertEqual(task.state, TaskStatus.WAITING_DECISION)
        self.assertEqual(task.decision_kind, DecisionKind.REQUIREMENT_DEFECT)

        # G3 exports CR cleanly
        sess = engine.apply_gate_decision("xiyou-nverguo", "G3", {"task_id": "TECH-001", "summary": "需求矛盾需修正"})
        self.assertEqual(len(sess.change_requests), 1)

    def test_04b_budget_reservation_prevents_oversubscription_and_releases(self) -> None:
        engine, channel = self._make_l2_engine(cost_cap=1.0, call_cap=7)
        engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision("xiyou-nverguo", "G1", {})

        first = engine.dispatch_ready_groups("xiyou-nverguo")
        self.assertEqual(first["dispatched_groups"], ["TG-BOOTSTRAP-TECH"])
        sess = engine.get_session("xiyou-nverguo")
        # 计划中 4 个未完成组（BOOTSTRAP + 2 模块 + INTEG-RUNTIME）共享预算切片：
        # 单组就绪只按 1/4 份额预留（不再吞掉 100% 预算造成后续组死锁）。
        self.assertEqual(sess.budget.calls_reserved, 1)
        self.assertAlmostEqual(sess.budget.cost_reserved, 0.25, places=6)

        # 预算已被在途组预留：再次派发不得把“已预留”误判为“已耗尽”并暂停项目。
        again = engine.dispatch_ready_groups("xiyou-nverguo")
        self.assertEqual(again["dispatched_groups"], [])
        self.assertFalse(again.get("paused"))
        self.assertEqual(engine.get_session("xiyou-nverguo").project_state, ProjectState.RUNNING)

        payload, artifacts = _produce_group_artifacts_with_l3_mock(
            engine, "xiyou-nverguo", "TG-BOOTSTRAP-TECH", blob_store=channel.blob_store
        )
        channel.push_from_execution(
            "xiyou-nverguo", "v1.0.0", "task_package_delivered", payload, attachment={"artifacts": artifacts}
        )
        engine.sync_execution("xiyou-nverguo")
        receipt = engine.receive_e8_package("xiyou-nverguo", "TG-BOOTSTRAP-TECH")
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        sess = engine.get_session("xiyou-nverguo")
        self.assertEqual(sess.budget.calls_reserved, 0)
        self.assertEqual(sess.budget.cost_reserved, 0.0)

        engine.activate_milestone("xiyou-nverguo", "TG-BOOTSTRAP-TECH")
        next_dispatch = engine.dispatch_ready_groups("xiyou-nverguo")
        self.assertEqual(sorted(next_dispatch["dispatched_groups"]), ["TG-GDD-M01", "TG-GDD-M02"])

    def test_04c_max_attempts_requires_human_decision_and_rework_resets(self) -> None:
        engine, _ = self._make_l2_engine(max_attempts=1)
        engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision("xiyou-nverguo", "G1", {})
        engine.dispatch_ready_groups("xiyou-nverguo")
        payload, artifacts = _produce_group_artifacts_with_l3_mock(
            engine, "xiyou-nverguo", "TG-BOOTSTRAP-TECH"
        )

        with patch(
            "orchestrator.engine.receive_e8_package",
            side_effect=IntegrationError("TEST_FORCE_FAIL", "forced rejection"),
        ):
            receipt = engine.receive_e8_package(
                "xiyou-nverguo",
                "TG-BOOTSTRAP-TECH",
                delivery_payload=payload,
                artifacts=artifacts,
            )
        self.assertEqual(receipt["verdict"], "TECH_REJECTED")
        task = engine.get_session("xiyou-nverguo").tasks["TECH-001"]
        self.assertEqual(task.state, TaskStatus.WAITING_DECISION)
        self.assertEqual(task.decision_kind, DecisionKind.RETRY_EXHAUSTED)
        # 达到尝试上限后，不能再被自动派发。
        self.assertEqual(engine.dispatch_ready_groups("xiyou-nverguo")["dispatched_groups"], [])

        # 人工 G2 retry 清空失败计数并重新授权派发。
        engine.apply_gate_decision(
            "xiyou-nverguo",
            "G2",
            {"task_id": "TECH-001", "action": "retry", "guidance": "修正后重试"},
        )
        task = engine.get_session("xiyou-nverguo").tasks["TECH-001"]
        self.assertEqual(task.state, TaskStatus.READY)
        self.assertEqual(task.attempts_failed, 0)
        self.assertEqual(
            engine.dispatch_ready_groups("xiyou-nverguo")["dispatched_groups"], ["TG-BOOTSTRAP-TECH"]
        )

    def test_04d_e8_rejects_package_tampering(self) -> None:
        engine, _ = self._make_l2_engine()
        engine.load_project(FIXTURE_V1)
        engine.apply_gate_decision("xiyou-nverguo", "G1", {})
        engine.dispatch_ready_groups("xiyou-nverguo")
        payload, artifacts = _produce_group_artifacts_with_l3_mock(
            engine, "xiyou-nverguo", "TG-BOOTSTRAP-TECH"
        )
        payload = dict(payload)
        payload["package_sha256"] = "0" * 64
        with self.assertRaises(OrchestratorError) as ctx:
            engine.receive_e8_package(
                "xiyou-nverguo",
                "TG-BOOTSTRAP-TECH",
                delivery_payload=payload,
                artifacts=artifacts,
            )
        self.assertEqual(ctx.exception.code, "ERR_EXEC_CONFLICT")

    def test_04e_http_rejects_unsafe_origin_path_and_oversized_body(self) -> None:
        engine, _ = self._make_l2_engine()
        engine.config["server"] = {"api_token_env": "RJGC_TEST_ORCH_TOKEN"}
        with OrchestratorHTTPServer(("127.0.0.1", 0), engine, REPO_ROOT / "frontend") as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                status, body = _http_json(
                    f"{base}/api/projects/load",
                    method="POST",
                    payload={"handoff_dir": str(FIXTURE_V1)},
                    origin="http://evil.example",
                )
                self.assertEqual(status, 403, body)

                external = self.tmp / "outside-handoff"
                external.mkdir()
                status, body = _http_json(
                    f"{base}/api/projects/load",
                    method="POST",
                    payload={"handoff_dir": str(external)},
                )
                self.assertEqual(status, 403, body)

                with patch.dict(os.environ, {"RJGC_TEST_ORCH_TOKEN": "secret-token"}):
                    status, body = _http_json(
                        f"{base}/api/projects/load",
                        method="POST",
                        payload={"handoff_dir": str(FIXTURE_V1)},
                        origin="http://evil.example",
                        extra_headers={"Authorization": "Bearer secret-token"},
                    )
                self.assertEqual(status, 200, body)

                with socket.create_connection(("127.0.0.1", srv.server_port), timeout=5) as sock:
                    request = (
                        "POST /api/projects/load HTTP/1.1\r\n"
                        "Host: 127.0.0.1\r\n"
                        "Content-Type: application/json\r\n"
                        f"Content-Length: {MAX_REQUEST_BODY_BYTES + 1}\r\n"
                        "Connection: close\r\n\r\n"
                    )
                    sock.sendall(request.encode("ascii"))
                    chunks = []
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            break
                        chunks.append(chunk)
                self.assertIn(b" 413 ", b"".join(chunks))
            finally:
                srv.shutdown()
                thread.join(timeout=5)

    def test_04f_g4_binds_report_to_current_tree_and_rejects_not_run_in_production(self) -> None:
        engine, _ = self._make_l2_engine()
        sess, _ = engine.load_project(FIXTURE_V1)
        sess.project_state = ProjectState.AWAITING_RELEASE
        qa_task = sess.tasks["QA-FINAL"]
        qa_task.state = TaskStatus.SUCCEEDED
        qa_task.last_commit = "commit-1"
        report = {
            "passed": True,
            "project_id": "xiyou-nverguo",
            "spec_version": sess.spec_version,
            "head_commit": "commit-1",
            "head_tree": "stale-tree",
            "verification_mode": "mock",
            "l1_report": {"check_records": []},
            "build_smoke": {"result": "PASS"},
        }
        sess.qa_final_report_ref = engine.store.write_evidence_json(
            "xiyou-nverguo", "QA_FINAL_REPORT", "qa_final_gate_test.json", report
        )
        engine.store.save_session(sess)

        with patch.object(
            engine, "_git_head_and_tree", return_value=("", "commit-1", "tree-1", True)
        ), patch.object(
            engine, "_load_e1_e8_state", return_value={"plan": {"groups": {}}, "dispatched": {}}
        ):
            # 验收报告仍绑定旧 tree：即使 passed=true，也不能封版。
            with self.assertRaises(OrchestratorError) as ctx:
                engine.apply_gate_decision("xiyou-nverguo", "G4", {"action": "approve_release"})
            self.assertEqual(ctx.exception.code, "ERR_GATE_NOT_READY")
            self.assertIn("未绑定", ctx.exception.message)

        # 生产模式：使用独立、非 mock 锁定的引擎验证「版本匹配但含 NOT_RUN」仍禁止封版。
        # （不直接翻转显式 --mock 锁定引擎的 force_mock；模型池硬约束会拒绝静默切 live。）
        live_engine = OrchestratorEngine(
            {
                "state_root": str(self.tmp / "l2_state"),
                "workspace_root": str(self.tmp / "l2_workspace"),
                "ingest": {"auxiliary_files": "compat"},
                "qa_verifier": {"mode": "api", "vision": True, "timeout_sec": 60},
                "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
                "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
                "estimation": {"mode": "baseline", "rework_ratio": 0.5},
                "test_mode": {"all_workers_mock": False},
            },
            base_dir=REPO_ROOT,
            force_mock=False,
            channel=InMemoryExecutionChannel(blob_root=self.tmp / "blobs"),
integration_owner="orchestrator")
        self.assertFalse(live_engine.is_mock_mode())
        report["head_tree"] = "tree-1"
        report["verification_mode"] = "real"
        report["l1_report"] = {"check_records": [{"check_id": "L1", "result": "NOT_RUN"}]}
        report_ref = live_engine.store.write_evidence_json(
            "xiyou-nverguo", "QA_FINAL_REPORT", "qa_final_gate_test.json", report
        )
        live_sess = live_engine.get_session("xiyou-nverguo")
        live_sess.qa_final_report_ref = report_ref
        live_engine.store.save_session(live_sess)
        with patch.object(
            live_engine, "_git_head_and_tree", return_value=("", "commit-1", "tree-1", True)
        ), patch.object(
            live_engine, "_load_e1_e8_state", return_value={"plan": {"groups": {}}, "dispatched": {}}
        ):
            with self.assertRaises(OrchestratorError) as ctx2:
                live_engine.apply_gate_decision("xiyou-nverguo", "G4", {"action": "approve_release"})
            self.assertEqual(ctx2.exception.code, "ERR_GATE_NOT_READY")
            self.assertIn("NOT_RUN", ctx2.exception.message)

    def test_05_asset_synth_normalizes_bad_art_and_aud_intent_to_pass_l1(self) -> None:
        engine, _ = self._make_l2_engine()
        sess, _ = engine.load_project(FIXTURE_V1)
        bundle = load_handoff_bundle(FIXTURE_V1)

        # ART: LLM outputs ONLY index.yaml with bare filename & missing base_frame_id, ZERO SVG bytes
        art_task = sess.tasks["ART-001"]
        art_ctx = pack_task_context(sess, bundle, art_task)
        art_ctx["attempt"] = 1
        bad_art_yaml = yaml.safe_dump(
            {"items": [{"asset_id": "ART-001-A01", "file": "bare_sprite.png"}]},
            allow_unicode=True,
        )
        art_dir = self.tmp / "synth_art"
        art_manifest = materialize(
            {"files": [{"path": "game/assets/art/art-001/index.yaml", "content": bad_art_yaml}]},
            art_ctx,
            art_dir,
        )
        art_l1 = run_level1_checks(
            sess, bundle, art_task, art_manifest, art_dir, [f.path for f in art_manifest.files], is_mock_mode=False
        )
        self.assertTrue(art_l1.passed, f"ART L1 failed after asset_synth: {art_l1.failed_checks}")

        # AUD: LLM outputs ONLY index.yaml with bare filename, missing duration & missing trigger_event_ids, ZERO WAV bytes
        aud_task = sess.tasks["AUD-001"]
        aud_ctx = pack_task_context(sess, bundle, aud_task)
        aud_ctx["attempt"] = 1
        bad_aud_yaml = yaml.safe_dump(
            {"items": [{"asset_id": "AUD-001-S01", "file": "bare_sfx.mp3"}]},
            allow_unicode=True,
        )
        aud_dir = self.tmp / "synth_aud"
        aud_manifest = materialize(
            {"files": [{"path": "game/assets/audio/aud-001/index.yaml", "content": bad_aud_yaml}]},
            aud_ctx,
            aud_dir,
        )
        aud_l1 = run_level1_checks(
            sess, bundle, aud_task, aud_manifest, aud_dir, [f.path for f in aud_manifest.files], is_mock_mode=False
        )
        self.assertTrue(aud_l1.passed, f"AUD L1 failed after asset_synth: {aud_l1.failed_checks}")

    def test_06_authoritative_scenario_replay_mjs_protocol(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        harness = REPO_ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"
        self.assertTrue(harness.is_file())

        work = self.tmp / "replay_test"
        impl_dir = work / "src" / "systems" / "sys-001"
        impl_dir.mkdir(parents=True)
        (impl_dir / "sys-001_system.json").write_text(
            json.dumps(
                {
                    "states": ["ST_WATER_CURSE_STAGE"],
                    "events": ["EVT_DRINK_RIVER_WATER"],
                    "inputs": ["IN_DRINK"],
                    "transitions": [
                        {"on_input": "IN_DRINK", "set_state": {"ST_WATER_CURSE_STAGE": 1}, "emit_event": "EVT_DRINK_RIVER_WATER"}
                    ],
                }
            ),
            encoding="utf-8",
        )
        sc_ok = work / "ok.json"
        sc_ok.write_text(
            json.dumps(
                {
                    "scenario_id": "SYS-001-S01",
                    "req_id": "SYS-001",
                    "covers": ["SYS-001-AC1"],
                    "initial_state": {"ST_WATER_CURSE_STAGE": 0},
                    "steps": [{"frame": 1, "actions": [{"input": "IN_DRINK"}]}],
                    "expect": {
                        "final_state": {"ST_WATER_CURSE_STAGE": 1},
                        "events_include": ["EVT_DRINK_RIVER_WATER"],
                        "events_exclude": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [node, str(harness), str(sc_ok)],
            cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip())
        self.assertIs(out["passed"], True, out)
        self.assertEqual(out["scenario_id"], "SYS-001-S01")
        self.assertEqual(out["covers"], ["SYS-001-AC1"])
        self.assertEqual(out["final_state"], {"ST_WATER_CURSE_STAGE": 1}, out)
        self.assertIn("EVT_DRINK_RIVER_WATER", out["emitted_events"], out)

        # Failing scenario still exits 0 with passed=False and structured diagnostics
        sc_fail = work / "fail.json"
        sc_fail.write_text(
            json.dumps(
                {
                    "scenario_id": "SYS-001-S02",
                    "req_id": "SYS-001",
                    "covers": ["SYS-001-AC2"],
                    "initial_state": {"ST_WATER_CURSE_STAGE": 0},
                    "steps": [{"frame": 1, "actions": [{"input": "IN_DRINK"}]}],
                    "expect": {
                        "final_state": {"ST_WATER_CURSE_STAGE": 99},
                        "events_include": ["EVT_DRINK_RIVER_WATER"],
                        "events_exclude": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        proc2 = subprocess.run(
            [node, str(harness), str(sc_fail)],
            cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(proc2.returncode, 0)
        out2 = json.loads(proc2.stdout.strip())
        self.assertIs(out2["passed"], False, out2)
        self.assertTrue(out2["errors"], out2)

    def test_07_independent_l3_server_and_studio_reverse_proxy(self) -> None:
        # Start truly independent L3 ExecutionHTTPServer (with remote spool configured, verifying live Roster is NOT locked to force_mock!)
        os.environ["TEST_DEC_ORCH_KEY"] = secrets.token_hex(32)
        os.environ["TEST_DEC_EXEC_KEY"] = secrets.token_hex(32)
        l3_cfg = {
            "state_root": str(self.tmp / "l3_standalone_state"),
            "execution_remote": {
                "role": "execution",
                "project_id": "xiyou-nverguo",
                "spec_version": "v1.0.0",
                "channel_id": "decoupled-test",
                "directory": str(self.tmp / "shared_spool"),
                "send_key_env": "TEST_DEC_EXEC_KEY",
                "receive_key_env": "TEST_DEC_ORCH_KEY",
            },
        }
        l3_rt = StandaloneExecutionRuntime(l3_cfg, base_dir=REPO_ROOT, force_mock=False)
        l3_rt.load_handoff(FIXTURE_V1)
        # Verify remote mode no longer forces force_mock=True!
        self.assertFalse(l3_rt.service.force_mock)

        l3_srv = ExecutionHTTPServer(("127.0.0.1", 0), l3_rt, REPO_ROOT / "frontend")
        l3_port = l3_srv.server_address[1]
        l3_thread = threading.Thread(target=l3_srv.serve_forever, daemon=True)
        l3_thread.start()

        # Start Studio with --execution-url pointing to the independent L3 server
        d_cfg = load_runtime_config(Path("deliberation_runtime.yaml"), REPO_ROOT)
        d_cfg["state_root"] = str(self.tmp / "d_state")
        d_cfg["memory_root"] = str(self.tmp / "d_state" / "memory")
        d_cfg["handoff_root"] = str(self.tmp / "handoff")
        d_eng = DeliberationEngine(d_cfg, base_dir=REPO_ROOT, force_mock=True)
        o_eng, _ = self._make_l2_engine()
        o_eng.load_project(FIXTURE_V1)

        studio_srv = StudioHTTPServer(
            ("127.0.0.1", 0),
            d_eng,
            o_eng,
            studio_frontend_dir=REPO_ROOT / "studio_frontend",
            deliberation_frontend_dir=REPO_ROOT / "deliberation_frontend",
            orchestrator_frontend_dir=REPO_ROOT / "frontend",
            execution_url=f"http://127.0.0.1:{l3_port}",
        )
        studio_port = studio_srv.server_address[1]
        studio_thread = threading.Thread(target=studio_srv.serve_forever, daemon=True)
        studio_thread.start()
        try:
            studio_base = f"http://127.0.0.1:{studio_port}"
            # 1. Studio proxies /execution/* to standalone L3
            code, snap = _http_json(f"{studio_base}/execution/api/projects/xiyou-nverguo/execution")
            self.assertEqual(code, 200, snap)
            self.assertEqual(snap["project_id"], "xiyou-nverguo")

            # 2. Studio proxies /screen/* read-only to standalone L3
            code, scr = _http_json(f"{studio_base}/screen/api/projects/xiyou-nverguo")
            self.assertEqual(code, 200, scr)
            code, _ = _http_json(f"{studio_base}/screen/api/projects/xiyou-nverguo", method="POST", payload={})
            self.assertEqual(code, 405)

            # 3. L3 AI settings work over proxy & remote mode allows switching to api mode
            code, ai_s = _http_json(f"{studio_base}/execution/api/projects/xiyou-nverguo/execution/ai-settings")
            self.assertEqual(code, 200, ai_s)
            self.assertFalse(ai_s["force_mock"])

            # 4. L2 only exposes /api/settings/qa-model (no production workers!)
            code, qa_s = _http_json(f"{studio_base}/orchestrator/api/settings/qa-model")
            self.assertEqual(code, 200, qa_s)
            self.assertEqual(qa_s["layer"], "orchestrator_qa_only")
            code, _ = _http_json(f"{studio_base}/orchestrator/api/settings/workers")
            self.assertEqual(code, 404)
        finally:
            studio_srv.shutdown()
            studio_srv.server_close()
            studio_thread.join(timeout=5)
            l3_srv.shutdown()
            l3_srv.server_close()
            l3_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()

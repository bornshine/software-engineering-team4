from __future__ import annotations

import json
import os
import secrets
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import yaml

from orchestrator.check_registry import load_check_registry, validate_evidence_record
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_evidence import run_e8_checks
from orchestrator.handoff_loader import compute_file_sha256
from orchestrator.schemas import ArtifactFile, ArtifactManifest, OrchestratorError, ProjectState, TaskStatus
from orchestrator.server import OrchestratorHTTPServer
from orchestrator.state_store import force_rmtree
from orchestrator.verifier import run_level1_checks
from orchestrator.verifier.scenario_runner import author_scenarios_for_sys

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
FIRST = "TG-GDD-M01-PILOT"
SECOND = "TG-GDD-M02-PILOT"


def _make_demo_config(root: Path, *, extra: dict | None = None) -> dict:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "execution_demo": True,
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True},
    }
    if extra:
        cfg.update(extra)
    return cfg


class TestOrchestratorExecutionBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="orch_exec_bridge_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _exec_cmd(self, eng: OrchestratorEngine, action: str, group_id: str = FIRST, **values):
        snap = eng.get_execution(PROJECT)
        group = snap["groups"].get(group_id)
        body = {"command_id": str(uuid4()), "spec_version": SPEC}
        if group:
            body.update(authorization_id=group["manifest"]["authorization_id"], expected_revision=group["state_revision"])
            if group["candidate"]:
                body.update(candidate_id=group["candidate"]["candidate_id"], package_sha256=group["candidate"]["package_sha256"])
            if group["delivery"]:
                body.update(
                    integration_commit=group["delivery"].get("candidate_commit"),
                    integration_base=group["delivery"].get("integration_base"),
                )
        body.update(values)
        return eng.apply_execution_command(PROJECT, action, body)

    def _deliver_group(self, eng: OrchestratorEngine, group_id: str, item_ids: tuple[str, ...]) -> None:
        self._exec_cmd(eng, "dispatch", group_id=group_id, group_id_override=None) if False else eng.apply_execution_command(
            PROJECT, "dispatch", {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": group_id}
        )
        for tid in item_ids:
            item = eng.get_execution(PROJECT)["groups"][group_id]["items"][tid]
            self._exec_cmd(eng, "claim", group_id=group_id, task_id=tid, expected_revision=item["state_revision"])
            item = eng.get_execution(PROJECT)["groups"][group_id]["items"][tid]
            self._exec_cmd(
                eng,
                "submit",
                group_id=group_id,
                task_id=tid,
                expected_revision=item["state_revision"],
                generation=item["claim"]["generation"],
                claim_token=item["claim"]["token"],
            )
            item = eng.get_execution(PROJECT)["groups"][group_id]["items"][tid]
            if item["state"] == "PENDING_GOD":
                art = item["artifact"]
                self._exec_cmd(
                    eng,
                    "approve",
                    group_id=group_id,
                    task_id=tid,
                    expected_revision=item["state_revision"],
                    artifact_version=art["version"],
                    sha256=art["sha256"],
                )
        self._exec_cmd(eng, "candidate", group_id=group_id)
        self._exec_cmd(eng, "deliver", group_id=group_id)

    def _deliver_and_activate_group(self, eng: OrchestratorEngine, group_id: str, item_ids: tuple[str, ...]) -> dict:
        self._deliver_group(eng, group_id, item_ids)
        self._exec_cmd(eng, "receive", group_id=group_id)
        receipt = eng.get_execution(PROJECT)["groups"][group_id]["delivery"]
        self.assertEqual(receipt["status"], "TECH_ACCEPTED")
        self._exec_cmd(eng, "activate", group_id=group_id)
        return eng.get_execution(PROJECT)["groups"][group_id]["delivery"]

    def _formal_e8_fixture(self, *, replay=True):
        cfg = _make_demo_config(self._tmp, extra={"execution_integration": {"checks": {"require_real_e8": True}}})
        eng = OrchestratorEngine(cfg, base_dir=REPO_ROOT, force_mock=True)
        eng.load_project(FIXTURE_V1)
        py = f'"{sys.executable}"'
        eng.apply_gate_decision(PROJECT, "G1", "confirm", payload={"tech_profile": {"runtime_harness": {
            "build": f"{py} ../verify_e8.py build", "smoke": f"{py} ../verify_e8.py smoke",
            "scenario_replay": f"{py} verify_e8.py replay {{scenario_file}}" if replay else None,
        }}})
        eng.run_wave(PROJECT)
        session = eng.get_session(PROJECT)
        root = eng.workspace_mgr.main_workspace(PROJECT)
        (root / "verify_e8.py").write_text(
            "import json, os, subprocess, sys\n"
            "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "if sys.argv[1] == 'replay':\n"
            "    with open(sys.argv[2], encoding='utf-8') as src:\n"
            "        scenario = json.load(src)\n"
            "    print(json.dumps({'passed': True, 'scenario_id': scenario['scenario_id'],\n"
            "                      'covers': scenario['covers']}))\n"
            "    print(head, file=sys.stderr)\n"
            "else:\n"
            "    print(sys.argv[1], head)\n"
            "    sys.exit(int(sys.argv[1] == 'smoke' and os.getenv('SE_TEST_FAIL_E8_SMOKE') == '1'))\n",
            encoding="utf-8",
        )
        bundle = eng._get_bundle(session)
        for req in bundle.system_requirements.stage_deliverables:
            author_scenarios_for_sys(bundle, req, session.state_events, root)
        binding = root / "game/src/modules/gdd-m01/module_binding.json"
        binding.parent.mkdir(parents=True, exist_ok=True)
        binding.write_text(json.dumps({"bound_events": [event.id for event in session.state_events.events]}),
                           encoding="utf-8")
        git = eng.workspace_mgr.git_for(PROJECT)
        for args in (["add", "-A"], ["commit", "-m", "Lock independent E8 fixture"]):
            ok, output = git._run_git(args)
            self.assertTrue(ok, output)
        self._deliver_group(eng, FIRST, ("SYS-001", "NAR-001", "SYS-LND-NAR-001"))
        return cfg, eng, git

    def test_formal_e8_rechecks_frozen_target_and_keeps_reads_available(self):
        cfg, eng, git = self._formal_e8_fixture()
        baseline = eng.get_project_baseline(PROJECT)["git_head"]
        unrelated = eng.run_project_build_smoke(PROJECT, target_commit=baseline, group_id=FIRST, force_run=True)
        self.assertEqual((unrelated["record"]["result"], unrelated["record"]["run_mode"]), ("PASS", "REAL"))
        with patch.dict(os.environ, {"SE_TEST_FAIL_E8_SMOKE": "1"}):
            failed = self._exec_cmd(eng, "receive")["groups"][FIRST]["delivery"]
        self.assertEqual(failed["status"], "TECH_REJECTED", failed)
        bad_build = next(r for r in failed["failure"]["evidence"]["checks"] if r["check_id"] == "INTEG.BUILD.SMOKE")
        self.assertEqual(bad_build["evidence"]["exit_codes"], {"build": 0, "smoke": 1})
        self.assertNotEqual(bad_build["target"]["candidate_commit"], baseline)
        with self.assertRaises(OrchestratorError):
            self._exec_cmd(eng, "activate")

        entered, release = threading.Event(), threading.Event()

        def delayed(*args):
            entered.set()
            if not release.wait(12):
                raise AssertionError("timed out waiting for concurrent read")
            return run_e8_checks(*args)

        with patch("orchestrator.engine.run_e8_checks", side_effect=delayed), ThreadPoolExecutor(2) as pool:
            pending = pool.submit(self._exec_cmd, eng, "receive")
            try:
                self.assertTrue(entered.wait(10))
                snapshot = pool.submit(eng.get_execution, PROJECT).result(timeout=3)
                self.assertEqual(snapshot["groups"][FIRST]["delivery"]["status"], "TECH_REJECTED")
                ok, message = git._run_git(["commit", "--allow-empty", "-m", "Advance base during verification"])
                self.assertTrue(ok, message)
            finally:
                release.set()
            stale = pending.result(timeout=30)["groups"][FIRST]["delivery"]
        self.assertEqual(stale["status"], "TECH_REJECTED", stale)
        self.assertEqual(stale["failure"]["code"], "BASE_CHANGED")

        def mock_record(*args):
            result = run_e8_checks(*args)
            replay = next(r for r in result["verification"] if r["check_id"] == "INTEG.SCENARIO.REPLAY")
            replay["run_mode"] = "MOCK"
            return result

        with patch("orchestrator.engine.run_e8_checks", side_effect=mock_record):
            rejected = self._exec_cmd(eng, "receive")["groups"][FIRST]["delivery"]
        self.assertEqual((rejected["status"], rejected["failure"]["code"]), ("TECH_REJECTED", "E8_EVIDENCE_STALE"))

        receipt = self._exec_cmd(eng, "receive")["groups"][FIRST]["delivery"]
        self.assertEqual(receipt["status"], "TECH_ACCEPTED", receipt)
        checked = [r for r in receipt["verification"] if r.get("target")]
        self.assertEqual(len(checked), 2)
        self.assertTrue(all(r["result"] == "PASS" and r["run_mode"] == "REAL" for r in checked))
        self.assertTrue(all(r["target"]["candidate_commit"] == receipt["candidate_commit"]
                            and r["target"]["candidate_tree"] == receipt["candidate_tree"]
                            and r["target"]["package_sha256"] == receipt["package_sha256"] for r in checked))
        for record in checked:
            self.assertEqual(validate_evidence_record(record), [])
        build, replay = checked
        replay_entries = replay["evidence"]["replay_entries"]
        self.assertTrue(replay_entries)
        logs = [build["evidence"]["build_and_smoke_log_path"], *(row["run_log_path"] for row in replay_entries)]
        for log in logs:
            self.assertIn(receipt["candidate_commit"], (eng.store.project_dir(PROJECT) / log).read_text(encoding="utf-8"))
        self.assertNotEqual(eng.get_project_baseline(PROJECT)["git_head"], receipt["candidate_commit"])

        cfg["execution_integration"]["checks"]["check_version"] = "regression-config-v2"
        restart = OrchestratorEngine(cfg, base_dir=REPO_ROOT, force_mock=True)
        revoked = self._exec_cmd(restart, "activate")["groups"][FIRST]["delivery"]
        self.assertEqual((revoked["status"], revoked["failure"]["code"]), ("TECH_REJECTED", "E8_EVIDENCE_STALE"))
        refreshed = self._exec_cmd(restart, "receive")["groups"][FIRST]["delivery"]
        self.assertEqual(refreshed["status"], "TECH_ACCEPTED", refreshed)
        self.assertNotEqual(receipt["e8_evidence"]["archive"], refreshed["e8_evidence"]["archive"])
        final = self._exec_cmd(restart, "activate")["groups"][FIRST]["delivery"]
        self.assertEqual(final["status"], "MILESTONE_ACTIVE")
        self.assertEqual(restart.get_project_baseline(PROJECT)["git_head"], refreshed["candidate_commit"])

    def test_formal_e8_not_run_cannot_promote(self):
        _, eng, _ = self._formal_e8_fixture(replay=False)
        receipt = self._exec_cmd(eng, "receive")["groups"][FIRST]["delivery"]
        self.assertEqual(receipt["status"], "TECH_REJECTED", receipt)
        records = {r["check_id"]: r for r in receipt["failure"]["evidence"]["checks"]}
        self.assertEqual(records["INTEG.BUILD.SMOKE"]["result"], "PASS")
        replay = records["INTEG.SCENARIO.REPLAY"]
        self.assertEqual((replay["result"], replay["run_mode"]), ("NOT_RUN", "NONE"))
        with self.assertRaises(OrchestratorError):
            self._exec_cmd(eng, "activate")

    def test_1_handoff_contract_baseline_and_27_check_config(self) -> None:
        eng = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", "confirm")
        eng.run_wave(PROJECT)  # TECH-001

        baseline = eng.get_project_baseline(PROJECT)
        self.assertEqual(baseline["git_branch"], "main")
        self.assertTrue(baseline["is_clean"])
        self.assertTrue(baseline["isolated_import_ready"])
        self.assertTrue(baseline["tech_commit"])
        self.assertTrue(baseline["contracts_files"]["contracts/state_events.json"])

        check_cfg = eng.get_project_check_config(PROJECT, persist=True)
        self.assertEqual(check_cfg["schema_version"], "project_check_config/v1")
        self.assertEqual(len(check_cfg["checks"]), 27)
        registry = load_check_registry(REPO_ROOT)
        self.assertEqual([c["id"] for c in check_cfg["checks"]], [c["id"] for c in registry["checks"]])
        self.assertTrue(check_cfg["stage_governance"]["G4"]["retains_release_sign_authority"])
        self.assertTrue(check_cfg["stage_governance"]["G4"]["retains_reject_authority"])
        self.assertEqual(len(check_cfg["scenario_sources"]), 2)
        # Persisting check_config into .orchestrator/evidence must NOT dirty the Git workspace!
        self.assertTrue(eng.get_project_baseline(PROJECT)["is_clean"])

        contract = eng.get_execution_handoff_contract(PROJECT)
        self.assertEqual(contract["schema_version"], "orchestrator_execution_handoff/v1")
        self.assertEqual(contract["authority_matrix"]["e1_dispatch_issuer"], "orchestrator")
        self.assertEqual(contract["authority_matrix"]["e8_tech_receive_issuer"], "orchestrator")
        self.assertEqual(contract["authority_matrix"]["e8_milestone_activation_issuer"], "orchestrator")
        self.assertEqual(contract["authority_matrix"]["g4_approver"], "human_director")
        self.assertEqual(contract["non_blocking_params"]["pending_review_reminder_hours"], 48)
        self.assertEqual(contract["non_blocking_params"]["rework_dispute_window_minutes"], 30)
        self.assertEqual(contract["non_blocking_params"]["freeze_timeout_hours"], 72)
        self.assertTrue(contract["project_input"]["source_write_scope_ceilings"]["SYS-001"])
        self.assertEqual(len(contract["project_input"]["group_checkpoint_mapping"]), 2)

    def test_2_g2_reject_upstream_blocks_execution_owned_tasks_and_remote_role_guards(self) -> None:
        eng = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", "confirm")
        eng.run_wave(PROJECT)  # TECH-001

        # Activate M01 via execution layer so SYS-001 / NAR-001 are owned and MILESTONE_ACTIVE
        self._deliver_and_activate_group(eng, FIRST, ("SYS-001", "NAR-001", "SYS-LND-NAR-001"))

        # Inject INTEG-GDD-M01 suspect upstream failure to enter G2 WAITING_DECISION
        eng.inject_demo_fault(PROJECT, "INTEG-GDD-M01", ["integ_suspect_upstream"])
        eng.run_until_settled(PROJECT)
        sess = eng.get_session(PROJECT)
        self.assertEqual(sess.tasks["INTEG-GDD-M01"].state, TaskStatus.WAITING_DECISION)

        # Attempting to G2 reject_upstream onto execution-owned SYS-001 MUST raise ERR_EXEC_CONFLICT
        with self.assertRaises(OrchestratorError) as ctx:
            eng.apply_gate_decision(
                PROJECT,
                "G2",
                "reject_upstream",
                target="INTEG-GDD-M01",
                note="attempt bypass",
                payload={"upstream_task_ids": ["SYS-001"]},
            )
        self.assertEqual(ctx.exception.code, "ERR_EXEC_CONFLICT")
        self.assertIn("SYS-001", ctx.exception.details.get("owned_conflicts", []))

        # Attempting to G2 reject_upstream onto TECH-001 while execution groups exist MUST also be blocked
        with self.assertRaises(OrchestratorError) as ctx2:
            eng.apply_gate_decision(
                PROJECT,
                "G2",
                "reject_upstream",
                target="INTEG-GDD-M01",
                note="attempt tech reset",
                payload={"upstream_task_ids": ["TECH-001"]},
            )
        self.assertEqual(ctx2.exception.code, "ERR_EXEC_CONFLICT")

        # Non-execution-owned upstream (ART-001) CAN still be bounced via G2 without conflict
        eng.apply_gate_decision(
            PROJECT,
            "G2",
            "reject_upstream",
            target="INTEG-GDD-M01",
            note="rework art only",
            payload={"upstream_task_ids": ["ART-001"]},
        )
        sess_after = eng.get_session(PROJECT)
        self.assertEqual(sess_after.tasks["SYS-001"].state, TaskStatus.SUCCEEDED)
        self.assertEqual(sess_after.tasks["ART-001"].state, TaskStatus.READY)

        # Verify remote execution role guards control / start_auto_run / create_change_request / build-smoke
        remote_root = self._tmp / "remote_exec"
        env_send = "TEST_BRIDGE_EXEC_SEND"
        env_recv = "TEST_BRIDGE_EXEC_RECV"
        os.environ[env_send] = secrets.token_hex(32)
        os.environ[env_recv] = secrets.token_hex(32)
        try:
            rem_cfg = _make_demo_config(
                remote_root,
                extra={
                    "execution_remote": {
                        "role": "execution",
                        "project_id": PROJECT,
                        "spec_version": SPEC,
                        "channel_id": "bridge-test-ch",
                        "directory": str(remote_root / "spool"),
                        "send_key_env": env_send,
                        "receive_key_env": env_recv,
                    }
                },
            )
            rem_eng = OrchestratorEngine(rem_cfg, base_dir=REPO_ROOT, force_mock=True)
            rem_eng.load_project(FIXTURE_V1)
            for fn in (
                lambda: rem_eng.control(PROJECT, "pause"),
                lambda: rem_eng.start_auto_run(PROJECT),
                lambda: rem_eng.create_change_request(
                    PROJECT,
                    trigger_source="playtest_feedback",
                    impacted_req_ids=["SYS-001"],
                    problem_statement="p",
                    requested_delta="d",
                ),
                lambda: rem_eng.inject_demo_fault(PROJECT, "SYS-001", ["fail_once"]),
                lambda: rem_eng.run_project_build_smoke(PROJECT),
            ):
                with self.assertRaises(OrchestratorError) as rctx:
                    fn()
                self.assertEqual(rctx.exception.code, "ERR_EXEC_CONFLICT")
        finally:
            os.environ.pop(env_send, None)
            os.environ.pop(env_recv, None)

    def test_3_xiyou_e2e_evidence_replay_build_smoke_logs_and_g4_gate(self) -> None:
        eng = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        eng.load_project(FIXTURE_V1)
        # Configure real cross-platform Python build & smoke commands in G1 tech_profile
        py = f'"{sys.executable}"'
        eng.apply_gate_decision(
            PROJECT,
            "G1",
            "confirm",
            payload={
                "tech_profile": {
                    "runtime_harness": {
                        "build": f'{py} -c "print(\'BUILD_OK_XIYOU\')"',
                        "unit_test": f'{py} -c "print(\'SMOKE_OK_XIYOU\')"',
                        "scenario_replay": None,
                        "perf_probe": f'{py} -c "print(\'PERF_OK\')"',
                        "save_load_roundtrip": f'{py} -c "print(\'SAVELOAD_OK\')"',
                    }
                }
            },
        )
        eng.run_wave(PROJECT)  # TECH-001

        # Deliver & activate both execution groups (M01 then M02)
        receipt1 = self._deliver_and_activate_group(eng, FIRST, ("SYS-001", "NAR-001", "SYS-LND-NAR-001"))
        # Test build & smoke in mock mode -> honest NOT_RUN + NONE
        mock_bs = eng.run_project_build_smoke(PROJECT, target_commit=receipt1["candidate_commit"], stage="E8_RECEIPT", group_id=FIRST)
        self.assertEqual(mock_bs["record"]["check_id"], "INTEG.BUILD.SMOKE")
        self.assertEqual(mock_bs["record"]["result"], "NOT_RUN")
        self.assertEqual(mock_bs["record"]["run_mode"], "NONE")
        self.assertEqual(validate_evidence_record(mock_bs["record"]), [])

        # Test real build & smoke pinned to candidate_commit in isolated worktree -> PASS + REAL + saved log
        real_bs = eng.run_project_build_smoke(
            PROJECT,
            target_commit=receipt1["candidate_commit"],
            stage="E8_RECEIPT",
            group_id=FIRST,
            force_run=True,
        )
        self.assertTrue(real_bs["ok"])
        self.assertEqual(real_bs["record"]["result"], "PASS")
        self.assertEqual(real_bs["record"]["run_mode"], "REAL")
        self.assertEqual(real_bs["record"]["target"]["candidate_commit"], receipt1["candidate_commit"])
        self.assertEqual(validate_evidence_record(real_bs["record"]), [])
        log_file = eng.store.project_dir(PROJECT) / real_bs["log_path"]
        self.assertTrue(log_file.is_file())
        log_text = log_file.read_text(encoding="utf-8")
        self.assertIn("BUILD_OK_XIYOU", log_text)
        self.assertIn("SMOKE_OK_XIYOU", log_text)
        # Main workspace MUST still be completely clean after isolated build-smoke!
        self.assertTrue(eng.get_project_baseline(PROJECT)["is_clean"])

        self._deliver_and_activate_group(eng, SECOND, ("SYS-002", "NAR-002", "SYS-LND-NAR-002"))
        # Finish remaining orchestrator tasks (ART/AUD/INTEG/QA-FINAL)
        sess = eng.run_until_settled(PROJECT)
        self.assertEqual(sess.project_state, ProjectState.AWAITING_RELEASE)
        self.assertTrue(sess.qa_final_report_ref)

        # Verify QA_FINAL_REPORT archive and 6-field evidence completeness
        evidence = eng.get_project_evidence(PROJECT)
        qa_report = evidence["qa_final_report"]
        self.assertIsNotNone(qa_report)
        self.assertEqual(qa_report["schema_version"], "qa_final_report/v1")
        self.assertTrue(qa_report["release_candidate_commit"])
        self.assertTrue(qa_report["release_candidate_tree"])
        check_ids = {r["check_id"] for r in qa_report["check_records"]}
        self.assertIn("QA_FINAL.SCENARIO.REPLAY", check_ids)
        self.assertIn("VERIFY.EVIDENCE.COMPLETE", check_ids)
        for rec in qa_report["check_records"]:
            self.assertEqual(validate_evidence_record(rec), [], rec)

        # Also check INTEG-GDD-M01 report contains INTEG.SCENARIO.REPLAY with valid evidence
        integ_detail = eng.get_task_detail(PROJECT, "INTEG-GDD-M01")
        integ_rep = json.loads(integ_detail["latest_report"])
        integ_ids = {r["check_id"] for r in integ_rep["level1"]["check_records"]}
        self.assertIn("INTEG.SCENARIO.REPLAY", integ_ids)
        self.assertIn("VERIFY.EVIDENCE.COMPLETE", integ_ids)
        for rec in integ_rep["level1"]["check_records"]:
            self.assertEqual(validate_evidence_record(rec), [], rec)

        # G4 reject_tasks revokes execution receipts & clears active qa_final_report_ref while keeping archive
        eng.apply_gate_decision(PROJECT, "G4", "reject_tasks", note="G4 打回验证", payload={"task_ids": ["SYS-002"]})
        sess_reopened = eng.get_session(PROJECT)
        self.assertEqual(sess_reopened.project_state, ProjectState.RUNNING)
        self.assertIsNone(sess_reopened.qa_final_report_ref)

    def test_4_l1_art_size_and_file_ref_evidence(self) -> None:
        eng = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", "confirm")
        bundle = eng._get_bundle(sess)
        art_task = sess.tasks["ART-001"]

        wd = self._tmp / "art_check_ws"
        art_dir = wd / "game/assets/art/art-001"
        art_dir.mkdir(parents=True)
        # Create valid minimal PNG header claiming 64x64 while index declares [256, 256]
        png_path = art_dir / "bad_size.png"
        ihdr_data = struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0)
        png_bytes = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
        png_path.write_bytes(png_bytes)
        idx_path = art_dir / "index.yaml"
        idx_path.write_text(
            yaml.safe_dump({
                "items": [{
                    "asset_id": "ART-001-A01",
                    "req_id": "ART-001",
                    "file": "game/assets/art/art-001/bad_size.png",
                    "kind": "sprite",
                    "size_px": [256, 256],
                    "reuse_group": "curse_marks",
                    "base_frame_id": "BASE-1",
                }]
            }),
            encoding="utf-8",
        )
        manifest = ArtifactManifest(
            task_id="ART-001",
            attempt=1,
            files=[
                ArtifactFile(path="game/assets/art/art-001/index.yaml", sha256=compute_file_sha256(idx_path)),
                ArtifactFile(path="game/assets/art/art-001/bad_size.png", sha256=compute_file_sha256(png_path)),
            ],
        )
        report = run_level1_checks(sess, bundle, art_task, manifest, wd, [f.path for f in manifest.files])
        self.assertFalse(report.passed)
        art_size_rec = next(r for r in report.check_records if r.check_id == "ART.SIZE")
        self.assertEqual(art_size_rec.result, "FAIL")
        self.assertEqual(art_size_rec.run_mode, "REAL")
        self.assertEqual(art_size_rec.evidence["mismatches"][0]["actual_size"], [64, 64])

    def test_5_http_handoff_baseline_checks_and_evidence_endpoints(self) -> None:
        eng = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        eng.load_project(FIXTURE_V1)
        py = f'"{sys.executable}"'
        eng.apply_gate_decision(
            PROJECT,
            "G1",
            "confirm",
            payload={
                "tech_profile": {
                    "runtime_harness": {
                        "build": f'{py} -c "print(\'HTTP_BUILD_OK\')"',
                        "unit_test": f'{py} -c "print(\'HTTP_SMOKE_OK\')"',
                    }
                }
            },
        )
        eng.run_wave(PROJECT)

        srv = OrchestratorHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "frontend")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def _get(path: str) -> dict:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
                    self.assertEqual(resp.status, 200)
                    return json.loads(resp.read().decode("utf-8"))

            def _post(path: str, payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    self.assertEqual(resp.status, 200)
                    return json.loads(resp.read().decode("utf-8"))

            hc = _get(f"/api/projects/{PROJECT}/handoff-contract")
            self.assertEqual(hc["schema_version"], "orchestrator_execution_handoff/v1")
            self.assertEqual(hc["authority_matrix"]["e1_dispatch_issuer"], "orchestrator")

            bl = _get(f"/api/projects/{PROJECT}/baseline")
            self.assertTrue(bl["isolated_import_ready"])

            cc = _get(f"/api/projects/{PROJECT}/checks/config?persist=true")
            self.assertEqual(len(cc["checks"]), 27)

            bs = _post(f"/api/projects/{PROJECT}/checks/build-smoke", {"stage": "E8_RECEIPT", "force_run": True})
            self.assertTrue(bs["ok"])
            self.assertEqual(bs["record"]["result"], "PASS")
            self.assertEqual(bs["record"]["run_mode"], "REAL")

            ev = _get(f"/api/projects/{PROJECT}/evidence")
            self.assertTrue(ev["files"]["config"])
            self.assertTrue(ev["files"]["E8_RECEIPT"])
            self.assertTrue(ev["files"]["logs"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_6_contract_protection_invariants(self) -> None:
        eng = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", "confirm")
        eng.run_wave(PROJECT)

        # 1. descriptor_sha256 & 27-item check config stay deterministic across reads and engine restarts
        c1 = eng.get_execution_handoff_contract(PROJECT)
        c2 = eng.get_execution_handoff_contract(PROJECT)
        self.assertEqual(c1["schema_version"], "orchestrator_execution_handoff/v1")
        self.assertEqual(c1["descriptor_sha256"], c2["descriptor_sha256"])
        self.assertEqual(len(c1["project_check_config"]["checks"]), 27)

        eng_reloaded = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        c3 = eng_reloaded.get_execution_handoff_contract(PROJECT)
        self.assertEqual(c1["descriptor_sha256"], c3["descriptor_sha256"])

        # 2. ExecutionService invariants: interface_version=exec-v2, reconcile() -> (owned, groups), command() replayed
        snap = eng_reloaded.get_execution(PROJECT)
        self.assertEqual(snap["interface_version"], "exec-v2")
        sess_now = eng_reloaded.get_session(PROJECT)
        bundle = eng_reloaded._get_bundle(sess_now)
        owned, active_groups = eng_reloaded.execution.reconcile(sess_now, bundle)
        self.assertIsInstance(owned, set)
        self.assertIsInstance(active_groups, list)
        self.assertIn("SYS-001", owned)

        cmd_body = {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": FIRST}
        r1 = eng_reloaded.apply_execution_command(PROJECT, "dispatch", cmd_body)
        r2 = eng_reloaded.apply_execution_command(PROJECT, "dispatch", cmd_body)
        self.assertFalse(r1["replayed"])
        self.assertTrue(r2["replayed"])

        # 3. Runtime status and job sidecars never pollute session_state.json schema
        raw_session = json.loads(eng_reloaded.store.state_file(PROJECT).read_text(encoding="utf-8"))
        self.assertNotIn("runtime_status", raw_session)
        self.assertNotIn("control_jobs", raw_session)

    def test_7_async_control_jobs_match_sync_and_guard_conflicts(self) -> None:
        sync_root = self._tmp / "sync_run"
        async_root = self._tmp / "async_run"
        py = f'"{sys.executable}"'
        g1_payload = {
            "tech_profile": {
                "runtime_harness": {
                    "build": f'{py} -c "print(\'JOB_BUILD_OK\')"',
                    "unit_test": f'{py} -c "print(\'JOB_SMOKE_OK\')"',
                }
            }
        }

        eng_sync = OrchestratorEngine(_make_demo_config(sync_root), base_dir=REPO_ROOT, force_mock=True)
        eng_sync.load_project(FIXTURE_V1)
        eng_sync.apply_gate_decision(PROJECT, "G1", "confirm", payload=g1_payload)
        sync_res = eng_sync.control(PROJECT, "step")

        eng_async = OrchestratorEngine(_make_demo_config(async_root), base_dir=REPO_ROOT, force_mock=True)
        eng_async.load_project(FIXTURE_V1)
        eng_async.apply_gate_decision(PROJECT, "G1", "confirm", payload=g1_payload)

        srv = OrchestratorHTTPServer(("127.0.0.1", 0), eng_async, REPO_ROOT / "frontend")
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            def _req(method: str, path: str, payload: dict | None = None):
                data = json.dumps(payload).encode("utf-8") if payload is not None else None
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=data,
                    headers={"Content-Type": "application/json"},
                    method=method,
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            st, created = _req("POST", f"/api/projects/{PROJECT}/control-jobs/step", {})
            self.assertEqual(st, 202)
            job_id = created["job"]["job_id"]
            settled = eng_async.job_runner.wait_job(PROJECT, job_id, timeout=30.0)
            self.assertEqual(settled["status"], "SUCCEEDED", settled)
            self.assertEqual(settled["result"], sync_res)

            st_get, polled = _req("GET", f"/api/projects/{PROJECT}/control-jobs/{job_id}")
            self.assertEqual(st_get, 200)
            self.assertEqual(polled["job"]["status"], "SUCCEEDED")

            # Compare task states, event types, and git commit count between sync and async step
            s_sync = eng_sync.get_session(PROJECT)
            s_async = eng_async.get_session(PROJECT)
            self.assertEqual(
                {k: v.state for k, v in s_sync.tasks.items()},
                {k: v.state for k, v in s_async.tasks.items()},
            )
            self.assertEqual(
                [e["event_type"] for e in eng_sync.store.read_events(PROJECT, 0)],
                [e["event_type"] for e in eng_async.store.read_events(PROJECT, 0)],
            )
            self.assertEqual(len(s_sync.git_commits), len(s_async.git_commits))

            # Async build_smoke job via HTTP 202 -> saves logs in evidence/logs and job sidecar in orchestration_jobs/
            head_commit = eng_async.get_project_baseline(PROJECT)["git_head"]
            st_bs, bs_created = _req(
                "POST",
                f"/api/projects/{PROJECT}/control-jobs/build_smoke",
                {"target_commit": head_commit, "stage": "E8_RECEIPT", "force_run": True},
            )
            self.assertEqual(st_bs, 202)
            bs_done = eng_async.job_runner.wait_job(PROJECT, bs_created["job"]["job_id"], timeout=30.0)
            self.assertEqual(bs_done["status"], "SUCCEEDED", bs_done)
            self.assertEqual(bs_done["result"]["record"]["result"], "PASS")
            self.assertEqual(bs_done["result"]["record"]["run_mode"], "REAL")
            self.assertTrue((async_root / "state" / "orchestration_jobs" / PROJECT / f"{bs_created['job']['job_id']}.json").is_file())
            self.assertTrue(eng_async.get_project_baseline(PROJECT)["is_clean"])

            st_rt, rt = _req("GET", f"/api/projects/{PROJECT}/runtime-status")
            self.assertEqual(st_rt, 200)
            self.assertEqual(rt["status"], "OK")
            self.assertEqual(rt["error_count"], 0)
        finally:
            srv.shutdown()
            srv.server_close()

        # Remote execution role MUST be rejected synchronously before job enqueue
        rem_root = self._tmp / "rem_job_guard"
        os.environ["TEST_JOB_SEND"] = secrets.token_hex(32)
        os.environ["TEST_JOB_RECV"] = secrets.token_hex(32)
        try:
            rem_eng = OrchestratorEngine(
                _make_demo_config(
                    rem_root,
                    extra={
                        "execution_remote": {
                            "role": "execution",
                            "project_id": PROJECT,
                            "spec_version": SPEC,
                            "channel_id": "job-guard-ch",
                            "directory": str(rem_root / "spool"),
                            "send_key_env": "TEST_JOB_SEND",
                            "receive_key_env": "TEST_JOB_RECV",
                        }
                    },
                ),
                base_dir=REPO_ROOT,
                force_mock=True,
            )
            rem_eng.load_project(FIXTURE_V1)
            with self.assertRaises(OrchestratorError) as ctx:
                rem_eng.job_runner.submit(PROJECT, "wave")
            self.assertEqual(ctx.exception.code, "ERR_EXEC_CONFLICT")
        finally:
            os.environ.pop("TEST_JOB_SEND", None)
            os.environ.pop("TEST_JOB_RECV", None)

    def test_8_runtime_error_visibility_and_lock_free_slow_io(self) -> None:
        eng = OrchestratorEngine(_make_demo_config(self._tmp), base_dir=REPO_ROOT, force_mock=True)
        eng.load_project(FIXTURE_V1)
        py = f'"{sys.executable}"'
        eng.apply_gate_decision(
            PROJECT,
            "G1",
            "confirm",
            payload={
                "tech_profile": {
                    "runtime_harness": {
                        "build": f'{py} -c "import time; time.sleep(0.5); print(\'SLOW_BUILD_OK\')"',
                        "unit_test": f'{py} -c "print(\'FAST_SMOKE_OK\')"',
                    }
                }
            },
        )
        eng.run_wave(PROJECT)  # TECH-001
        head = eng.get_project_baseline(PROJECT)["git_head"]

        # 1. Verify isolated run_project_build_smoke(target_commit=...) releases self._lock during subprocess wait
        bs_result: dict = {}
        bs_entered = threading.Event()
        real_run_bs = eng.workspace_mgr.run_build_and_smoke

        def _tracked_bs(*args, **kwargs):
            bs_entered.set()
            return real_run_bs(*args, **kwargs)

        def _run_slow_bs():
            bs_result.update(eng.run_project_build_smoke(PROJECT, target_commit=head, stage="E8_RECEIPT", force_run=True))

        with patch.object(eng.workspace_mgr, "run_build_and_smoke", side_effect=_tracked_bs):
            t_bs = threading.Thread(target=_run_slow_bs)
            t_bs.start()
            self.assertTrue(bs_entered.wait(timeout=15.0))
            probe_start = time.monotonic()
            _ = eng.get_session(PROJECT)
            probe_elapsed = time.monotonic() - probe_start
            t_bs.join(timeout=20.0)
        self.assertTrue(bs_result.get("ok"), bs_result)
        self.assertLess(probe_elapsed, 0.25, f"get_session blocked on isolated build-smoke lock: {probe_elapsed:.3f}s")

        # 2. Verify run_level2_qa executes outside self._lock during run_wave
        from orchestrator.verifier.level2_qa import run_level2_qa as real_l2

        l2_entered = threading.Event()
        def _slow_l2(*args, **kwargs):
            l2_entered.set()
            time.sleep(0.35)
            return real_l2(*args, **kwargs)

        with patch("orchestrator.engine.run_level2_qa", side_effect=_slow_l2):
            t_wave = threading.Thread(target=lambda: eng.run_wave(PROJECT, max_tasks=1))
            t_wave.start()
            self.assertTrue(l2_entered.wait(timeout=15.0))
            probe2_start = time.monotonic()
            _ = eng.get_session(PROJECT)
            probe2_elapsed = time.monotonic() - probe2_start
            t_wave.join(timeout=20.0)
            self.assertLess(probe2_elapsed, 0.2, f"get_session blocked during L2 QA: {probe2_elapsed:.3f}s")

        # 3. Verify auto_run unexpected error is surfaced to runtime_status + ORCHESTRATOR_ERROR (not silently swallowed)
        before_desc = eng.get_execution_handoff_contract(PROJECT)["descriptor_sha256"]
        with patch.object(eng, "_select_and_prepare_tasks_locked", side_effect=RuntimeError("boom-auto-loop")):
            eng.start_auto_run(PROJECT)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and eng.get_runtime_status(PROJECT)["error_count"] == 0:
                time.sleep(0.05)
        rt = eng.get_runtime_status(PROJECT)
        self.assertEqual(rt["status"], "ERROR")
        self.assertGreaterEqual(rt["error_count"], 1)
        self.assertIn("boom-auto-loop", rt["last_error"]["message"])
        events = eng.store.read_events(PROJECT, 0)
        self.assertTrue(any(e["event_type"] == "ORCHESTRATOR_ERROR" for e in events))
        self.assertEqual(eng.get_execution_handoff_contract(PROJECT)["descriptor_sha256"], before_desc)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for Track C mine-hunt fixes:
- studio/server.py: detailed L3 handoff load errors, fail-fast on auto_start when L3 configured,
  truthful dispatch fields & async_dispatch support.
- execution_plane/autorun_jobs.py: chain clean stop reasons mark job succeeded; failures stay failed.
- execution_plane/total_merger.py: _snapshot surfaces INTERNAL_ERROR when _completion_blockers fails.
- execution_plane/_merger_qa_final.py: run_qa_final rolls back QA_FINAL_RUNNING on pre-persist error.
- execution_plane/server.py: /live-status compact integration + item_states,
  atomic multi-item force_rework_pending, non-None autorun_wave stopped_reason.
- se_contracts/error_catalog.py: ERR_L3_HANDOFF_LOAD_FAILED catalog entry.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from execution_plane import StandaloneExecutionRuntime
from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.server import ExecutionRequestHandler
from execution_plane.total_merger import TotalMerger
from se_contracts.error_catalog import ERROR_CATALOG
from se_contracts.integration import TotalIntegrationState
from se_contracts.schemas import OrchestratorError, TaskStatus
from studio.server import StudioRequestHandler

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


def _wait_job(jobs: AutorunJobs, project_id: str, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = jobs.get(project_id, job_id)
        if job and job["status"] not in ("queued", "running"):
            return job
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} did not finish in time")


def _capture_live_status(rt, project_id: str) -> dict:
    captured: dict = {}

    class _Handler:
        server = type("Srv", (), {"runtime": rt})()

        def _send_json(self, code: int, data: dict) -> None:
            captured["code"] = code
            captured["data"] = data

        def _send_error_json(self, code: int, err_code: str, msg: str, details=None) -> None:
            raise AssertionError(f"unexpected error {code} {err_code}: {msg}")

    ExecutionRequestHandler._live_status(_Handler(), project_id)
    assert captured.get("code") == 200
    return captured["data"]


class StudioHandoffMinesTest(unittest.TestCase):
    def _make_handler(self, *, execution_runtime=None, execution_url=None, o_eng=None, d_eng=None):
        handler = object.__new__(StudioRequestHandler)
        handler.server = SimpleNamespace(
            execution_runtime=execution_runtime,
            execution_url=execution_url,
            orchestrator_engine=o_eng,
            deliberation_engine=d_eng,
        )
        return handler

    def test_load_handoff_in_execution_detailed_inprocess_exception(self):
        rt = MagicMock()
        rt.load_handoff.side_effect = RuntimeError("disk full")
        handler = self._make_handler(execution_runtime=rt)
        with self.assertLogs("studio.server", level="WARNING") as cm:
            ok, err = handler._load_handoff_in_execution_detailed(FIXTURE, engine_plugin_id="html5-web")
        self.assertFalse(ok)
        self.assertIn("disk full", err)
        self.assertTrue(any("disk full" in line for line in cm.output))
        # Backwards-compatible bool wrapper
        self.assertFalse(handler._load_handoff_in_execution(FIXTURE, engine_plugin_id="html5-web"))

    def test_load_handoff_in_execution_detailed_http_500(self):
        fake_resp = MagicMock()
        fake_resp.status = 500
        fake_conn = MagicMock()
        fake_conn.getresponse.return_value = fake_resp
        handler = self._make_handler(execution_url="http://127.0.0.1:9999")
        with patch("studio.server._open_exec_connection", return_value=(fake_conn, "http://127.0.0.1:9999")), \
             patch("studio.server.read_body", return_value=b'{"error":"bad handoff"}'), \
             self.assertLogs("studio.server", level="WARNING") as cm:
            ok, err = handler._load_handoff_in_execution_detailed(FIXTURE, engine_plugin_id="html5-web")
        self.assertFalse(ok)
        self.assertIn("HTTP 500", err)
        self.assertIn("bad handoff", err)
        self.assertTrue(any("HTTP 500" in line for line in cm.output))
        fake_conn.close.assert_called_once()

    def test_handoff_to_orchestrator_auto_start_raises_on_l3_load_failure(self):
        d_sess = SimpleNamespace(
            frozen_handoff_dir=str(FIXTURE),
            boundary=SimpleNamespace(preferred_engine_plugin="html5-web"),
        )
        d_eng = SimpleNamespace(
            get_session=lambda _pid: d_sess,
            store=SimpleNamespace(load_session=lambda _pid: d_sess),
            model_pool=SimpleNamespace(has_enabled_live_models=lambda: False),
            is_mock_mode=lambda: True,
        )
        o_sess = SimpleNamespace(
            project_id=PROJECT,
            spec_version=SPEC,
            project_state=SimpleNamespace(value="AWAITING_TECH_CONFIRM"),
            tech_profile=SimpleNamespace(
                engine_plugin_id="html5-web",
                engine_selection_source="studio",
                engine_selection_reason="test",
            ),
            model_dump=lambda mode="json": {"project_id": PROJECT},
        )
        o_eng = SimpleNamespace(
            base_dir=ROOT,
            config={},
            force_mock=True,
            load_project=lambda *a, **kw: (o_sess, "NEW"),
            apply_gate_decision=MagicMock(),
            dispatch_ready_groups=MagicMock(),
        )
        rt = MagicMock()
        rt.load_handoff.side_effect = RuntimeError("l3 offline")
        handler = self._make_handler(execution_runtime=rt, o_eng=o_eng, d_eng=d_eng)

        with self.assertRaises(OrchestratorError) as ctx:
            handler._handle_handoff_to_orchestrator({"project_id": PROJECT, "auto_start": True})
        self.assertEqual(ctx.exception.code, "ERR_L3_HANDOFF_LOAD_FAILED")
        self.assertIn("l3 offline", ctx.exception.message)
        o_eng.apply_gate_decision.assert_not_called()
        o_eng.dispatch_ready_groups.assert_not_called()
        self.assertIn("ERR_L3_HANDOFF_LOAD_FAILED", ERROR_CATALOG)

    def test_handoff_to_orchestrator_forwards_scenario_approval_and_async_dispatch(self):
        d_sess = SimpleNamespace(
            frozen_handoff_dir=str(FIXTURE),
            boundary=SimpleNamespace(preferred_engine_plugin="html5-web"),
        )
        d_eng = SimpleNamespace(
            get_session=lambda _pid: d_sess,
            store=SimpleNamespace(load_session=lambda _pid: d_sess),
            model_pool=SimpleNamespace(has_enabled_live_models=lambda: False),
            is_mock_mode=lambda: True,
        )
        o_sess = SimpleNamespace(
            project_id=PROJECT,
            spec_version=SPEC,
            project_state=SimpleNamespace(value="RUNNING"),
            tech_profile=SimpleNamespace(
                engine_plugin_id="html5-web",
                engine_selection_source="studio",
                engine_selection_reason="test",
            ),
            model_dump=lambda mode="json": {"project_id": PROJECT, "project_state": "RUNNING"},
        )
        job_runner = MagicMock()
        job_runner.submit.return_value = {"job_id": "job-disp-1", "status": "PENDING"}
        o_eng = SimpleNamespace(
            base_dir=ROOT,
            config={},
            force_mock=True,
            job_runner=job_runner,
            load_project=lambda *a, **kw: (o_sess, "NEW"),
            get_session=lambda _pid: o_sess,
            dispatch_ready_groups=lambda _pid: {
                "dispatched_groups": [],
                "scenario_approval_required": True,
                "manifest_sha256": "abc123",
                "dispatch_blockers": [{"group_id": "TG-1", "reason": "needs G2"}],
                "scenario_authoring_errors": [{"task_id": "SYS-001", "error": "timeout"}],
            },
        )
        rt = MagicMock()
        handler = self._make_handler(execution_runtime=rt, o_eng=o_eng, d_eng=d_eng)

        # Sync dispatch requiring G2 approval must NOT claim auto_started=True
        res_sync = handler._handle_handoff_to_orchestrator({
            "project_id": PROJECT,
            "auto_start": True,
            "async_dispatch": False,
        })
        self.assertFalse(res_sync["auto_started"])
        self.assertTrue(res_sync["scenario_approval_required"])
        self.assertEqual(res_sync["manifest_sha256"], "abc123")
        self.assertEqual(res_sync["dispatch_blockers"], [{"group_id": "TG-1", "reason": "needs G2"}])
        self.assertEqual(res_sync["scenario_authoring_errors"], [{"task_id": "SYS-001", "error": "timeout"}])

        # Async dispatch submits to job_runner and exposes dispatch_job_id
        res_async = handler._handle_handoff_to_orchestrator({
            "project_id": PROJECT,
            "auto_start": True,
            "async_dispatch": True,
        })
        job_runner.submit.assert_called_once_with(PROJECT, "dispatch", {})
        self.assertTrue(res_async["auto_started"])
        self.assertEqual(res_async["dispatch_job_id"], "job-disp-1")
        self.assertEqual(res_async["dispatch_status"], "PENDING")


class AutorunJobsChainTest(unittest.TestCase):
    def test_clean_chain_stop_reasons_succeed(self):
        jobs = AutorunJobs()
        for reason in (
            "completed",
            "all_done",
            "budget_exhausted",
            "max_groups_exceeded",
            "awaiting_human_review",
            "waiting_manual_approval",
            "waiting_activation",
            "paused_for_review",
            "no_ready_groups",
        ):
            with self.subTest(reason=reason):
                code, ticket = jobs.submit(
                    lambda _p, r=reason: {
                        "groups": [{"group_id": "G1", "outcome": r}],
                        "steps": [{"action": "claim"}],
                        "errors": [],
                        "delivered": False,
                        "stopped_reason": r,
                    },
                    "proj",
                    _job_kind="chain",
                )
                self.assertEqual(code, 202)
                done = _wait_job(jobs, "proj", ticket["job_id"])
                self.assertEqual(done["status"], "succeeded", done)
                self.assertEqual(done["result"]["stopped_reason"], reason)

    def test_chain_errors_and_rejected_stay_failed(self):
        jobs = AutorunJobs()
        # Non-empty errors -> failed
        _, t_err = jobs.submit(
            lambda _p: {
                "groups": [],
                "steps": [],
                "errors": [{"error_code": "ERR_BOOM"}],
                "delivered": False,
                "stopped_reason": "completed",
            },
            "proj",
            _job_kind="chain",
        )
        j_err = _wait_job(jobs, "proj", t_err["job_id"])
        self.assertEqual(j_err["status"], "failed")
        self.assertEqual(j_err["error_code"], "ERR_BOOM")

        # tech_rejected -> failed with ERR_AUTORUN_STOPPED
        _, t_rej = jobs.submit(
            lambda _p: {
                "groups": [{"group_id": "G1", "outcome": "tech_rejected"}],
                "steps": [{"action": "deliver"}],
                "errors": [],
                "delivered": False,
                "stopped_reason": "tech_rejected",
            },
            "proj",
            _job_kind="chain",
        )
        j_rej = _wait_job(jobs, "proj", t_rej["job_id"])
        self.assertEqual(j_rej["status"], "failed")
        self.assertEqual(j_rej["error_code"], "ERR_AUTORUN_STOPPED")

        # Single-group noop stays failed with ERR_AUTORUN_NOOP
        _, t_noop = jobs.submit(
            lambda _p: {"steps": [], "errors": [], "delivered": False},
            "proj",
            _job_kind="project",
        )
        j_noop = _wait_job(jobs, "proj", t_noop["job_id"])
        self.assertEqual(j_noop["status"], "failed")
        self.assertEqual(j_noop["error_code"], "ERR_AUTORUN_NOOP")


class TotalMergerAndQaFinalMinesTest(unittest.TestCase):
    def _make_merger(self, tmp_path: Path) -> TotalMerger:
        return TotalMerger(
            tmp_path / "state",
            qa_config_provider=lambda: {"mode": "mock"},
        )

    def test_snapshot_reports_internal_error_instead_of_empty_blockers(self):
        with tempfile.TemporaryDirectory(prefix="tc-tm-") as tmp:
            merger = self._make_merger(Path(tmp))
            merger._ensure_integration(PROJECT, SPEC)
            with patch.object(merger, "_completion_blockers", side_effect=RuntimeError("db corrupt")), \
                 self.assertLogs("execution_plane.total_merger", level="WARNING") as cm:
                snap = merger.snapshot_projection(PROJECT, SPEC)
            self.assertEqual(snap.get("completion_blockers"), {"INTERNAL_ERROR": ["db corrupt"]})
            self.assertTrue(any("db corrupt" in line for line in cm.output))

    def test_run_qa_final_rolls_back_qa_final_running_on_exception(self):
        with tempfile.TemporaryDirectory(prefix="tc-qa-") as tmp:
            merger = self._make_merger(Path(tmp))
            merger._ensure_integration(PROJECT, SPEC)
            merger.store.update_integration(
                PROJECT, SPEC,
                state=TotalIntegrationState.COLLECTING.value,
                completion={"mode": "declared", "declared_at": "2026-12-28T00:00:00Z", "rework_generation": 0},
            )
            with patch.object(merger, "_completion_blockers", return_value=({}, [], 1)), \
                 patch.object(merger, "_run_qa_final_locked", side_effect=RuntimeError("git boom")):
                with self.assertRaisesRegex(RuntimeError, "git boom"):
                    merger.run_qa_final(PROJECT, SPEC)
            row = merger.store.get_integration(PROJECT, SPEC)
            self.assertEqual(row["state"], TotalIntegrationState.COLLECTING.value)

            # If _run_qa_final_locked already persisted AWAITING_TOTAL_ACCEPTANCE before raising, do NOT clobber it.
            def _persist_then_fail(pid, sv, **_kw):
                merger.store.update_integration(
                    pid, sv, state=TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value
                )
                raise RuntimeError("emit boom")

            with patch.object(merger, "_completion_blockers", return_value=({}, [], 1)), \
                 patch.object(merger, "_run_qa_final_locked", side_effect=_persist_then_fail):
                with self.assertRaisesRegex(RuntimeError, "emit boom"):
                    merger.run_qa_final(PROJECT, SPEC)
            row2 = merger.store.get_integration(PROJECT, SPEC)
            self.assertEqual(row2["state"], TotalIntegrationState.AWAITING_TOTAL_ACCEPTANCE.value)


class ExecutionServerMinesTest(unittest.TestCase):
    def _new_runtime(self, template_text: str):
        tmp = tempfile.TemporaryDirectory(prefix="tc-srv-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "template.yaml"
        tpl.write_text(template_text, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        sess = rt._sessions[PROJECT]
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
        return rt

    def test_live_status_exposes_compact_integration_and_item_states(self):
        tpl = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-TC-1
    checkpoint: TG-TC-1-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
      - {task_id: NAR-001, rigidity: AUTO}
"""
        rt = self._new_runtime(tpl)
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-TC-1", "spec_version": SPEC, "command_id": "d-ls"})
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            items = plan["dispatched"]["TG-TC-1"]["items"]
            items["SYS-001"]["state"] = "APPROVED"
            items["NAR-001"]["state"] = "WAITING_DISPOSITION"
            rt.service._save(db, key, plan)
            db.execute(
                "INSERT OR REPLACE INTO total_integration "
                "(project_id, spec_version, state, repo_path, head_commit, head_tree, "
                "qa_final_report, final_delivery, rework_generation, state_revision, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    PROJECT, SPEC, "RELEASED", str(rt.state_root / "repo"), "a" * 40, "b" * 40,
                    json.dumps({
                        "project_id": PROJECT,
                        "spec_version": SPEC,
                        "head_commit": "a" * 40,
                        "head_tree": "b" * 40,
                        "passed": True,
                        "verdict": "PASS",
                    }),
                    json.dumps({
                        "project_id": PROJECT,
                        "spec_version": SPEC,
                        "repo_path": str(rt.state_root / "repo"),
                        "head_commit": "a" * 40,
                        "head_tree": "b" * 40,
                        "release_tag": "release/v1.0.0",
                        "delivered_at": "2026-12-28T01:00:00Z",
                    }),
                    0, 2, "2026-12-28T00:00:00Z", "2026-12-28T01:00:00Z",
                ),
            )
        rt.invalidate_snapshot_cache(PROJECT)
        ls = _capture_live_status(rt, PROJECT)
        self.assertEqual(ls["item_states"]["TG-TC-1"]["SYS-001"], "APPROVED")
        self.assertEqual(ls["item_states"]["TG-TC-1"]["NAR-001"], "WAITING_DISPOSITION")
        integ = ls["integration"]
        self.assertIsNotNone(integ)
        self.assertEqual(integ["state"], "RELEASED")
        self.assertEqual(integ["head_commit_short"], "a" * 12)
        self.assertEqual(integ["release_tag"], "release/v1.0.0")
        # Compact qa_final must preserve the fields L2 WorkflowDag consumes
        # (passed / release_eligible / verification_mode), not just verdict/status.
        self.assertEqual(integ["qa_final"], {
            "verdict": "PASS",
            "status": "PASSED",
            "passed": True,
            "release_eligible": False,
            "verification_mode": "mock",
            "stale": False,
            "blocking_reasons": [],
            "release_blockers": [],
            "l2_error": None,
            "release_gate_error": None,
            "reviewer_model": None,
            "l2_decision": None,
            "l2_summary": "",
            "l2_notes": [],
            "l2_findings": [],
            "suggested_reject_groups": [],
        })
        self.assertEqual(
            integ["final_delivery"],
            {"release_tag": "release/v1.0.0", "delivered_at": "2026-12-28T01:00:00Z"},
        )

    def test_multi_item_force_rework_uses_single_atomic_call(self):
        tpl = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-TC-RW
    checkpoint: TG-TC-RW-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
      - {task_id: NAR-001, rigidity: AUTO}
"""
        rt = self._new_runtime(tpl)
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-TC-RW", "spec_version": SPEC, "command_id": "d-rw"})
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            grp = plan["dispatched"]["TG-TC-RW"]
            for tid in ("SYS-001", "NAR-001"):
                grp["items"][tid]["state"] = "APPROVED"
            grp["candidate"] = {
                "candidate_id": "cand-multi",
                "package_sha256": "3" * 64,
                "items": {
                    "SYS-001": {"version": 1, "files": {}},
                    "NAR-001": {"version": 1, "files": {}},
                },
            }
            grp["delivery"] = {
                "status": "TECH_REJECTED",
                "candidate_id": "cand-multi",
                "package_sha256": "3" * 64,
                "failure": {"code": "E8_MERGE_VERIFY", "detail": "both SYS-001 and SYS-002 failed", "evidence": {}},
            }
            grp["pending_review"] = {
                "review_id": "rev-multi",
                "stage": "total_reject",
                "reason": "both SYS-001 and SYS-002 failed",
                "failure_code": "E8_MERGE_VERIFY",
                "candidate_id": "cand-multi",
                "package_sha256": "3" * 64,
            }
            rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(PROJECT)

        orig_apply = rt.apply_command
        resolve_calls = []

        def _spy_apply(pid, action, body, **kw):
            if action == "resolve":
                resolve_calls.append(body)
            return orig_apply(pid, action, body, **kw)

        with patch.object(rt, "apply_command", side_effect=_spy_apply), \
             patch.object(rt, "_force_rework_group_items", wraps=rt._force_rework_group_items) as spy_rework:
            res = rt.autorun_group(
                PROJECT, group_id="TG-TC-RW", approve_pending=False, allow_live=False, force_rework_pending=True
            )
        self.assertEqual(resolve_calls, [], "multi-item reopen must not split into resolve + second tx")
        spy_rework.assert_called_once()
        _, kwargs = spy_rework.call_args
        self.assertTrue(kwargs.get("clear_delivery"))
        hr_step = next(s for s in res["steps"] if s.get("action") == "human_triggered_rework")
        self.assertEqual(set(hr_step["task_ids"]), {"SYS-001", "NAR-001"})

    def test_autorun_wave_always_sets_stopped_reason_on_failures_or_pending(self):
        tpl = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-W1
    checkpoint: TG-W1-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-W2
    checkpoint: TG-W2-M1
    items:
      - {task_id: SYS-002, rigidity: AUTO}
"""
        rt = self._new_runtime(tpl)

        def _stub_mixed(pid, *, group_id=None, **_kw):
            if group_id == "TG-W1":
                return {"group_id": group_id, "delivered": True, "steps": [{"action": "deliver"}], "errors": [], "stopped_reason": None}
            return {"group_id": group_id, "delivered": False, "steps": [], "errors": [{"error_code": "ERR_X"}], "stopped_reason": "boom"}

        with patch.object(rt, "_autorun_group_impl", side_effect=_stub_mixed):
            res_partial = rt.autorun_wave(PROJECT, group_ids=["TG-W1", "TG-W2"], max_parallel_groups=2, allow_live=False)
        self.assertEqual(res_partial["stopped_reason"], "partial_failed")

        def _stub_all_fail(pid, *, group_id=None, **_kw):
            return {"group_id": group_id, "delivered": False, "steps": [], "errors": [{"error_code": "ERR_X"}], "stopped_reason": "boom"}

        with patch.object(rt, "_autorun_group_impl", side_effect=_stub_all_fail):
            res_fail = rt.autorun_wave(PROJECT, group_ids=["TG-W1", "TG-W2"], max_parallel_groups=2, allow_live=False)
        self.assertEqual(res_fail["stopped_reason"], "failed")

        def _stub_pending(pid, *, group_id=None, **_kw):
            return {"group_id": group_id, "delivered": False, "steps": [], "errors": [], "stopped_reason": "待人工审批"}

        with patch.object(rt, "_autorun_group_impl", side_effect=_stub_pending):
            res_pend = rt.autorun_wave(PROJECT, group_ids=["TG-W1", "TG-W2"], max_parallel_groups=2, allow_live=False)
        self.assertEqual(res_pend["stopped_reason"], "pending_review")


if __name__ == "__main__":
    unittest.main()

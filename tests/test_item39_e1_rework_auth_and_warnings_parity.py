"""Item 39 regression tests:

1. L2->L3 E1 acceptance contract compile-warning parity: cross-task warnings
   filtered by ``pack_task_context`` must pass L3 E1 verification for both the
   initial dispatch and rework redispatch, while tampering
   ``acceptance_contract_sha256`` / ``acceptance_items`` still raises 409.
2. Failed re-dispatch (``DISPATCH_REJECTED`` with overwritten authorization)
   plus stale ``authorization_drift`` escalation and reject_total on both
   ``TG-BOOTSTRAP-TECH`` and ``TG-INTEG-RUNTIME``: L2 sync re-authorizes both
   with the L3-accepted ``previous_authorization_id`` and L3 accepts/unlocks.
3. ``_projection_receipt_verified`` honors ``delegation.target_branch`` so a
   ``new-SE`` receipt validates instead of being misjudged against ``main``.
"""

from __future__ import annotations

import copy
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from orchestrator.delegation_contract import evidence_sha256
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import HttpExecutionChannel
from se_contracts.acceptance_contract import contract_context
from se_contracts.check_registry import build_project_check_config
from se_contracts.hashing import stable_json_sha256
from se_contracts.protocol import sign_event_envelope
from se_contracts.release_plan import l3_task_edges, publish_plan
from se_contracts.schemas import OrchestratorError, TaskKind, TaskStatus
from se_contracts.write_scope import get_scenario_dir
from tests.test_ccr_boundary_flows import PROJECT, _CcrEngineHarness

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
INTEG = "TG-INTEG-RUNTIME"
TECH = "TECH-001"
INTEG_TASK = "INTEG-RUNTIME"


def _l2_cfg(root: Path) -> dict:
    return {
        "state_root": str(root / "l2_state"),
        "workspace_root": str(root / "l2_ws"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_verifier": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {
            "project_cost_cap": 50.0,
            "project_call_cap": 2000,
            "per_attempt_call_cap": 40,
        },
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {
            "all_workers_mock": True,
            "allow_mock_verification_for_tests": True,
        },
    }


class _HttpPair:
    """Standalone L3 HTTP runtime plus a routed L2 engine on a temp directory."""

    def __init__(self, test_case: unittest.TestCase):
        tmp = tempfile.TemporaryDirectory(prefix="item39_", ignore_cleanup_errors=True)
        test_case.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        shared_blobs = self.root / "shared_blobs"
        self.rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.root / "l3_state"),
                "integration_owner": "execution",
                "execution_http_bridge": True,
                "shared_blob_dir": str(shared_blobs),
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        test_case.addCleanup(self.rt.close)
        self.rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")
        self.server = ExecutionHTTPServer(("127.0.0.1", 0), self.rt, ROOT / "frontend")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        test_case.addCleanup(
            lambda: (self.server.shutdown(), self.server.server_close(),
                     self.thread.join(timeout=5))
        )
        self.channel = HttpExecutionChannel(
            f"http://127.0.0.1:{self.server.server_port}",
            blob_root=shared_blobs,
            request_attempts=1,
        )
        self.engine = OrchestratorEngine(
            _l2_cfg(self.root),
            base_dir=ROOT,
            force_mock=True,
            channel=self.channel,
            integration_owner="execution",
        )
        self.engine.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
        self.engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})

    def load_state(self):
        session = self.engine._load_session(PROJECT)
        bundle = self.engine._get_bundle(session)
        state = self.engine._load_e1_e8_state(session, bundle)
        return session, bundle, state

    def save_state(self, session, state):
        self.engine._save_e1_e8_state(PROJECT, state)
        self.engine.store.save_session(session)

    def snapshot(self):
        self.rt.invalidate_snapshot_cache(PROJECT)
        return self.rt.get_snapshot(PROJECT)


def _inject_cross_task_warnings(state, *, total: int = 42) -> list:
    """Write 42 cross-task/global compile warnings into the published contract."""
    pub = deepcopy(state["plan"]["published_plan"])
    acceptance = pub["acceptance"]
    basis = acceptance["acceptance_basis"]
    contract = basis["acceptance_contract"]
    warnings = []
    cross_count = total - 12
    for i in range(cross_count):
        warnings.append({
            "code": "CROSS_TASK_WARN",
            "task_id": "AUD-001" if i % 2 else "NAR-001",
            "message": f"cross-task compile warning {i}",
        })
    for i in range(12):
        warnings.append({
            "code": "GLOBAL_WARN",
            "message": f"global compile warning {i}",
        })
    contract["compile_warnings"] = warnings
    basis["acceptance_contract_sha256"] = stable_json_sha256(contract)
    acceptance["acceptance_basis_sha256"] = stable_json_sha256(basis)
    pub["plan_sha256"] = stable_json_sha256(
        {k: v for k, v in pub.items() if k != "plan_sha256"})
    state["plan"]["published_plan"] = pub
    return warnings


def _freeze_v3_plan(engine, session, bundle, state):
    """Freeze a v3 acceptance contract into the published plan for the test."""
    import hashlib

    plan = state["plan"]
    plan["revision_seq"] = max(int(plan.get("revision_seq") or 1), 2)
    files = {}
    for entry in plan["groups"].values():
        for tid in entry["task_ids"]:
            task = session.tasks[tid]
            if task.kind == TaskKind.SYS and task.req_id:
                rel = f"{get_scenario_dir(task.req_id)}index.yaml"
                content = "scenarios: []\n"
                files[rel] = {
                    "content": content,
                    "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                }
    approval = {
        "version": plan["revision_seq"],
        "approved_by": "item39-test",
        "files": files,
        "manifest_sha256": stable_json_sha256(files),
    }
    check_config = build_project_check_config(
        session, bundle, engine.config, engine.base_dir)
    published = publish_plan(
        session,
        {**plan, "task_edges": l3_task_edges(plan["task_edges"])},
        bundle=bundle,
        check_config=check_config,
        scenario_approval=approval,
    )
    plan["published_plan"] = published
    return published


def _new_auth_event(event: dict, attachment: dict, *, protocol_key: str,
                    directive: dict | None = None) -> tuple[dict, dict]:
    ev = deepcopy(event)
    att = deepcopy(attachment)
    ev.pop("mac", None)
    ev["event_id"] = str(uuid4())
    ev["payload"]["authorization_id"] = str(uuid4())
    if directive is None:
        ev["payload"].pop("rework_directive", None)
    else:
        ev["payload"]["rework_directive"] = dict(directive)
    if protocol_key:
        ev = sign_event_envelope(ev, att, protocol_key)
    return ev, att


class TestE1WarningsParity(unittest.TestCase):
    def test_initial_and_rework_e1_accept_with_cross_task_warnings_and_tamper_409(self):
        pair = _HttpPair(self)
        _session, bundle, state = pair.load_state()
        _freeze_v3_plan(pair.engine, _session, bundle, state)
        warnings = _inject_cross_task_warnings(state, total=42)
        self.assertEqual(len(warnings), 42)
        pair.save_state(_session, state)

        captured: dict = {}
        orig_recv = pair.rt.service.receive_protocol_event

        def _capture_only(sess, bund, ev, att):
            if not captured and (ev.get("payload") or {}).get("group_id") == BOOT:
                captured["event"] = deepcopy(ev)
                captured["attachment"] = deepcopy(att)
                return {"received": True, "duplicate": False, "sequence": 1,
                        "event_id": ev["event_id"]}
            return orig_recv(sess, bund, ev, att)

        with patch.object(pair.rt.service, "receive_protocol_event", side_effect=_capture_only):
            disp = pair.engine.dispatch_ready_groups(PROJECT, group_id=BOOT)
        self.assertEqual(disp.get("dispatched_groups"), [BOOT], disp)
        self.assertTrue(captured, "expected initial E1 event for bootstrap group")
        ev, att = captured["event"], captured["attachment"]
        pub = pair.engine._load_e1_e8_state(
            pair.engine.get_session(PROJECT))["plan"]["published_plan"]
        raw_ctx = contract_context(pub, TECH)
        self.assertEqual(
            len(raw_ctx["acceptance_contract_compile_warnings"]), 42)
        packed_ctx = att["task_contexts"][TECH]
        self.assertEqual(
            len(packed_ctx["acceptance_contract_compile_warnings"]), 8,
            "pack_task_context must filter cross-task warnings and cap globals",
        )

        l3_sess, l3_bund = pair.rt._require_project(PROJECT)
        protocol_key = getattr(pair.rt.service.remote, "protocol_key", None)

        # Tampered acceptance_contract_sha256 -> still 409 conflict.
        ev_bad_sha, att_bad_sha = _new_auth_event(ev, att, protocol_key=protocol_key)
        att_bad_sha["task_contexts"][TECH]["acceptance_contract_sha256"] = "0" * 64
        if protocol_key:
            ev_bad_sha = sign_event_envelope(ev_bad_sha, att_bad_sha, protocol_key)
        with self.assertRaises(OrchestratorError) as cm_sha:
            pair.rt.service.receive_protocol_event(l3_sess, l3_bund, ev_bad_sha, att_bad_sha)
        self.assertEqual(cm_sha.exception.code, "ERR_EXEC_CONFLICT")
        self.assertIn("E1 验收契约与发布计划不符", cm_sha.exception.message)

        # Tampered acceptance_items -> still 409 conflict.
        ev_bad_items, att_bad_items = _new_auth_event(ev, att, protocol_key=protocol_key)
        att_bad_items["task_contexts"][TECH]["acceptance_items"] = [
            *(att_bad_items["task_contexts"][TECH].get("acceptance_items") or []),
            {"ac_id": "FORGED-AC", "observable_statement": "forged"},
        ]
        if protocol_key:
            ev_bad_items = sign_event_envelope(ev_bad_items, att_bad_items, protocol_key)
        with self.assertRaises(OrchestratorError) as cm_items:
            pair.rt.service.receive_protocol_event(l3_sess, l3_bund, ev_bad_items, att_bad_items)
        self.assertEqual(cm_items.exception.code, "ERR_EXEC_CONFLICT")
        self.assertIn("E1 验收契约与发布计划不符", cm_items.exception.message)

        # Valid initial E1 accepts despite 42 cross-task warnings.
        res = pair.rt.service.receive_protocol_event(l3_sess, l3_bund, ev, att)
        self.assertTrue(res["received"], res)
        snap = pair.snapshot()
        grp = snap["groups"][BOOT]
        old_auth = grp["manifest"]["authorization_id"]
        self.assertTrue(grp["mutable"], grp)
        self.assertIsNone(grp["authorization_blocker"])

        # Simulate reject_total rework on L3, then send a rework E1 with the same
        # packed task contexts (filtered warnings). It must be accepted too.
        rework = pair.rt.service.reject_release(
            l3_sess, {TECH}, "human_director", "total reject rework",
            {"source": "test"}, scoped=True, integration_generation=2,
        )
        self.assertTrue(rework)
        snap = pair.snapshot()
        receipt = snap["groups"][BOOT]["release_rework_receipt"]
        self.assertTrue(receipt)
        self.assertEqual(receipt["authorization_id"], old_auth)
        ev_ok, att_ok = _new_auth_event(
            ev, att, protocol_key=protocol_key,
            directive={
                "task_ids": [TECH],
                "failed_task_ids": [TECH],
                "release_rework_id": receipt["rework_id"],
                "previous_authorization_id": old_auth,
                "rework_generation": receipt["rework_generation"],
            },
        )
        res2 = pair.rt.service.receive_protocol_event(l3_sess, l3_bund, ev_ok, att_ok)
        self.assertTrue(res2["received"], res2)
        snap2 = pair.snapshot()
        grp2 = snap2["groups"][BOOT]
        self.assertNotEqual(grp2["manifest"]["authorization_id"], old_auth)
        self.assertTrue(grp2["mutable"], grp2)
        self.assertIsNone(grp2["authorization_blocker"])
        self.assertFalse(grp2.get("release_rework_receipt"))


class TestFailedRedispatchDualGroupRecovery(unittest.TestCase):
    def test_dual_reject_total_recovery_after_dispatch_rejected_and_drift_lock(self):
        pair = _HttpPair(self)
        session, bundle, state = pair.load_state()
        # Test fixture: make INTEG independent so both groups can be dispatched
        # to the standalone L3 without having to materialize all M01..M06 merges.
        integ_entry = state["plan"]["groups"][INTEG]
        integ_entry["depends_on"] = []
        integ_entry["external_tasks"] = []
        for tid in integ_entry["task_ids"]:
            state["plan"]["task_edges"][tid] = []
        _freeze_v3_plan(pair.engine, session, bundle, state)
        # The L3 published-plan validation mirrors task_edges into its session.
        session.tasks[INTEG_TASK].depends_on = []
        pair.save_state(session, state)

        for gid in (BOOT, INTEG):
            res = pair.engine.dispatch_ready_groups(PROJECT, group_id=gid)
            self.assertEqual(res.get("dispatched_groups"), [gid], res)
        snap = pair.snapshot()
        old_auths = {
            gid: snap["groups"][gid]["manifest"]["authorization_id"]
            for gid in (BOOT, INTEG)
        }

        l3_sess, _l3_bund = pair.rt._require_project(PROJECT)
        rework = pair.rt.service.reject_release(
            l3_sess, {TECH, INTEG_TASK}, "human_director", "双组总验收打回",
            {"source": "test"}, scoped=True, integration_generation=12,
        )
        self.assertTrue(rework)
        snap = pair.snapshot()
        failed_auths = {}
        for gid in (BOOT, INTEG):
            grp = snap["groups"][gid]
            self.assertEqual(grp["authorization_blocker"], "rework_authorization_required")
            self.assertFalse(grp["mutable"])
            self.assertEqual(
                grp["release_rework_receipt"]["authorization_id"], old_auths[gid])
            failed_auths[gid] = str(uuid4())

        # Simulate the failed re-dispatch that overwrote L2's authorization_id
        # (DISPATCH_REJECTED) and left a stale authorization_drift human lock.
        session, _bundle, state = pair.load_state()
        for gid in (BOOT, INTEG):
            rec = state["dispatched"][gid]
            rec["status"] = "DISPATCH_REJECTED"
            rec["authorization_id"] = failed_auths[gid]
            rec.pop("accepted_authorization_id", None)
            rec.pop("last_delivery_meta", None)
            rec["rework_task_ids"] = list(snap["groups"][gid]["release_rework_receipt"]["task_ids"])
            rec.pop("rework", None)
            rec["budget_reserved"] = {"calls": 0, "cost": 0.0, "settled": True}
            esc = {
                "group_id": gid,
                "reason": "authorization_drift",
                "attempt": 0,
                "escalated_at": "2026-12-31T00:00:00Z",
                "human_required": True,
                "action": "escalate_human",
                "detail": "upstream_receipt_unverifiable",
                "actor": "system_auto_recovery",
            }
            rec["projection_escalations"] = {f"{gid}:authorization_drift": deepcopy(esc)}
            state.setdefault("projection_escalations", {})[
                f"{gid}:authorization_drift"] = deepcopy(esc)
        session.tasks[TECH].state = TaskStatus.FAILED
        session.tasks[INTEG_TASK].state = TaskStatus.FAILED
        pair.save_state(session, state)

        # R-02 pilot expansion gate must not deadlock legal rework re-auth.
        blocked_gate = {
            "allowed": False,
            "status": "waiting_pilot",
            "reason": "EC-SLICE-PREREQ 未满足: TECH-001",
            "blocked_groups": [INTEG],
        }
        with patch.object(pair.engine, "_pilot_gate_snapshot", return_value=blocked_gate):
            result = pair.engine.sync_execution(PROJECT)
        redispatched = result.get("rework_redispatched") or {}
        for gid in (BOOT, INTEG):
            out = redispatched.get(gid) or {}
            self.assertEqual(out.get("dispatched_groups"), [gid], result)
            self.assertEqual(out.get("dispatch_errors") or [], [], result)

        final_session = pair.engine.get_session(PROJECT)
        final_state = pair.engine._load_e1_e8_state(final_session)
        snap_after = pair.snapshot()
        for gid in (BOOT, INTEG):
            rec = final_state["dispatched"][gid]
            grp = snap_after["groups"][gid]
            self.assertEqual(rec["status"], "DISPATCHED")
            self.assertNotEqual(rec["authorization_id"], failed_auths[gid])
            self.assertEqual(grp["manifest"]["authorization_id"], rec["authorization_id"])
            self.assertTrue(grp["mutable"], grp)
            self.assertIsNone(grp["authorization_blocker"])
            self.assertFalse(grp.get("release_rework_receipt"))
            self.assertIn(old_auths[gid], grp.get("superseded_authorizations") or [])
            self.assertEqual(
                rec.get("rework_previous_authorization_id") or
                (rec.get("rework") or {}).get("previous_authorization_id") or
                old_auths[gid],
                old_auths[gid],
            )
        for esc in (final_state.get("projection_escalations") or {}).values():
            self.assertFalse(esc.get("human_required"), esc)
        events = [e for e in pair.engine.store.read_events(PROJECT)
                  if e.get("event_type") == "L3_PROJECTION_ESCALATED"]
        self.assertFalse(
            [e for e in events if (e.get("payload") or {}).get("group_id") in (BOOT, INTEG)],
            events,
        )


class TestProjectionReceiptBranchConfig(unittest.TestCase):
    def test_projection_receipt_verified_accepts_configured_non_main_branch(self):
        h = _CcrEngineHarness(self)
        gid = h.gid
        tasks = list(h.state["plan"]["groups"][gid]["task_ids"])
        engine = h.engine
        state = copy.deepcopy(h.state)
        engine.config["delegation"] = {"target_branch": "new-SE"}
        grant = state["dispatched"][gid]
        grant["status"] = "DISPATCHED"
        grant["task_ids"] = list(tasks)

        evidence = {
            "checks": [{"name": "smoke", "status": "PASS", "evidence_ref": "ev.txt"}],
            "group_id": gid,
        }
        receipt = {
            "candidate_id": "cand-1",
            "group_id": gid,
            "authorization_id": grant["authorization_id"],
            "revision_seq": grant["revision_seq"],
            "integration_base": "b" * 40,
            "git_commit_sha": "1" * 40,
            "git_tree_sha": "2" * 40,
            "target_branch": "new-SE",
            "merged_by": "execution",
            "merged_at": "2026-12-21T00:00:00Z",
            "task_ids": sorted(tasks),
            "verification_summary": {
                "total": 1, "passed": 1, "failed": 0, "skipped": 0,
                "checks": evidence["checks"],
            },
            "evidence_sha256": evidence_sha256(evidence),
            "artifact_manifest_sha256": "c" * 64,
        }
        snap_group = {
            "group_id": gid,
            "manifest": {"authorization_id": grant["authorization_id"],
                         "groups": [{"depends_on": []}]},
            "items": {tid: {"versions": [{"sha256": "a" * 64}]} for tid in tasks},
            "upstream_receipt": receipt,
            "upstream_receipt_evidence": evidence,
        }
        changed, valid, digest = engine._projection_receipt_verified(
            gid, grant, snap_group, state)
        self.assertTrue(valid)
        self.assertTrue(changed)
        self.assertTrue(digest)
        normalized = {**receipt, "schema_version": "merge-audit-receipt/v1"}
        self.assertEqual(digest, stable_json_sha256(normalized))

        # A receipt for the wrong branch must still fail validation.
        bad = {**receipt, "target_branch": "main"}
        snap_bad = {**snap_group, "upstream_receipt": bad}
        _changed, valid_bad, _digest = engine._projection_receipt_verified(
            gid, grant, snap_bad, state)
        self.assertFalse(valid_bad)


if __name__ == "__main__":
    unittest.main()

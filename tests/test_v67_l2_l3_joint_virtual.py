"""v6.7 joint L2+L3 virtual test for the formal runtime integration package.

L2-1 wired ``TG-INTEG-RUNTIME`` / ``INTEG-RUNTIME`` into the L2 DAG, E1 plan
and E1 dispatch payload.  The existing full-mock E2E test drives
``InMemoryExecutionChannel`` directly from MockWorker output, so it proves L2
bookkeeping but never proves that the real L3 runtime (StandaloneExecutionRuntime)
receives, claims, produces, approves and delivers the runtime integration group.

This test closes that gap with a real HTTP protocol bridge:

* L2: OrchestratorEngine.load_project -> G1 confirm -> dispatch_ready_groups ->
  sync_execution -> receive_e8_package -> activate_milestone, force_mock=True,
  integration_owner="orchestrator";
* L3: StandaloneExecutionRuntime + ExecutionHTTPServer on 127.0.0.1:0 with
  force_mock=True and ``integration_owner="orchestrator"``; every group is
  produced by the real MockWorker through ``autorun_group``.

Assertions focus on the cross-layer runtime integration closure:
1. Before any production work L2's plan, the actual E1 plan shape and L3's plan
   snapshot already contain ``TG-INTEG-RUNTIME`` with ``INTEG-RUNTIME``, whose
   L2 dependency set is exactly the production tasks;
2. L3 never dispatches ``TG-INTEG-RUNTIME`` before every production group has
   passed E8 and been activated;
3. The real E1 request captured on the wire for the integration group carries
   ``group_kind=integration``, task ids ``["INTEG-RUNTIME"]``, task context and
   write scope;
4. L3's autorun actually claims/submits ``INTEG-RUNTIME`` (AUTO system work is
   auto-approved on submit, with no separate approve step) and the snapshot
   contains its approved artifact;
5. L2 receives that delivery, independently accepts it (TECH_ACCEPTED,
   SUCCEEDED, mock receipt with release_eligible=False) and syncs the receipt
   back to L3, whose delivery status becomes TECH_ACCEPTED / MILESTONE_ACTIVE.

It also backfills the L2/L3 contract parity check promised by the docstring of
``se_contracts/integ_runtime_contract.py`` (it names ``tests/test_l2_runtime_integration.py``,
which does not exist): both layers construct the same ``INTEG-RUNTIME`` task record and
share identical IDs / write scope / checkpoint.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from execution_plane import integ_runtime as l3_contract
from orchestrator.engine import OrchestratorEngine
from se_contracts import integ_runtime_contract as l2_contract
from se_contracts.schemas import TaskKind, TaskStatus
from se_contracts.state_owner import force_rmtree

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
INTEG_TASK = "INTEG-RUNTIME"
INTEG_GROUP = "TG-INTEG-RUNTIME"


def _l2_config(root: Path, *, execution_url: str, shared_dir: Path) -> dict:
    """Same mock口径 as test_mock_e2e_flow, but L3 is a real HTTP runtime."""
    return {
        "state_root": str(root / "orch"),
        "workspace_root": str(root / "ws"),
        "execution_url": execution_url,
        "shared_blob_dir": str(shared_dir),
        "ingest": {"auxiliary_files": "compat"},
        "qa_verifier": {"mode": "api", "vision": True, "timeout_sec": 60},
        "policy": {
            "max_attempts": 3,
            "human_spot_check": ["AUD"],
            "oversized_task_hours": 16,
        },
        "budget": {
            "project_cost_cap": 50.0,
            "project_call_cap": 2000,
            "per_attempt_call_cap": 40,
        },
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "execution_integration": {
            "checks": {
                "require_real_e8": True,
                "deliverable_audit_at_e8": True,
            }
        },
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }


def _approve_pending_spot_checks(engine: OrchestratorEngine, project_id: str) -> list[str]:
    approved: list[str] = []
    sess = engine.get_session(project_id)
    for tid, task in sess.tasks.items():
        if (
            task.decision_kind is not None
            and task.state == TaskStatus.WAITING_DECISION
            and getattr(task.decision_kind, "value", "") == "SPOT_CHECK"
        ):
            engine.apply_gate_decision(
                project_id,
                "G2",
                {"task_id": tid, "action": "approve_spot_check", "actor": "human_director"},
            )
            approved.append(tid)
    return approved


class TestL2L3RuntimeIntegrationVirtual(unittest.TestCase):
    """Full project over real HTTP L2<->L3: TG-INTEG-RUNTIME must be accepted end to end."""

    def test_all_groups_then_integ_runtime_is_executed_and_accepted(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="v67_joint_"))
        self.addCleanup(force_rmtree, base)
        shared_dir = base / "shared_blobs"
        shared_dir.mkdir(parents=True, exist_ok=True)

        exec_rt = StandaloneExecutionRuntime(
            {
                "state_root": str(base / "exec"),
                "execution_http_bridge": True,
                "shared_blob_dir": str(shared_dir),
                "integration_owner": "orchestrator",
            },
            base_dir=ROOT,
            force_mock=True,
        )
        # LIFO cleanups: stop the reconcile thread before removing the tempdir.
        self.addCleanup(exec_rt.close)

        exec_srv = ExecutionHTTPServer(("127.0.0.1", 0), exec_rt, ROOT / "frontend")
        exec_url = f"http://127.0.0.1:{exec_srv.server_port}"
        exec_th = threading.Thread(target=exec_srv.serve_forever, daemon=True)
        exec_th.start()
        try:
            o_eng = OrchestratorEngine(
                _l2_config(base, execution_url=exec_url, shared_dir=shared_dir),
                base_dir=ROOT,
                force_mock=True,
                integration_owner="orchestrator",
            )
            sess, _mode = o_eng.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
            pid = sess.project_id
            self.assertEqual(pid, "xiyou-nverguo")
            o_eng.apply_gate_decision(
                pid,
                "G1",
                {"action": "confirm", "tech_profile": sess.tech_profile.model_dump(mode="json")},
            )

            # --- E1 plan (L2) already contains the runtime integration group/task ---
            overview = o_eng.get_execution_overview(pid)
            plan_groups = overview["plan"]["groups"]
            self.assertIn(INTEG_GROUP, plan_groups, sorted(plan_groups))
            integ_entry = plan_groups[INTEG_GROUP]
            self.assertEqual(integ_entry["group_kind"], "integration")
            self.assertEqual(integ_entry["task_ids"], [INTEG_TASK])
            self.assertEqual(integ_entry["checkpoint"], f"{INTEG_GROUP}-M1")
            self.assertIn(INTEG_TASK, integ_entry["item_policies"])
            self.assertEqual(integ_entry["task_ids"], [l3_contract.TASK_ID])
            self.assertEqual(integ_entry["checkpoint"], l3_contract.CHECKPOINT)
            self.assertEqual(
                integ_entry["item_policies"][INTEG_TASK]["write_scope"],
                list(l3_contract.WRITE_SCOPE),
            )
            production_gids = sorted(
                gid
                for gid, entry in plan_groups.items()
                if entry.get("group_kind") == "production"
            )
            self.assertTrue(production_gids, sorted(plan_groups))
            self.assertNotIn(INTEG_GROUP, production_gids)

            # L2 task dependency contract: INTEG-RUNTIME depends on every production task.
            session = o_eng.get_session(pid)
            self.assertIn(INTEG_TASK, session.tasks)
            integ_task = session.tasks[INTEG_TASK]
            self.assertEqual(integ_task.kind, TaskKind.SYS)
            production_tids = {
                tid
                for tid, t in session.tasks.items()
                if t.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)
                and t.gdd_ref
            }
            self.assertTrue(production_tids)
            self.assertEqual(set(integ_task.depends_on), production_tids)
            self.assertEqual(
                set(integ_task.depends_on),
                set(l3_contract.build_task(sorted(production_tids)).depends_on),
            )
            self.assertEqual(integ_task.state, TaskStatus.PENDING)

            # --- L1 already pushed the initial E1 plan into L3's plan table ---
            # The dispatch of BOOT happens below; before any dispatch L3 has no loaded project,
            # so dispatch BOOT first (E1 attachment makes L3 load the handoff on demand), then
            # inspect L3's planned (not yet dispatched) group entries.
            e1_sent: dict = {}

            def _record_send(project_id, spec_version, event_type, payload, **kwargs):
                if (
                    event_type == "group_dispatched"
                    and isinstance(payload, dict)
                    and payload.get("group_id")
                ):
                    e1_sent[payload["group_id"]] = (payload, kwargs.get("attachment") or {})
                return original_send(project_id, spec_version, event_type, payload, **kwargs)

            original_send = o_eng.channel.send_event
            delivered_groups: list[str] = []
            activated_groups: list[str] = []
            accepted_receipts: dict = {}
            all_approved_spot: list[str] = []

            def _sync_and_receive(gid: str) -> dict:
                synced = o_eng.sync_execution(pid)
                self.assertIn(gid, synced.get("received_deliveries") or [], synced)
                receipt = o_eng.receive_e8_package(pid, gid)
                # Push the E8 receipt back to L3 so its snapshot reflects the L2 verdict.
                synced_after = o_eng.sync_execution(pid)
                self.assertFalse(synced_after.get("errors"), synced_after)
                accepted_receipts[gid] = receipt
                return receipt

            with patch.object(o_eng.channel, "send_event", side_effect=_record_send):
                # --- bootstrap ---
                boot_disp = o_eng.dispatch_ready_groups(pid)
                self.assertIn(BOOT, boot_disp.get("dispatched_groups") or [], boot_disp)

                # L3 plan snapshot (draft/plan table) contains the integration group before execution.
                l3_plan = {
                    entry["group_id"]: entry
                    for entry in (exec_rt.get_snapshot(pid).get("plan") or {}).get("groups") or []
                }
                self.assertIn(INTEG_GROUP, l3_plan, sorted(l3_plan))
                l3_integ_plan = l3_plan[INTEG_GROUP]
                self.assertEqual(l3_integ_plan.get("group_kind"), "integration")
                self.assertEqual(l3_integ_plan.get("task_ids"), [INTEG_TASK])
                self.assertEqual(l3_integ_plan.get("task_ids"), [l3_contract.TASK_ID])
                self.assertEqual(l3_integ_plan.get("checkpoint"), l3_contract.CHECKPOINT)
                self.assertEqual(
                    ((l3_integ_plan.get("item_policies") or {}).get(INTEG_TASK) or {}).get("write_scope"),
                    list(l3_contract.WRITE_SCOPE),
                )
                # Group-level readiness projection must match across layers too: both derive
                # it from INTEG-RUNTIME's production-task dependencies (all production groups).
                self.assertTrue(integ_entry.get("depends_on"), integ_entry)
                self.assertEqual(l3_integ_plan.get("depends_on"), integ_entry.get("depends_on"))
                self.assertEqual(set(integ_entry["depends_on"]), set(production_gids))
                l3_boot_snapshot = exec_rt.get_snapshot(pid)
                self.assertIn(BOOT, l3_boot_snapshot.get("groups") or {})
                self.assertNotIn(
                    INTEG_GROUP,
                    l3_boot_snapshot.get("groups") or {},
                    "TG-INTEG-RUNTIME 不得在依赖未满足时提前出现在已派发组中",
                )

                boot_ar = exec_rt.autorun_group(pid, group_id=BOOT, approve_pending=True)
                self.assertTrue(boot_ar.get("delivered"), boot_ar.get("errors") or boot_ar)
                exec_rt.poll_protocol(pid)
                boot_receipt = _sync_and_receive(BOOT)
                self.assertEqual(boot_receipt.get("verdict"), "TECH_ACCEPTED", boot_receipt)
                self.assertEqual(boot_receipt.get("verification_mode"), "mock", boot_receipt)
                self.assertIs(boot_receipt.get("release_eligible"), False, boot_receipt)
                boot_act = o_eng.activate_milestone(pid, BOOT)
                self.assertEqual(boot_act.get("status"), "MILESTONE_ACTIVE")
                o_eng.sync_execution(pid)
                activated_groups.append(BOOT)
                delivered_groups.append(BOOT)

                # --- production waves, then the integration group ---
                guard = 0
                while True:
                    guard += 1
                    self.assertLess(guard, 12, f"dispatch loop did not converge: {activated_groups}")
                    dispatched = o_eng.dispatch_ready_groups(pid)
                    gids = list(dispatched.get("dispatched_groups") or [])
                    if not gids:
                        break
                    if INTEG_GROUP in gids:
                        # L2-1 dependency gate: runtime integration is only released after every
                        # production group has been accepted AND activated.
                        self.assertEqual(
                            set(production_gids) - set(activated_groups),
                            set(),
                            f"TG-INTEG-RUNTIME dispatched before production completion: {activated_groups}",
                        )
                        # The actual E1 dispatch payload sent through the HTTP channel carries the
                        # integration group/task with its context and write scope.
                        self.assertIn(INTEG_GROUP, e1_sent, "TG-INTEG-RUNTIME E1 payload was not sent")
                        e1_payload, e1_attachment = e1_sent[INTEG_GROUP]
                        self.assertEqual(e1_payload.get("group_id"), INTEG_GROUP)
                        self.assertEqual(e1_payload.get("group_kind"), "integration")
                        sent_groups = (e1_payload.get("manifest") or {}).get("groups") or []
                        self.assertEqual(len(sent_groups), 1, sent_groups)
                        sent_group = sent_groups[0]
                        self.assertEqual(sent_group.get("group_id"), INTEG_GROUP)
                        self.assertEqual(sent_group.get("task_ids"), [INTEG_TASK])
                        self.assertIn(INTEG_TASK, e1_attachment.get("task_contexts") or {})
                        self.assertIn(INTEG_TASK, e1_attachment.get("write_scopes") or {})
                        self.assertTrue(
                            e1_attachment["write_scopes"][INTEG_TASK],
                            "INTEG-RUNTIME E1 写域不应为空",
                        )
                        # Immediately after E1 is accepted by L3, the group exists with a QUEUED item.
                        snap_dispatched = exec_rt.get_snapshot(pid)
                        l3_group = (snap_dispatched.get("groups") or {}).get(INTEG_GROUP) or {}
                        self.assertTrue(l3_group, "L3 snapshot missing dispatched TG-INTEG-RUNTIME")
                        self.assertEqual(
                            list((l3_group.get("items") or {}).keys()), [INTEG_TASK], l3_group
                        )
                        self.assertEqual(
                            (l3_group["items"][INTEG_TASK] or {}).get("state"), "QUEUED", l3_group
                        )
                        self.assertEqual(
                            (l3_group.get("manifest") or {}).get("authorization_id"),
                            e1_payload.get("authorization_id"),
                        )

                    for gid in gids:
                        delivered_groups.append(gid)
                        ar = exec_rt.autorun_group(pid, group_id=gid, approve_pending=True)
                        self.assertTrue(ar.get("delivered"), (gid, ar.get("errors"), ar))
                        if gid == INTEG_GROUP:
                            steps = ar.get("steps") or []
                            bound = [
                                (s.get("action"), s.get("task_id"))
                                for s in steps
                                if s.get("task_id")
                            ]
                            self.assertTrue(bound, steps)
                            self.assertEqual(
                                {tid for _action, tid in bound}, {INTEG_TASK}, bound
                            )
                            self.assertTrue(
                                {"claim", "submit"}.issubset(
                                    {action for action, _tid in bound}
                                ),
                                bound,
                            )
                            # INTEG-RUNTIME is AUTO rigidity / unsampled system work, so L3
                            # auto-approves on submit (no separate human "approve" step).
                            self.assertNotIn("approve", {action for action, _tid in bound}, bound)
                            # After autorun L3 must actually hold approved artifacts for INTEG-RUNTIME.
                            snap_after_run = exec_rt.get_snapshot(pid)
                            grp_after_run = (snap_after_run.get("groups") or {}).get(INTEG_GROUP) or {}
                            item_after_run = (grp_after_run.get("items") or {}).get(INTEG_TASK) or {}
                            self.assertEqual(item_after_run.get("state"), "APPROVED", item_after_run)
                            self.assertTrue(item_after_run.get("artifact"), item_after_run)
                            self.assertTrue(
                                item_after_run["artifact"].get("files"),
                                item_after_run["artifact"],
                            )
                        exec_rt.poll_protocol(pid)
                        receipt = _sync_and_receive(gid)
                        self.assertEqual(
                            receipt.get("verdict"), "TECH_ACCEPTED", (gid, receipt)
                        )
                        self.assertEqual(receipt.get("verification_mode"), "mock", (gid, receipt))
                        self.assertIs(receipt.get("release_eligible"), False, (gid, receipt))

                        if gid == INTEG_GROUP:
                            # After E8 accepts the runtime-integration delivery, L2 holds the task
                            # at WAITING_VERIFY until the human milestone activation makes it SUCCEEDED.
                            sess_after_accept = o_eng.get_session(pid)
                            self.assertEqual(
                                sess_after_accept.tasks[INTEG_TASK].state,
                                TaskStatus.WAITING_VERIFY,
                                sess_after_accept.tasks[INTEG_TASK],
                            )
                            ov_after_accept = o_eng.get_execution_overview(pid)
                            self.assertEqual(
                                (ov_after_accept.get("dispatched") or {}).get(INTEG_GROUP, {}).get("status"),
                                "TECH_ACCEPTED",
                                (ov_after_accept.get("dispatched") or {}).get(INTEG_GROUP),
                            )
                            # L3 received the TECH_ACCEPTED receipt and shows the delivery echoed.
                            grp_after_accept = (
                                (exec_rt.get_snapshot(pid).get("groups") or {}).get(INTEG_GROUP) or {}
                            )
                            self.assertEqual(
                                (grp_after_accept.get("delivery") or {}).get("status"),
                                "TECH_ACCEPTED",
                                grp_after_accept.get("delivery"),
                            )
                            # receipt was verified by L2's L2 QA contract gate for INTEG-RUNTIME.
                            l2_reports = receipt.get("l2_reports") or {}
                            if l2_reports:
                                self.assertIn(INTEG_TASK, l2_reports, sorted(l2_reports))

                        approved_spot = _approve_pending_spot_checks(o_eng, pid)
                        all_approved_spot.extend(approved_spot)
                        act = o_eng.activate_milestone(pid, gid)
                        self.assertEqual(act.get("status"), "MILESTONE_ACTIVE", (gid, act))
                        o_eng.sync_execution(pid)
                        activated_groups.append(gid)

                    if INTEG_GROUP in gids:
                        break

            # --- final closure assertions ---
            self.assertEqual(
                set(delivered_groups),
                set(plan_groups),
                f"not every planned group was dispatched/executed: {delivered_groups}",
            )
            self.assertEqual(set(activated_groups), set(plan_groups))
            self.assertIn(INTEG_GROUP, activated_groups)
            self.assertIn("AUD-001", all_approved_spot, all_approved_spot)
            self.assertEqual(production_gids, [g for g in production_gids if g in activated_groups])

            final_receipt = accepted_receipts[INTEG_GROUP]
            self.assertEqual(final_receipt.get("group_id"), INTEG_GROUP)
            self.assertEqual(final_receipt.get("verdict"), "TECH_ACCEPTED")
            self.assertEqual(final_receipt.get("verification_mode"), "mock")
            self.assertIs(final_receipt.get("release_eligible"), False)
            # Whole-project mock run must still not be release-eligible.
            qa_final = o_eng.run_qa_final(pid)
            self.assertIs(qa_final.get("passed"), True, qa_final.get("report"))
            self.assertIs(qa_final.get("release_eligible"), False, qa_final.get("report"))
            self.assertEqual(qa_final.get("project_state"), "AWAITING_RELEASE", qa_final)

            final_snapshot = exec_rt.get_snapshot(pid)
            final_group = (final_snapshot.get("groups") or {}).get(INTEG_GROUP) or {}
            self.assertEqual((final_group.get("delivery") or {}).get("status"), "MILESTONE_ACTIVE")
            self.assertEqual(
                ((final_group.get("items") or {}).get(INTEG_TASK) or {}).get("state"),
                "APPROVED",
            )
            final_overview = o_eng.get_execution_overview(pid)
            self.assertEqual(
                (final_overview.get("dispatched") or {}).get(INTEG_GROUP, {}).get("status"),
                "MILESTONE_ACTIVE",
            )
            final_sess = o_eng.get_session(pid)
            self.assertEqual(final_sess.tasks[INTEG_TASK].state, TaskStatus.SUCCEEDED)
            self.assertEqual(final_sess.tasks[INTEG_TASK].decision_kind, None)
            # L2 plan/E1 payload did not change group identity across the run.
            self.assertEqual(plan_groups[INTEG_GROUP]["task_ids"], [INTEG_TASK])
            self.assertEqual(
                (final_overview["plan"]["groups"][INTEG_GROUP]).get("group_kind"), "integration"
            )
        finally:
            exec_srv.shutdown()
            exec_srv.server_close()
            exec_th.join(timeout=5)


class TestRuntimeIntegrationContractParity(unittest.TestCase):
    """L2-1 parity contract: L2 and L3 must describe INTEG-RUNTIME identically."""

    def test_task_record_and_constants_match_between_layers(self) -> None:
        ids = ["SYS-002", "ART-001", "SYS-001", "AUD-001", "NAR-001", "SYS-001"]
        l2_task = l2_contract.build_runtime_integration_task(ids)
        l3_task = l3_contract.build_task(ids)

        # Field-by-field dump equality (covers task_id/title/kind/dev_stage/role/req_id/
        # gdd_ref/priority/depends_on/writable_paths/guidance_notes and any future field).
        self.assertEqual(l2_task.model_dump(), l3_task.model_dump())
        for field in (
            "task_id",
            "title",
            "kind",
            "role",
            "dev_stage",
            "depends_on",
            "writable_paths",
            "guidance_notes",
            "priority",
            "req_id",
            "gdd_ref",
        ):
            self.assertEqual(
                getattr(l2_task, field),
                getattr(l3_task, field),
                f"L2/L3 INTEG-RUNTIME TaskRecord drift on field {field!r}",
            )
        self.assertEqual(l2_task.depends_on, sorted({"SYS-002", "ART-001", "SYS-001", "AUD-001", "NAR-001"}))
        self.assertIsNone(l2_task.req_id)
        self.assertIsNone(l2_task.gdd_ref)

        # Shared identifiers / checkpoint / write scope must be byte-for-byte equal.
        self.assertEqual(l2_contract.TASK_ID, l3_contract.TASK_ID)
        self.assertEqual(l2_contract.GROUP_ID, l3_contract.GROUP_ID)
        self.assertEqual(l2_contract.CHECKPOINT, l3_contract.CHECKPOINT)
        self.assertEqual(l2_contract.WRITE_SCOPE, l3_contract.WRITE_SCOPE)
        self.assertEqual(l2_contract.TITLE, l3_contract.TITLE)

        # L3's own group entry (auto-plan path) uses the same task id/checkpoint/write scope
        # and leaves the group's depends_on empty (readiness is task-state driven).
        l3_group = l3_contract.group_entry(business_milestones=["M01"])
        self.assertEqual(l3_group["group_id"], l2_contract.GROUP_ID)
        self.assertEqual(l3_group["group_kind"], "integration")
        self.assertEqual(l3_group["task_ids"], [l2_contract.TASK_ID])
        self.assertEqual(l3_group["checkpoint"], l2_contract.CHECKPOINT)
        self.assertEqual(l3_group["depends_on"], [])
        self.assertEqual(
            l3_group["item_policies"][l2_contract.TASK_ID]["write_scope"],
            list(l2_contract.WRITE_SCOPE),
        )


if __name__ == "__main__":
    unittest.main()

"""任务 3：投影漂移检测→告警→限次自动恢复→审计，及 roster/授权过期自愈边界。"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
import unittest
from types import SimpleNamespace

from execution_plane.service import ExecutionService
from orchestrator.delegation_contract import evidence_sha256
from orchestrator.engine import OrchestratorEngine
from se_contracts.hashing import stable_json_sha256
from tests.test_ccr_boundary_flows import PROJECT, _CcrEngineHarness


def _engine_harness(test):
    class _H(_CcrEngineHarness):
        pass
    return _CcrEngineHarness(test)


def _snap_group(gid, tasks, *, auth=None, delivery=None, receipt=None, evidence=None):
    group = {
        "group_id": gid,
        "manifest": {"authorization_id": auth or "auth-1", "groups": [{"depends_on": []}]},
        "items": {tid: {"versions": [{"sha256": ("a" * 63 + str(i % 10))}]}
                  for i, tid in enumerate(sorted(tasks))},
    }
    if delivery is not None:
        group["delivery"] = delivery
    if receipt is not None:
        group["upstream_receipt"] = receipt
    if evidence is not None:
        group["upstream_receipt_evidence"] = evidence
    return group


def _valid_receipt(gid, tasks):
    evidence = {"checks": [{"name": "smoke", "status": "PASS", "evidence_ref": "ev.txt"}],
                "group_id": gid}
    receipt = {
        "candidate_id": "cand-1", "group_id": gid, "authorization_id": "auth-1",
        "revision_seq": 2, "integration_base": "b" * 40,
        "git_commit_sha": "1" * 40, "git_tree_sha": "2" * 40,
        "target_branch": "main", "merged_by": "execution", "merged_at": "2026-12-21T00:00:00Z",
        "task_ids": sorted(tasks),
        "verification_summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0,
                                 "checks": evidence["checks"]},
        "evidence_sha256": evidence_sha256(evidence),
        "artifact_manifest_sha256": "c" * 64,
    }
    return receipt, evidence


class TestL2ProjectionRecovery(unittest.TestCase):
    def _setup(self):
        self.h = _CcrEngineHarness(self)
        self.gid = self.h.gid
        self.tasks = list(self.h.state["plan"]["groups"][self.gid]["task_ids"])
        self.engine = self.h.engine
        self.session = self.engine.get_session(PROJECT)
        self.state = copy.deepcopy(self.h.state)

    def _recover(self, issues, snap_groups):
        return self.engine._recover_l3_projection_issues(
            self.session, self.state, issues, snap_groups,
            {"plan": {"graph_sha256": self.h.published["plan_sha256"]}},
            "2026-12-21T12:00:00Z")

    def test_activation_not_projected_auto_projection_with_audit_and_alert(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "DISPATCHED"
        grant["receipt"] = {"verdict": "TECH_ACCEPTED", "package_sha256": "d" * 64}
        grant["approved_by"] = "human_director"
        snap = {self.gid: _snap_group(
            self.gid, self.tasks, auth=grant["authorization_id"],
            delivery={"status": "MILESTONE_ACTIVE", "package_sha256": "d" * 64,
                      "milestone_id": "M1"})}
        result = self._recover(
            {self.gid: {"reason": "activation_not_projected", "package_sha256": "d" * 64}}, snap)
        self.assertTrue(result["changed"])
        self.assertEqual(grant["status"], "MILESTONE_ACTIVE")
        self.assertEqual(grant["activation_projection"]["package_sha256"], "d" * 64)
        audit = self.state["projection_recovery_audit"]
        self.assertEqual(audit[-1]["actor"], "system_auto_recovery")
        self.assertEqual(audit[-1]["action"], "project_activation")
        self.assertEqual(audit[-1]["before"]["status"], "DISPATCHED")
        events = [e["event_type"] for e in self.engine.store.read_events(PROJECT)]
        self.assertIn("L3_PROJECTION_ISSUE_DETECTED", events)
        self.assertIn("L3_PROJECTION_AUTO_RECOVERED", events)

    def test_authorization_drift_auto_resign_and_limit_escalation(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "DISPATCHED"
        grant["authorization_id"] = "auth-new"
        grant["task_ids"] = list(self.tasks)
        receipt, evidence = _valid_receipt(self.gid, self.tasks)
        snap_group = _snap_group(
            self.gid, self.tasks, auth="auth-old", receipt=receipt, evidence=evidence)
        digest, task_ids = self.engine._projection_artifacts_digest(snap_group)
        self.state.setdefault("l3_projection_baselines", {})[self.gid] = {
            "artifacts_sha256": digest, "task_ids": sorted(task_ids)}
        issue = {"reason": "authorization_drift", "expected_authorization_id": "auth-new",
                 "observed_authorization_id": "auth-old"}
        r1 = self._recover({self.gid: issue}, {self.gid: snap_group})
        self.assertIn(self.gid, r1["redispatch_groups"])
        self.assertEqual(grant["status"], "REWORK_REQUESTED")
        self.assertEqual(
            self.state["projection_recovery_attempts"][f"{self.gid}:authorization_drift"], 1)
        self.assertEqual(self.state["projection_recovery_audit"][-1]["actor"],
                         "system_auto_recovery")
        self.assertEqual(self.state["projection_recovery_audit"][-1]["action"],
                         "resign_or_redispatch_same_scope")
        # 第二次仍可自动；第三次超限挂起升级人工，不再自动。
        receipt2, evidence2 = _valid_receipt(self.gid, self.tasks)
        receipt2["merged_at"] = "2026-12-21T01:00:00Z"
        snap_group2 = _snap_group(
            self.gid, self.tasks, auth="auth-old", receipt=receipt2, evidence=evidence2)
        self._recover({self.gid: issue}, {self.gid: snap_group2})
        self.assertEqual(
            self.state["projection_recovery_attempts"][f"{self.gid}:authorization_drift"], 2)
        r3 = self._recover({self.gid: issue}, {self.gid: snap_group2})
        self.assertEqual(r3["redispatch_groups"], [])
        escalation = self.state["projection_escalations"][f"{self.gid}:authorization_drift"]
        self.assertTrue(escalation["human_required"])
        self.assertEqual(escalation["action"], "suspended_pending_human")
        self.assertIn("projection_escalations",
                      self.state["dispatched"][self.gid])

    def test_forged_receipt_and_changed_artifacts_never_auto_renew(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "DISPATCHED"
        grant["authorization_id"] = "auth-new"
        grant["task_ids"] = list(self.tasks)
        receipt, evidence = _valid_receipt(self.gid, self.tasks)
        forged = {**receipt, "evidence_sha256": "0" * 64}
        snap_group = _snap_group(
            self.gid, self.tasks, auth="auth-old", receipt=forged, evidence=evidence)
        digest, _ = self.engine._projection_artifacts_digest(snap_group)
        self.state.setdefault("l3_projection_baselines", {})[self.gid] = {
            "artifacts_sha256": digest, "task_ids": sorted(self.tasks)}
        issue = {"reason": "authorization_drift"}
        result = self._recover({self.gid: issue}, {self.gid: snap_group})
        self.assertEqual(result["redispatch_groups"], [])
        self.assertEqual(grant["status"], "DISPATCHED")
        audit = self.state["projection_recovery_audit"][-1]
        self.assertEqual(audit["action"], "escalate_human")
        self.assertEqual(audit["detail"], "upstream_receipt_unverifiable")

        # 产物已变：合法回执也不自动恢复，升级人工。
        receipt2, evidence2 = _valid_receipt(self.gid, self.tasks)
        snap_group2 = _snap_group(
            self.gid, self.tasks, auth="auth-old", receipt=receipt2, evidence=evidence2)
        snap_group2["items"][self.tasks[0]]["versions"][0]["sha256"] = "9" * 64
        state2 = copy.deepcopy(self.h.state)
        grant2 = state2["dispatched"][self.gid]
        grant2["status"] = "DISPATCHED"
        grant2["authorization_id"] = "auth-new"
        grant2["task_ids"] = list(self.tasks)
        state2.setdefault("l3_projection_baselines", {})[self.gid] = {
            "artifacts_sha256": digest, "task_ids": sorted(self.tasks)}
        result2 = self.engine._recover_l3_projection_issues(
            self.session, state2, {self.gid: issue}, {self.gid: snap_group2},
            {"plan": {"graph_sha256": self.h.published["plan_sha256"]}},
            "2026-12-21T12:00:00Z")
        self.assertEqual(result2["redispatch_groups"], [])
        self.assertEqual(grant2["status"], "DISPATCHED")
        self.assertEqual(state2["projection_recovery_audit"][-1]["detail"],
                         "artifacts_changed")

    def _pending_payload_for(self, grant, package_sha="d" * 64, *, forged=False):
        receipt, evidence = _valid_receipt(self.gid, self.tasks)
        receipt["authorization_id"] = grant["authorization_id"]
        receipt["package_sha256"] = package_sha
        if forged:
            receipt["evidence_sha256"] = "0" * 64
        return {
            "group_id": self.gid,
            "authorization_id": grant["authorization_id"],
            "revision_seq": receipt["revision_seq"],
            "candidate_id": receipt["candidate_id"],
            "package_sha256": package_sha,
            "manifest_sha256": receipt["artifact_manifest_sha256"],
            "integration_base": receipt["integration_base"],
            "merge_audit_receipt": receipt,
            "verification_evidence": evidence,
        }

    def test_activation_not_projected_transient_pending_delivery_not_escalated(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "DELIVERED"
        grant["task_ids"] = list(self.tasks)
        package_sha = "d" * 64
        payload = self._pending_payload_for(grant, package_sha)
        self.state.setdefault("pending_deliveries", {})[self.gid] = {
            "delivery_payload": payload,
            "artifacts": {},
            "received_at": "2026-12-21T12:00:00Z",
        }
        snap_group = _snap_group(
            self.gid, self.tasks, auth=grant["authorization_id"],
            delivery={"status": "MILESTONE_ACTIVE", "package_sha256": package_sha,
                      "milestone_id": "M1",
                      "merge_audit_receipt": payload["merge_audit_receipt"]})
        # 直调旧 reason 路径也不得升级人工。
        result = self._recover(
            {self.gid: {"reason": "activation_not_projected",
                        "package_sha256": package_sha}},
            {self.gid: snap_group})
        self.assertFalse(result.get("audit"))
        self.assertNotIn(f"{self.gid}:activation_not_projected",
                         self.state.get("projection_escalations", {}))
        events = [e["event_type"] for e in self.engine.store.read_events(PROJECT)]
        self.assertNotIn("L3_PROJECTION_ESCALATED", events)
        self.assertEqual(grant["status"], "DELIVERED")
        self.assertTrue(any(str(k).startswith(f"{self.gid}:")
                            for k in self.state.get("projection_pending_settlement", {})))

        # 经综合快照入口应归类为非人工升级的 activation_pending_e8_settlement。
        snap = {
            "project_id": PROJECT,
            "spec_version": self.session.spec_version,
            "integration": {"owner": "execution", "state": "REWORK",
                            "rework_generation": 0, "head_commit": None,
                            "head_tree": None, "qa_final": None},
            "plan": {"graph_sha256": self.h.published["plan_sha256"]},
            "groups": {self.gid: snap_group},
        }
        self.state["last_l3_integration_receipt"] = snap
        self.engine._sync_l3_integration_qa_state(PROJECT, self.session, self.state)
        self.assertEqual(
            self.state["l3_projection_issues"][self.gid]["reason"],
            "activation_pending_e8_settlement",
        )
        self.assertNotIn(f"{self.gid}:activation_not_projected",
                         self.state.get("projection_escalations", {}))

    def test_activation_not_projected_true_stuck_still_escalates(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "DELIVERED"
        grant["task_ids"] = list(self.tasks)
        snap = {self.gid: _snap_group(
            self.gid, self.tasks, auth=grant["authorization_id"],
            delivery={"status": "MILESTONE_ACTIVE", "package_sha256": "d" * 64,
                      "milestone_id": "M1"})}
        result = self._recover(
            {self.gid: {"reason": "activation_not_projected",
                        "package_sha256": "d" * 64}}, snap)
        key = f"{self.gid}:activation_not_projected"
        self.assertIn(key, self.state["projection_escalations"])
        escalation = self.state["projection_escalations"][key]
        self.assertTrue(escalation["human_required"])
        self.assertEqual(escalation["detail"], "activation_requires_e8_human_activation")
        self.assertEqual(grant["status"], "DELIVERED")
        events = [e for e in self.engine.store.read_events(PROJECT)
                  if e["event_type"] == "L3_PROJECTION_ESCALATED"]
        self.assertTrue(events)
        self.assertTrue(events[-1]["payload"]["human_required"])
        self.assertEqual(result["audit"][-1]["action"], "escalate_human")

    def test_activation_pending_invalid_receipt_still_escalates(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "DELIVERED"
        grant["task_ids"] = list(self.tasks)
        package_sha = "d" * 64
        self.state.setdefault("pending_deliveries", {})[self.gid] = {
            "delivery_payload": self._pending_payload_for(grant, package_sha, forged=True),
            "artifacts": {},
        }
        snap = {self.gid: _snap_group(
            self.gid, self.tasks, auth=grant["authorization_id"],
            delivery={"status": "MILESTONE_ACTIVE", "package_sha256": package_sha,
                      "milestone_id": "M1"})}
        self._recover({self.gid: {"reason": "activation_not_projected",
                                  "package_sha256": package_sha}}, snap)
        key = f"{self.gid}:activation_not_projected"
        self.assertIn(key, self.state["projection_escalations"])
        self.assertTrue(self.state["projection_escalations"][key]["human_required"])
        self.assertEqual(grant["status"], "DELIVERED")

    def test_activation_not_projected_scope_out_of_bounds_escalates(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "TECH_ACCEPTED"
        grant["receipt"] = {"verdict": "TECH_ACCEPTED", "package_sha256": "d" * 64}
        grant["approved_by"] = "human_director"
        subset = self.tasks[:-1]
        snap = {self.gid: _snap_group(
            self.gid, subset, auth=grant["authorization_id"],
            delivery={"status": "MILESTONE_ACTIVE", "package_sha256": "d" * 64,
                      "milestone_id": "M1"})}
        result = self._recover(
            {self.gid: {"reason": "activation_not_projected",
                        "package_sha256": "d" * 64}}, snap)
        self.assertEqual(result["audit"][-1]["detail"], "activation_projection_out_of_bounds")
        self.assertTrue(result["audit"][-1]["human_required"])
        self.assertNotEqual(grant["status"], "MILESTONE_ACTIVE")

    def test_projection_escalation_marked_resolved_after_milestone_active(self):
        self._setup()
        grant = self.state["dispatched"][self.gid]
        grant["status"] = "DELIVERED"
        grant["task_ids"] = list(self.tasks)
        snap = {self.gid: _snap_group(
            self.gid, self.tasks, auth=grant["authorization_id"],
            delivery={"status": "MILESTONE_ACTIVE", "package_sha256": "d" * 64,
                      "milestone_id": "M1"})}
        self._recover({self.gid: {"reason": "activation_not_projected",
                                  "package_sha256": "d" * 64}}, snap)
        key = f"{self.gid}:activation_not_projected"
        self.assertTrue(self.state["projection_escalations"][key]["human_required"])
        # 真正进入 MILESTONE_ACTIVE 后综合同步自动标记 resolved。
        grant["status"] = "MILESTONE_ACTIVE"
        self.state["last_l3_integration_receipt"] = None
        self.engine._sync_l3_integration_qa_state(PROJECT, self.session, self.state)
        esc = self.state["projection_escalations"][key]
        self.assertFalse(esc["human_required"])
        self.assertEqual(esc["resolved_by"], "e8_milestone_active")
        self.assertIn("resolved_at", esc)
        grant_esc = grant["projection_escalations"][key]
        self.assertFalse(grant_esc["human_required"])
        self.assertNotIn(key, self.state.get("projection_recovery_attempts", {}))
        # 历史 resolved 记录不得再屏蔽同 key 后续真实恢复。
        grant["status"] = "DELIVERED"
        snap2 = {self.gid: _snap_group(
            self.gid, self.tasks, auth=grant["authorization_id"],
            delivery={"status": "MILESTONE_ACTIVE", "package_sha256": "d" * 64,
                      "milestone_id": "M1"})}
        self._recover({self.gid: {"reason": "activation_not_projected",
                                  "package_sha256": "d" * 64}}, snap2)
        # 无合法 pending 时仍会重新升级人工，不被历史 resolved 标记跳过。
        self.assertTrue(grant["projection_escalations"][key]["human_required"])


class _DummyService(ExecutionService):
    def __init__(self):
        self.ai_runner = SimpleNamespace(
            _lock=threading.Lock(), _inflight={})


class TestRosterAndAuthorizationRecovery(unittest.TestCase):
    def test_stale_executing_released_by_unified_expiry_and_limited(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE execution_plans (project_id TEXT, spec_version TEXT, state TEXT)")
        plan = {"dispatched": {"TG-M1": {"items": {
            "OLD": {"state": "EXECUTING", "claim": {"expires_at": time.time() - 10},
                    "state_revision": 1},
            "LIVE": {"state": "EXECUTING", "claim": {"expires_at": time.time() + 600},
                     "state_revision": 1},
            "IDLE": {"state": "QUEUED", "claim": None, "state_revision": 1},
        }}}}
        db.execute("INSERT INTO execution_plans VALUES (?,?,?)",
                   ("P", "v1", json.dumps(plan)))
        db.commit()
        service = _DummyService()
        active = service._inflight_tasks_for_project(db, "P")
        ids = {a["task_id"] for a in active}
        self.assertEqual(ids, {"LIVE"})
        stored = json.loads(db.execute(
            "SELECT state FROM execution_plans WHERE project_id='P'").fetchone()[0])
        old = stored["dispatched"]["TG-M1"]["items"]["OLD"]
        self.assertEqual(old["state"], "QUEUED")
        self.assertIsNone(old["claim"])
        audit = stored["roster_recovery_audit"][-1]
        self.assertEqual(audit["actor"], "system_auto_recovery")
        self.assertEqual(audit["action"], "release_stale_executing")
        # 重复残留最多自动恢复 2 次，第三次超限升级人工并保持阻塞。
        for attempt in (1, 2, 3):
            stored["dispatched"]["TG-M1"]["items"]["OLD"].update(
                state="EXECUTING", claim={"expires_at": time.time() - 10})
            db.execute("UPDATE execution_plans SET state=? WHERE project_id='P'",
                       (json.dumps(stored),))
            db.commit()
            service._inflight_tasks_for_project(db, "P")
            stored = json.loads(db.execute(
                "SELECT state FROM execution_plans WHERE project_id='P'").fetchone()[0])
            if attempt == 1:
                self.assertEqual(
                    stored["dispatched"]["TG-M1"]["items"]["OLD"]["state"], "QUEUED")
            else:
                self.assertEqual(
                    stored["dispatched"]["TG-M1"]["items"]["OLD"]["state"], "EXECUTING")
                self.assertIn("TG-M1:OLD:stale_executing",
                              stored["roster_recovery_escalations"])

    def test_authorization_expiry_auto_renew_only_when_safe(self):
        service = _DummyService()
        service._pin_upstream = lambda group, active: group.update(upstream={
            dep: {k: active[dep][k] for k in ("package_sha256", "candidate_commit", "milestone_id")}
            for dep in group["upstream"] if dep in active})
        group = {
            "group_id": "TG-M1",
            "manifest": {"authorization_id": "auth-1",
                         "groups": [{"depends_on": ["TG-UP"]}]},
            "upstream": {"TG-UP": {"package_sha256": "oldpkg", "candidate_commit": "a" * 40,
                                   "milestone_id": "M1"}},
            "items": {"T1": {"versions": [{"sha256": "1" * 64}]}},
            "state_revision": 1,
        }
        new_receipt = {
            "package_sha256": "newpkg", "candidate_commit": "b" * 40, "milestone_id": "M1",
        }
        new_receipt["receipt_sha256"] = stable_json_sha256(new_receipt)
        active = {"TG-UP": new_receipt}
        ok = service._try_auto_renew_expired_authorization(None, {}, group, active)
        self.assertTrue(ok)
        self.assertEqual(group["upstream"]["TG-UP"]["package_sha256"], "newpkg")
        self.assertEqual(group["recovery_audit"][-1]["actor"], "system_auto_recovery")
        self.assertEqual(group["recovery_audit"][-1]["action"], "auto_renew_authorization")

        # 伪造回执：摘要不符，不自动重签，升级人工。
        group2 = copy.deepcopy(group)
        group2["upstream"]["TG-UP"]["package_sha256"] = "oldpkg"
        forged = {**new_receipt, "receipt_sha256": "0" * 64}
        ok2 = service._try_auto_renew_expired_authorization(
            None, {}, group2, {"TG-UP": forged})
        self.assertFalse(ok2)
        self.assertEqual(group2["upstream"]["TG-UP"]["package_sha256"], "oldpkg")
        self.assertTrue(group2["authorization_recovery_escalation"]["human_required"])
        self.assertEqual(group2["recovery_audit"][-1]["reason"],
                         "upstream_receipt_unverifiable")

        # 产物已变：合法回执也不自动重签。
        group3 = copy.deepcopy(group)
        group3["upstream"]["TG-UP"]["package_sha256"] = "oldpkg"
        group3["authorization_artifacts_sha256"] = "0" * 64
        ok3 = service._try_auto_renew_expired_authorization(None, {}, group3, active)
        self.assertFalse(ok3)
        self.assertEqual(group3["recovery_audit"][-1]["reason"], "artifacts_changed")

        # 同一问题自动续期上限 8 次（首次成功已计 1 次），第 9 次挂起等人工。
        for _ in range(7):
            group["upstream"]["TG-UP"]["package_sha256"] = "oldpkg"
            new_receipt2 = copy.deepcopy(new_receipt)
            new_receipt2["package_sha256"] = "newpkg"
            new_receipt2["receipt_sha256"] = stable_json_sha256(
                {k: new_receipt2[k] for k in ("package_sha256", "candidate_commit", "milestone_id")})
            self.assertTrue(service._try_auto_renew_expired_authorization(
                None, {}, group, {"TG-UP": new_receipt2}))
        group["upstream"]["TG-UP"]["package_sha256"] = "oldpkg"
        self.assertFalse(service._try_auto_renew_expired_authorization(
            None, {}, group, {"TG-UP": new_receipt}))
        self.assertEqual(group["recovery_audit"][-1]["reason"],
                         "auto_renewal_limit_exceeded")


if __name__ == "__main__":
    unittest.main()

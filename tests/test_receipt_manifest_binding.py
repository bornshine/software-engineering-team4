# -*- coding: utf-8 -*-
"""波48-50 TG-M03 回归：回执 manifest 绑定冻结摘要 + 铸错回执重签补发。"""
import unittest

from execution_plane.service import ExecutionService
from execution_plane.total_adapter import build_v6_context
from se_contracts.schemas import OrchestratorError


class ReceiptManifestBindingTest(unittest.TestCase):
    def test_v6_context_binds_frozen_candidate_manifest(self):
        group = {
            "manifest": {"authorization_id": "a1", "revision_seq": 7,
                         "groups": [{"group_id": "TG-M03"}]},
            "candidate": {"manifest_sha256": "7" * 64},
            "delivery": {"manifest_sha256": "7" * 64},
        }
        ctx = build_v6_context({}, group=group, task_ids=["T1"])
        self.assertEqual(ctx["artifact_manifest_sha256"], "7" * 64)

    def test_v6_context_falls_back_to_live_manifest(self):
        group = {"manifest": {"authorization_id": "a1", "revision_seq": 1,
                              "groups": [{"group_id": "TG-M01"}]}}
        ctx = build_v6_context({}, group=group, task_ids=["T1"])
        self.assertRegex(ctx["artifact_manifest_sha256"], r"^[0-9a-f]{64}$")


class ResendRequestBindingTest(unittest.TestCase):
    """波61-62：补发请求只以 candidate+package 绑定，manifest 漂移不拒。"""

    def _group_event(self, payload):
        group = {"v6": {"mode": "delegated"}, "delivery": {
            "candidate_id": "cand-1", "package_sha256": "p" * 64,
            "manifest_sha256": "a" * 64, "baseline": "b" * 40,
            "status": "MILESTONE_ACTIVE",
            "v6_delivered_emitted_for": "p" * 64,
            "merge_audit_receipt": {"schema_version": "merge-audit-receipt/v1"},
        }}
        event = {"event_type": "task_package_tech_result",
                 "emitted_by": "orchestrator", "event_id": "e1",
                 "payload": payload}
        return group, event

    def test_resend_request_with_drifted_manifest_imports(self):
        payload = {"status": "TECH_REJECTED", "candidate_id": "cand-1",
                   "package_sha256": "p" * 64,
                   "manifest_sha256": "c" * 64, "baseline": "d" * 40,
                   "resend_request": {"kind": "merge_audit_receipt",
                                      "candidate_id": "cand-1",
                                      "package_sha256": "p" * 64}}
        group, event = self._group_event(payload)
        ExecutionService._import_receipt(group, event, None)
        self.assertEqual(group["delivery"]["e8_audit"]["status"], "TECH_REJECTED")

    def test_resend_request_wrong_package_still_rejected(self):
        payload = {"status": "TECH_REJECTED", "candidate_id": "cand-1",
                   "package_sha256": "p" * 64,
                   "manifest_sha256": "c" * 64, "baseline": "d" * 40,
                   "resend_request": {"kind": "merge_audit_receipt",
                                      "candidate_id": "cand-1",
                                      "package_sha256": "q" * 64}}
        group, event = self._group_event(payload)
        with self.assertRaises(OrchestratorError):
            ExecutionService._import_receipt(group, event, None)


if __name__ == "__main__":
    unittest.main()

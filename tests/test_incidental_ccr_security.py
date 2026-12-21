"""附带小项：复核名单未配置禁用、L2 独立回查 CCR 证据快照。"""

from __future__ import annotations

import unittest
from uuid import uuid4

from se_contracts.acceptance_contract import contract_context
from se_contracts.hashing import stable_json_sha256
from tests.test_ccr_boundary_flows import PROJECT, SPEC, _CcrEngineHarness


class TestIncidentalSecurityBounds(unittest.TestCase):
    def test_review_disabled_and_warned_when_reviewers_unconfigured(self):
        h = _CcrEngineHarness(self)  # independent_reviewers 未配置
        item = h.target_item()
        request = h.request(change_type="EQUIVALENT_MEASUREMENT",
                            proposed="环境提示间隔保持 3 秒，按完整提示周期等价测量。")
        h.push_ccr(request)
        review = {
            "reviewer": "outsider", "reviewer_role": "independent_qa",
            "decision": "APPROVE",
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav",
                          "sha256": "b" * 64}],
            "scope": {"task_id": "AUD-001", "group_id": h.gid, "ac_id": item["ac_id"]},
            "reason": "未配置名单仍尝试复核",
            "expected_plan_sha256": h.published["plan_sha256"],
            "expected_acceptance_basis_sha256":
                h.published["acceptance"]["acceptance_basis_sha256"],
        }
        from se_contracts.schemas import OrchestratorError
        with self.assertRaises(OrchestratorError) as err:
            h.engine.review_criteria_change(PROJECT, request["request_id"], review)
        self.assertEqual(err.exception.code, "ERR_CRITERIA_REVIEW_UNAUTHORIZED")
        events = [e["event_type"] for e in h.engine.store.read_events(PROJECT)]
        self.assertIn("CRITERIA_REVIEW_UNCONFIGURED", events)
        entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(entry["status"], "AWAITING_DECISION")

    def test_l2_rejects_ccr_evidence_snapshot_mismatch(self):
        h = _CcrEngineHarness(self)
        request = h.request(change_type="IN_ENVELOPE_TARGET",
                            proposed="环境提示间隔目标为 4 秒。")
        binding = h.state["dispatched"][h.gid]["acceptance_binding"]
        payload = {
            "group_id": h.gid, "authorization_id": h.auth,
            "revision_seq": h.state["dispatched"][h.gid]["revision_seq"],
            "request": request, "request_sha256": stable_json_sha256(request),
            "evidence_files": {"game/loop.wav": "0" * 64},
            "failed_checks": ["AUD.DURATION"],
            **binding,
        }
        h.engine.channel.push_from_execution(
            PROJECT, SPEC, "criteria_change_request", payload, actor="execution")
        result = h.engine.sync_execution(PROJECT)
        self.assertGreater(result.get("rejected_count", 0), 0)
        self.assertNotIn(request["request_id"], h.engine.criteria_change_requests(PROJECT))


if __name__ == "__main__":
    unittest.main()

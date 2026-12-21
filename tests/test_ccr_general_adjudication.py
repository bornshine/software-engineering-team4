"""任务 2：CCR 通用人工裁决闭合、HARD 硬拦截、阻塞收窄与 L1_CHANGE 关闭。"""

from __future__ import annotations

import copy
import unittest
from uuid import uuid4

from se_contracts.acceptance_contract import (
    apply_human_adjudication_plan,
    contract_context,
    normalize_human_adjudication,
    validated_predecessors,
)
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError
from tests.test_ccr_boundary_flows import (
    PROJECT, SPEC, _CcrEngineHarness,
)


def _refresh(harness):
    session = harness.engine.get_session(PROJECT)
    bundle = harness.engine._get_bundle(session)
    harness.state = harness.engine._load_e1_e8_state(session, bundle)
    harness.published = harness.state["plan"]["published_plan"]
    return harness


def _adjudication(harness, request, *, decision="APPROVE", actor="human_director",
                  signature="human-sig-1", reason="人工裁决", **overrides):
    payload = {
        "actor": actor, "signature": signature, "decision": decision,
        "reason": reason, "request_sha256": stable_json_sha256(request),
        "expected_plan_sha256": harness.published["plan_sha256"],
        "expected_acceptance_basis_sha256":
            harness.published["acceptance"]["acceptance_basis_sha256"],
        "authorization_id": harness.auth, "group_id": harness.gid,
    }
    payload.update(overrides)
    return payload


class TestCcrHumanAdjudication(unittest.TestCase):
    def _push(self, change_type, proposed, **request_overrides):
        h = _CcrEngineHarness(self)
        h.published = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))[
            "plan"]["published_plan"]
        request = h.request(change_type=change_type, proposed=proposed, **request_overrides)
        h.push_ccr(request)
        _refresh(h)
        return h, request

    def test_clarify_tighten_relax_approve_and_reject_flow(self):
        cases = [
            ("CLARIFY", "环境提示间隔目标为 3 秒（按完整提示周期观测）。"),
            ("TIGHTEN", "环境提示间隔目标为 3 秒且必须在 4 秒内可观测到反馈。"),
            ("RELAX_OUT_OF_ENVELOPE", "环境提示间隔目标放宽为 1 秒。"),
        ]
        for change_type, proposed in cases:
            with self.subTest(change_type=change_type):
                h, request = self._push(change_type, proposed)
                initial_plan = copy.deepcopy(h.published)
                original_contract = copy.deepcopy(
                    initial_plan["acceptance"]["acceptance_basis"]["acceptance_contract"])
                self.assertEqual(
                    h.engine.criteria_change_requests(PROJECT)[request["request_id"]]["status"],
                    "AWAITING_DECISION")
                result = h.engine.adjudicate_criteria_change(
                    PROJECT, request["request_id"],
                    **_adjudication(h, request, reason=f"人工批准 {change_type}"))
                self.assertEqual(result["status"], "APPROVED")
                _refresh(h)
                entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
                self.assertEqual(entry["status"], "APPROVED")
                self.assertEqual(entry["adjudication"]["request_sha256"],
                                 stable_json_sha256(request))
                self.assertEqual(entry["adjudication"]["actor"], "human_director")
                if change_type == "RELAX_OUT_OF_ENVELOPE":
                    self.assertTrue(entry["out_of_envelope_human_approved"])
                    self.assertTrue(entry["reauthorization_required"])
                    self.assertIn("reauthorization", entry)
                contract = h.published["acceptance"]["acceptance_basis"]["acceptance_contract"]
                change = contract["change_log"][-1]
                self.assertEqual(change["kind"], "human_adjudication")
                self.assertEqual(change["change_type"], change_type)
                self.assertEqual(change["request_sha256"], stable_json_sha256(request))
                # 审批链可重放：前代即人工裁决前的发布计划。
                predecessors = validated_predecessors(
                    h.published, copy.deepcopy(original_contract), h.session.tasks)
                self.assertEqual(predecessors, [initial_plan["plan_sha256"]])

        # 驳回：每个类型也走通人工驳回。
        for change_type, proposed in cases:
            with self.subTest(change_type=change_type, decision="REJECT"):
                h, request = self._push(change_type, proposed)
                plan_before = h.published["plan_sha256"]
                result = h.engine.adjudicate_criteria_change(
                    PROJECT, request["request_id"],
                    **_adjudication(h, request, decision="REJECT", reason="不批准"))
                self.assertEqual(result["status"], "REJECTED")
                _refresh(h)
                self.assertEqual(h.published["plan_sha256"], plan_before)
                self.assertEqual(
                    h.engine.criteria_change_requests(PROJECT)[request["request_id"]]["status"],
                    "REJECTED")

    def test_hard_relaxation_rejected_even_with_human_signature(self):
        h = _CcrEngineHarness(self)
        item = next(i for i in h.published["acceptance"]["acceptance_basis"]
                    ["acceptance_contract"]["tasks"]["AUD-001"] if i["strength"] == "HARD")
        ctx = contract_context(h.published, "AUD-001")
        req = {
            **h.request(change_type="RELAX_OUT_OF_ENVELOPE",
                        proposed=item["observable_statement"] + "（放宽）"),
            "request_id": str(uuid4()), "task_id": "AUD-001", "ac_id": item["ac_id"],
            "source_req_id": item["source_req_id"], "source_ac_id": item["source_ac_id"],
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": item["observable_statement"],
            "proposed_standard": item["observable_statement"] + "（放宽）",
        }
        h.push_ccr(req)
        _refresh(h)
        for change_type in ("RELAX_OUT_OF_ENVELOPE", "IN_ENVELOPE_TARGET",
                            "EQUIVALENT_MEASUREMENT"):
            with self.subTest(change_type=change_type):
                bad = {**req, "request_id": str(uuid4()), "change_type": change_type}
                plan = h.published
                with self.assertRaises(OrchestratorError) as err:
                    apply_human_adjudication_plan(
                        plan, bad, {
                            "actor": "human_director", "signature": "human-sig",
                            "decision": "APPROVE", "reason": "尝试放宽 HARD",
                            "request_sha256": stable_json_sha256(bad),
                            "expected_plan_sha256": plan["plan_sha256"],
                            "expected_acceptance_basis_sha256":
                                plan["acceptance"]["acceptance_basis_sha256"],
                        }, "AUD", at="2026-12-21T12:00:00Z", group_id="TG-GDD-M01",
                        authorization_id="auth-1")
                self.assertEqual(err.exception.code,
                                 "ERR_CRITERIA_ADJUDICATION_HARD_RELAXATION")
        with self.assertRaises(OrchestratorError) as err:
            h.engine.adjudicate_criteria_change(
                PROJECT, req["request_id"],
                **_adjudication(h, req, reason="人工尝试放宽 HARD"))
        self.assertEqual(err.exception.code, "ERR_CRITERIA_ADJUDICATION_HARD_RELAXATION")
        stat = h.engine.criteria_change_requests(PROJECT)[req["request_id"]]
        self.assertEqual(stat["status"], "AWAITING_DECISION")

    def test_sys_scenario_approval_stays_pending_g2_refreeze(self):
        h = _CcrEngineHarness(self)
        item = h.published["acceptance"]["acceptance_basis"]["acceptance_contract"][
            "tasks"]["SYS-001"][0]
        ctx = contract_context(h.published, "SYS-001")
        req = {
            "request_id": str(uuid4()), "task_id": "SYS-001", "ac_id": item["ac_id"],
            "source_req_id": item["source_req_id"], "source_ac_id": item["source_ac_id"],
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": item["observable_statement"],
            "proposed_standard": item["observable_statement"] + " 且操作反馈可见。",
            "change_type": "TIGHTEN", "replacement_verification": "x",
            "preserved_invariants": "x", "risk_and_impact": "x", "reproduction": "x",
            "attempt": 1, "attempt_count": 1, "attempted_solutions": ["x"],
            "evidence": [{"check_id": "SYS.CHECK", "path": "game/a.js", "sha256": "a" * 64}],
        }
        h.push_ccr(req)
        _refresh(h)
        before = h.published["plan_sha256"]
        result = h.engine.adjudicate_criteria_change(
            PROJECT, req["request_id"], **_adjudication(h, req, reason="批准但须 G2 重冻结"))
        self.assertEqual(result["status"], "APPROVED_PENDING_SCENARIO_G2")
        _refresh(h)
        self.assertEqual(h.published["plan_sha256"], before)
        entry = h.engine.criteria_change_requests(PROJECT)[req["request_id"]]
        self.assertEqual(entry["status"], "APPROVED_PENDING_SCENARIO_G2")
        self.assertTrue(entry["requires_scenario_refreeze"])

    def test_scenario_sys_approval_requires_g2_refreeze(self):
        from types import SimpleNamespace
        from se_contracts.acceptance_contract import compile_contract, contract_context
        contract = compile_contract(
            [{"task_id": "SYS-001", "req_id": "SYS-001", "kind": "SYS"}],
            {"SYS-001": SimpleNamespace(acceptance_criteria=["[HARD] 按钮可点击。"])},
            {"check_config_sha256": "c" * 64},
            {"files": {"game/tests/scenarios/sys-001/index.yaml": {"sha256": "s" * 64}}},
            handoff_version="v1",
        )
        basis = {"acceptance_contract": contract,
                 "acceptance_contract_sha256": stable_json_sha256(contract),
                 "envelope_policy": {"enabled": False}, "scenario_approval": {"files": {}}}
        plan = {"plan_version": 2, "groups": {"TG-S": {"task_ids": ["SYS-001"]}},
                "task_edges": {"SYS-001": []},
                "acceptance": {"acceptance_basis": basis,
                               "acceptance_basis_sha256": stable_json_sha256(basis)}}
        plan["plan_sha256"] = stable_json_sha256(plan)
        item = contract["tasks"]["SYS-001"][0]
        ctx = contract_context(plan, "SYS-001")
        request = {
            "request_id": str(uuid4()), "task_id": "SYS-001", "ac_id": item["ac_id"],
            "source_req_id": "SYS-001", "source_ac_id": "SYS-001-AC1",
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": item["observable_statement"],
            "proposed_standard": "按钮可点击且键盘可操作。",
            "change_type": "TIGHTEN", "replacement_verification": "x",
            "preserved_invariants": "x", "risk_and_impact": "x", "reproduction": "x",
            "attempt": 1, "attempt_count": 1, "attempted_solutions": ["x"],
            "evidence": [{"check_id": "SYS.CLICK", "path": "game/a.js", "sha256": "a" * 64}],
        }
        adjudication = {
            "actor": "human_director", "signature": "sig", "decision": "APPROVE",
            "reason": "人工批准场景收紧", "request_sha256": stable_json_sha256(request),
            "expected_plan_sha256": plan["plan_sha256"],
            "expected_acceptance_basis_sha256": plan["acceptance"]["acceptance_basis_sha256"],
        }
        _item, record = normalize_human_adjudication(
            plan, request, adjudication, "SYS", task_id="SYS-001", group_id="TG-S",
            at="2026-12-21T12:00:00Z")
        self.assertTrue(record["requires_scenario_refreeze"])
        with self.assertRaises(OrchestratorError) as err:
            apply_human_adjudication_plan(
                plan, request, adjudication, "SYS", at="2026-12-21T12:00:00Z",
                group_id="TG-S", authorization_id="a1")
        self.assertEqual(err.exception.code,
                         "ERR_CRITERIA_ADJUDICATION_REQUIRES_G2_REFREEZE")

    def test_signature_digest_auto_and_stale_negative_cases(self):
        h, request = self._push("CLARIFY", "环境提示间隔目标为 3 秒（澄清口径）。")
        base = _adjudication(h, request)
        rejections = [
            ("ERR_CRITERIA_ADJUDICATION_SIGNATURE", {"signature": ""}),
            ("ERR_CRITERIA_ADJUDICATION_SIGNATURE", {"actor": "L2_ENVELOPE_POLICY/v1"}),
            ("ERR_CRITERIA_ADJUDICATION_SIGNATURE", {"approval_mode": "auto"}),
            ("ERR_CRITERIA_ADJUDICATION_SIGNATURE", {"auto_approver": "L2_ENVELOPE_POLICY/v1"}),
            ("ERR_CRITERIA_ADJUDICATION_DIGEST", {"request_sha256": "0" * 64}),
            ("ERR_CRITERIA_ADJUDICATION_DIGEST", {"request_sha256": ""}),
            ("ERR_CRITERIA_ADJUDICATION_STALE", {"expected_plan_sha256": "0" * 64}),
            ("ERR_CRITERIA_ADJUDICATION_INVALID", {"decision": "MAYBE"}),
            ("ERR_CRITERIA_ADJUDICATION_INVALID", {"reason": ""}),
        ]
        for code, override in rejections:
            with self.subTest(code=code, override=override):
                with self.assertRaises(OrchestratorError) as err:
                    h.engine.adjudicate_criteria_change(
                        PROJECT, request["request_id"], **{**base, **override})
                self.assertEqual(err.exception.code, code)

    def test_envelope_disabled_falls_back_to_human_adjudication(self):
        from se_contracts.acceptance_contract import normalize_envelope_policy
        h = _CcrEngineHarness(self)
        session = h.engine.get_session(PROJECT)
        bundle = h.engine._get_bundle(session)
        state = h.engine._load_e1_e8_state(session, bundle)
        plan = state["plan"]["published_plan"]
        basis = plan["acceptance"]["acceptance_basis"]
        basis["envelope_policy"] = normalize_envelope_policy({})
        basis["acceptance_contract_sha256"] = stable_json_sha256(basis["acceptance_contract"])
        plan["acceptance"]["acceptance_basis_sha256"] = stable_json_sha256(basis)
        plan["plan_sha256"] = stable_json_sha256(
            {k: v for k, v in plan.items() if k != "plan_sha256"})
        state["dispatched"][h.gid]["acceptance_binding"] = {
            "plan_sha256": plan["plan_sha256"],
            "acceptance_basis_sha256": plan["acceptance"]["acceptance_basis_sha256"],
        }
        h.engine._save_e1_e8_state(PROJECT, state)
        h.state = state
        h.published = plan
        request = h.request(change_type="IN_ENVELOPE_TARGET",
                            proposed="环境提示间隔目标为 4 秒。")
        h.push_ccr(request)
        _refresh(h)
        entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(entry["status"], "AWAITING_DECISION")
        self.assertEqual(entry["envelope_check"], "policy_disabled")
        result = h.engine.adjudicate_criteria_change(
            PROJECT, request["request_id"], **_adjudication(h, request, reason="策略未启用转人工"))
        self.assertEqual(result["status"], "APPROVED")

    def test_l1_change_closes_with_delta_rfc_outcome(self):
        h = _CcrEngineHarness(self, l1_escalation={"retry_threshold": 2})
        h.published = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))[
            "plan"]["published_plan"]
        request = h.request(change_type="L1_CHANGE", attempt_count=2,
                            proposed="按 Delta RFC 修订 L1 标准。")
        h.push_ccr(request)
        entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(entry["status"], "AWAITING_DECISION")
        cr_id = entry["delta_rfc_change_request"]["change_request_id"]
        # 人工裁决不得直接批准 L1_CHANGE。
        with self.assertRaises(OrchestratorError) as err:
            h.engine.adjudicate_criteria_change(
                PROJECT, request["request_id"],
                **_adjudication(h, request, reason="尝试直接批准 L1_CHANGE"))
        self.assertEqual(err.exception.code, "ERR_CRITERIA_ADJUDICATION_L1_REQUIRED")
        result = h.engine.record_delta_rfc_outcome(
            PROJECT, cr_id, decision="APPROVE", new_spec_version="v1.1.0",
            actor="human_director", reason="L1 批准升版")
        self.assertTrue(result["reconciled"])
        closed = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(closed["status"], "RESOLVED")
        self.assertEqual(closed["resolution"]["handoff_version"], "v1.1.0")
        self.assertEqual(closed["resolution"]["change_request_id"], cr_id)

        # RFC 被驳回则 CCR 同步驳回。
        h2 = _CcrEngineHarness(self, l1_escalation={"retry_threshold": 2})
        h2.published = h2.engine._load_e1_e8_state(h2.engine.get_session(PROJECT))[
            "plan"]["published_plan"]
        req2 = h2.request(change_type="L1_CHANGE", attempt_count=2,
                          proposed="另一种 L1 矛盾申请。")
        h2.push_ccr(req2)
        entry2 = h2.engine.criteria_change_requests(PROJECT)[req2["request_id"]]
        cr2 = entry2["delta_rfc_change_request"]["change_request_id"]
        h2.engine.record_delta_rfc_outcome(
            PROJECT, cr2, decision="REJECT", actor="human_director", reason="L1 驳回")
        rejected = h2.engine.criteria_change_requests(PROJECT)[req2["request_id"]]
        self.assertEqual(rejected["status"], "REJECTED")
        self.assertEqual(rejected["resolution"]["outcome"], "DELTA_RFC_REJECTED")


class TestCcrBlockingNarrowed(unittest.TestCase):
    def test_pending_ccr_only_blocks_related_task_and_delivery_carries_list(self):
        from execution_plane.service import ExecutionService

        request = {"task_id": "AUD-001", "ac_id": "AUD-001-AC1",
                   "change_type": "CLARIFY"}
        row = {"request": request, "request_sha256": stable_json_sha256(request),
               "status": "AWAITING_DECISION", "submitted_at": "2026-12-21T00:00:00Z"}
        group = {"criteria_change_requests": {"r1": row}, "delivery": None,
                 "release_rework_receipt": None, "abandoned": False,
                 "pending_review": False, "rework_stop": False,
                 "items": {
                     "AUD-001": {"task_id": "AUD-001", "state": "QUEUED",
                                 "claim": None, "depends_on": []},
                     "AUD-002": {"task_id": "AUD-002", "state": "QUEUED",
                                 "claim": None, "depends_on": []},
                 }}
        self.assertTrue(ExecutionService._criteria_change_pending(group, "AUD-001"))
        self.assertFalse(ExecutionService._criteria_change_pending(group, "AUD-002"))
        self.assertFalse(ExecutionService._criteria_change_pending(group))
        self.assertFalse(ExecutionService._can_claim(group, group["items"]["AUD-001"]))
        self.assertTrue(ExecutionService._can_claim(group, group["items"]["AUD-002"]))
        pending = ExecutionService._pending_criteria_changes(group)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["task_id"], "AUD-001")

    def test_total_action_does_not_block_on_pending_ccr(self):
        from execution_plane.service import ExecutionService

        service = ExecutionService.__new__(ExecutionService)
        group = {"criteria_change_requests": {"r1": {
            "request": {"task_id": "AUD-001"}, "status": "AWAITING_DECISION"}},
            "manifest": {"authorization_id": "auth-1"},
            "authorization_id": "auth-1", "abandoned": False, "rework_stop": False,
            "pending_review": False, "release_rework_receipt": None,
            "group_id": "TG-M1", "state_revision": 1, "candidate": None,
            "delivery": None, "items": {}}
        plan = {"dispatched": {"TG-M1": group}, "groups": {"TG-M1": {"group_id": "TG-M1"}},
                "freezes": []}
        service._baseline_matches = lambda session, g: True
        service._confirmed_active = lambda session, p: {}
        service._group_waiting = lambda session, g, active: []
        # 提前在核心校验处失败（无 candidate），但绝不能因 CCR 被拦。
        with self.assertRaises(OrchestratorError) as err:
            service._validate_total_action(
                object(), plan, "deliver",
                {"authorization_id": "auth-1", "group_id": "TG-M1",
                 "expected_revision": 1, "candidate_id": "c", "package_sha256": "p"},
                None)
        self.assertNotIn("验收标准变更", str(err.exception.message))


if __name__ == "__main__":
    unittest.main()

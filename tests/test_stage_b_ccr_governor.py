"""Stage B1 & B2 tests: structured VerifyFinding, 4 mandatory missing-field negative tests
(v2.4 R4-1 / R5-3), 7-guard 0-Token envelope policy, Shadow Mode, one-click revoke,
conflict descoping human lock, B3 quantitative exit gate, and Stage B HTTP routes.
"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from orchestrator.acceptance_compiler import compile_acceptance_contract
from orchestrator.acceptance_governor import (
    decide_ccr,
    evaluate_ccr_envelope,
    evaluate_shadow_mode_exit_gate,
    normalize_envelope_policy,
    propose_conflict_descoping,
    revoke_adjustment,
    submit_ccr,
)
from orchestrator.server import OrchestratorHTTPServer
from se_contracts.seam_governance import (
    AcceptanceContractV1,
    CriteriaChangeRequest,
    SubstantiveFailureTracker,
    compute_substantive_error_fingerprint,
)
from se_contracts.check_registry import NUMERIC_PROBE_AUDIO_DUCKING_ID, get_registered_numeric_probes
from se_contracts.level2_qa import _coerce_verify_finding
from se_contracts.protocol import CONTROL_ACTIONS, ROUTES_V2
from se_contracts.schemas import (
    ApprovalSignature,
    ArtRequirements,
    AudioRequirements,
    CanonRegistry,
    GddIndex,
    GddModule,
    HandoffBundle,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
    SessionState,
    SystemDeliverable,
    SystemRequirements,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
)


def _make_b_contract():
    bundle = HandoffBundle(
        source_dir="fixtures/hb",
        manifest=Manifest(
            contract_version="layer1-handoff/v1.2",
            project_id="demo-b",
            spec_version="v1.0.0",
            canonical_sha256="e" * 64,
            scope_tier="vertical_slice",
            lead_pillars=["system"],
            derived_pillars=[],
            approval_signature=ApprovalSignature(status="APPROVED", approved_by="fixture"),
            interceptors_passed=InterceptorsPassed(
                linked_gdd_ref_integrity=True,
                system_no_how_blacklist_clean=True,
                cross_table_state_event_closed=True,
                feasibility_cold_reader_audit=True,
            ),
            files=[],
        ),
        master_gdd_markdown="# B Fixture",
        gdd_index=GddIndex(
            schema_version="gdd_index/v1",
            source_document="gdd/master_gdd.md",
            modules=[GddModule(gdd_id="GDD-M01", title="核心", pillar_origin="system", anchor_heading="## 1")],
        ),
        system_requirements=SystemRequirements(
            schema_version="system_requirements/v1.1",
            discipline="system",
            milestone_scope="vertical_slice",
            global_constraints={},
            stage_deliverables=[
                SystemDeliverable(
                    req_id="SYS-001",
                    tree_path="SYSTEMS/SYS-001",
                    linked_gdd_ref="GDD-M01",
                    title="核心",
                    priority="P0",
                    acceptance_criteria=[
                        "[SYS-001-AC1][HARD] 硬底线",
                        "[SYS-001-AC2][TARGET range=80ms~150ms target<=80ms] 延迟",
                        "[SYS-001-AC3][ADVISORY] 建议项",
                    ],
                )
            ],
        ),
        narrative_requirements=NarrativeRequirements(
            schema_version="narrative_requirements/v1.1", discipline="narrative",
            milestone_scope="vertical_slice", global_constraints={}, stage_deliverables=[],
        ),
        art_requirements=ArtRequirements(
            schema_version="art_requirements/v1.1", discipline="art",
            milestone_scope="vertical_slice", global_constraints={}, stage_deliverables=[],
        ),
        audio_requirements=AudioRequirements(
            schema_version="audio_requirements/v1.1", discipline="audio",
            milestone_scope="vertical_slice", global_constraints={}, stage_deliverables=[],
        ),
        canon_registry=CanonRegistry(schema_version="canon/v1", project_id="demo-b", entries=[]),
        adr_records=[],
    )
    session = SessionState(
        project_id="demo-b",
        spec_version="v1.0.0",
        canonical_sha256="e" * 64,
        scope_tier="vertical_slice",
        handoff_dir="fixtures/hb",
        tech_profile=TechProfile(engine_plugin_id="html5-web", confirmed=True),
        tasks={
            "SYS-001": TaskRecord(task_id="SYS-001", req_id="SYS-001", kind=TaskKind.SYS, role="system", title="核心", priority="P0", dev_stage="DEV_STAGE_2", state=TaskStatus.PENDING),
        },
        edges=[],
    )
    contract = compile_acceptance_contract(
        session, bundle, {"TG-GDD-M01": {"required": True, "task_ids": ["SYS-001"]}},
        registered_numeric_probes=get_registered_numeric_probes(),
    )
    data = contract.model_dump(mode="json")
    for tc in data["task_clauses"]:
        if tc["clause_id"] == "CL-SYS-001-AC2":
            tc["target_spec"]["measurement"] = {
                "probe_check_id": NUMERIC_PROBE_AUDIO_DUCKING_ID,
                "value_field": "evidence.measured_value",
                "unit": "ms",
            }
            tc["target_spec"]["auto_adjustable"] = True
            tc["target_spec"]["auto_adjustable_reason"] = None
    return AcceptanceContractV1.model_validate(data), session


class _FakeBEngine:
    def __init__(self, contract: AcceptanceContractV1) -> None:
        self.config = {}
        self.channel = SimpleNamespace(mode="spool")
        self.state: dict = {}
        self.contract = contract

    def criteria_change_requests(self, pid: str):
        return {}

    def get_criteria_change_governance_summary(self, pid: str):
        from orchestrator.acceptance_governor import build_fidelity_summary

        return {
            "fidelity_summary": build_fidelity_summary(self.state, raw_policy={"enabled": False, "shadow_mode": True}),
            "change_log": [],
            "acceptance_contract_revision": self.contract.contract_revision,
        }


class TestStageBCCRGovernor(unittest.TestCase):
    def test_protocol_routes_and_verify_finding_coercion(self):
        self.assertIn("ccr_decision", ROUTES_V2["orchestrator"])
        self.assertIn("criteria_change_request", ROUTES_V2["execution"])
        self.assertIn("ADOPT_CONTRACT_REVISION", CONTROL_ACTIONS)

        f_ok = _coerce_verify_finding(
            {"ac_id": "AC1", "result": "FAIL", "defect_type": "IMPLEMENTATION", "failure_category": "UI_OCCLUSION", "failing_symbol_or_path": "game/src/hud.js"},
            "AC1",
        )
        self.assertEqual(f_ok.failure_category, "UI_OCCLUSION")
        self.assertEqual(f_ok.failing_symbol_or_path, "game/src/hud.js")

        f_bad = _coerce_verify_finding(
            {"ac_id": "AC1", "result": "FAIL", "failure_category": "NOT_A_CATEGORY", "failing_symbol_or_path": "free text prose here"},
            "AC1",
        )
        self.assertIsNone(f_bad.failure_category)
        self.assertIsNone(f_bad.failing_symbol_or_path)

    def test_four_mandatory_missing_field_negative_tests(self):
        r1 = compute_substantive_error_fingerprint(
            check_id="SEAM.REPLAY.CROSS_MODULE", failure_category=None,
            failing_symbol_or_path="game/src/door.js", defect_type="IMPLEMENTATION",
        )
        self.assertFalse(r1["eligible_for_auto_ccr"])
        self.assertIsNone(r1["fingerprint"])
        self.assertIn("failure_category", r1["missing_or_invalid_fields"])

        r2 = compute_substantive_error_fingerprint(
            check_id="SEAM.REPLAY.CROSS_MODULE", failure_category="UI_OCCLUSION",
            failing_symbol_or_path="", defect_type="IMPLEMENTATION",
        )
        self.assertFalse(r2["eligible_for_auto_ccr"])
        self.assertIsNone(r2["fingerprint"])
        self.assertIn("failing_symbol_or_path", r2["missing_or_invalid_fields"])

        r3 = compute_substantive_error_fingerprint(
            check_id="SEAM.REPLAY.CROSS_MODULE", failure_category="UI_OCCLUSION",
            failing_symbol_or_path="game/src/hud.js", defect_type="some random free text",
        )
        self.assertFalse(r3["eligible_for_auto_ccr"])
        self.assertEqual(r3["normalized_defect_type"], "UNKNOWN")
        self.assertIsNone(r3["fingerprint"])

        tracker = SubstantiveFailureTracker()
        t1 = tracker.record_failure(
            scope_id="SYS-001", clause_id="CL-1", check_id="CHK", failure_category="UI_OCCLUSION",
            failing_symbol_or_path="game/src/hud.js", defect_type="IMPLEMENTATION",
        )
        t2 = tracker.record_failure(
            scope_id="SYS-001", clause_id="CL-1", check_id="CHK", failure_category="STATE_INDISTINCT",
            failing_symbol_or_path="game/src/hud.js", defect_type="IMPLEMENTATION",
        )
        self.assertFalse(t1["trigger_ccr"])
        self.assertFalse(t2["trigger_ccr"])
        self.assertEqual(t2["fingerprint_count"], 1)
        t3 = tracker.record_failure(
            scope_id="SYS-001", clause_id="CL-1", check_id="CHK", failure_category="AUDIO_TIMING_OR_CLIP",
            failing_symbol_or_path="game/src/aud.js", defect_type="IMPLEMENTATION",
        )
        self.assertTrue(t3["force_human_triage"])

    def test_envelope_guards_shadow_mode_and_revoke(self):
        contract, session = _make_b_contract()

        pol = normalize_envelope_policy({"allow_hard_auto_modification": True, "allow_auto_conflict_descoping": True, "q0_requires_human": False})
        self.assertFalse(pol["allow_hard_auto_modification"])
        self.assertFalse(pol["allow_auto_conflict_descoping"])
        self.assertTrue(pol["q0_requires_human"])

        live_pol = {"enabled": True, "shadow_mode": False}
        ccr_hard = CriteriaChangeRequest(
            ccr_id="CCR-HARD", project_id="demo-b", spec_version="v1.0.0",
            scope_id="SYS-001", clause_id="CL-SYS-001-AC1", change_type="CLARIFY", reason="hard",
        )
        self.assertEqual(evaluate_ccr_envelope(ccr_hard, contract, live_pol, b3_exit_gate_passed=True)["outcome"], "REQUIRES_HUMAN")

        prop = propose_conflict_descoping(session, {}, conflicting_task_ids=["SYS-001"])
        self.assertTrue(prop["requires_human"])
        self.assertTrue(prop["q0_requires_human"])
        self.assertFalse(prop["auto_applied"])

        ccr_target = CriteriaChangeRequest(
            ccr_id="CCR-T1", project_id="demo-b", spec_version="v1.0.0",
            scope_id="SYS-001", clause_id="CL-SYS-001-AC2", change_type="IN_ENVELOPE_TARGET",
            reason="95ms 稳定", measured_value=95.0, proposed_threshold=110.0,
        )
        res_shadow = evaluate_ccr_envelope(ccr_target, contract, {"enabled": True, "shadow_mode": True}, b3_exit_gate_passed=True)
        self.assertEqual(res_shadow["outcome"], "REQUIRES_HUMAN")
        self.assertEqual(res_shadow["shadow_recommendation"], "AUTO_ADJUST")

        ccr_too_far = ccr_target.model_copy(update={"proposed_threshold": 140.0})
        self.assertEqual(evaluate_ccr_envelope(ccr_too_far, contract, live_pol, b3_exit_gate_passed=True)["outcome"], "REQUIRES_HUMAN")

        ccr_clar = CriteriaChangeRequest(
            ccr_id="CCR-C1", project_id="demo-b", spec_version="v1.0.0",
            scope_id="SYS-001", clause_id="CL-SYS-001-AC2", change_type="CLARIFY", reason="同义澄清",
        )
        res_c1 = evaluate_ccr_envelope(ccr_clar, contract, live_pol, b3_exit_gate_passed=True)
        self.assertTrue(res_c1["auto_approved"])
        self.assertEqual(res_c1["quota_cost"], 0)

        e1_state: dict = {}
        sub = submit_ccr(e1_state, contract, ccr_target, raw_policy=live_pol)
        self.assertEqual(e1_state["ccr_governance"]["locked_scopes"]["SYS-001"], "CCR-T1")
        self.assertEqual(sub["evaluation"]["outcome"], "REQUIRES_HUMAN")

        updated_c, dec, adj = decide_ccr(
            e1_state, contract, "CCR-T1", approve=False, use_auto_policy=True,
            raw_policy=live_pol, b3_exit_gate_passed=True,
        )
        self.assertEqual(dec.outcome, "AUTO_APPROVED")
        self.assertEqual(dec.approved_by, "auto_approver")
        self.assertNotIn("SYS-001", e1_state["ccr_governance"]["locked_scopes"])
        self.assertEqual(updated_c.contract_revision, 2)
        assert adj is not None

        revoked_c, rev_adj = revoke_adjustment(e1_state, updated_c, adj.change_id, actor="director")
        self.assertTrue(rev_adj["revoked"])
        self.assertEqual(revoked_c.contract_revision, 3)
        tc2 = [t for t in revoked_c.task_clauses if t.clause_id == "CL-SYS-001-AC2"][0]
        assert tc2.target_spec is not None
        self.assertEqual(tc2.target_spec.active_threshold, 80.0)

    def test_b3_quantitative_exit_gate(self):
        recs_20 = [{"shadow_recommendation": "AUTO_ADJUST", "human_outcome": "HUMAN_APPROVED"} for _ in range(20)]
        g20 = evaluate_shadow_mode_exit_gate(
            recs_20, owner_signoff={"approved_by": "lead", "approved_at": "2026-12-21", "audit_report_ref": "rep.md"}
        )
        self.assertFalse(g20["passed"])
        self.assertTrue(g20["pilot_threshold_20_met"])

        recs_50_bad = [{"shadow_recommendation": "AUTO_ADJUST", "human_outcome": "HUMAN_APPROVED"} for _ in range(49)] + [
            {"shadow_recommendation": "AUTO_ADJUST", "human_outcome": "REJECTED"}
        ]
        g_bad = evaluate_shadow_mode_exit_gate(
            recs_50_bad, owner_signoff={"approved_by": "lead", "approved_at": "2026-12-21", "audit_report_ref": "rep.md"}
        )
        self.assertFalse(g_bad["passed"])
        self.assertGreater(g_bad["false_relaxation_rate"], 0.0)

        recs_50 = [{"shadow_recommendation": "AUTO_ADJUST", "human_outcome": "HUMAN_APPROVED"} for _ in range(50)]
        self.assertFalse(evaluate_shadow_mode_exit_gate(recs_50)["passed"])
        self.assertTrue(
            evaluate_shadow_mode_exit_gate(
                recs_50,
                owner_signoff={"approved_by": "lead", "approved_at": "2026-12-21", "audit_report_ref": "rep.md"},
                incident_count=0,
            )["passed"]
        )

    def test_stage_b_http_routes(self):
        """Parallel /ccrs routes stay removed (404); canonical CCR route serves fidelity_summary."""
        contract, _ = _make_b_contract()
        eng = _FakeBEngine(contract)
        with TemporaryDirectory() as td:
            server = OrchestratorHTTPServer(("127.0.0.1", 0), eng, Path(td))  # type: ignore[arg-type]
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # All 4 legacy parallel routes must return 404 (anti-regression lock).
                for method, path, body in (
                    ("GET", "/api/projects/demo-b/ccrs", None),
                    ("POST", "/api/projects/demo-b/ccrs", {"scope_id": "SYS-001", "clause_id": "CL-SYS-001-AC2", "change_type": "CLARIFY", "reason": "removed"}),
                    ("POST", "/api/projects/demo-b/ccrs/CCR-HTTP-1/decision", {"approve": True, "actor": "director"}),
                    ("POST", "/api/projects/demo-b/acceptance-contract/changes/c1/revoke", {"actor": "director"}),
                ):
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    headers = {"Content-Type": "application/json"} if data is not None else {}
                    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=5)
                    self.assertEqual(ctx.exception.code, 404, f"{method} {path} should be removed (404)")
                    ctx.exception.close()

                # Canonical unified CCR endpoint must return 200 with requests + fidelity_summary + change_log.
                with urllib.request.urlopen(f"{base}/api/projects/demo-b/execution/criteria-change-requests", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    payload = json.loads(r.read())
                    self.assertIn("requests", payload)
                    self.assertIn("fidelity_summary", payload)
                    self.assertIn("change_log", payload)
                    self.assertEqual(payload["acceptance_contract_revision"], contract.contract_revision)
                    self.assertIn("pending_requests", payload["fidelity_summary"])
                    self.assertIn("shadow_exit_gate", payload["fidelity_summary"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

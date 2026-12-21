"""Milestone A2 tests: FaultLocalizer confidence tiers, v2->v3 clause diff migration,
and L2 observability / migration / change_request/v2 HTTP routes.
"""

from __future__ import annotations

import json
import threading
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from orchestrator.acceptance_compiler import compile_acceptance_contract
from orchestrator.acceptance_migration import diff_v2_vs_v3_clauses
from orchestrator.fault_localizer import diagnose_failure
from orchestrator.server import OrchestratorHTTPServer
from se_contracts.schemas import (
    ApprovalSignature,
    ArtRequirements,
    AudioRequirements,
    CanonRegistry,
    EventContractItem,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InputActionDef,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
    SessionState,
    StateContractItem,
    StateDef,
    StateEventsContract,
    SystemDeliverable,
    SystemRequirements,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
)


def _fixture():
    bundle = HandoffBundle(
        source_dir="fixtures/a2",
        manifest=Manifest(
            contract_version="layer1-handoff/v1.2",
            project_id="demo-a2",
            spec_version="v1.0.0",
            canonical_sha256="c" * 64,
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
        master_gdd_markdown="# A2 Fixture",
        gdd_index=GddIndex(
            schema_version="gdd_index/v1",
            source_document="gdd/master_gdd.md",
            modules=[
                GddModule(gdd_id="GDD-M01", title="m1", pillar_origin="system", anchor_heading="## 1"),
                GddModule(gdd_id="GDD-M02", title="m2", pillar_origin="system", anchor_heading="## 2"),
            ],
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
                    title="模块1",
                    priority="P0",
                    acceptance_criteria=["[SYS-001-AC1][TARGET range=80ms~150ms target<=100ms] 延迟"],
                    exposed_state_ids=[StateDef(id="ST_A", value_type="int", meaning="a")],
                    emitted_event_ids=[EventDef(id="EVT_A", meaning="a")],
                ),
                SystemDeliverable(
                    req_id="SYS-002",
                    tree_path="SYSTEMS/SYS-002",
                    linked_gdd_ref="GDD-M02",
                    title="模块2",
                    priority="P0",
                    acceptance_criteria=["[SYS-002-AC1][HARD] 触发 EVT_B"],
                    exposed_state_ids=[StateDef(id="ST_B", value_type="int", meaning="b")],
                    emitted_event_ids=[EventDef(id="EVT_B", meaning="b")],
                ),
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
        canon_registry=CanonRegistry(schema_version="canon/v1", project_id="demo-a2", entries=[]),
        adr_records=[],
    )
    se = StateEventsContract(
        source_sha256="d" * 64,
        states=[
            StateContractItem(id="ST_A", value_type="int", owner_req="SYS-001", meaning="a"),
            StateContractItem(id="ST_B", value_type="int", owner_req="SYS-002", meaning="b"),
        ],
        events=[
            EventContractItem(id="EVT_A", owner_req="SYS-001", meaning="a"),
            EventContractItem(id="EVT_B", owner_req="SYS-002", meaning="b"),
        ],
        inputs=[
            InputActionDef(id="IN_A", req_id="SYS-001", source_text="a"),
            InputActionDef(id="IN_B", req_id="SYS-002", source_text="b"),
        ],
        contract_sha256="d" * 64,
    )
    session = SessionState(
        project_id="demo-a2",
        spec_version="v1.0.0",
        canonical_sha256="c" * 64,
        scope_tier="vertical_slice",
        handoff_dir="fixtures/a2",
        tech_profile=TechProfile(engine_plugin_id="html5-web", confirmed=True),
        state_events=se,
        tasks={
            "TECH-001": TaskRecord(task_id="TECH-001", kind=TaskKind.TECH, role="tech", title="tech", priority="P0", dev_stage="DEV_STAGE_1", state=TaskStatus.SUCCEEDED, writable_paths=["game/index.html"]),
            "SYS-001": TaskRecord(task_id="SYS-001", req_id="SYS-001", kind=TaskKind.SYS, role="system", title="m1", priority="P0", dev_stage="DEV_STAGE_2", state=TaskStatus.SUCCEEDED, writable_paths=["game/src/sys1/"]),
            "SYS-002": TaskRecord(task_id="SYS-002", req_id="SYS-002", kind=TaskKind.SYS, role="system", title="m2", priority="P0", dev_stage="DEV_STAGE_2", state=TaskStatus.SUCCEEDED, writable_paths=["game/src/sys2/"]),
        },
        edges=[],
    )
    e1_state = {
        "plan": {
            "groups": {
                "TG-BOOTSTRAP-TECH": {"required": True, "task_ids": ["TECH-001"]},
                "TG-GDD-M01": {"required": True, "task_ids": ["SYS-001"]},
                "TG-GDD-M02": {"required": True, "task_ids": ["SYS-002"]},
            }
        }
    }
    return bundle, session, e1_state


class _FakeEngine:
    def __init__(self) -> None:
        self.config = {}
        self.channel = SimpleNamespace(mode="spool")

    def get_acceptance_contract(self, pid: str):
        return {"project_id": pid, "basis_schema_version": "acceptance-basis/v3"}

    def get_seam_receipts(self, pid: str):
        return {"project_id": pid, "receipts": {}, "diagnoses": {}}

    def export_change_request_v2(self, pid: str, payload: dict):
        return {"change_request": {"schema_version": "change_request/v2", "project_id": pid, **payload}}

    def migrate_acceptance_basis_v2_to_v3(self, pid: str, *, actor: str = "human_director", note: str = ""):
        return {"project_id": pid, "schema_version": "acceptance-basis/v3", "actor": actor, "note": note, "requires_g2_reapproval": True}


class TestA2LocalizerAndMigration(unittest.TestCase):
    def test_fault_localizer_four_tiers(self):
        bundle, session, e1_state = _fixture()

        d_infra = diagnose_failure(
            scope_id="SYS-001", session=session, bundle=bundle, e1_state=e1_state, infra_error="NO_VERDICT timeout"
        )
        self.assertEqual(d_infra["attribution_confidence"], "INFRA")
        self.assertFalse(d_infra["counts_as_substantive_failure"])
        self.assertEqual(d_infra["recommended_action"], "RETRY_INFRA")

        seam_high = {
            "check_records": [
                {
                    "seam_id": "SEAM-1",
                    "check_id": "SEAM.CONTRACT.SYMBOL_CLOSURE",
                    "result": "FAIL",
                    "evidence": {"unknown_ids": [{"path": "game/src/sys1/door.js", "identifier": "ST_BAD"}]},
                }
            ]
        }
        d_high_def = diagnose_failure(
            scope_id="XINTEG-STATIC-01", session=session, bundle=bundle, e1_state=e1_state, seam_receipt=seam_high
        )
        self.assertEqual(d_high_def["attribution_confidence"], "HIGH")
        self.assertEqual(d_high_def["suspect_tasks"], ["SYS-001"])
        self.assertFalse(d_high_def["auto_reopen_allowed"])
        self.assertEqual(d_high_def["recommended_action"], "PROPOSE_SCOPED_REOPEN")

        d_high_auto = diagnose_failure(
            scope_id="XINTEG-STATIC-01",
            session=session,
            bundle=bundle,
            e1_state=e1_state,
            seam_receipt=seam_high,
            auto_reopen_high_confidence_only=True,
        )
        self.assertTrue(d_high_auto["auto_reopen_allowed"])
        self.assertEqual(d_high_auto["recommended_action"], "AUTO_SCOPED_REOPEN")

        seam_med = {
            "group_revisions": {"TG-GDD-M01": 1, "TG-GDD-M02": 1},
            "check_records": [
                {"seam_id": "SEAM-MATRIX-01", "check_id": "SEAM.REPLAY.CROSS_MODULE", "result": "FAIL", "evidence": {}}
            ],
        }
        d_med = diagnose_failure(
            scope_id="XINTEG-REPLAY-01", session=session, bundle=bundle, e1_state=e1_state, seam_receipt=seam_med
        )
        self.assertEqual(d_med["attribution_confidence"], "MEDIUM")
        self.assertIn("SYS-001", d_med["solo_passed_tasks"])
        self.assertEqual(d_med["recommended_action"], "HUMAN_TRIAGE")
        self.assertIsNotNone(d_med["seam_pair"])

        vr_low = {
            "task_id": "SYS-001",
            "level2": {"decision": "FAIL", "findings": [{"ac_id": "AC1", "result": "FAIL", "failure_category": "UI_OCCLUSION"}]},
        }
        d_low = diagnose_failure(
            scope_id="SYS-001", session=session, bundle=bundle, e1_state=e1_state, verify_report=vr_low
        )
        self.assertEqual(d_low["attribution_confidence"], "LOW")
        self.assertEqual(d_low["recommended_action"], "HUMAN_TRIAGE")

    def test_v2_to_v3_clause_diff_migration(self):
        bundle, session, e1_state = _fixture()
        contract = compile_acceptance_contract(session, bundle, e1_state["plan"]["groups"])

        old_basis = {
            "schema_version": "acceptance-basis/v2",
            "task_acceptance": {
                "SYS-001": ["[SYS-001-AC1][TARGET range=80ms~150ms target<=120ms] 延迟"],
                "SYS-002": ["[SYS-002-AC1][HARD] 触发 EVT_B"],
            },
        }
        diff = diff_v2_vs_v3_clauses(old_basis, contract)
        self.assertTrue(diff["requires_g2_reapproval"])
        self.assertIn("SYS-001", diff["dirty_tasks"])
        self.assertIn("SYS-002", diff["inheritable_tasks"])
        self.assertTrue(len(diff["dirty_seams"]) >= 2)

    def test_a2_http_routes(self):
        with TemporaryDirectory() as td:
            server = OrchestratorHTTPServer(("127.0.0.1", 0), _FakeEngine(), Path(td))  # type: ignore[arg-type]
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/api/projects/demo-a2/acceptance-contract", timeout=5) as r:
                    self.assertEqual(json.loads(r.read())["basis_schema_version"], "acceptance-basis/v3")
                with urllib.request.urlopen(f"{base}/api/projects/demo-a2/seam-receipts", timeout=5) as r:
                    self.assertEqual(json.loads(r.read())["project_id"], "demo-a2")
                req = urllib.request.Request(
                    f"{base}/api/projects/demo-a2/change-requests/v2",
                    data=json.dumps({"impacted_req_ids": ["SYS-001"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(json.loads(r.read())["change_request"]["schema_version"], "change_request/v2")
                req2 = urllib.request.Request(
                    f"{base}/api/projects/demo-a2/acceptance-contract/migrate-v3",
                    data=json.dumps({"actor": "lead", "note": "upgrade"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req2, timeout=5) as r:
                    self.assertTrue(json.loads(r.read())["requires_g2_reapproval"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

"""Milestone A1 tests: SEAM.ASSET.INDEX_BINDING, matrix seam scenario authoring,
numeric probes + threshold_ref, Delta RFC v2 capability boundary, and delta_reconciler
dependency closure + solo_only exclusion.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from deliberation.delta_rfc import apply_tier_a_local_delta, summarize_rfc_capability_constraints
from deliberation.schemas import DeltaRfcInput
from orchestrator.acceptance_compiler import compile_acceptance_contract
from orchestrator.delta_reconciler import reconcile_delta_upgrade
from orchestrator.state_store import StateStore
from se_contracts.seam_governance import (
    SEAM_ASSET_INDEX_BINDING_CHECK_ID,
    TargetEnvelope,
    TargetMeasurement,
    TargetSpec,
    evaluate_target_threshold,
    parse_l1_acceptance_intent,
    resolve_threshold_ref,
)
from se_contracts.check_registry import (
    NUMERIC_PROBE_AUDIO_DUCKING_ID,
    NUMERIC_PROBE_FRAME_RATE_ID,
    get_registered_numeric_probes,
    is_registered_numeric_probe,
)
from se_contracts.scenario_runner import (
    author_seam_scenarios_for_matrix,
    load_seam_scenarios_from_paths,
)
from se_contracts.schemas import (
    ApprovalSignature,
    ArtDeliverable,
    ArtRequirements,
    AudioRequirements,
    CanonRegistry,
    DiffChanges,
    DiffModifiedItem,
    DiffSummary,
    EventContractItem,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InputActionDef,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
    ProjectState,
    SessionState,
    StateContractItem,
    StateDef,
    StateEventsContract,
    SystemDeliverable,
    SystemInteractionRule,
    SystemRequirements,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
)
from se_contracts.seam_runner import run_seam_asset_index_binding


def _make_bundle(*, spec_version: str = "v1.0.0", include_art: bool = True, diff_summary=None) -> HandoffBundle:
    manifest = Manifest(
        contract_version="layer1-handoff/v1.2",
        project_id="demo-a1",
        spec_version=spec_version,
        canonical_sha256="a" * 64,
        scope_tier="vertical_slice",
        lead_pillars=["system"],
        derived_pillars=["art"] if include_art else [],
        approval_signature=ApprovalSignature(status="APPROVED", approved_by="fixture"),
        interceptors_passed=InterceptorsPassed(
            linked_gdd_ref_integrity=True,
            system_no_how_blacklist_clean=True,
            cross_table_state_event_closed=True,
            feasibility_cold_reader_audit=True,
        ),
        files=[],
    )
    gdd = GddIndex(
        schema_version="gdd_index/v1",
        source_document="gdd/master_gdd.md",
        modules=[
            GddModule(gdd_id="GDD-M01", title="门控", pillar_origin="system", anchor_heading="## 1"),
            GddModule(gdd_id="GDD-M02", title="计时", pillar_origin="system", anchor_heading="## 2"),
        ],
    )
    sys_table = SystemRequirements(
        schema_version="system_requirements/v1.1",
        discipline="system",
        milestone_scope="vertical_slice",
        global_constraints={},
        system_interaction_matrix=[
            SystemInteractionRule(
                pair=["SYS-001", "SYS-002"],
                concurrent_trigger="同帧开门与超时",
                resolution_rule="优先结算开门事件",
            )
        ],
        stage_deliverables=[
            SystemDeliverable(
                req_id="SYS-001",
                tree_path="SYSTEMS/SYS-001",
                title="门控系统",
                linked_gdd_ref="GDD-M01",
                priority="P0",
                exposed_state_ids=[StateDef(id="ST_DOOR", value_type="int", meaning="door state")],
                emitted_event_ids=[EventDef(id="EVT_DOOR_OPEN", meaning="door opened")],
                acceptance_criteria=["[SYS-001-AC1][HARD] 开门触发 EVT_DOOR_OPEN"],
            ),
            SystemDeliverable(
                req_id="SYS-002",
                tree_path="SYSTEMS/SYS-002",
                title="计时系统",
                linked_gdd_ref="GDD-M02",
                priority="P0",
                exposed_state_ids=[StateDef(id="ST_TIMER", value_type="int", meaning="timer")],
                emitted_event_ids=[EventDef(id="EVT_TIMEOUT", meaning="timeout")],
                acceptance_criteria=[
                    "[SYS-002-AC1][TARGET range=80ms~150ms target<=80ms] 音频压低延迟目标 80ms 内。"
                ],
            ),
        ],
    )
    art_items = []
    if include_art:
        art_items.append(
            ArtDeliverable(
                req_id="ART-001",
                tree_path="ART/ART-001",
                title="门贴图",
                linked_gdd_ref="GDD-M01",
                priority="P1",
                deliverable_spec="门两态 SVG",
                linked_state_ids=["ST_DOOR"],
                trigger_event_ids=["EVT_DOOR_OPEN"],
                acceptance_criteria=["[ART-001-AC1][HARD] 贴图绑定 ST_DOOR"],
            )
        )
    return HandoffBundle(
        source_dir="fixtures/a1",
        manifest=manifest,
        master_gdd_markdown="# A1 Fixture",
        gdd_index=gdd,
        canon_registry=CanonRegistry(schema_version="canon/v1", project_id="demo-a1", entries=[]),
        system_requirements=sys_table,
        narrative_requirements=NarrativeRequirements(
            schema_version="narrative_requirements/v1.1", discipline="narrative",
            milestone_scope="vertical_slice", global_constraints={}, stage_deliverables=[],
        ),
        art_requirements=ArtRequirements(
            schema_version="art_requirements/v1.1", discipline="art",
            milestone_scope="vertical_slice", global_constraints={}, stage_deliverables=art_items,
        ),
        audio_requirements=AudioRequirements(
            schema_version="audio_requirements/v1.1", discipline="audio",
            milestone_scope="vertical_slice", global_constraints={}, stage_deliverables=[],
        ),
        adr_records=[],
        diff_summary=diff_summary,
    )


def _make_session(bundle: HandoffBundle) -> SessionState:
    se = StateEventsContract(
        source_sha256="b" * 64,
        states=[
            StateContractItem(id="ST_DOOR", value_type="int", owner_req="SYS-001", meaning="door"),
            StateContractItem(id="ST_TIMER", value_type="int", owner_req="SYS-002", meaning="timer"),
        ],
        events=[
            EventContractItem(id="EVT_DOOR_OPEN", owner_req="SYS-001", meaning="open"),
            EventContractItem(id="EVT_TIMEOUT", owner_req="SYS-002", meaning="timeout"),
        ],
        inputs=[
            InputActionDef(id="IN_PRESS", req_id="SYS-001", source_text="press"),
            InputActionDef(id="IN_TICK", req_id="SYS-002", source_text="tick"),
        ],
        contract_sha256="b" * 64,
    )
    tasks = {
        "TECH-001": TaskRecord(task_id="TECH-001", kind=TaskKind.TECH, role="tech", title="tech", priority="P0", dev_stage="DEV_STAGE_1", state=TaskStatus.SUCCEEDED),
        "SYS-001": TaskRecord(task_id="SYS-001", req_id="SYS-001", gdd_ref="GDD-M01", kind=TaskKind.SYS, role="system", title="门", priority="P0", dev_stage="DEV_STAGE_2", state=TaskStatus.SUCCEEDED, depends_on=["TECH-001"]),
        "SYS-002": TaskRecord(task_id="SYS-002", req_id="SYS-002", gdd_ref="GDD-M02", kind=TaskKind.SYS, role="system", title="计时", priority="P0", dev_stage="DEV_STAGE_2", state=TaskStatus.SUCCEEDED, depends_on=["TECH-001"]),
        "ART-001": TaskRecord(task_id="ART-001", req_id="ART-001", gdd_ref="GDD-M01", kind=TaskKind.ART, role="art", title="门贴图", priority="P1", dev_stage="DEV_STAGE_2", state=TaskStatus.SUCCEEDED, depends_on=["TECH-001"]),
        "QA-FINAL": TaskRecord(task_id="QA-FINAL", kind=TaskKind.QA_FINAL, role="qa", title="终验", priority="P0", dev_stage="DEV_STAGE_4", state=TaskStatus.SUCCEEDED, depends_on=["SYS-001", "SYS-002", "ART-001"]),
    }
    return SessionState(
        project_id="demo-a1",
        spec_version=bundle.manifest.spec_version,
        canonical_sha256=bundle.manifest.canonical_sha256,
        scope_tier="vertical_slice",
        handoff_dir=bundle.source_dir,
        tech_profile=TechProfile(engine_plugin_id="html5-web", confirmed=True),
        state_events=se,
        tasks=tasks,
        edges=[
            ["TECH-001", "SYS-001"], ["TECH-001", "SYS-002"], ["TECH-001", "ART-001"],
            ["SYS-001", "QA-FINAL"], ["SYS-002", "QA-FINAL"], ["ART-001", "QA-FINAL"],
        ],
    )


class TestA1AssetDeltaAndMatrix(unittest.TestCase):
    def test_numeric_probes_and_threshold_ref(self):
        probes = get_registered_numeric_probes()
        self.assertIn(NUMERIC_PROBE_AUDIO_DUCKING_ID, probes)
        self.assertIn(NUMERIC_PROBE_FRAME_RATE_ID, probes)
        self.assertTrue(is_registered_numeric_probe(NUMERIC_PROBE_AUDIO_DUCKING_ID))
        self.assertFalse(is_registered_numeric_probe("UNKNOWN.PROBE"))

        intent = parse_l1_acceptance_intent(
            "[AUD-002-AC1][TARGET range=80ms~150ms target<=80ms] BGM 80ms 内压低",
            req_id="AUD-002",
            measurement_probe_check_id=NUMERIC_PROBE_AUDIO_DUCKING_ID,
            registered_numeric_probes=probes,
        )
        assert intent.target_spec is not None
        self.assertTrue(intent.target_spec.auto_adjustable)
        ok_pass, _ = evaluate_target_threshold(intent.target_spec, 72.0)
        ok_fail, reason = evaluate_target_threshold(intent.target_spec, 95.0)
        self.assertTrue(ok_pass)
        self.assertFalse(ok_fail)
        self.assertIn("95.0 > 80.0", reason)

        ib = TargetSpec(
            direction="in_band",
            authorized_envelope=TargetEnvelope(min=10, max=20, raw="10~20"),
            active_threshold=15,
            measurement=TargetMeasurement(probe_check_id=NUMERIC_PROBE_FRAME_RATE_ID),
        )
        ib_ok, ib_reason = evaluate_target_threshold(ib, 15.0)
        self.assertFalse(ib_ok)
        self.assertEqual(ib_reason, "in_band_not_supported_in_v1")

    def test_seam_asset_index_binding_pass_and_failures(self):
        bundle = _make_bundle(include_art=True)
        session = _make_session(bundle)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            art_dir = root / "game" / "assets" / "art"
            art_dir.mkdir(parents=True)
            (art_dir / "door.svg").write_text("<svg/>", encoding="utf-8")
            (art_dir / "index.json").write_text(
                json.dumps({"items": [{"path": "door.svg"}]}), encoding="utf-8"
            )
            rec = run_seam_asset_index_binding(root, session, bundle, seam_id="SEAM-ASSET-1")
            self.assertEqual(rec.check_id, SEAM_ASSET_INDEX_BINDING_CHECK_ID)
            self.assertEqual(rec.result, "PASS")

            # Empty asset file fails
            (art_dir / "door.svg").write_text("", encoding="utf-8")
            rec_empty = run_seam_asset_index_binding(root, session, bundle, seam_id="SEAM-ASSET-1")
            self.assertEqual(rec_empty.result, "FAIL")
            self.assertTrue(any(m["kind"] == "empty_asset_file" for m in rec_empty.evidence["missing_refs"]))

            # Traversal path blocked
            (art_dir / "door.svg").write_text("<svg/>", encoding="utf-8")
            (art_dir / "index.json").write_text(
                json.dumps({"items": [{"path": "../../../secret.txt"}]}), encoding="utf-8"
            )
            rec_trav = run_seam_asset_index_binding(root, session, bundle, seam_id="SEAM-ASSET-1")
            self.assertEqual(rec_trav.result, "FAIL")
            self.assertTrue(any(m["kind"] == "unsafe_asset_path" for m in rec_trav.evidence["missing_refs"]))

            # Unknown contract ID fails
            bad_bundle = _make_bundle(include_art=True)
            bad_bundle.art_requirements.stage_deliverables[0].linked_state_ids = ["ST_NON_EXISTENT"]
            (art_dir / "index.json").write_text(
                json.dumps({"items": [{"path": "door.svg"}]}), encoding="utf-8"
            )
            rec_unk = run_seam_asset_index_binding(root, session, bad_bundle, seam_id="SEAM-ASSET-1")
            self.assertEqual(rec_unk.result, "FAIL")
            self.assertTrue(any(m["kind"] == "unknown_contract_id" for m in rec_unk.evidence["missing_refs"]))

    def test_author_seam_scenarios_for_matrix_and_threshold_ref(self):
        bundle = _make_bundle(include_art=True)
        session = _make_session(bundle)
        plan_groups = {
            "TG-BOOTSTRAP-TECH": {"required": True, "task_ids": ["TECH-001"]},
            "TG-GDD-M01": {"required": True, "task_ids": ["SYS-001", "ART-001"]},
            "TG-GDD-M02": {"required": True, "task_ids": ["SYS-002"]},
        }
        contract = compile_acceptance_contract(
            session, bundle, plan_groups, registered_numeric_probes=get_registered_numeric_probes()
        )
        self.assertTrue(any(sc.check_id == SEAM_ASSET_INDEX_BINDING_CHECK_ID for sc in contract.seam_clauses))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            active = author_seam_scenarios_for_matrix(
                root, bundle, contract, session.state_events, is_mock_mode=True
            )
            self.assertIn("SEAM-MATRIX-01", active)
            rel_paths = active["SEAM-MATRIX-01"]
            scenarios, digests = load_seam_scenarios_from_paths(root, rel_paths, checkpoint_id="XINTEG-REPLAY-01")
            self.assertEqual(len(scenarios), 1)
            self.assertEqual(scenarios[0].threshold_ref, "CL-SYS-002-AC1.active_threshold")
            self.assertTrue(digests)

            promoted = compile_acceptance_contract(
                session, bundle, plan_groups,
                registered_numeric_probes=get_registered_numeric_probes(),
                active_seam_scenarios=active,
            )
            resolved = resolve_threshold_ref(promoted, scenarios[0].threshold_ref or "")
            self.assertIsNotNone(resolved)
            assert resolved is not None
            self.assertEqual(resolved[1], 80.0)

    def test_delta_rfc_v2_capability_constraints(self):
        rfc = DeltaRfcInput(
            schema_version="change_request/v2",
            request_id="CR-20261221-01",
            project_id="demo-a1",
            base_spec_version="v1.0.0",
            trigger_source="verification_escalation",
            impacted_req_ids=["SYS-002"],
            problem_statement="并发压低失败",
            requested_delta="改为离散三档",
            proven_capabilities=[
                {"req_id": "SYS-001", "verified_scope": "seam_verified", "summary": "门开关稳过"}
            ],
            capability_boundary={"what_works_reliably": ["离散触发稳定"], "what_fails_reliably": ["连续时长并发"]},
        )
        summary = summarize_rfc_capability_constraints(rfc)
        self.assertEqual(summary["proven_by_scope"]["seam_verified"], ["SYS-001"])

        sys_item = SimpleNamespace(
            req_id="SYS-002",
            business_rules=[],
            acceptance_criteria=["[SYS-002-AC1][HARD] 计时"],
        )
        fake_session = SimpleNamespace(
            step3=SimpleNamespace(
                system_fills={"M02": SimpleNamespace(system_deliverable=sys_item, common_deliverables=[])},
                world_fills={},
            )
        )
        reasons = apply_tier_a_local_delta(fake_session, rfc)
        self.assertIn("SYS-002", reasons)
        self.assertTrue(any("CAPABILITY_BOUNDARY" in r for r in sys_item.business_rules))

    def test_delta_reconciler_blocks_solo_only_reuse(self):
        old_bundle = _make_bundle(include_art=True)
        diff = DiffSummary(
            schema_version="diff_summary/v1",
            project_id="demo-a1",
            from_version="v1.0.0",
            to_version="v1.1.0",
            change_request_id="CR-1",
            delta_tier="TIER_A_LOCAL_TUNING",
            global_constraints_changed=False,
            changes=DiffChanges(
                added_ids=[],
                modified_ids=[DiffModifiedItem(req_id="SYS-001", discipline="system", reason="微调")],
                deprecated_ids=[],
                unchanged_ids=["SYS-002", "ART-001"],
            ),
        )
        new_bundle = _make_bundle(spec_version="v1.1.0", include_art=True, diff_summary=diff)
        session = _make_session(old_bundle)
        session.project_state = ProjectState.RUNNING
        # Match baseline hashes so only SYS-001 (modified) and SYS-002 (solo_only) go dirty.
        session.global_constraints_hashes = dict(new_bundle.global_constraints_hashes)
        session.state_events = None  # let reconciler build fresh from old/new symmetrically

        class _FakeWorkspaceMgr:
            def cleanup_all_verify_worktrees(self, _pid):
                pass
            def write_contracts_to_main(self, _s):
                pass
            def regenerate_shared_generated_files(self, _s):
                pass

        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            report, _ = reconcile_delta_upgrade(
                session,
                old_bundle,
                new_bundle,
                config={},
                store=store,
                workspace_mgr=_FakeWorkspaceMgr(),
                aux_warnings=[],
                verified_scopes={
                    "TECH-001": "seam_verified",
                    "SYS-001": "seam_verified",
                    "SYS-002": "solo_only",
                    "ART-001": "solo_and_merged",
                },
            )
            self.assertIn("SYS-001", report.dirty_ids)
            self.assertIn("QA-FINAL", report.dirty_ids)
            self.assertIn("SYS-002", report.dirty_ids)
            self.assertNotIn("SYS-002", report.reused_ids)
            self.assertIn("TECH-001", report.reused_ids)
            self.assertIn("ART-001", report.reused_ids)


if __name__ == "__main__":
    unittest.main()

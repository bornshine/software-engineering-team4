"""Regression tests for the 2026-12-23 objective orchestrator bug audit (HEAD d426279)."""

from __future__ import annotations

import io
import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from orchestrator.acceptance_governor import (
    decide_ccr,
    normalize_envelope_policy,
    revoke_adjustment,
    submit_ccr,
)
from orchestrator.acceptance_migration import diff_v2_vs_v3_clauses
from orchestrator.architect_registry import ArchitectModelRegistry, CompositeOrchestratorRegistry
from orchestrator.architecture_backfill import build_backfill_architecture
from orchestrator.architecture_planner import normalize_arch_config, plan_architecture, validate_and_normalize
from orchestrator.cpm import _compute_resource_waits
from orchestrator.dag_builder import refresh_task_writable_paths
from orchestrator.delta_reconciler import reconcile_delta_upgrade
from orchestrator.descoping import plan_descoping
from orchestrator.e1_planner import build_e1_plan
from orchestrator.e8_receiver import receive_e8_package
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import HttpExecutionChannel, SpoolExecutionChannel
from orchestrator.fault_localizer import diagnose_failure
from orchestrator.job_runner import OrchestrationJobRunner
from orchestrator.pilot_profile import validate_pilot_profile
from orchestrator.server import OrchestratorRequestHandler
from orchestrator.state_store import StateStore
from orchestrator.topology import _build_architecture_view, _build_descoping_projection, build_project_topology
from orchestrator.verifier.qa_client import QA_HARD_MAX_ATTEMPTS, QA_MAX_TIMEOUT_SEC, QaModelRegistry
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import IntegrationError
from se_contracts.release_plan import RUNTIME_TASK_ID, runtime_scope_for
from se_contracts.schemas import (
    ApprovalSignature,
    ArtRequirements,
    AudioRequirements,
    CanonRegistry,
    DecisionKind,
    DiffChanges,
    DiffSummary,
    EventContractItem,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
    OrchestratorError,
    ProjectState,
    SessionState,
    SkipInfo,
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
from se_contracts.seam_governance import (
    AcceptanceContractV1,
    CriteriaChangeRequest,
    TargetEnvelope,
    TargetSpec,
    TaskAcceptanceClause,
)


def _mini_bundle(project_id: str = "audit-fix", spec_version: str = "v1.0.0", *, extra_sys: bool = False) -> HandoffBundle:
    sys_items = [
        SystemDeliverable(
            req_id="SYS-001",
            tree_path="SYSTEMS/SYS-001",
            linked_gdd_ref="GDD-M01",
            title="门禁系统",
            priority="P1",
            acceptance_criteria=["[SYS-001-AC1][TARGET range=80ms~150ms target<=100ms] 响应延迟"],
            exposed_state_ids=[StateDef(id="ST_DOOR", value_type="int", meaning="door")],
            emitted_event_ids=[EventDef(id="EVT_DOOR", meaning="door")],
        )
    ]
    modules = [GddModule(gdd_id="GDD-M01", title="模块一", pillar_origin="system", anchor_heading="## 1")]
    if extra_sys:
        modules.append(GddModule(gdd_id="GDD-M02", title="模块二", pillar_origin="system", anchor_heading="## 2"))
        sys_items.append(
            SystemDeliverable(
                req_id="SYS-002",
                tree_path="SYSTEMS/SYS-002",
                linked_gdd_ref="GDD-M02",
                title="结算系统",
                priority="P1",
                acceptance_criteria=["[SYS-002-AC1][HARD] 触发 EVT_END"],
                exposed_state_ids=[StateDef(id="ST_END", value_type="int", meaning="end")],
                emitted_event_ids=[EventDef(id="EVT_END", meaning="end")],
            )
        )
    return HandoffBundle(
        source_dir="fixtures/audit",
        manifest=Manifest(
            contract_version="layer1-handoff/v1.2",
            project_id=project_id,
            spec_version=spec_version,
            canonical_sha256="a" * 64,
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
        master_gdd_markdown="# Audit Fixture",
        gdd_index=GddIndex(schema_version="gdd_index/v1", source_document="gdd/master_gdd.md", modules=modules),
        system_requirements=SystemRequirements(
            schema_version="system_requirements/v1.1",
            discipline="system",
            milestone_scope="vertical_slice",
            global_constraints={},
            stage_deliverables=sys_items,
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
        canon_registry=CanonRegistry(schema_version="canon/v1", project_id=project_id, entries=[]),
        adr_records=[],
    )


def _mini_contract(project_id: str = "audit-fix", spec_version: str = "v1.0.0") -> AcceptanceContractV1:
    return AcceptanceContractV1(
        project_id=project_id,
        spec_version=spec_version,
        handoff_sha256="a" * 64,
        contract_revision=1,
        task_clauses=[
            TaskAcceptanceClause(
                clause_id="TC-SYS-001-AC1",
                task_id="SYS-001",
                source_req_id="SYS-001",
                source_ac_id="SYS-001-AC1",
                source_text="[SYS-001-AC1][TARGET range=80ms~150ms target<=100ms] 响应延迟",
                observable_statement="响应延迟 <= 100ms",
                strength="TARGET",
                check_type="deterministic_script",
                registered_check_id="AUD.DUCKING.LATENCY_MS",
                target_spec=TargetSpec(
                    direction="upper_bound",
                    initial_target=100.0,
                    active_threshold=100.0,
                    unit="ms",
                    auto_adjustable=True,
                    authorized_envelope=TargetEnvelope(min=80.0, max=150.0, raw="80ms~150ms"),
                ),
            ),
            TaskAcceptanceClause(
                clause_id="TC-SYS-001-AC2",
                task_id="SYS-001",
                source_req_id="SYS-001",
                source_ac_id="SYS-001-AC2",
                source_text="[SYS-001-AC2][HARD] 触发 EVT_DOOR",
                observable_statement="触发 EVT_DOOR",
                strength="HARD",
                check_type="deterministic_script",
            ),
        ],
    )


def _mini_session(project_id: str = "audit-fix", spec_version: str = "v1.0.0") -> SessionState:
    return SessionState(
        project_id=project_id,
        spec_version=spec_version,
        canonical_sha256="a" * 64,
        scope_tier="vertical_slice",
        handoff_dir="fixtures/audit",
        project_state=ProjectState.RUNNING,
        tech_profile=TechProfile(engine_plugin_id="html5-web", engine_selection_source="explicit"),
        state_events=StateEventsContract(
            source_sha256="b" * 64,
            states=[StateContractItem(id="ST_DOOR", value_type="int", meaning="door", owner_req="SYS-001")],
            events=[EventContractItem(id="EVT_DOOR", meaning="door", owner_req="SYS-001")],
            inputs=[],
        ),
        tasks={
            "TECH-001": TaskRecord(
                task_id="TECH-001", title="tech", kind=TaskKind.TECH, dev_stage="DEV_STAGE_1",
                role="ROLE_ENGINEER", priority="P0", state=TaskStatus.SUCCEEDED,
                writable_paths=["game/"], estimate_hours=2.0,
            ),
            "SYS-001": TaskRecord(
                task_id="SYS-001", title="sys1", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
                role="ROLE_ENGINEER", req_id="SYS-001", gdd_ref="GDD-M01", priority="P1",
                state=TaskStatus.SUCCEEDED, depends_on=["TECH-001"],
                writable_paths=["game/src/systems/sys-001/"], estimate_hours=4.0,
            ),
            RUNTIME_TASK_ID: TaskRecord(
                task_id=RUNTIME_TASK_ID, title="runtime", kind=TaskKind.SYS, dev_stage="DEV_STAGE_3",
                role="ROLE_ENGINEER", priority="P0", state=TaskStatus.SUCCEEDED,
                depends_on=["SYS-001"], writable_paths=list(runtime_scope_for("html5-web")),
                estimate_hours=2.0,
            ),
            "QA-FINAL": TaskRecord(
                task_id="QA-FINAL", title="qa", kind=TaskKind.QA_FINAL, dev_stage="DEV_STAGE_4",
                role="ROLE_QA_INTEG", priority="P0", state=TaskStatus.PENDING,
                depends_on=[RUNTIME_TASK_ID], writable_paths=[], estimate_hours=1.0,
            ),
        },
    )


class TestGovernorAndMigrationFixes(unittest.TestCase):
    def test_decide_ccr_blocks_envelope_bypass_terminal_reuse_and_tracks_concurrent_locks(self):
        policy = {
            "enabled": True,
            "shadow_mode": False,
            "max_target_step_ratio": 0.0,
            "max_auto_adjustments_per_scope": 2,
            "max_project_auto_adjustments": 4,
        }
        norm = normalize_envelope_policy(policy)
        self.assertEqual(norm["max_target_step_ratio"], 0.0)

        live_policy = {**policy, "max_target_step_ratio": 0.5}
        contract = _mini_contract()
        state: dict = {"seam_acceptance_contract": contract.model_dump(mode="json")}

        ccr1 = CriteriaChangeRequest(
            ccr_id="CCR-001", project_id="audit-fix", spec_version="v1.0.0",
            scope_id="SYS-001", clause_id="TC-SYS-001-AC1",
            change_type="IN_ENVELOPE_TARGET", proposed_threshold=120.0, reason="latency",
        )
        ccr2 = CriteriaChangeRequest(
            ccr_id="CCR-002", project_id="audit-fix", spec_version="v1.0.0",
            scope_id="SYS-001", clause_id="TC-SYS-001-AC1",
            change_type="CLARIFY", reason="clarify wording",
        )
        submit_ccr(state, contract, ccr1, raw_policy=live_policy)
        submit_ccr(state, contract, ccr2, raw_policy=live_policy)
        self.assertEqual(state["ccr_governance"]["locked_scopes"].get("SYS-001"), "CCR-002")

        # Attempting to inject out-of-envelope threshold=999.0 under auto policy must fail closed.
        _, dec_bypass, adj_bypass = decide_ccr(
            state, contract, "CCR-001", approve=True, new_threshold=999.0,
            use_auto_policy=True, raw_policy=live_policy, b3_exit_gate_passed=True,
        )
        self.assertEqual(dec_bypass.outcome, "REQUIRES_HUMAN")
        self.assertIsNone(adj_bypass)

        # Approving CCR-002 keeps SYS-001 locked because CCR-001 is still pending.
        updated, dec2, _ = decide_ccr(
            state, contract, "CCR-002", approve=True, actor="human_director", raw_policy=live_policy
        )
        self.assertEqual(dec2.outcome, "HUMAN_APPROVED")
        self.assertEqual(state["ccr_governance"]["locked_scopes"].get("SYS-001"), "CCR-001")
        # Both persistence keys stay synchronized.
        self.assertEqual(state["seam_acceptance_contract"]["contract_revision"], updated.contract_revision)
        self.assertEqual(state["acceptance_contract"]["contract_revision"], updated.contract_revision)

        # Re-deciding terminal CCR-002 raises ValueError.
        with self.assertRaises(ValueError):
            decide_ccr(state, updated, "CCR-002", approve=False, actor="human_director")

        # Approving CCR-001 clears the lock.
        updated2, _, adj1 = decide_ccr(
            state, updated, "CCR-001", approve=True, actor="human_director",
            new_threshold=120.0, raw_policy=live_policy,
        )
        self.assertNotIn("SYS-001", state["ccr_governance"]["locked_scopes"])
        assert adj1 is not None
        revoked, _ = revoke_adjustment(state, updated2, adj1.change_id, actor="human_director")
        self.assertEqual(state["seam_acceptance_contract"]["contract_revision"], revoked.contract_revision)
        self.assertEqual(state["acceptance_contract"]["contract_revision"], revoked.contract_revision)

    def test_equivalent_measurement_auto_approval_increments_clause_adjustment_count(self):
        policy = {"enabled": True, "shadow_mode": False, "max_auto_adjustments_per_scope": 2, "max_project_auto_adjustments": 4}
        contract = _mini_contract()
        state: dict = {}
        ccr = CriteriaChangeRequest(
            ccr_id="CCR-EQ", project_id="audit-fix", spec_version="v1.0.0",
            scope_id="SYS-001", clause_id="TC-SYS-001-AC1",
            change_type="EQUIVALENT_MEASUREMENT", alias_id="ALIAS_OK", reason="equiv",
        )
        alias_table = {
            "ALIAS_OK": {
                "human_approved": True,
                "version": "1",
                "preserves_coverage": True,
                "approved_by": "owner",
                "clause_id": "TC-SYS-001-AC1",
            }
        }
        submit_ccr(state, contract, ccr, raw_policy=policy, approved_alias_table=alias_table)
        updated, dec, _ = decide_ccr(
            state, contract, "CCR-EQ", approve=True, use_auto_policy=True,
            raw_policy=policy, b3_exit_gate_passed=True, approved_alias_table=alias_table,
        )
        self.assertEqual(dec.outcome, "AUTO_APPROVED")
        tc = next(c for c in updated.task_clauses if c.clause_id == "TC-SYS-001-AC1")
        self.assertEqual(tc.adjustment_count, 1)

    def test_diff_v2_vs_v3_recognizes_real_v2_criteria_sha256_summary(self):
        contract = _mini_contract()
        old_basis = {
            "schema_version": "acceptance-basis/v2",
            "task_acceptance": {
                "source": "handoff_bundle",
                "tasks": [
                    {
                        "task_id": "SYS-001",
                        "ac_ids": ["SYS-001-AC1", "SYS-001-AC2"],
                        "criteria_sha256": stable_json_sha256([tc.source_text for tc in contract.task_clauses]),
                    }
                ],
                "sha256": "0" * 64,
            },
        }
        diff = diff_v2_vs_v3_clauses(old_basis, contract)
        self.assertEqual(diff["inheritable_tasks"], ["SYS-001"])
        self.assertEqual(diff["dirty_tasks"], [])


class TestFaultLocalizerAndDeltaFixes(unittest.TestCase):
    def test_fault_localizer_uses_owner_req_longest_prefix_and_unattributed_guard(self):
        session = _mini_session()
        # bundle=None exercises session.state_events owner_req lookup
        diag_sym = diagnose_failure(
            scope_id="XINTEG-1",
            session=session,
            bundle=None,
            seam_receipt={
                "check_records": [
                    {"check_id": "SEAM.CONTRACT.SYMBOL_CLOSURE", "result": "FAIL",
                     "evidence": {"unknown_ids": [{"identifier": "ST_DOOR"}]}},
                ]
            },
        )
        self.assertEqual(diag_sym["attribution_confidence"], "HIGH")
        self.assertEqual(diag_sym["suspect_tasks"], ["SYS-001"])

        # Longest prefix beats TECH-001's "game/"
        diag_path = diagnose_failure(
            scope_id="XINTEG-2",
            session=session,
            bundle=None,
            seam_receipt={
                "check_records": [
                    {"check_id": "SEAM.CONTRACT.SYMBOL_CLOSURE", "result": "FAIL",
                     "evidence": {"unknown_ids": [{"path": "game/src/systems/sys-001/door.js"}]}},
                ]
            },
        )
        self.assertEqual(diag_path["attribution_confidence"], "HIGH")
        self.assertEqual(diag_path["suspect_tasks"], ["SYS-001"])

        # Mixed attributed + unattributed check records must NOT claim HIGH
        diag_mixed = diagnose_failure(
            scope_id="XINTEG-3",
            session=session,
            bundle=None,
            seam_receipt={
                "check_records": [
                    {"check_id": "SEAM.CONTRACT.SYMBOL_CLOSURE", "result": "FAIL",
                     "evidence": {"unknown_ids": [{"identifier": "ST_DOOR"}]}},
                    {"check_id": "SEAM.BUILD_AND_ENTRY_STATIC", "result": "FAIL",
                     "evidence": {"entry_errors": ["missing data-testid"]}},
                ]
            },
        )
        self.assertNotEqual(diag_mixed["attribution_confidence"], "HIGH")
        self.assertEqual(diag_mixed["attribution_confidence"], "MEDIUM")

    def test_delta_reconciler_validates_engine_before_draining_and_propagates_solo_only_and_deprecated(self):
        with TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state")
            ws = MagicMock()
            session = _mini_session()
            session.tech_profile = TechProfile(engine_plugin_id="", engine_selection_source="none")
            old_bundle = _mini_bundle(spec_version="v1.0.0")
            new_bundle = _mini_bundle(spec_version="v1.1.0")
            new_bundle.diff_summary = DiffSummary(
                schema_version="diff_summary/v1", project_id="audit-fix", delta_tier="TIER_A_LOCAL_TUNING",
                from_version="v1.0.0", to_version="v1.1.0",
                changes=DiffChanges(unchanged_ids=["SYS-001"]),
            )
            with self.assertRaises(OrchestratorError) as ctx:
                reconcile_delta_upgrade(
                    session, old_bundle, new_bundle,
                    config={}, store=store, workspace_mgr=ws, aux_warnings=[],
                )
            self.assertEqual(ctx.exception.code, "ERR_ENGINE_PLUGIN_MISSING")
            self.assertEqual(session.project_state, ProjectState.RUNNING)
            ws.cleanup_all_verify_worktrees.assert_not_called()

            # solo_only propagates dirty downstream to INTEG-RUNTIME and QA-FINAL
            session2 = _mini_session()
            ws.archive_deprecated_task.return_value = ("archive/old", None)
            new_bundle2 = _mini_bundle(spec_version="v1.1.0")
            new_bundle2.diff_summary = DiffSummary(
                schema_version="diff_summary/v1", project_id="audit-fix", delta_tier="TIER_A_LOCAL_TUNING",
                from_version="v1.0.0", to_version="v1.1.0",
                changes=DiffChanges(unchanged_ids=["SYS-001"]),
            )
            report2, _canceled2 = reconcile_delta_upgrade(
                session2, old_bundle, new_bundle2,
                config={}, store=store, workspace_mgr=ws, aux_warnings=[],
                verified_scopes={"SYS-001": "solo_only", RUNTIME_TASK_ID: "merged"},
            )
            self.assertIn("SYS-001", report2.dirty_ids)
            self.assertIn(RUNTIME_TASK_ID, report2.dirty_ids)
            self.assertIn("QA-FINAL", report2.dirty_ids)
            self.assertTrue(any("DELTA_REUSE_BLOCKED" in w for w in report2.warnings))

            # deprecated_ids dirties INTEG-RUNTIME
            session3 = _mini_session()
            new_bundle3 = _mini_bundle(spec_version="v1.1.0")
            new_bundle3.diff_summary = DiffSummary(
                schema_version="diff_summary/v1", project_id="audit-fix", delta_tier="TIER_A_LOCAL_TUNING",
                from_version="v1.0.0", to_version="v1.1.0",
                changes=DiffChanges(deprecated_ids=["SYS-OLD"]),
            )
            report3, _ = reconcile_delta_upgrade(
                session3, old_bundle, new_bundle3,
                config={}, store=store, workspace_mgr=ws, aux_warnings=[],
            )
            self.assertIn(RUNTIME_TASK_ID, report3.dirty_ids)


class TestQaAndArchitectRegistryFixes(unittest.TestCase):
    def test_qa_registry_preserves_cli_clamps_disk_bounds_max_tokens_and_mode_error(self):
        with TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            cfg = {"qa_verifier": {"mode": "cli", "provider": "codex-cli", "model": "gpt-5", "max_tokens": 999999}}
            reg = QaModelRegistry(cfg, state_root=state_root, force_mock=False)
            spec = reg.get_qa_spec()
            self.assertEqual(spec["mode"], "cli")
            self.assertEqual(spec["max_tokens"], 32768)

            # Disk tampering outside bounds is clamped
            settings_file = state_root / "_qa_settings.json"
            settings_file.write_text(json.dumps({
                "mode": "cli", "force_mock": False, "pool_mode": "live",
                "timeout_sec": 9999, "max_attempts": 99, "max_tokens": 50000,
            }), encoding="utf-8")
            spec2 = reg.get_qa_spec()
            self.assertEqual(spec2["mode"], "cli")
            self.assertEqual(spec2["timeout_sec"], QA_MAX_TIMEOUT_SEC)
            self.assertEqual(spec2["max_attempts"], QA_HARD_MAX_ATTEMPTS)
            self.assertEqual(spec2["max_tokens"], 32768)

            # Conflicting disk mode returns mode_error instead of crashing
            settings_file.write_text(json.dumps({
                "force_mock": True, "pool_mode": "live",
            }), encoding="utf-8")
            snap = reg.get_settings_snapshot()
            self.assertIn("mode_error", snap)

    def test_architect_registry_and_composite_fixes(self):
        with TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            (state_root / "_architect_settings.json").write_text(json.dumps({
                "adapter": "api", "mode": "api", "force_mock": True, "model": "old-model",
            }), encoding="utf-8")
            arch = ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "model": "old-model"}},
                state_root=state_root,
                force_mock=False,
            )
            self.assertTrue(arch.force_mock)
            self.assertEqual(arch._spec["mode"], "mock")
            self.assertEqual(arch.get_planner_config()["mode"], "mock")

            # test_connection unwraps nested {"architect": {...}} and honors mode="cli"
            live_arch = ArchitectModelRegistry(
                {"dag_architect": {"enabled": True, "mode": "api", "model": "old-model"}},
                state_root=state_root / "live",
                force_mock=False,
            )
            with patch("orchestrator.architect_registry.CliLlmClient") as mock_cli:
                mock_cli.return_value.invoke.return_value = SimpleNamespace(
                    ok=True, provider="codex-cli", model="gpt-cli", runtime_sec=0.1, error_message=""
                )
                out = live_arch.test_connection({"architect": {"mode": "cli", "model": "gpt-cli"}})
                self.assertTrue(out["ok"])
                self.assertEqual(out["mode"], "cli")
                self.assertEqual(mock_cli.call_args.kwargs["model"], "gpt-cli")

            # CompositeOrchestratorRegistry.force_mock matches snapshot & routes nested roles.ROLE_DAG_ARCHITECT
            qa = QaModelRegistry({"qa_verifier": {"mode": "api"}}, state_root=state_root / "qa", force_mock=False)
            comp = CompositeOrchestratorRegistry(qa, arch)
            self.assertEqual(comp.force_mock, comp.get_settings_snapshot()["force_mock"])
            self.assertTrue(comp.force_mock)
            comp_live = CompositeOrchestratorRegistry(qa, live_arch)
            with patch("orchestrator.architect_registry.CliLlmClient") as mock_cli2:
                mock_cli2.return_value.invoke.return_value = SimpleNamespace(
                    ok=True, provider="codex-cli", model="m-cli", runtime_sec=0.1, error_message=""
                )
                out2 = comp_live.test_connection({
                    "roles": {"ROLE_DAG_ARCHITECT": {"adapter": "", "mode": "cli", "model": "m-cli"}}
                })
                self.assertTrue(out2["ok"])
                self.assertEqual(out2["mode"], "cli")
                self.assertEqual(mock_cli2.call_args.kwargs["model"], "m-cli")


class TestArchitectureDagCpmDescopingPilotFixes(unittest.TestCase):
    def test_architecture_planner_link_dedup_cli_enabled_api_key_and_dup_xinteg(self):
        bundle = _mini_bundle(extra_sys=True)
        tasks = {
            "SYS-001": TaskRecord(task_id="SYS-001", title="s1", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
                                  role="ROLE_ENGINEER", req_id="SYS-001", gdd_ref="GDD-M01", priority="P1"),
            "SYS-002": TaskRecord(task_id="SYS-002", title="s2", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
                                  role="ROLE_ENGINEER", req_id="SYS-002", gdd_ref="GDD-M02", priority="P1",
                                  depends_on=["SYS-001"]),
            "SYS-003": TaskRecord(task_id="SYS-003", title="s3", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
                                  role="ROLE_ENGINEER", req_id="SYS-001", gdd_ref="GDD-M01", priority="P1"),
        }
        # Previously hung forever when L-003 and L-004 already occupied by prior links.
        raw_plan = {
            "modules": [
                {"module_id": "M01", "title": "m1", "gdd_ref": "GDD-M01", "task_ids": ["SYS-001"]},
                {"module_id": "M02", "title": "m2", "gdd_ref": "GDD-M02", "task_ids": ["SYS-002"]},
                {"module_id": "M03", "title": "m3", "gdd_ref": "GDD-M01", "task_ids": ["SYS-003"]},
            ],
            "tasks": [
                {"task_id": "SYS-001", "module_id": "M01", "substeps": ["s1", "s1b"]},
                {"task_id": "SYS-002", "module_id": "M02", "substeps": ["s2", "s2b"]},
                {"task_id": "SYS-003", "module_id": "M03", "substeps": ["s3", "s3b"]},
            ],
            "cross_links": [
                {"link_id": "L-003", "from_task": "SYS-001", "to_task": "SYS-002", "kind": "state"},
                {"link_id": "L-004", "from_task": "SYS-002", "to_task": "SYS-003", "kind": "event"},
                {"link_id": "L-003", "from_task": "SYS-001", "to_task": "SYS-003", "kind": "state"},
            ],
            "xintegr": [
                {"node_id": "XINTEG-M01-M02", "title": "wrong name", "trigger_task_ids": ["SYS-001", "SYS-003"]},
            ],
        }
        norm_plan, errors, _ = validate_and_normalize(raw_plan, bundle, tasks)
        self.assertEqual(errors, [])
        lids = [l["link_id"] for l in norm_plan["cross_links"]]
        self.assertEqual(len(lids), len(set(lids)))
        xids = [x["node_id"] for x in norm_plan["xintegr"]]
        self.assertEqual(len(xids), len(set(xids)))

        # mode="cli" enabled preserved
        cfg_cli = normalize_arch_config({"dag_architect": {"enabled": True, "mode": "cli", "api_key": "k-direct"}})
        self.assertTrue(cfg_cli["enabled"])
        self.assertEqual(cfg_cli["api_key"], "k-direct")

        # enabled=False skips client even when mode="api"
        fake_client = MagicMock()
        res_off = plan_architecture(
            bundle, tasks, config={"dag_architect": {"enabled": False, "mode": "api"}}, client=fake_client
        )
        fake_client.call_json.assert_not_called()
        self.assertEqual(res_off.meta["fallback_reason"], "llm_disabled")

        # mode="cli" with client=None builds CliArchitectClient instead of failing on MAGPIE_API_KEY
        with patch("orchestrator.architect_registry.CliArchitectClient") as mock_cli_arch:
            mock_cli_arch.return_value.call_json.side_effect = RuntimeError("cli invoked")
            res_cli = plan_architecture(
                bundle, tasks, config={"dag_architect": {"enabled": True, "mode": "cli", "model": "m-cli"}}, client=None
            )
            mock_cli_arch.assert_called_once()
            self.assertNotIn("MAGPIE_API_KEY", str(res_cli.meta.get("fallback_reason") or ""))

    def test_backfill_skips_xintegr_and_dag_builder_preserves_runtime_scope(self):
        bundle = _mini_bundle()
        session = _mini_session()
        session.tasks["XINTEG-M01-M02"] = TaskRecord(
            task_id="XINTEG-M01-M02", title="x", kind=TaskKind.INTEG, dev_stage="DEV_STAGE_3",
            role="ROLE_ENGINEER", priority="P0", depends_on=["SYS-001"],
        )
        bf = build_backfill_architecture(session, bundle)
        plan_tids = {t["task_id"] for t in bf.plan["tasks"]}
        self.assertNotIn("XINTEG-M01-M02", plan_tids)

        refresh_task_writable_paths(session.tasks, "godot4-2d")
        self.assertEqual(session.tasks[RUNTIME_TASK_ID].writable_paths, list(runtime_scope_for("godot4-2d")))

    def test_pilot_profile_fixed_point_closure_and_non_list_xintegr_ids(self):
        plan = {
            "modules": [
                {"module_id": "M01", "title": "m1", "task_ids": ["T1", "T2"]},
                {"module_id": "M02", "title": "m2", "task_ids": ["T3", "T4"]},
                {"module_id": "M03", "title": "m3", "task_ids": ["T5"]},
            ],
            "tasks": [
                {"task_id": "T1", "module_id": "M01", "depends_on": []},
                {"task_id": "T2", "module_id": "M01", "depends_on": ["T3"]},
                {"task_id": "T3", "module_id": "M02", "depends_on": []},
                {"task_id": "T4", "module_id": "M02", "depends_on": ["T5"]},
                {"task_id": "T5", "module_id": "M03", "depends_on": []},
            ],
            "xintegr": [],
        }
        profile, errs, _ = validate_pilot_profile(
            {
                "modules": ["M01"],
                "deliverables": [{"id": "D1", "module_id": "M01", "title": "d1", "task_ids": ["T1"], "xintegr_ids": "XINTEG-M01-M02"}],
            },
            plan,
        )
        self.assertTrue(any("E_PILOT_DELIVERABLE_XINTEG" in e for e in errs))
        # Fixed-point closure expanded all the way to M03 without closure errors
        self.assertFalse(any("E_PILOT_CLOSURE" in e for e in errs))
        self.assertFalse(any("E_PILOT_MODULE_COVERAGE" in e for e in errs))

    def test_cpm_zero_duration_topo_order_and_descoping_human_and_rollback(self):
        t0 = TaskRecord(task_id="SYS-000", title="0", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
                        role="ROLE_ENGINEER", priority="P1", estimate_hours=10.0, es=0.0, ef=10.0)
        t2 = TaskRecord(task_id="SYS-002", title="2", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
                        role="ROLE_ENGINEER", priority="P1", estimate_hours=0.0, es=10.0, ef=10.0, depends_on=["SYS-000"])
        t1 = TaskRecord(task_id="SYS-001", title="1", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
                        role="ROLE_ART_2D", priority="P1", estimate_hours=4.0, es=10.0, ef=14.0, depends_on=["SYS-002"])
        art = TaskRecord(task_id="ART-000", title="a", kind=TaskKind.ART, dev_stage="DEV_STAGE_2",
                         role="ROLE_ART_2D", priority="P1", estimate_hours=8.0, es=0.0, ef=8.0)
        _compute_resource_waits([t0, t2, t1, art], {t.task_id: t for t in (t0, t2, t1, art)}, {"ROLE_ENGINEER": 1, "ROLE_ART_2D": 1})
        self.assertEqual(t1.resource_wait_hours, 0.0)

        # Parallel P0 (10h, immovable) + P2 (10h, auto eligible): zero-CP-gain step must roll back.
        bundle = _mini_bundle(extra_sys=True)
        bundle.system_requirements.stage_deliverables[0].priority = "P0"
        bundle.system_requirements.stage_deliverables[1].priority = "P2"
        session = _mini_session()
        session.tasks["SYS-001"].priority = "P0"
        session.tasks["SYS-001"].estimate_hours = 10.0
        session.tasks["SYS-001"].state = TaskStatus.READY
        session.tasks["SYS-002"] = TaskRecord(
            task_id="SYS-002", title="s2", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
            role="ROLE_ENGINEER", req_id="SYS-002", gdd_ref="GDD-M02", priority="P2",
            state=TaskStatus.READY, depends_on=["TECH-001"], estimate_hours=10.0,
        )
        session.tasks[RUNTIME_TASK_ID].depends_on = ["SYS-001", "SYS-002"]
        session.tasks[RUNTIME_TASK_ID].state = TaskStatus.PENDING
        policy = {"enabled": True, "auto_max_per_run": 5, "total_step_cap": 10}
        state_out, outcome = plan_descoping(
            session,
            {"modules": [], "tasks": []},
            {"available_hours": 8.0, "estimated_remaining_hours": 12.0},
            config={"descoping": policy},
            state=None,
        )
        self.assertNotEqual(outcome.get("status"), "invalid_report")
        self.assertEqual(outcome.get("applied", []), [])
        self.assertEqual(state_out.get("tiers", {}), {})


class TestTopologyFixes(unittest.TestCase):
    def test_topology_superseded_partial_pilot_sibling_skip_and_seam_overview(self):
        tiers, _, meta = _build_descoping_projection({
            "tiers": {"T1": {"tier": "Q2"}},
            "proposals": [
                {"proposal_id": "P1", "status": "superseded", "changes": []},
                {
                    "proposal_id": "P2",
                    "status": "approved",
                    "decision": {"approved_task_ids": ["T1"], "rejected_task_ids": ["T2"]},
                    "changes": [
                        {"task_id": "T1", "from_tier": "Q3", "to_tier": "Q2"},
                        {"task_id": "T2", "from_tier": "Q3", "to_tier": "Q1"},
                    ],
                },
            ],
        })
        self.assertEqual(meta["pending_count"], 0)
        self.assertIn("T1", tiers)
        self.assertNotIn("T2", tiers)

        # Sibling modules sharing gdd_ref must not contaminate each other, and integration=None must not crash.
        session = _mini_session()
        session.tasks["SYS-001"].skip = SkipInfo(waiver=True, reason="old")
        session.tasks["SYS-001"].state = TaskStatus.READY  # reopened!
        session.tasks["SYS-001"].decision_kind = DecisionKind.RETRY_EXHAUSTED
        session.tasks["SYS-002"] = TaskRecord(
            task_id="SYS-002", title="s2", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
            role="ROLE_ENGINEER", req_id="SYS-002", gdd_ref="GDD-M01", priority="P1",
            state=TaskStatus.PENDING,
        )
        arch = {
            "modules": [
                {"module_id": "M01", "title": "m1", "gdd_ref": "GDD-M01", "task_ids": ["SYS-001"]},
                {"module_id": "M02", "title": "m2", "gdd_ref": "GDD-M01", "task_ids": ["SYS-002"]},
            ],
            "xintegr": [{"node_id": "XINTEG-M01-M02", "title": "x", "module_ids": ["M01", "M02"], "trigger_task_ids": ["SYS-001", "SYS-002"]}],
            "pilot": {"pilot_group_ids": ["TG-M01"], "expansion_group_ids": ["TG-M02"]},
        }
        groups = [
            {"group_id": "TG-M01", "group_kind": "production", "module_id": "GDD-M01", "architecture_module_id": "M01", "status": "DISPATCHED", "task_ids": ["SYS-001"]},
            {"group_id": "TG-M02", "group_kind": "production", "module_id": "GDD-M01", "architecture_module_id": "M02", "status": "PENDING", "task_ids": ["SYS-002"]},
        ]
        tasks_snap = {tid: {"task_id": t.task_id, "state": t.state.value, "skip": {"waiver": t.skip.waiver if t.skip else None}, "decision_kind": t.decision_kind.value if t.decision_kind else None} for tid, t in session.tasks.items()}
        view = _build_architecture_view(
            arch, {},
            tasks=tasks_snap,
            group_rows=groups,
            integrations=[],
            project_id="audit-fix",
            spec_version="v1.0.0",
            pilot={"pilot_group_ids": ["TG-M01"], "expansion_group_ids": ["TG-M02"]},
            overview={"integration": None, "seam_receipts": {"XINTEG-M01-M02": {"status": "FAILED"}}, "seam_diagnoses": {"XINTEG-M01-M02": {"attribution_confidence": "LOW"}}},
        )
        m1, m2 = view["modules"]
        self.assertEqual(m1["group_ids"], ["TG-M01"])
        self.assertEqual(m2["group_ids"], ["TG-M02"])
        self.assertEqual(m2["pilot_role"], "expansion")
        self.assertFalse(m1["tasks"][0]["done"])
        self.assertEqual(view["xintegr"][0]["receipt_status"], "FAILED")
        self.assertEqual(view["xintegr"][0]["diagnosis"]["attribution_confidence"], "LOW")

        # Missing task with bundle=None must not raise KeyError('priority')
        topo = build_project_topology(
            session, None,
            {"plan": {"groups": {"TG-MISS": {"group_id": "TG-MISS", "group_kind": "production", "gdd_ref": "GDD-MISS", "task_ids": ["MISS-001"], "depends_on": []}}}, "dispatched": {}},
        )
        self.assertIn("modules", topo)


class TestServerChannelStoreRunnerPlannerFixes(unittest.TestCase):
    def test_job_runner_prevents_running_deadlock_on_error_recorder_failure(self):
        with TemporaryDirectory() as tmp:
            fake_engine = MagicMock()
            fake_engine.guard.redact_obj.side_effect = lambda x: x
            fake_engine.control.side_effect = RuntimeError("boom")
            fake_engine._record_runtime_error.side_effect = RuntimeError("store corrupt")
            runner = OrchestrationJobRunner(fake_engine, Path(tmp))
            job = runner.submit("p1", "step")
            done = runner.wait_job("p1", job["job_id"], timeout=5.0)
            self.assertEqual(done["status"], "FAILED")

    def test_state_store_reset_and_corrupt_event_line(self):
        with TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp))
            pdir = store.project_dir("p1")
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "architecture_plan.json").write_text("{}", encoding="utf-8")
            (pdir / "descoping_state.json").write_text("{}", encoding="utf-8")
            store.reset_project("p1")
            self.assertFalse((pdir / "architecture_plan.json").exists())
            self.assertFalse((pdir / "descoping_state.json").exists())

            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "events.jsonl").write_text(
                '{"seq": 1, "event_type": "OK"}\n{"seq": 2, truncated\n{"seq": 3, "event_type": "OK2"}\n',
                encoding="utf-8",
            )
            evs = store.read_events("p1")
            self.assertEqual([e["seq"] for e in evs], [1, 3])

    def test_e1_planner_detects_group_cycles_unknown_deps_and_duplicates(self):
        bundle = _mini_bundle(extra_sys=True)
        session = _mini_session()
        session.tasks["SYS-002"] = TaskRecord(
            task_id="SYS-002", title="s2", kind=TaskKind.SYS, dev_stage="DEV_STAGE_2",
            role="ROLE_ENGINEER", req_id="SYS-002", gdd_ref="GDD-M02", priority="P1",
        )
        # Mutual group cycle via template
        tpl_cycle = {
            "schema_version": "execution-template/v2",
            "groups": [
                {"group_id": "G1", "depends_on": ["G2"], "items": [{"task_id": "SYS-001"}]},
                {"group_id": "G2", "depends_on": ["G1"], "items": [{"task_id": "SYS-002"}]},
            ],
        }
        with self.assertRaises(OrchestratorError):
            build_e1_plan(session, bundle, template=tpl_cycle)

        # Duplicate task across groups
        tpl_dup = {
            "schema_version": "execution-template/v2",
            "groups": [
                {"group_id": "G1", "items": [{"task_id": "SYS-001"}]},
                {"group_id": "G2", "items": [{"task_id": "SYS-001"}]},
            ],
        }
        with self.assertRaises(OrchestratorError):
            build_e1_plan(session, bundle, template=tpl_dup)

    def test_execution_channel_spool_seq_recovery_uuid_and_http_cursor_prune_reset(self):
        with TemporaryDirectory() as tmp:
            os.environ["SE_TEST_SEND"] = "11" * 32
            os.environ["SE_TEST_RECV"] = "22" * 32
            cfg = {
                "project_id": "p1", "spec_version": "v1.0.0", "channel_id": "ch1",
                "directory": "spool", "send_key_env": "SE_TEST_SEND", "receive_key_env": "SE_TEST_RECV",
            }
            ch = SpoolExecutionChannel(cfg, Path(tmp))
            good_id = str(uuid4())
            ch.send_event("p1", "v1.0.0", "group_dispatched", {"k": 1}, event_id=good_id)
            with self.assertRaises(OrchestratorError):
                ch.send_event("p1", "v1.0.0", "group_dispatched", {"k": 1}, event_id="evt-non-uuid")
            # Corrupt .seq -> recovers max seq from messages dir
            ch._seq_file.write_text("", encoding="utf-8")
            ch2 = SpoolExecutionChannel(cfg, Path(tmp))
            self.assertEqual(ch2._seq, 1)

            http = HttpExecutionChannel("http://127.0.0.1:9999")
            key = ("p1", "v1.0.0")
            http._pending_valid[key] = {5: "e5"}
            http._poll_cursors[key] = 4
            http._max_seen_seq[key] = 5
            with patch.object(http, "_request", return_value={"messages": [], "has_more": False}):
                http.poll_incoming("p1", "v1.0.0")
            self.assertEqual(http._pending_valid[key], {})
            self.assertEqual(http._poll_cursors[key], 5)
            http.reset_cursor("p1")
            self.assertEqual(http._poll_cursors.get(key), None)

    def test_server_read_json_body_invalid_utf8_returns_400_error(self):
        handler = object.__new__(OrchestratorRequestHandler)
        handler.headers = {"Content-Length": "2"}
        handler.rfile = io.BytesIO(b"\xff\xfe")
        with self.assertRaises(OrchestratorError) as ctx:
            handler._read_json_body()
        self.assertEqual(ctx.exception.code, "ERR_SCHEMA_INVALID")

    def test_e8_receiver_rejects_unnormalized_paths(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            from orchestrator.workspace_manager import WorkspaceManager
            ws = WorkspaceManager(root / "ws", root / "state")
            session = _mini_session()
            bundle = _mini_bundle()
            ws.ensure_project_workspace(session)
            with self.assertRaises(IntegrationError) as ctx:
                receive_e8_package(
                    ws,
                    session,
                    bundle,
                    group_entry={"group_id": "TG-M01", "task_ids": ["SYS-001"], "item_policies": {"SYS-001": {"write_scope": ["game/"]}}},
                    delivery_payload={"group_id": "TG-M01", "authorization_id": "a1", "candidate_id": "c1", "package_sha256": "0" * 64, "manifest_sha256": "0" * 64, "items": [{"task_id": "SYS-001", "version": 1, "files": [{"path": "game/src/./a.js", "sha256": "0" * 64}]}]},
                    artifacts={"SYS-001": {"version": 1, "files": [{"path": "game/src/./a.js", "sha256": "0" * 64, "content_base64": "eA=="}]}},
                    qa_config={},
                    is_mock_mode=True,
                )
            self.assertEqual(ctx.exception.code, "E8_PATH_NOT_CANONICAL")

    def test_engine_prepare_seam_scenarios_control_owner_and_audit_defects(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            eng = OrchestratorEngine(
                config={"integration_owner": "execution", "test_mode": {"all_workers_mock": True}},
                base_dir=root,
                force_mock=True,
            )
            session = _mini_session()
            bundle = _mini_bundle()
            # Save session & bundle cache
            eng.store.save_session(session)
            eng._bundles[f"{session.project_id}@{session.spec_version}:{bundle.manifest.canonical_sha256}"] = bundle
            eng.workspace_mgr.main_workspace(session.project_id).mkdir(parents=True, exist_ok=True)
            # 1) prepare_seam_scenarios_for_project no longer raises AttributeError
            with patch("se_contracts.scenario_runner.author_seam_scenarios_for_matrix", return_value=[]):
                res = eng.prepare_seam_scenarios_for_project(session.project_id)
                self.assertEqual(res["project_id"], session.project_id)

            # 2) control("step") under integration_owner="execution" does not call run_qa_final
            with patch.object(eng, "dispatch_ready_groups", return_value={}), \
                 patch.object(eng, "sync_execution", return_value={}), \
                 patch.object(eng, "run_qa_final", side_effect=AssertionError("must not run legacy qa_final")):
                step_res = eng.control(session.project_id, "step")
                self.assertIsNone(step_res["qa_final"])

            # 3) audit_and_project_seam_receipts missing project raises ERR_PROJECT_NOT_FOUND
            with self.assertRaises(OrchestratorError) as ctx:
                eng.audit_and_project_seam_receipts("no-such-project", [], head_tree_sha256="0" * 40)
            self.assertEqual(ctx.exception.code, "ERR_PROJECT_NOT_FOUND")

            # 4) receive_e8_package rejects REWORK_REQUESTED
            state = eng._load_e1_e8_state(session, bundle)
            state["dispatched"]["TG-M01"] = {
                "authorization_id": "a1", "revision_seq": 1, "status": "REWORK_REQUESTED",
                "task_ids": ["SYS-001"],
            }
            eng._save_e1_e8_state(session.project_id, state)
            with self.assertRaises(OrchestratorError) as ctx2:
                eng.receive_e8_package(session.project_id, "TG-M01")
            self.assertEqual(ctx2.exception.code, "ERR_EXEC_CONFLICT")

    def test_pass2_engine_probes_late_delivery_and_e12_head_tree_order(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            eng = OrchestratorEngine(
                config={
                    "integration_owner": "execution",
                    "test_mode": {"all_workers_mock": True},
                    "acceptance_governance": {"new_project_basis_version": "acceptance-basis/v3"},
                },
                base_dir=root,
                force_mock=True,
            )
            session = _mini_session()
            bundle = _mini_bundle()
            eng.store.save_session(session)
            eng._bundles[f"{session.project_id}@{session.spec_version}:{bundle.manifest.canonical_sha256}"] = bundle
            eng.workspace_mgr.main_workspace(session.project_id).mkdir(parents=True, exist_ok=True)

            # 1) Initial v3 compile passes registered_numeric_probes (auto_adjustable enabled for AUD.DUCKING.LATENCY_MS)
            bundle.audio_requirements.stage_deliverables = []
            # Verify directly by checking that compile_acceptance_contract is called with non-empty registered_numeric_probes.
            with patch("orchestrator.engine.compile_acceptance_contract", wraps=__import__("orchestrator.acceptance_compiler", fromlist=["compile_acceptance_contract"]).compile_acceptance_contract) as spy_compile:
                e1_state = eng._load_e1_e8_state(session, bundle)
                self.assertTrue(spy_compile.called)
                probes_arg = spy_compile.call_args.kwargs.get("registered_numeric_probes")
                self.assertTrue(probes_arg)

            # 2) Late task_package_delivered does NOT overwrite REWORK_REQUESTED back to DELIVERED
            e1_state["dispatched"]["TG-M01"] = {
                "authorization_id": "auth-1", "revision_seq": 1, "status": "REWORK_REQUESTED",
                "task_ids": ["SYS-001"], "delivery_meta": {"package_sha256": "0" * 64, "package_revision": 1},
            }
            eng._save_e1_e8_state(session.project_id, e1_state)
            msg = {
                "event": {
                    "event_id": str(uuid4()),
                    "event_type": "task_package_delivered",
                    "interface_version": "v3",
                    "source": "execution",
                    "project_id": session.project_id,
                    "spec_version": session.spec_version,
                    "emitted_at": "2026-12-23T00:00:00Z",
                    "emitted_by": "execution",
                    "payload": {
                        "group_id": "TG-M01", "authorization_id": "auth-1", "revision_seq": 1,
                        "candidate_id": "c-late", "package_sha256": "1" * 64, "manifest_sha256": "2" * 64,
                        "package_revision": 2, "items": [],
                    },
                },
                "attachment": {"artifacts": {}},
                "digest": "d-late",
            }
            with patch.object(eng.channel, "poll_incoming", return_value=([msg], [])), \
                 patch.object(eng.channel, "ack_incoming"):
                eng.sync_execution(session.project_id)
            after_late = json.loads(eng._e1_e8_state_path(session.project_id).read_text(encoding="utf-8"))
            self.assertEqual(after_late["dispatched"]["TG-M01"]["status"], "REWORK_REQUESTED")
            self.assertNotIn("TG-M01", after_late["pending_deliveries"])

            # 3) E12 seam_receipts are buffered and audited AFTER _sync_l3_integration_qa_state populates head_tree
            order_log = []
            e12_msg = {
                "event": {
                    "event_id": str(uuid4()),
                    "event_type": "execution_status_report",
                    "interface_version": "v3",
                    "source": "execution",
                    "project_id": session.project_id,
                    "spec_version": session.spec_version,
                    "emitted_at": "2026-12-23T00:00:01Z",
                    "emitted_by": "execution",
                    "payload": {"capacity": {}, "seam_receipts": [{"checkpoint_id": "XINTEG-STATIC-01"}]},
                },
                "attachment": {},
                "digest": "d-e12",
            }

            def _fake_l3_sync(pid, sess, st):
                order_log.append("l3_sync")
                st["l3_integration"] = {"head_tree": "f" * 40, "state": "COLLECTING"}
                return {"changed": True}

            def _fake_seam_audit(sess, st, recs, *, head_tree_sha256, **kw):
                order_log.append(f"seam_audit:{head_tree_sha256}")
                return {"accepted": ["XINTEG-STATIC-01"], "rejected": []}

            with patch.object(eng.channel, "poll_incoming", return_value=([e12_msg], [])), \
                 patch.object(eng.channel, "ack_incoming"), \
                 patch.object(eng, "_sync_l3_integration_qa_state", side_effect=_fake_l3_sync), \
                 patch.object(eng, "_audit_and_project_seam_receipts_locked", side_effect=_fake_seam_audit):
                eng.sync_execution(session.project_id)
            self.assertEqual(order_log, ["l3_sync", f"seam_audit:{'f' * 40}"])

    def test_pass2_pending_scenario_g2_refreeze_validates_published_plan(self):
        from se_contracts.release_plan import validate_published_plan
        from se_contracts.scenario_runner import author_scenarios_for_sys
        from tests.test_ccr_boundary_flows import PROJECT as _CCR_PROJECT, _CcrEngineHarness

        h = _CcrEngineHarness(self)
        eng = h.engine
        session = eng.get_session(_CCR_PROJECT)
        bundle = eng._get_bundle(session)
        state = eng._load_e1_e8_state(session, bundle)
        sys_tid = next(
            tid for tid, t in session.tasks.items()
            if t.kind == TaskKind.SYS and t.req_id
        )
        req = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == session.tasks[sys_tid].req_id)
        item = next(
            it for it in state["plan"]["published_plan"]["acceptance"]["acceptance_basis"]["acceptance_contract"]["tasks"][sys_tid]
        )
        main_ws = eng.workspace_mgr.main_workspace(session.project_id)
        for _tid, _t in session.tasks.items():
            if _t.kind == TaskKind.SYS and _t.req_id:
                _req = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == _t.req_id)
                author_scenarios_for_sys(
                    bundle, _req, session.state_events, main_ws,
                    spec_version=session.spec_version, is_mock_mode=True,
                )
        # Establish a valid baseline G2 approval before testing pending_scenario refreeze.
        saved_dispatched = dict(state.get("dispatched") or {})
        state["dispatched"] = {}
        eng._save_e1_e8_state(session.project_id, state)
        base_files = eng._scenario_approval_files(session, bundle, state["plan"]["groups"])
        with eng._lock:
            eng._approve_scenarios(session, bundle, "human_director", "baseline", stable_json_sha256(base_files))
        state = eng._load_e1_e8_state(session, bundle)
        state["dispatched"] = saved_dispatched
        state.setdefault("criteria_change_requests", {})["CCR-G2-1"] = {
            "request_id": "CCR-G2-1",
            "group_id": h.gid,
            "authorization_id": state["dispatched"][h.gid]["authorization_id"],
            "request_sha256": "0" * 64,
            "status": "APPROVED_PENDING_SCENARIO_G2",
            "requires_scenario_refreeze": True,
            "request": {
                "request_id": "CCR-G2-1",
                "task_id": sys_tid,
                "ac_id": item["ac_id"],
                "change_type": "TIGHTEN",
                "proposed_standard": item["observable_statement"] + " (refrozen)",
            },
            "adjudication": {"actor": "human_director", "signature": "sig-1", "reason": "g2 refreeze", "binding_sha256": "1" * 64},
            "decision": {"actor": "human_director", "reason": "g2 refreeze"},
        }
        eng._save_e1_e8_state(session.project_id, state)
        files = eng._scenario_approval_files(session, bundle, state["plan"]["groups"])
        with eng._lock:
            eng._approve_scenarios(session, bundle, "human_director", "refreeze", stable_json_sha256(files))
        state2 = eng._load_e1_e8_state(session, bundle)
        pub2 = state2["plan"]["published_plan"]
        from se_contracts.check_registry import build_project_check_config
        check_cfg = build_project_check_config(session, bundle, eng.config, eng.base_dir)
        validate_published_plan(session, pub2, bundle=bundle, check_config=check_cfg)
        self.assertEqual(state2["criteria_change_requests"]["CCR-G2-1"]["status"], "APPROVED")
        self.assertFalse(state2.get("g2_reapproval_required", False))


if __name__ == "__main__":
    unittest.main()

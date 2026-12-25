"""Comprehensive tests for Milestone A0a (v2.4 blueprint §4.4, §8.1, §9).

Covers:
- A0a-0: SeamReceiptStatus state machine & runner_env_digest sensitivity
- A0a-1: L1->L2 target_spec parser (no guessing, numeric probe gate, in_band)
- A0a-2: Minimal two-tier contract compiler, R5-4 trigger check, basis/v3, v2 compat
- A0a-3: total_seam_receipts ledger, two-phase crash recovery (Window A & B),
         full reject_total recovery loop & rework limit, static vs release entry
         contrast (R4-3), runner_env_digest invalidation, and L2 anti-self-attestation audit.

Note: uses deterministic local fixtures and temporary Git/SQLite repos (no real API).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

from execution_plane.total_merger import TotalMerger
from execution_plane.total_store import TotalStore
from execution_plane.total_verify import tree_files_of_commit
from orchestrator.acceptance_compiler import (
    STATIC_SEAM_CHECKPOINT_ID,
    build_seam_constraints_for_task,
    compile_acceptance_contract,
)
from orchestrator.engine import OrchestratorEngine
from se_contracts.seam_governance import (
    ERR_SEAM_RECEIPT_INCOMPLETE,
    ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
    ERR_SEAM_REWORK_LIMIT_REACHED,
    ERR_SEAM_RUNNER_DIGEST_UNTRUSTED,
    ERR_SEAM_SCENARIO_DIGEST_MISMATCH,
    SEAM_BUILD_ENTRY_STATIC_CHECK_ID,
    SEAM_SYMBOL_CLOSURE_CHECK_ID,
    SeamCheckpointSpec,
    SeamReceiptStatus,
    SeamVerifyReceipt,
    compute_runner_env_digest,
    parse_l1_acceptance_intent,
    validate_acceptance_contract_invariants,
    validate_entry_static_trigger_groups,
    validate_seam_receipt_transition,
)
from se_contracts.context import pack_task_context
from se_contracts.entry_contract import check_html_entry_contract
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import IntegrationError, TotalPackageStatus
from se_contracts.release_plan import (
    FROZEN_BASIS_SCHEMA_VERSION,
    GOVERNED_BASIS_SCHEMA_VERSION,
    l3_task_edges,
    publish_plan,
    published_acceptance_evidence,
    validate_published_plan,
)
from se_contracts.schemas import (
    ApprovalSignature,
    ArtDeliverable,
    ArtRequirements,
    AudioRequirements,
    CanonRegistry,
    EventContractItem,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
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
from se_contracts.seam_runner import (
    audit_seam_receipt,
    run_seam_build_and_entry_static,
    run_seam_checkpoint,
    l2_independent_rerun_hard_replay_seams,
    seam_runner_code_digest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECT = "a0a-seam-demo"
SPEC = "v1.0.0"

GOOD_HTML = """<!doctype html>
<html>
<body>
  <button data-testid="game-start" type="button">开始</button>
  <output data-testid="game-state" data-game-state="playing"></output>
  <script type="module" src="./src/main.js"></script>
</body>
</html>
"""

GOOD_MAIN_JS = """
const btn = document.querySelector('[data-testid="game-start"]');
const stateEl = document.querySelector('[data-testid="game-state"]');
const TERMINAL_STATES = ['won', 'lost'];
if (btn && stateEl) {
  btn.addEventListener('click', () => {
    stateEl.dataset.gameState = 'playing';
  });
}
export const CURRENT_STATE = 'ST_DOOR_STATE';
export const _UNUSED_TERMINAL = TERMINAL_STATES;
"""

BAD_SYMBOL_JS = """
export const BAD = 'ST_GHOST_NOT_IN_CONTRACT';
"""

GOOD_ASSET_FILES = {
    "game/assets/art/door.svg": "<svg xmlns='http://www.w3.org/2000/svg'/>",
    "game/assets/art/index.json": '{"items":[{"path":"door.svg"}]}',
}


def _make_bundle() -> HandoffBundle:
    manifest = Manifest(
        contract_version="layer1-handoff/v1.2",
        project_id=PROJECT,
        spec_version=SPEC,
        canonical_sha256="a" * 64,
        scope_tier="vertical_slice",
        lead_pillars=["system"],
        derived_pillars=["art"],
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
            GddModule(
                gdd_id="GDD-M01",
                title="核心门控",
                pillar_origin="system",
                anchor_heading="## 2.1 核心门控",
            ),
        ],
    )
    sys_table = SystemRequirements(
        schema_version="system_requirements/v1.1",
        discipline="system",
        milestone_scope="vertical_slice",
        global_constraints={},
        system_interaction_matrix=[
            SystemInteractionRule(
                pair=["SYS-001", "ART-001"],
                concurrent_trigger="同帧切换",
                resolution_rule="优先结算门控状态后再更新徽记。",
            )
        ],
        stage_deliverables=[
            SystemDeliverable(
                req_id="SYS-001",
                tree_path="SYSTEMS/SYS-001",
                title="核心门控",
                linked_gdd_ref="GDD-M01",
                priority="P0",
                exposed_state_ids=[
                    StateDef(id="ST_DOOR_STATE", value_type="enum", meaning="门控状态")
                ],
                emitted_event_ids=[
                    EventDef(id="EVT_DOOR_TOGGLE", meaning="门控切换事件")
                ],
                acceptance_criteria=[
                    "[SYS-001-AC1][HARD] 触发 EVT_DOOR_TOGGLE 后 ST_DOOR_STATE 精确切换。",
                    "[SYS-001-AC2][TARGET range=45fps~60fps target>=55fps] 常规场景帧率初始目标 >=55fps。",
                ],
            )
        ],
    )
    nar_table = NarrativeRequirements(
        schema_version="narrative_requirements/v1.1",
        discipline="narrative",
        milestone_scope="vertical_slice",
        global_constraints={},
        stage_deliverables=[],
    )
    art_table = ArtRequirements(
        schema_version="art_requirements/v1.1",
        discipline="art",
        milestone_scope="vertical_slice",
        global_constraints={},
        stage_deliverables=[
            ArtDeliverable(
                req_id="ART-001",
                tree_path="ART/ART-001",
                title="门控状态图标",
                linked_gdd_ref="GDD-M01",
                priority="P0",
                linked_state_ids=["ST_DOOR_STATE"],
                deliverable_spec="门控图标 SVG",
                acceptance_criteria=[
                    "[ART-001-AC1][TARGET range=0.5s~1.0s] 旧式无 target 条目，不应猜测初始目标。",
                ],
            )
        ],
    )
    aud_table = AudioRequirements(
        schema_version="audio_requirements/v1.1",
        discipline="audio",
        milestone_scope="vertical_slice",
        global_constraints={},
        stage_deliverables=[],
    )
    return HandoffBundle(
        source_dir="fixtures/a0a",
        manifest=manifest,
        master_gdd_markdown="# 门控测试",
        gdd_index=gdd,
        canon_registry=CanonRegistry(schema_version="canon/v1", project_id=PROJECT, entries=[]),
        system_requirements=sys_table,
        narrative_requirements=nar_table,
        art_requirements=art_table,
        audio_requirements=aud_table,
    )


def _make_session(bundle: HandoffBundle) -> SessionState:
    se = StateEventsContract(
        source_sha256="b" * 64,
        states=[
            StateContractItem(
                id="ST_DOOR_STATE",
                value_type="enum",
                owner_req="SYS-001",
                meaning="门控状态",
            )
        ],
        events=[
            EventContractItem(
                id="EVT_DOOR_TOGGLE",
                owner_req="SYS-001",
                meaning="门控切换事件",
            )
        ],
        inputs=[],
    )
    tasks = {
        "TECH-001": TaskRecord(
            task_id="TECH-001",
            title="骨架",
            kind=TaskKind.TECH,
            dev_stage="DEV_STAGE_1",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=[],
            writable_paths=["game/"],
        ),
        "SYS-001": TaskRecord(
            task_id="SYS-001",
            title="门控系统",
            kind=TaskKind.SYS,
            req_id="SYS-001",
            gdd_ref="GDD-M01",
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS_DEV",
            priority="P0",
            depends_on=["TECH-001"],
            writable_paths=["game/src/modules/sys-001/"],
        ),
        "ART-001": TaskRecord(
            task_id="ART-001",
            title="门控图标",
            kind=TaskKind.ART,
            req_id="ART-001",
            gdd_ref="GDD-M01",
            dev_stage="DEV_STAGE_2",
            role="ROLE_ART_DEV",
            priority="P0",
            depends_on=["TECH-001"],
            writable_paths=["game/assets/art/"],
        ),
        "INTEG-RUNTIME": TaskRecord(
            task_id="INTEG-RUNTIME",
            title="运行时联调",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=["TECH-001", "SYS-001", "ART-001"],
            writable_paths=["game/index.html", "game/src/main.js"],
        ),
        "QA-FINAL": TaskRecord(
            task_id="QA-FINAL",
            title="终检",
            kind=TaskKind.QA_FINAL,
            dev_stage="DEV_STAGE_4",
            role="ROLE_QA_INTEG",
            priority="P0",
            depends_on=["INTEG-RUNTIME"],
            writable_paths=[],
        ),
    }
    return SessionState(
        project_id=PROJECT,
        spec_version=SPEC,
        scope_tier="vertical_slice",
        handoff_dir="fixtures/a0a",
        canonical_sha256=bundle.manifest.canonical_sha256,
        tech_profile=TechProfile(engine_plugin_id="html5-web"),
        state_events=se,
        tasks=tasks,
    )


def _plan_groups() -> Dict[str, Dict[str, Any]]:
    return {
        "TG-BOOTSTRAP-TECH": {
            "group_id": "TG-BOOTSTRAP-TECH",
            "required": True,
            "task_ids": ["TECH-001"],
            "depends_on": [],
        },
        "TG-GDD-M01": {
            "group_id": "TG-GDD-M01",
            "required": True,
            "task_ids": ["SYS-001", "ART-001"],
            "depends_on": ["TG-BOOTSTRAP-TECH"],
        },
        "TG-INTEG-RUNTIME": {
            "group_id": "TG-INTEG-RUNTIME",
            "required": True,
            "task_ids": ["INTEG-RUNTIME"],
            "depends_on": ["TG-BOOTSTRAP-TECH", "TG-GDD-M01"],
        },
    }


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _commit_files(repo: Path, files: Dict[str, str], msg: str) -> tuple[str, str]:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    commit = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    return commit, tree


class TestA0a0FrozenInterface(unittest.TestCase):
    def test_seam_receipt_status_transitions(self) -> None:
        # Legal transitions
        self.assertEqual(
            validate_seam_receipt_transition(SeamReceiptStatus.PENDING, SeamReceiptStatus.PASS),
            SeamReceiptStatus.PASS,
        )
        self.assertEqual(
            validate_seam_receipt_transition("PENDING", "FAILED"),
            SeamReceiptStatus.FAILED,
        )
        self.assertEqual(
            validate_seam_receipt_transition("FAILED", "PENDING"),
            SeamReceiptStatus.PENDING,
        )
        for src in ("PENDING", "PASS", "FAILED"):
            self.assertEqual(
                validate_seam_receipt_transition(src, "SUPERSEDED"),
                SeamReceiptStatus.SUPERSEDED,
            )
        # Illegal transitions
        for src, dst in (
            ("PASS", "FAILED"),
            ("PASS", "PENDING"),
            ("SUPERSEDED", "PENDING"),
            ("SUPERSEDED", "PASS"),
            ("SUPERSEDED", "FAILED"),
            ("SUPERSEDED", "SUPERSEDED"),
        ):
            with self.assertRaises(ValueError, msg=f"{src} -> {dst}"):
                validate_seam_receipt_transition(src, dst)

    def test_runner_env_digest_determinism_and_sensitivity(self) -> None:
        base = {
            "seam_runner_code_digest": "1" * 64,
            "build_smoke_config_sha256": "2" * 64,
            "harness_template_version": "harness/v1",
            "engine_toolchain_version": "node/24",
        }
        d0 = compute_runner_env_digest(**base)
        self.assertEqual(d0, compute_runner_env_digest(**base))
        for key, new_val in (
            ("seam_runner_code_digest", "9" * 64),
            ("build_smoke_config_sha256", "8" * 64),
            ("harness_template_version", "harness/v2"),
            ("engine_toolchain_version", "node/25"),
        ):
            mutated = {**base, key: new_val}
            self.assertNotEqual(d0, compute_runner_env_digest(**mutated), key)


class TestA0a1TargetSpecParser(unittest.TestCase):
    def test_parses_upper_and_lower_bounds_without_guessing(self) -> None:
        p_hi = parse_l1_acceptance_intent(
            "[AUD-002-AC1][TARGET range=80ms~150ms target<=80ms] BGM 压低延迟。",
            req_id="AUD-002",
            index=1,
            measurement_probe_check_id="AUD.DUCKING.LATENCY_MS",
            registered_numeric_probes={"AUD.DUCKING.LATENCY_MS"},
        )
        self.assertEqual(p_hi.strength, "TARGET")
        self.assertIsNotNone(p_hi.target_spec)
        assert p_hi.target_spec is not None
        self.assertEqual(p_hi.target_spec.direction, "upper_bound")
        self.assertEqual(p_hi.target_spec.initial_target, 80.0)
        self.assertEqual(p_hi.target_spec.active_threshold, 80.0)
        self.assertEqual(p_hi.target_spec.unit, "ms")
        self.assertTrue(p_hi.target_spec.auto_adjustable)

        p_lo = parse_l1_acceptance_intent(
            "[SYS-003-AC1][TARGET range=45fps~60fps target>=55fps] 帧率。",
            req_id="SYS-003",
            index=1,
        )
        assert p_lo.target_spec is not None
        self.assertEqual(p_lo.target_spec.direction, "lower_bound")
        self.assertEqual(p_lo.target_spec.initial_target, 55.0)
        self.assertFalse(p_lo.target_spec.auto_adjustable)
        self.assertEqual(p_lo.target_spec.auto_adjustable_reason, "missing_numeric_probe")

        # Legacy TARGET without explicit target<= / target>= MUST NOT guess min or max
        p_old = parse_l1_acceptance_intent(
            "[ART-001-AC1][TARGET range=0.5s~1.0s] 1 秒内肉眼可区分。",
            req_id="ART-001",
            index=1,
            measurement_probe_check_id="ART.TIME",
            registered_numeric_probes={"ART.TIME"},
        )
        assert p_old.target_spec is not None
        self.assertIsNone(p_old.target_spec.initial_target)
        self.assertIsNone(p_old.target_spec.active_threshold)
        self.assertFalse(p_old.target_spec.auto_adjustable)
        self.assertEqual(p_old.target_spec.auto_adjustable_reason, "missing_explicit_initial_target")

        # in_band is never auto-adjustable in v1
        p_band = parse_l1_acceptance_intent(
            "[SYS-009-AC1][TARGET range=10ms~20ms target<=15ms] 区间目标。",
            req_id="SYS-009",
            index=1,
            measurement_probe_check_id="SYS.LAT",
            registered_numeric_probes={"SYS.LAT"},
            in_band=True,
        )
        assert p_band.target_spec is not None
        self.assertEqual(p_band.target_spec.direction, "in_band")
        self.assertFalse(p_band.target_spec.auto_adjustable)

        # Out-of-envelope target fails validation
        p_bad = parse_l1_acceptance_intent(
            "[AUD-002-AC1][TARGET range=80ms~150ms target<=200ms] 越界。",
            req_id="AUD-002",
            index=1,
        )
        self.assertTrue(p_bad.parse_errors)
        assert p_bad.target_spec is not None
        self.assertFalse(p_bad.target_spec.auto_adjustable)

        # Untagged defaults to HARD
        p_untagged = parse_l1_acceptance_intent("历史无标签条目。", req_id="SYS-001", index=1)
        self.assertEqual(p_untagged.strength, "HARD")
        self.assertFalse(p_untagged.has_explicit_tag)


class TestA0a2CompilerAndBasisV3(unittest.TestCase):
    def test_compile_with_and_without_architect_fallback_and_r54_guard(self) -> None:
        bundle = _make_bundle()
        session = _make_session(bundle)
        groups = _plan_groups()

        # Works cleanly with deterministic architect fallback (architecture=None)
        contract = compile_acceptance_contract(session, bundle, groups, architecture=None)
        self.assertEqual(contract.schema_version, "acceptance_contract/v1")
        self.assertEqual(len(contract.task_clauses), 3)
        self.assertIn(seam_runner_code_digest(), contract.trusted_seam_runner_digests)
        deferred = [c for c in contract.seam_clauses if c.deferred_reason == "deferred_manual_g4"]
        self.assertEqual(len(deferred), 1)
        self.assertFalse(deferred[0].required)

        # Works with architecture_plan present
        contract_arch = compile_acceptance_contract(
            session, bundle, groups, architecture={"modules": []}
        )
        self.assertEqual(contract_arch.seam_checkpoints[0].source, "architecture_plan")

        # R5-4 negative test: missing entry-producing groups rejected
        bad_cp = SeamCheckpointSpec(
            checkpoint_id="XINTEG-EARLY",
            title="过早触发",
            trigger_groups=["TG-GDD-M01"],
            seam_clause_ids=["SEAM-XINTEG-STATIC-01-ENTRY"],
        )
        errs = validate_entry_static_trigger_groups(bad_cp, groups)
        self.assertTrue(errs)
        self.assertIn("TG-BOOTSTRAP-TECH", errs[0])
        self.assertIn("TG-INTEG-RUNTIME", errs[0])

        # pack_task_context injects seam_constraints_readonly
        constraints = build_seam_constraints_for_task(contract, "SYS-001", group_id="TG-GDD-M01")
        self.assertTrue(constraints)
        ctx = pack_task_context(
            session, bundle, session.tasks["SYS-001"], seam_constraints_readonly=constraints
        )
        self.assertEqual(ctx["seam_constraints_readonly"], constraints)

        # publish_plan v3 vs legacy v2 compatibility
        task_edges = l3_task_edges({tid: list(t.depends_on) for tid, t in session.tasks.items()})
        plan_input = {"revision_seq": 1, "groups": groups, "task_edges": task_edges}
        pub_v3 = publish_plan(
            session,
            plan_input,
            bundle=bundle,
            acceptance_contract=contract,
            seam_checkpoints=contract.seam_checkpoints,
            trusted_seam_runner_digests=contract.trusted_seam_runner_digests,
        )
        self.assertEqual(
            pub_v3["acceptance"]["acceptance_basis"]["schema_version"],
            GOVERNED_BASIS_SCHEMA_VERSION,
        )
        self.assertEqual(len(pub_v3["seam_checkpoints"]), 2)
        validate_published_plan(session, pub_v3)
        ev_v3 = published_acceptance_evidence(pub_v3)
        assert ev_v3 is not None
        self.assertEqual(ev_v3["basis_schema_version"], GOVERNED_BASIS_SCHEMA_VERSION)
        self.assertEqual(ev_v3["seam_checkpoints_count"], 2)

        # Legacy v1/v2 publish_plan remains untouched
        pub_legacy = publish_plan(session, plan_input, bundle=bundle)
        self.assertEqual(
            pub_legacy["acceptance"]["acceptance_basis"]["schema_version"],
            "acceptance-basis/v1",
        )
        self.assertNotIn("seam_checkpoints", pub_legacy)
        validate_published_plan(session, pub_legacy, bundle=bundle)


class TestA0a3LedgerRecoveryAndAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="a0a_seam_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bundle = _make_bundle()
        self.session = _make_session(self.bundle)
        self.groups = _plan_groups()
        self.contract = compile_acceptance_contract(self.session, self.bundle, self.groups)
        task_edges = l3_task_edges(
            {tid: list(t.depends_on) for tid, t in self.session.tasks.items()}
        )
        self.published = publish_plan(
            self.session,
            {"revision_seq": 1, "groups": self.groups, "task_edges": task_edges},
            bundle=self.bundle,
            acceptance_contract=self.contract,
            seam_checkpoints=self.contract.seam_checkpoints,
            trusted_seam_runner_digests=self.contract.trusted_seam_runner_digests,
        )
        self.env_state: Dict[str, str] = {
            "build_smoke_config_sha256": "c" * 64,
            "harness_template_version": "harness/v1",
            "engine_toolchain_version": "node/24",
        }
        self.smoke_calls = 0

    def _make_merger(self, *, max_seam_rework_attempts: int = 2) -> TotalMerger:
        def _smoke(_wd: Path) -> Dict[str, Any]:
            self.smoke_calls += 1
            return {"result": "PASS", "run_mode": "REAL"}

        return TotalMerger(
            self.tmp / "state",
            release_plan_provider=lambda _p, _s: {
                "groups": self.groups,
                "published_plan": self.published,
            },
            max_seam_rework_attempts=max_seam_rework_attempts,
            seam_env_provider=lambda _p, _s: dict(self.env_state),
            seam_build_smoke_runner=_smoke,
        )

    def _seed_merged_groups(self, merger: TotalMerger, files: Dict[str, str]) -> tuple[str, str]:
        row = merger._ensure_integration(PROJECT, SPEC, session=self.session, bundle=self.bundle)
        repo = Path(row["repo_path"])
        commit, tree = _commit_files(repo, files, "seed all groups")
        merger.store.update_integration(PROJECT, SPEC, head_commit=commit, head_tree=tree)
        for gid in sorted(self.groups):
            sha = stable_json_sha256({"gid": gid, "commit": commit})
            merger.store.insert_package(
                {
                    "project_id": PROJECT,
                    "spec_version": SPEC,
                    "group_id": gid,
                    "package_sha256": sha,
                    "status": TotalPackageStatus.MERGED.value,
                    "candidate_commit": commit,
                    "candidate_tree": tree,
                    "payload": {
                        "session": self.session.model_dump(mode="json"),
                        "bundle": self.bundle.model_dump(mode="json"),
                        "group_entry": self.groups[gid],
                    },
                }
            )
        return commit, tree

    def test_preview_defers_unmerged_symbols_and_cannot_release(self):
        merger = self._make_merger()
        full, preview = self.published["seam_checkpoints"]
        self.assertTrue(full["required"])
        self.assertFalse(preview["required"])
        self.assertEqual(set(full["trigger_groups"]), set(self.groups))
        self.assertEqual(set(preview["trigger_groups"]), {"TG-BOOTSTRAP-TECH", "TG-INTEG-RUNTIME"})
        self.groups = {g: self.groups[g] for g in preview["trigger_groups"]}
        self._seed_merged_groups(merger, {"game/index.html": GOOD_HTML, "game/src/main.js": GOOD_MAIN_JS})
        records = merger.run_pending_seams(PROJECT, SPEC)
        self.assertEqual([r["checkpoint_id"] for r in records], [preview["checkpoint_id"]])
        self.assertEqual(records[0]["status"], SeamReceiptStatus.PASS.value)
        self.assertIn("ST_DOOR_STATE", records[0]["check_records"][0]["evidence"]["pending"])
        ok, _, _ = l2_independent_rerun_hard_replay_seams(
            project_id=PROJECT, spec_version=SPEC, session=self.session, bundle=self.bundle,
            delivery={"head_tree": records[0]["head_tree_sha256"]},
            published_plan=self.published, l3_seam_receipts=records,
        )
        self.assertFalse(ok)
        with self.assertRaises(IntegrationError):
            merger.declare_complete(PROJECT, SPEC, declared_by="tester")
        with self.assertRaises(IntegrationError):
            merger.run_qa_final(PROJECT, SPEC, session=self.session, bundle=self.bundle)

    def test_full_receipt_allows_static_release_audit(self):
        merger = self._make_merger()
        _, tree = self._seed_merged_groups(
            merger, {"game/index.html": GOOD_HTML, "game/src/main.js": GOOD_MAIN_JS, **GOOD_ASSET_FILES}
        )
        records = merger.run_pending_seams(PROJECT, SPEC)
        self.assertEqual([r["checkpoint_id"] for r in records], [STATIC_SEAM_CHECKPOINT_ID])
        ok, _, detail = l2_independent_rerun_hard_replay_seams(
            project_id=PROJECT, spec_version=SPEC, session=self.session, bundle=self.bundle,
            delivery={"head_tree": tree}, published_plan=self.published, l3_seam_receipts=records,
        )
        self.assertTrue(ok, detail)

    def test_recovery_loop_supersede_rework_limit_and_env_invalidation(self) -> None:
        merger = self._make_merger(max_seam_rework_attempts=2)
        _commit1, tree1 = self._seed_merged_groups(
            merger, {"game/index.html": GOOD_HTML, "game/src/main.js": BAD_SYMBOL_JS}
        )
        # Missing receipt blocks declare_complete AND run_qa_final
        with self.assertRaises(IntegrationError) as ctx_miss:
            merger.declare_complete(PROJECT, SPEC, declared_by="tester")
        self.assertEqual(ctx_miss.exception.code, ERR_SEAM_RECEIPTS_MISSING_OR_FAILED)
        with self.assertRaises(IntegrationError) as ctx_qa:
            merger.run_qa_final(PROJECT, SPEC, session=self.session, bundle=self.bundle)
        self.assertEqual(ctx_qa.exception.code, ERR_SEAM_RECEIPTS_MISSING_OR_FAILED)

        # Execute static seam on bad tree -> FAILED in independent ledger; packages stay MERGED
        recs1 = merger.run_pending_seams(PROJECT, SPEC)
        self.assertEqual(len(recs1), 1)
        self.assertEqual(recs1[0]["status"], SeamReceiptStatus.FAILED.value)
        for pkg in merger.store.list_packages(PROJECT, SPEC):
            self.assertEqual(pkg["status"], TotalPackageStatus.MERGED.value)

        # Still blocked after FAILED
        with self.assertRaises(IntegrationError) as ctx_fail:
            merger.declare_complete(PROJECT, SPEC, declared_by="tester")
        self.assertEqual(ctx_fail.exception.code, ERR_SEAM_RECEIPTS_MISSING_OR_FAILED)

        # R5-1: bounce via reject_total, commit fixed revision on new head
        merger.reject_total(PROJECT, SPEC, rejected_by="director", reason="seam symbol closure failed")
        repo = merger.repo_path(PROJECT, SPEC)
        commit2, tree2 = _commit_files(
            repo, {"game/index.html": GOOD_HTML, "game/src/main.js": GOOD_MAIN_JS, **GOOD_ASSET_FILES}, "fix symbol"
        )
        merger.store.update_integration(PROJECT, SPEC, head_commit=commit2, head_tree=tree2, state="COLLECTING")
        recs2 = merger.run_pending_seams(PROJECT, SPEC)
        self.assertEqual(recs2[0]["status"], SeamReceiptStatus.PASS.value)

        # All old-head rows are SUPERSEDED
        all_rows = merger.store.list_seam_receipts(PROJECT, SPEC)
        old_rows = [r for r in all_rows if r["head_tree_sha256"] == tree1]
        self.assertTrue(old_rows)
        self.assertTrue(all(r["status"] == SeamReceiptStatus.SUPERSEDED.value for r in old_rows))

        # Idempotent re-run does NOT execute PASS again
        calls_before = self.smoke_calls
        recs2_again = merger.run_pending_seams(PROJECT, SPEC)
        self.assertEqual(recs2_again[0]["status"], SeamReceiptStatus.PASS.value)
        self.assertEqual(self.smoke_calls, calls_before)

        # declare_complete succeeds now!
        snap = merger.declare_complete(PROJECT, SPEC, declared_by="tester")
        self.assertEqual(snap.state.value, "QA_FINAL_RUNNING")

        # runner_env_digest change invalidates cached PASS
        self.env_state["harness_template_version"] = "harness/v2"
        with self.assertRaises(IntegrationError) as ctx_env:
            merger.declare_complete(PROJECT, SPEC, declared_by="tester")
        self.assertEqual(ctx_env.exception.code, ERR_SEAM_RECEIPTS_MISSING_OR_FAILED)

        # Rework limit test on fresh merger (2 distinct failed heads -> ERR_SEAM_REWORK_LIMIT_REACHED)
        merger2 = self._make_merger(max_seam_rework_attempts=2)
        self.env_state["harness_template_version"] = "harness/v1"
        commit3, tree3 = _commit_files(
            repo, {"game/index.html": GOOD_HTML, "game/src/main.js": BAD_SYMBOL_JS + "\n// round2\n"}, "still broken"
        )
        merger2.store.update_integration(PROJECT, SPEC, head_commit=commit3, head_tree=tree3, state="COLLECTING")
        recs3 = merger2.run_pending_seams(PROJECT, SPEC)
        self.assertEqual(recs3[0]["status"], SeamReceiptStatus.FAILED.value)
        with self.assertRaises(IntegrationError) as ctx_lim:
            merger2.declare_complete(PROJECT, SPEC, declared_by="tester")
        self.assertEqual(ctx_lim.exception.code, ERR_SEAM_REWORK_LIMIT_REACHED)

    def test_static_entry_vs_release_entry_contrast(self) -> None:
        # Entry contract is complete, yet clicking never transitions to "won".
        work = self.tmp / "static_vs_release"
        (work / "game" / "src").mkdir(parents=True)
        (work / "game" / "index.html").write_text(GOOD_HTML, encoding="utf-8")
        (work / "game" / "src" / "main.js").write_text(GOOD_MAIN_JS, encoding="utf-8")

        rec = run_seam_build_and_entry_static(
            work,
            self.session,
            seam_id="SEAM-ENTRY",
            engine_plugin_id="html5-web",
            current_runner_env_digest="e" * 64,
        )
        self.assertEqual(rec.result, "PASS")
        self.assertFalse(rec.evidence["full_release_entry_executed"])
        self.assertEqual(check_html_entry_contract(work), [])
        # Contrast: click handler never transitions to 'won' (would fail release entry gate).
        self.assertNotIn("dataset.gameState = 'won'", GOOD_MAIN_JS)

    def test_two_phase_crash_recovery_windows_a_and_b(self) -> None:
        merger = self._make_merger()
        commit1, tree1 = self._seed_merged_groups(
            merger, {"game/index.html": GOOD_HTML, "game/src/main.js": GOOD_MAIN_JS, **GOOD_ASSET_FILES}
        )
        # Seed an old-head PASS row that must become SUPERSEDED after Window A replay
        old_basis = self.published["acceptance"]["acceptance_basis_sha256"]
        old_env = merger._current_runner_env_digest(
            PROJECT, SPEC, self.published["acceptance"]["acceptance_basis"]
        )
        merger.store.ensure_seam_receipt_pending(
            PROJECT, SPEC, STATIC_SEAM_CHECKPOINT_ID, "0" * 40, old_basis, old_env
        )
        merger.store.record_seam_receipt_result(
            PROJECT, SPEC, STATIC_SEAM_CHECKPOINT_ID, "0" * 40, old_basis, old_env,
            status=SeamReceiptStatus.PASS, verdict="PASS",
            seam_runner_code_digest=seam_runner_code_digest(),
            check_records=[], receipt={"status": "PASS"},
        )

        # Window A: Git already fast-forwarded to commit1, SQLite still VERIFYING + promotion_pending=True
        pkg = merger.store.find_package(PROJECT, SPEC, "TG-INTEG-RUNTIME")
        assert pkg is not None
        repo = merger.repo_path(PROJECT, SPEC)
        parent1 = _git(repo, "rev-parse", f"{commit1}^")
        real_tree_files = tree_files_of_commit(merger._git(PROJECT, SPEC), commit1)
        merger.store.update_package(
            PROJECT, SPEC, "TG-INTEG-RUNTIME", pkg["package_sha256"],
            status=TotalPackageStatus.VERIFYING.value,
            promotion_pending=True,
            integration_base=parent1,
            receipt={
                "check_version": "total-merger/v1",
                "verdict": "TECH_ACCEPTED",
                "status": "VERIFYING",
                "project_id": PROJECT,
                "spec_version": SPEC,
                "group_id": "TG-INTEG-RUNTIME",
                "package_sha256": pkg["package_sha256"],
                "merge_revision": 0,
                "integration_base": parent1,
                "candidate_commit": commit1,
                "candidate_tree": tree1,
                "tree_files": real_tree_files,
                "verification_mode": "real",
                "promotion_pending": True,
            },
        )
        merger.reconcile(PROJECT, SPEC, session=self.session, bundle=self.bundle)
        repaired_pkg = merger.store.get_package(PROJECT, SPEC, "TG-INTEG-RUNTIME", pkg["package_sha256"])
        assert repaired_pkg is not None
        self.assertEqual(repaired_pkg["status"], TotalPackageStatus.MERGED.value)
        self.assertFalse(repaired_pkg["promotion_pending"])
        old_rec = merger.store.get_seam_receipt(
            PROJECT, SPEC, STATIC_SEAM_CHECKPOINT_ID, "0" * 40, old_basis, old_env
        )
        assert old_rec is not None
        self.assertEqual(old_rec["status"], SeamReceiptStatus.SUPERSEDED.value)
        cur_rec = merger.store.get_seam_receipt(
            PROJECT, SPEC, STATIC_SEAM_CHECKPOINT_ID, tree1, old_basis, old_env
        )
        assert cur_rec is not None
        self.assertEqual(cur_rec["status"], SeamReceiptStatus.PASS.value)

        # Window B: simulate PENDING row left behind after Phase 3 before seam_runner finishes
        repo = merger.repo_path(PROJECT, SPEC)
        commit2, tree2 = _commit_files(
            repo, {"game/src/main.js": GOOD_MAIN_JS + "\n// windowB\n"}, "window B"
        )
        merger.store.update_integration(PROJECT, SPEC, head_commit=commit2, head_tree=tree2)
        merger.store.ensure_seam_receipt_pending(
            PROJECT, SPEC, STATIC_SEAM_CHECKPOINT_ID, tree2, old_basis, old_env, head_commit=commit2
        )
        merger.reconcile(PROJECT, SPEC, session=self.session, bundle=self.bundle)
        rec_b = merger.store.get_seam_receipt(
            PROJECT, SPEC, STATIC_SEAM_CHECKPOINT_ID, tree2, old_basis, old_env
        )
        assert rec_b is not None
        self.assertEqual(rec_b["status"], SeamReceiptStatus.PASS.value)

    def test_l2_anti_self_attestation_and_no_xintegr_rubber_stamp(self) -> None:
        work = self.tmp / "audit_work"
        (work / "game" / "src").mkdir(parents=True)
        (work / "game" / "index.html").write_text(GOOD_HTML, encoding="utf-8")
        (work / "game" / "src" / "main.js").write_text(GOOD_MAIN_JS, encoding="utf-8")
        for rel, content in GOOD_ASSET_FILES.items():
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        cp = self.published["seam_checkpoints"][0]
        seam_clauses = (
            self.published["acceptance"]["acceptance_basis"].get("seam_contract")
            or self.published["acceptance"]["acceptance_basis"]["acceptance_contract"]
        )["seam_clauses"]
        basis_sha = self.published["acceptance"]["acceptance_basis_sha256"]
        trusted = self.published["acceptance"]["acceptance_basis"]["trusted_seam_runner_digests"]

        good_rec = run_seam_checkpoint(
            work,
            project_id=PROJECT,
            spec_version=SPEC,
            checkpoint=cp,
            seam_clauses=seam_clauses,
            head_commit="f" * 40,
            head_tree_sha256="d" * 40,
            acceptance_basis_sha256=basis_sha,
            runner_env_digest="e" * 64,
            session=self.session,
            bundle=self.bundle,
            run_mode="REAL",
        )
        ok, err_code, errs = audit_seam_receipt(
            good_rec,
            checkpoint=cp,
            seam_clauses=seam_clauses,
            trusted_seam_runner_digests=trusted,
            expected_head_tree="d" * 40,
            expected_basis_sha256=basis_sha,
            require_real=True,
        )
        self.assertTrue(ok, errs)
        self.assertIsNone(err_code)

        # Untrusted runner digest rejected
        tampered_digest = good_rec.model_copy(update={"seam_runner_code_digest": "0" * 64})
        ok, err_code, _ = audit_seam_receipt(
            tampered_digest,
            checkpoint=cp,
            seam_clauses=seam_clauses,
            trusted_seam_runner_digests=trusted,
            expected_head_tree="d" * 40,
            expected_basis_sha256=basis_sha,
        )
        self.assertFalse(ok)
        self.assertEqual(err_code, ERR_SEAM_RUNNER_DIGEST_UNTRUSTED)

        # Missing clause rejected
        incomplete = good_rec.model_copy(update={"check_records": good_rec.check_records[:1]})
        ok, err_code, _ = audit_seam_receipt(
            incomplete,
            checkpoint=cp,
            seam_clauses=seam_clauses,
            trusted_seam_runner_digests=trusted,
            expected_head_tree="d" * 40,
            expected_basis_sha256=basis_sha,
        )
        self.assertFalse(ok)
        self.assertEqual(err_code, ERR_SEAM_RECEIPT_INCOMPLETE)

        # MOCK receipt rejected in REAL mode
        mock_rec = good_rec.model_copy(
            update={
                "check_records": [r.model_copy(update={"run_mode": "MOCK"}) for r in good_rec.check_records]
            }
        )
        ok, err_code, _ = audit_seam_receipt(
            mock_rec,
            checkpoint=cp,
            seam_clauses=seam_clauses,
            trusted_seam_runner_digests=trusted,
            expected_head_tree="d" * 40,
            expected_basis_sha256=basis_sha,
            require_real=True,
        )
        self.assertFalse(ok)
        self.assertEqual(err_code, ERR_SEAM_RECEIPT_INCOMPLETE)

        # Scenario digest mismatch rejected
        ok, err_code, _ = audit_seam_receipt(
            good_rec,
            checkpoint=cp,
            seam_clauses=seam_clauses,
            trusted_seam_runner_digests=trusted,
            expected_head_tree="d" * 40,
            expected_basis_sha256=basis_sha,
            approved_scenario_digests={"game/tests/scenarios/seams/x/s1.yaml": "9" * 64},
        )
        self.assertFalse(ok)
        self.assertEqual(err_code, ERR_SEAM_SCENARIO_DIGEST_MISMATCH)

        # OrchestratorEngine v3: _activate_xintegr_locked MUST NOT rubber-stamp,
        # and audit_and_project_seam_receipts rejects untrusted & projects valid PASS.
        eng = OrchestratorEngine(
            {
                "state_root": str(self.tmp / "orch_state"),
                "workspace_root": str(self.tmp / "orch_ws"),
                "handoff_root": str(self.tmp / "handoff"),
                "acceptance_governance": {
                    "new_project_basis_version": "acceptance-basis/v3",
                    "executable_xinteg_enabled": True,
                },
            },
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        xinteg_task = TaskRecord(
            task_id=STATIC_SEAM_CHECKPOINT_ID,
            title="静态接缝检查点",
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=["INTEG-RUNTIME"],
            writable_paths=[],
        )
        self.session.tasks[STATIC_SEAM_CHECKPOINT_ID] = xinteg_task
        self.session.tasks["INTEG-RUNTIME"].state = TaskStatus.SUCCEEDED
        eng.store.save_session(self.session)
        e1_state = {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "plan": {"revision_seq": 1, "groups": self.groups, "published_plan": self.published},
            "dispatched": {},
            "pending_deliveries": {},
            "last_e12_report": None,
            "paused_by_control": False,
            "acceptance_contract": self.contract.model_dump(mode="json"),
        }
        eng._save_e1_e8_state(PROJECT, e1_state)
        self.assertEqual(eng._activate_xintegr_locked(self.session), [])
        self.assertEqual(self.session.tasks[STATIC_SEAM_CHECKPOINT_ID].state, TaskStatus.PENDING)

        res_bad = eng.audit_and_project_seam_receipts(
            PROJECT,
            [tampered_digest.model_dump(mode="json")],
            head_tree_sha256="d" * 40,
            require_real=True,
        )
        self.assertEqual(res_bad["accepted"], [])
        self.assertEqual(res_bad["rejected"][0]["code"], ERR_SEAM_RUNNER_DIGEST_UNTRUSTED)
        reloaded = eng.store.load_session(PROJECT)
        self.assertEqual(reloaded.tasks[STATIC_SEAM_CHECKPOINT_ID].state, TaskStatus.PENDING)

        res_ok = eng.audit_and_project_seam_receipts(
            PROJECT,
            [good_rec.model_dump(mode="json")],
            head_tree_sha256="d" * 40,
            require_real=True,
        )
        self.assertEqual(res_ok["accepted"], [STATIC_SEAM_CHECKPOINT_ID])
        self.assertEqual(res_ok["rejected"], [])
        reloaded_ok = eng.store.load_session(PROJECT)
        self.assertEqual(reloaded_ok.tasks[STATIC_SEAM_CHECKPOINT_ID].state, TaskStatus.SUCCEEDED)

    def test_arch_xintegr_requires_audited_delegated_receipt_under_seams(self) -> None:
        """Under executable_xinteg_enabled + seams, arch XINTEG nodes (e.g. XINTEG-M01-M04)
        are never rubber-stamped, yet project to SUCCEEDED once all covering groups are
        MILESTONE_ACTIVE with audited V6.XINTEG.<nid>.* PASS checks — preventing pilot-gate deadlock.
        """
        eng = OrchestratorEngine(
            {
                "state_root": str(self.tmp / "orch_pilot_state"),
                "workspace_root": str(self.tmp / "orch_pilot_ws"),
                "handoff_root": str(self.tmp / "handoff"),
                "acceptance_governance": {
                    "new_project_basis_version": "acceptance-basis/v3",
                    "executable_xinteg_enabled": True,
                },
            },
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        arch_xid = "XINTEG-M01-M04"
        self.session.tasks["SYS-001"].state = TaskStatus.SUCCEEDED
        self.session.tasks[arch_xid] = TaskRecord(
            task_id=arch_xid,
            title="模块跨接缝",
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_2",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=["SYS-001"],
            writable_paths=[],
        )
        self.session.tasks[STATIC_SEAM_CHECKPOINT_ID] = TaskRecord(
            task_id=STATIC_SEAM_CHECKPOINT_ID,
            title="静态接缝检查点",
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P0",
            depends_on=["SYS-001"],
            writable_paths=[],
        )
        eng.store.save_session(self.session)
        arch_payload = {
            "spec_version": SPEC,
            "xintegr": [
                {"node_id": arch_xid, "title": "M01×M04", "module_ids": ["M01"], "trigger_task_ids": ["SYS-001"], "checks": ["SYM"]},
                {"node_id": STATIC_SEAM_CHECKPOINT_ID, "title": "STATIC", "module_ids": ["M01"], "trigger_task_ids": ["SYS-001"], "checks": []},
            ],
        }
        eng._get_architecture = lambda _pid, _sv=None: arch_payload  # type: ignore[method-assign]

        # 1) Without MILESTONE_ACTIVE delegated receipt carrying V6.XINTEG.XINTEG-M01-M04.* PASS -> must NOT activate.
        e1_no_rcpt = {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "plan": {
                "revision_seq": 1,
                "groups": {"TG-M01": {"group_id": "TG-M01", "task_ids": ["SYS-001"]}},
                "published_plan": self.published,
            },
            "dispatched": {"TG-M01": {"status": "MILESTONE_ACTIVE", "receipt": {"verdict": "TECH_ACCEPTED", "verification_mode": "delegated_receipt", "verification": []}}},
        }
        self.assertEqual(eng._activate_xintegr_locked(self.session, e1_state=e1_no_rcpt), [])
        self.assertEqual(self.session.tasks[arch_xid].state, TaskStatus.PENDING)
        self.assertEqual(self.session.tasks[STATIC_SEAM_CHECKPOINT_ID].state, TaskStatus.PENDING)

        # 2) With audited delegated receipt proving V6.XINTEG.XINTEG-M01-M04.4 PASS -> arch node activates,
        #    while compiled seam checkpoint XINTEG-STATIC-01 still stays PENDING!
        e1_pass = {
            **e1_no_rcpt,
            "dispatched": {
                "TG-M01": {
                    "status": "MILESTONE_ACTIVE",
                    "receipt": {
                        "verdict": "TECH_ACCEPTED",
                        "verification_mode": "delegated_receipt",
                        "verification": [
                            {"name": f"V6.XINTEG.{arch_xid}.4", "status": "PASS", "evidence_ref": "total-verify:x:1"}
                        ],
                    },
                }
            },
        }
        activated = eng._activate_xintegr_locked(self.session, e1_state=e1_pass)
        self.assertEqual(activated, [arch_xid])
        self.assertEqual(self.session.tasks[arch_xid].state, TaskStatus.SUCCEEDED)
        self.assertEqual(self.session.tasks[STATIC_SEAM_CHECKPOINT_ID].state, TaskStatus.PENDING)


if __name__ == "__main__":
    unittest.main()

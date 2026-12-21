"""Comprehensive tests for Milestone A0b (v2.4 blueprint §3.3, §4.1, §7.1, §9).

Covers:
- A0b-1: seam_scenario/v1 schema & loader (isolated from single-req_id scenario_policy),
         scenario_managed attribution, G2 approval blocking on missing seam scenario,
         HTML vertical-slice pilot (2 SYS + 1 system_interaction_matrix) executing
         SEAM.REPLAY.CROSS_MODULE with real Python replay harness, BOTH local repo_path
         and remote ArtifactBlobStore tree_archive_ref extraction paths, and adversarial
         R5-5 test (L3 PASS vs L2 local re-run FAIL -> ERR_L2_SEAM_RERUN_DISAGREEMENT).
- A0b-2: change_request/v2 dual extra="forbid" compatibility on ChangeRequest &
         DeltaRfcInput, plus manual build_and_export_change_request_v2 distinguishing
         seam_verified / solo_and_merged / solo_only.

Note: uses deterministic local fixtures, temp Git/SQLite repos, and a Python replay
harness (no real API).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

import yaml

from deliberation.schemas import DeltaRfcInput
from execution_plane.total_merger import TotalMerger
from orchestrator.acceptance_compiler import (
    REPLAY_SEAM_CHECKPOINT_ID,
    compile_acceptance_contract,
)
from orchestrator.change_request import build_and_export_change_request_v2
from orchestrator.engine import OrchestratorEngine
from se_contracts.seam_governance import (
    ERR_L2_SEAM_RERUN_DISAGREEMENT,
    SeamReceiptStatus,
    SeamScenarioSpec,
)
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.integration import TotalPackageStatus
from se_contracts.protocol import ArtifactBlobStore
from se_contracts.release_plan import approved_scenario_files, l3_task_edges, publish_plan
from se_contracts.scenario_policy import build_coverage
from se_contracts.scenario_runner import load_seam_scenarios
from se_contracts.schemas import (
    ApprovalSignature,
    ArtRequirements,
    AudioRequirements,
    CanonRegistry,
    ChangeRequest,
    EventContractItem,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
    ProjectState,
    ScenarioExpect,
    ScenarioStep,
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
    extract_tree_from_delivery,
    l2_independent_rerun_hard_replay_seams,
    pack_tree_archive,
)
from se_contracts.write_scope import get_seam_scenario_dir, is_seam_scenario_path

REPO_ROOT = Path(__file__).resolve().parents[1]
PROJECT = "a0b-pilot"
SPEC = "v1.0.0"

SEAM_SCENARIO_REL = f"{get_seam_scenario_dir(REPLAY_SEAM_CHECKPOINT_ID)}index.yaml"

GOOD_HTML = """<!doctype html>
<html><body>
  <button data-testid="game-start" type="button">开始</button>
  <output data-testid="game-state" data-game-state="playing"></output>
  <script type="module" src="./src/main.js"></script>
</body></html>
"""

GOOD_MAIN_JS = """
const btn = document.querySelector('[data-testid="game-start"]');
const stateEl = document.querySelector('[data-testid="game-state"]');
const STATES = ['playing', 'won', 'lost'];
if (btn && stateEl) {
  btn.addEventListener('click', () => { stateEl.dataset.gameState = 'won'; });
}
export const ST = ['ST_DOOR_OPEN', 'ST_LOCK_ACTIVE'];
export const _ALL = STATES;
"""

# Real Python replay harness reading game/src/arbitration_policy.json
REPLAY_SCRIPT = r"""
import json, sys
from pathlib import Path

scen = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
policy_path = Path("game/src/arbitration_policy.json")
if not policy_path.is_file():
    print(json.dumps({
        "passed": False,
        "scenario_id": scen["scenario_id"],
        "checkpoint_id": scen["checkpoint_id"],
        "covers": scen["covers"],
        "errors": ["missing arbitration_policy.json"],
    }))
    sys.exit(0)
policy = json.loads(policy_path.read_text(encoding="utf-8"))
expected = scen["expect"].get("final_state", {}).get("ST_DOOR_OPEN")
actual = policy.get("door_open_on_concurrent_lock")
ok = (actual == expected)
print(json.dumps({
    "passed": ok,
    "scenario_id": scen["scenario_id"],
    "checkpoint_id": scen["checkpoint_id"],
    "covers": scen["covers"],
    "errors": [] if ok else [f"arbitration mismatch: actual={actual} expected={expected}"],
}))
"""

SEAM_SCENARIO_YAML = yaml.safe_dump(
    {
        "scenarios": [
            {
                "schema_version": "seam_scenario/v1",
                "scenario_id": "SEAM-SCN-01",
                "checkpoint_id": REPLAY_SEAM_CHECKPOINT_ID,
                "req_ids": ["SYS-001", "SYS-002"],
                "covers": ["SEAM-MATRIX-01"],
                "title": "同帧关锁与开门并发仲裁",
                "initial_state": {"ST_DOOR_OPEN": False, "ST_LOCK_ACTIVE": False},
                "steps": [{"frame": 1, "actions": [{"input": "IN_TOGGLE"}]}],
                "expect": {"final_state": {"ST_DOOR_OPEN": False}},
            }
        ]
    },
    allow_unicode=True,
    sort_keys=False,
)

SIMPLE_SYS_SCENARIO_YAML = yaml.safe_dump(
    {
        "scenarios": [
            {
                "schema_version": "scenario/v1",
                "scenario_id": "SCN-BASIC-01",
                "req_id": "SYS-001",
                "covers": ["SYS-001-AC1"],
                "initial_state": {"ST_DOOR_OPEN": False},
                "steps": [{"frame": 1, "actions": [{"input": "IN_TOGGLE"}]}],
                "expect": {"final_state": {"ST_DOOR_OPEN": True}},
            }
        ]
    },
    allow_unicode=True,
    sort_keys=False,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit_files(repo: Path, files: Dict[str, str], msg: str) -> tuple[str, str]:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", "HEAD^{tree}")


def _make_pilot_bundle_and_session(replay_cmd: str) -> tuple[HandoffBundle, SessionState, Dict[str, Any]]:
    manifest = Manifest(
        contract_version="layer1-handoff/v1.2",
        project_id=PROJECT,
        spec_version=SPEC,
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
    )
    gdd = GddIndex(
        schema_version="gdd_index/v1",
        source_document="gdd/master_gdd.md",
        modules=[
            GddModule(gdd_id="GDD-M01", title="门控", pillar_origin="system", anchor_heading="## 1"),
            GddModule(gdd_id="GDD-M02", title="安全锁", pillar_origin="system", anchor_heading="## 2"),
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
                concurrent_trigger="同帧触发开门与上锁",
                resolution_rule="安全锁优先，门保持关闭。",
            )
        ],
        stage_deliverables=[
            SystemDeliverable(
                req_id="SYS-001",
                tree_path="SYSTEMS/SYS-001",
                title="门控",
                linked_gdd_ref="GDD-M01",
                priority="P0",
                exposed_state_ids=[StateDef(id="ST_DOOR_OPEN", value_type="bool", meaning="门开")],
                emitted_event_ids=[EventDef(id="EVT_DOOR_TOGGLE", meaning="门切换")],
                acceptance_criteria=["[SYS-001-AC1][HARD] 开关门确定性切换。"],
            ),
            SystemDeliverable(
                req_id="SYS-002",
                tree_path="SYSTEMS/SYS-002",
                title="安全锁",
                linked_gdd_ref="GDD-M02",
                priority="P0",
                exposed_state_ids=[StateDef(id="ST_LOCK_ACTIVE", value_type="bool", meaning="锁生效")],
                emitted_event_ids=[EventDef(id="EVT_LOCK_SET", meaning="上锁")],
                acceptance_criteria=["[SYS-002-AC1][HARD] 锁激活后阻止开门。"],
            ),
        ],
    )
    bundle = HandoffBundle(
        source_dir="fixtures/a0b",
        manifest=manifest,
        master_gdd_markdown="# A0b pilot",
        gdd_index=gdd,
        canon_registry=CanonRegistry(schema_version="canon/v1", project_id=PROJECT, entries=[]),
        system_requirements=sys_table,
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
    )
    se = StateEventsContract(
        source_sha256="b" * 64,
        states=[
            StateContractItem(id="ST_DOOR_OPEN", value_type="bool", owner_req="SYS-001", meaning="门开"),
            StateContractItem(id="ST_LOCK_ACTIVE", value_type="bool", owner_req="SYS-002", meaning="锁生效"),
        ],
        events=[
            EventContractItem(id="EVT_DOOR_TOGGLE", owner_req="SYS-001", meaning="门切换"),
            EventContractItem(id="EVT_LOCK_SET", owner_req="SYS-002", meaning="上锁"),
        ],
        inputs=[],
    )
    tasks = {
        "TECH-001": TaskRecord(
            task_id="TECH-001", title="骨架", kind=TaskKind.TECH, dev_stage="DEV_STAGE_1",
            role="ROLE_TECH_LEAD", priority="P0", depends_on=[], writable_paths=["game/"],
        ),
        "SYS-001": TaskRecord(
            task_id="SYS-001", title="门控", kind=TaskKind.SYS, req_id="SYS-001", gdd_ref="GDD-M01",
            dev_stage="DEV_STAGE_2", role="ROLE_SYS_DEV", priority="P0", depends_on=["TECH-001"],
            writable_paths=["game/src/modules/sys-001/"],
        ),
        "SYS-002": TaskRecord(
            task_id="SYS-002", title="安全锁", kind=TaskKind.SYS, req_id="SYS-002", gdd_ref="GDD-M02",
            dev_stage="DEV_STAGE_2", role="ROLE_SYS_DEV", priority="P0", depends_on=["TECH-001"],
            writable_paths=["game/src/modules/sys-002/"],
        ),
        "INTEG-RUNTIME": TaskRecord(
            task_id="INTEG-RUNTIME", title="联调", kind=TaskKind.SYS, dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD", priority="P0", depends_on=["TECH-001", "SYS-001", "SYS-002"],
            writable_paths=["game/index.html", "game/src/main.js"],
        ),
        "QA-FINAL": TaskRecord(
            task_id="QA-FINAL", title="终检", kind=TaskKind.QA_FINAL, dev_stage="DEV_STAGE_4",
            role="ROLE_QA_INTEG", priority="P0", depends_on=["INTEG-RUNTIME"], writable_paths=[],
        ),
    }
    tp = TechProfile(engine_plugin_id="html5-web")
    tp.runtime_harness["scenario_replay"] = replay_cmd
    session = SessionState(
        project_id=PROJECT,
        spec_version=SPEC,
        scope_tier="vertical_slice",
        handoff_dir="fixtures/a0b",
        canonical_sha256=manifest.canonical_sha256,
        tech_profile=tp,
        state_events=se,
        tasks=tasks,
    )
    groups = {
        "TG-BOOTSTRAP-TECH": {"group_id": "TG-BOOTSTRAP-TECH", "required": True, "task_ids": ["TECH-001"], "depends_on": []},
        "TG-GDD-M01": {"group_id": "TG-GDD-M01", "required": True, "task_ids": ["SYS-001"], "depends_on": ["TG-BOOTSTRAP-TECH"]},
        "TG-GDD-M02": {"group_id": "TG-GDD-M02", "required": True, "task_ids": ["SYS-002"], "depends_on": ["TG-BOOTSTRAP-TECH"]},
        "TG-INTEG-RUNTIME": {"group_id": "TG-INTEG-RUNTIME", "required": True, "task_ids": ["INTEG-RUNTIME"], "depends_on": ["TG-GDD-M01", "TG-GDD-M02"]},
    }
    return bundle, session, groups


class TestA0bSeamReplayAndL2Rerun(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="a0b_seam_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.replay_cmd = f'"{sys.executable}" game/tools/seam_replay.py {{scenario_file}}'
        self.bundle, self.session, self.groups = _make_pilot_bundle_and_session(self.replay_cmd)
        self.contract = compile_acceptance_contract(
            self.session,
            self.bundle,
            self.groups,
            active_seam_scenarios={"SEAM-MATRIX-01": [SEAM_SCENARIO_REL]},
        )
        self.check_config = {
            "config_sha256": "c" * 64,
            "check_version": "orch-check/1.0.0",
            "registry_schema_version": "execution-check-registry/v1",
            "registry_version": "1.0.1",
            "registry_sha256": "r" * 64,
            "checks": [],
        }

    def _frozen_files(self, *, include_seam: bool = True) -> Dict[str, Dict[str, str]]:
        import hashlib

        files: Dict[str, Dict[str, str]] = {}
        for rel in ("game/tests/scenarios/sys-001/index.yaml", "game/tests/scenarios/sys-002/index.yaml"):
            content = SIMPLE_SYS_SCENARIO_YAML
            files[rel] = {"content": content, "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}
        if include_seam:
            files[SEAM_SCENARIO_REL] = {
                "content": SEAM_SCENARIO_YAML,
                "sha256": hashlib.sha256(SEAM_SCENARIO_YAML.encode("utf-8")).hexdigest(),
            }
        return files

    def _publish(self, files: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
        task_edges = l3_task_edges({tid: list(t.depends_on) for tid, t in self.session.tasks.items()})
        approval = {
            "version": 1,
            "approved_by": "human_director",
            "approved_at": "2026-12-21T00:00:00Z",
            "manifest_sha256": stable_json_sha256(files),
            "files": files,
        }
        return publish_plan(
            self.session,
            {"revision_seq": 1, "groups": self.groups, "task_edges": task_edges},
            bundle=self.bundle,
            check_config=self.check_config,
            scenario_approval=approval,
            acceptance_contract=self.contract,
            seam_checkpoints=self.contract.seam_checkpoints,
            trusted_seam_runner_digests=self.contract.trusted_seam_runner_digests,
        )

    def test_seam_scenario_schema_isolation_and_g2_approval_gate(self) -> None:
        self.assertTrue(is_seam_scenario_path(SEAM_SCENARIO_REL))
        self.assertFalse(is_seam_scenario_path("game/tests/scenarios/sys-001/index.yaml"))
        # Must reject < 2 req_ids
        with self.assertRaises(ValueError):
            SeamScenarioSpec(
                scenario_id="BAD",
                checkpoint_id=REPLAY_SEAM_CHECKPOINT_ID,
                req_ids=["SYS-001"],
                covers=["SEAM-MATRIX-01"],
                expect=ScenarioExpect(final_state={"ST_DOOR_OPEN": False}),
            )

        # Separate loader reads seam scenarios cleanly
        scen_path = self.tmp / SEAM_SCENARIO_REL
        scen_path.parent.mkdir(parents=True, exist_ok=True)
        scen_path.write_text(SEAM_SCENARIO_YAML, encoding="utf-8")
        loaded, digests = load_seam_scenarios(self.tmp, REPLAY_SEAM_CHECKPOINT_ID)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(digests[SEAM_SCENARIO_REL], compute_file_sha256(scen_path))

        # Single-req_id scenario_policy ignores seam directory completely
        cov = build_coverage([], self.bundle.system_requirements.stage_deliverables[0], self.session.state_events)
        self.assertEqual(cov["status"], "gaps")

        # Missing seam scenario file in G2 approval MUST block approved_scenario_files()
        pub_missing = self._publish(self._frozen_files(include_seam=False))
        self.assertIsNone(approved_scenario_files(pub_missing))

        pub_ok = self._publish(self._frozen_files(include_seam=True))
        approved = approved_scenario_files(pub_ok)
        self.assertIsNotNone(approved)
        assert approved is not None
        self.assertIn(SEAM_SCENARIO_REL, approved)

    def test_end_to_end_replay_dual_tree_extraction_and_adversarial_l2_rerun(self) -> None:
        files_map = self._frozen_files(include_seam=True)
        published = self._publish(files_map)
        blob_store = ArtifactBlobStore(self.tmp / "blobs")
        merger = TotalMerger(
            self.tmp / "state",
            blob_store=blob_store,
            release_plan_provider=lambda _p, _s: {"groups": self.groups, "published_plan": published},
            seam_build_smoke_runner=lambda _wd: {"result": "PASS", "run_mode": "REAL"},
        )
        row = merger._ensure_integration(PROJECT, SPEC, session=self.session, bundle=self.bundle)
        repo = Path(row["repo_path"])
        good_commit, good_tree = _commit_files(
            repo,
            {
                "game/index.html": GOOD_HTML,
                "game/src/main.js": GOOD_MAIN_JS,
                "game/tools/seam_replay.py": REPLAY_SCRIPT,
                "game/src/arbitration_policy.json": json.dumps({"door_open_on_concurrent_lock": False}),
            },
            "good arbitration",
        )
        merger.store.update_integration(PROJECT, SPEC, head_commit=good_commit, head_tree=good_tree)
        for gid in sorted(self.groups):
            merger.store.insert_package(
                {
                    "project_id": PROJECT,
                    "spec_version": SPEC,
                    "group_id": gid,
                    "package_sha256": stable_json_sha256({"gid": gid, "c": good_commit}),
                    "status": TotalPackageStatus.MERGED.value,
                    "candidate_commit": good_commit,
                    "candidate_tree": good_tree,
                    "payload": {
                        "session": self.session.model_dump(mode="json"),
                        "bundle": self.bundle.model_dump(mode="json"),
                        "group_entry": self.groups[gid],
                    },
                }
            )

        recs = merger.run_pending_seams(PROJECT, SPEC, replay_cmd=self.replay_cmd)
        by_cp = {r["checkpoint_id"]: r for r in recs}
        self.assertEqual(by_cp[REPLAY_SEAM_CHECKPOINT_ID]["status"], SeamReceiptStatus.PASS.value)
        self.assertEqual(
            by_cp[REPLAY_SEAM_CHECKPOINT_ID]["scenario_digests"][SEAM_SCENARIO_REL],
            files_map[SEAM_SCENARIO_REL]["sha256"],
        )

        # Dual tree acquisition paths: local repo_path AND remote ArtifactBlobStore archive
        archive_ref, archive_sha = pack_tree_archive(repo, good_commit, blob_store)
        delivery = {
            "repo_path": str(repo),
            "head_commit": good_commit,
            "head_tree": good_tree,
            "tree_archive_ref": archive_ref,
            "tree_archive_sha256": archive_sha,
        }
        dest_local = self.tmp / "extract_local"
        _, tree_local = extract_tree_from_delivery(delivery, dest_local, prefer_archive=False)
        self.assertEqual(tree_local, good_tree)
        self.assertTrue((dest_local / "game" / "src" / "arbitration_policy.json").is_file())

        dest_arch = self.tmp / "extract_arch"
        _, tree_arch = extract_tree_from_delivery(
            delivery, dest_arch, blob_store=blob_store, prefer_archive=True
        )
        self.assertEqual(tree_arch, good_tree)
        self.assertTrue((dest_arch / "game" / "src" / "arbitration_policy.json").is_file())

        # L2 mandatory local re-run PASSES on good tree (both archive & local)
        ok_good, err_good, detail_good = l2_independent_rerun_hard_replay_seams(
            project_id=PROJECT,
            spec_version=SPEC,
            delivery=delivery,
            published_plan=published,
            l3_seam_receipts=[r["receipt"] for r in recs],
            session=self.session,
            bundle=self.bundle,
            replay_cmd=self.replay_cmd,
            blob_store=blob_store,
            prefer_archive=True,
        )
        self.assertTrue(ok_good, detail_good)
        self.assertIsNone(err_good)
        self.assertIn(REPLAY_SEAM_CHECKPOINT_ID, detail_good["checked_checkpoints"])

        # Adversarial R5-5 test: tree violates HARD arbitration rule, yet forged L3 receipt says PASS
        bad_commit, bad_tree = _commit_files(
            repo,
            {"game/src/arbitration_policy.json": json.dumps({"door_open_on_concurrent_lock": True})},
            "violate lock priority",
        )
        bad_archive_ref, bad_archive_sha = pack_tree_archive(repo, bad_commit, blob_store)
        bad_delivery = {
            "repo_path": str(repo),
            "head_commit": bad_commit,
            "head_tree": bad_tree,
            "tree_archive_ref": bad_archive_ref,
            "tree_archive_sha256": bad_archive_sha,
        }
        forged_l3_receipt = dict(by_cp[REPLAY_SEAM_CHECKPOINT_ID]["receipt"])
        forged_l3_receipt["head_commit"] = bad_commit
        forged_l3_receipt["head_tree_sha256"] = bad_tree
        forged_l3_receipt["status"] = "PASS"
        forged_l3_receipt["verdict"] = "PASS"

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
        self.session.project_state = ProjectState.AWAITING_RELEASE
        eng.store.save_session(self.session)
        state = {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "plan": {"revision_seq": 1, "groups": self.groups, "published_plan": published},
            "dispatched": {},
            "pending_deliveries": {},
            "last_e12_report": None,
            "paused_by_control": False,
            "acceptance_contract": self.contract.model_dump(mode="json"),
        }
        eng._save_e1_e8_state(PROJECT, state)
        eng._get_bundle = lambda _s: self.bundle  # type: ignore[method-assign]
        res = eng._project_l3_completion(
            PROJECT,
            self.session,
            state,
            {
                "state": "RELEASED",
                "head_commit": bad_commit,
                "head_tree": bad_tree,
                "final_delivery": bad_delivery,
                "seam_receipts": [forged_l3_receipt],
            },
            {"head_commit": bad_commit, "head_tree": bad_tree, "passed": True},
            {"state": "RELEASED"},
            "2026-12-21T00:00:00Z",
        )
        self.assertTrue(res.get("rejected"))
        self.assertEqual(res.get("error_code"), ERR_L2_SEAM_RERUN_DISAGREEMENT)
        self.assertNotEqual(self.session.project_state, ProjectState.RELEASED)
        self.assertIn("l2_seam_rerun_disagreement", state)
        self.assertEqual(res["detail"]["l3_receipt"]["verdict"], "PASS")
        self.assertEqual(res["detail"]["l2_receipt"]["verdict"], "FAIL")


class TestA0bChangeRequestV2(unittest.TestCase):
    def test_dual_schema_v1_v2_extra_forbid_and_manual_export(self) -> None:
        v1 = {
            "schema_version": "change_request/v1",
            "request_id": "CR-20261221-01",
            "project_id": PROJECT,
            "base_spec_version": SPEC,
            "trigger_source": "playtest_feedback",
            "impacted_req_ids": ["SYS-001"],
            "problem_statement": "old v1 issue",
            "requested_delta": "tweak rule",
        }
        self.assertEqual(ChangeRequest.model_validate(v1).schema_version, "change_request/v1")
        self.assertEqual(DeltaRfcInput.model_validate(v1).schema_version, "change_request/v1")

        # Unknown extra field must still be rejected by extra="forbid"
        with self.assertRaises(Exception):
            ChangeRequest.model_validate({**v1, "unexpected_field": 123})
        with self.assertRaises(Exception):
            DeltaRfcInput.model_validate({**v1, "unexpected_field": 123})

        tmp = Path(tempfile.mkdtemp(prefix="a0b_crv2_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        replay_cmd = f'"{sys.executable}" game/tools/seam_replay.py {{scenario_file}}'
        _bundle, session, groups = _make_pilot_bundle_and_session(replay_cmd)
        # SYS-001: seam_verified; SYS-002: FAILED; add ART-001: solo_only; NAR-001: solo_and_merged
        session.tasks["SYS-001"].state = TaskStatus.SUCCEEDED
        session.tasks["SYS-002"].state = TaskStatus.FAILED
        session.tasks["ART-001"] = TaskRecord(
            task_id="ART-001", title="图标", kind=TaskKind.ART, req_id="ART-001",
            dev_stage="DEV_STAGE_2", role="ROLE_ART_DEV", priority="P0", depends_on=[],
            writable_paths=["game/assets/art/"], state=TaskStatus.SUCCEEDED,
        )
        session.tasks["NAR-001"] = TaskRecord(
            task_id="NAR-001", title="文案", kind=TaskKind.NAR, req_id="NAR-001",
            dev_stage="DEV_STAGE_2", role="ROLE_NAR_DEV", priority="P0", depends_on=[],
            writable_paths=["game/data/narrative/"], state=TaskStatus.SUCCEEDED,
        )
        groups["TG-ART"] = {"group_id": "TG-ART", "required": True, "task_ids": ["ART-001"], "depends_on": []}
        groups["TG-NAR"] = {"group_id": "TG-NAR", "required": True, "task_ids": ["NAR-001"], "depends_on": []}
        e1_state = {
            "plan": {"groups": groups},
            "dispatched": {
                "TG-GDD-M01": {"status": "MILESTONE_ACTIVE"},
                "TG-NAR": {"status": "MILESTONE_ACTIVE"},
                "TG-ART": {"status": "DELIVERED"},
            },
        }
        seam_receipts = [
            {
                "receipt_id": "seam-rec-ok",
                "checkpoint_id": "XINTEG-STATIC-01",
                "status": "PASS",
                "group_revisions": {"TG-GDD-M01": 1},
            },
            {
                "receipt_id": "seam-rec-fail",
                "checkpoint_id": REPLAY_SEAM_CHECKPOINT_ID,
                "status": "FAILED",
                "check_records": [{"check_id": "SEAM.REPLAY.CROSS_MODULE", "result": "FAIL"}],
            },
        ]
        eng = OrchestratorEngine(
            {"state_root": str(tmp / "state"), "workspace_root": str(tmp / "ws"), "handoff_root": str(tmp / "h")},
            base_dir=REPO_ROOT,
            force_mock=True,
        )
        cr = build_and_export_change_request_v2(
            session,
            eng.store,
            impacted_req_ids=["SYS-002"],
            problem_statement="并发锁仲裁反复冲突",
            requested_delta="改为离散状态切换",
            e1_state=e1_state,
            seam_receipts=seam_receipts,
            escalation_context={"scope_kind": "seam_integration", "scope_id": REPLAY_SEAM_CHECKPOINT_ID},
            capability_boundary={"what_works_reliably": ["单模块门控"], "what_fails_reliably": ["并发锁仲裁"]},
        )
        self.assertEqual(cr.schema_version, "change_request/v2")
        self.assertEqual(cr.trigger_source, "verification_escalation")
        scopes = {p["req_id"]: p["verified_scope"] for p in cr.proven_capabilities}
        self.assertEqual(scopes["SYS-001"], "seam_verified")
        self.assertEqual(scopes["NAR-001"], "solo_and_merged")
        self.assertEqual(scopes["ART-001"], "solo_only")
        self.assertTrue(cr.unachievable_or_conflicting)
        # Round-trip through L1 DeltaRfcInput with extra="forbid"
        loaded_v2 = DeltaRfcInput.model_validate(cr.model_dump(mode="json"))
        self.assertEqual(loaded_v2.schema_version, "change_request/v2")
        self.assertEqual(len(loaded_v2.proven_capabilities), 3)


if __name__ == "__main__":
    unittest.main()

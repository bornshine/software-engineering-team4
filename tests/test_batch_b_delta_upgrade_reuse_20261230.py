"""Regression tests for Wave 2 Batch B (#09 version upgrade reuse 4-layer closed loop)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from uuid import uuid4

from execution_plane.remote import HttpProtocolRemote
from execution_plane.service import ExecutionService
from execution_plane.total_merger import TotalMerger
from execution_plane.total_verify import main_head, tree_files_of_commit
from orchestrator.architecture_planner import ArchitecturePlanResult, save_architecture
from orchestrator.e1_planner import build_e1_plan, group_is_ready
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.integration import (
    INTEGRATION_OWNER_EXECUTION,
    INTEGRATION_OWNER_ORCHESTRATOR,
    IntegrationError,
    TotalPackageStatus,
)
from se_contracts.schemas import (
    ArtifactFile,
    DecisionKind,
    ProjectState,
    SkipInfo,
    TaskStatus,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"


def _make_l2_engine(
    tmp: Path,
    *,
    integration_owner: str = INTEGRATION_OWNER_ORCHESTRATOR,
    cost_cap: float = 50.0,
    call_cap: int = 2000,
):
    channel = InMemoryExecutionChannel(blob_root=tmp / "blobs")
    cfg = {
        "state_root": str(tmp / "l2_state"),
        "workspace_root": str(tmp / "l2_ws"),
        "integration": {"owner": integration_owner},
        "budget": {
            "project_cost_cap": cost_cap,
            "project_call_cap": call_cap,
            "per_attempt_call_cap": 40,
        },
    }
    engine = OrchestratorEngine(
        cfg,
        base_dir=ROOT,
        force_mock=True,
        channel=channel,
        integration_owner=integration_owner,
    )
    return engine, channel


def _make_l3_service(tmp: Path, *, integration_owner: str = INTEGRATION_OWNER_EXECUTION):
    l3_state = tmp / "l3_state"
    l3_state.mkdir(parents=True, exist_ok=True)
    remote = HttpProtocolRemote(l3_state, blob_root=tmp / "blobs", shared_blob_mode=True, require_signature=False)
    service = ExecutionService(
        l3_state,
        remote=remote,
        integration_owner=integration_owner,
        force_mock=True,
    )
    return service


def _bridge_l2_to_l3(channel: InMemoryExecutionChannel, service: ExecutionService, session, bundle):
    """Deliver all unsent L2 events to L3 receive_protocol_event and return L3 outbox messages."""
    delivered = []
    for item in list(channel.sent_events):
        ev = item["event"]
        if ev["spec_version"] != session.spec_version:
            continue
        if ev["event_id"] in getattr(channel, "_bridged_ids", set()):
            continue
        if not hasattr(channel, "_bridged_ids"):
            channel._bridged_ids = set()
        res = service.receive_protocol_event(session, bundle, ev, item.get("attachment") or {})
        channel._bridged_ids.add(ev["event_id"])
        delivered.append(res)
    polled = service.poll_protocol_events(session, after_seq=0, limit=100)
    for msg in polled.get("messages") or []:
        ev = msg["event"]
        channel.push_from_execution(
            session.project_id,
            session.spec_version,
            ev["event_type"],
            ev["payload"],
            attachment=msg.get("attachment") or {},
            actor=ev.get("emitted_by") or "execution",
        )
        service.ack_protocol_event(session, ev["event_id"])
    return delivered


class TestBatchBDeltaUpgradeReuse(unittest.TestCase):
    def test_e1_planner_zero_text_and_guide_skip_landing_and_group_is_ready(self) -> None:
        with tempfile.TemporaryDirectory(prefix="batch_b_e1_") as td:
            tmp = Path(td)
            engine, _ = _make_l2_engine(tmp)
            engine.load_project(FIXTURE_V1)
            engine.apply_gate_decision("xiyou-nverguo", "G1", {})
            session = engine.get_session("xiyou-nverguo")
            bundle = engine._get_bundle(session)

            # Verify zero_player_text=True disables landing="required" for NAR tasks
            bundle.narrative_requirements.global_constraints["zero_player_text"] = True
            plan = build_e1_plan(session, bundle)
            for grp in plan["groups"].values():
                for tid, pol in (grp.get("item_policies") or {}).items():
                    if session.tasks[tid].kind.value == "NAR":
                        self.assertEqual(pol["landing"], "none", f"{tid} should skip landing when zero_player_text=True")

            # Verify group_is_ready: full-reused returns False; half-reused returns True
            boot = plan["groups"]["TG-BOOTSTRAP-TECH"]
            session.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
            session.tasks["TECH-001"].delta_tag = "REUSED"
            self.assertFalse(group_is_ready(session, boot, set()))

            # Half-reused production group (one REUSED+SUCCEEDED, others PENDING/READY)
            prod_gid = next(g for g, e in plan["groups"].items() if e["group_kind"] == "production" and len(e["task_ids"]) >= 2)
            prod_entry = plan["groups"][prod_gid]
            first_tid = prod_entry["task_ids"][0]
            session.tasks[first_tid].state = TaskStatus.SUCCEEDED
            session.tasks[first_tid].delta_tag = "REUSED"
            for other in prod_entry["task_ids"][1:]:
                session.tasks[other].state = TaskStatus.READY
            self.assertTrue(group_is_ready(session, prod_entry, {"TG-BOOTSTRAP-TECH"}))

            # Fully waived group returns False (does not enter normal LLM production dispatch)
            for tid in prod_entry["task_ids"]:
                session.tasks[tid].state = TaskStatus.SKIPPED
                session.tasks[tid].skip = SkipInfo(waiver=True, reason="test waiver")
            self.assertFalse(group_is_ready(session, prod_entry, {"TG-BOOTSTRAP-TECH"}))

    def test_r01_r02_full_and_half_reused_execution_mode_materialization_and_unlock(self) -> None:
        """R-01 + R-02: v1.0.0 merges TG-BOOTSTRAP-TECH & TG-GDD-M01 in L3 TotalMerger ->
        upgrade v1.1.0 -> L3 materializes TECH-001 into v1.1.0 repo with exact SHA-256 ->
        L2 verifies carried_merge_receipt -> TG-BOOTSTRAP-TECH MILESTONE_ACTIVE ->
        half-reused group dispatches without flipping REUSED tasks to RUNNING and L3 accepts parent_version."""
        with tempfile.TemporaryDirectory(prefix="batch_b_r01_r02_") as td:
            tmp = Path(td)
            engine, channel = _make_l2_engine(tmp, integration_owner=INTEGRATION_OWNER_EXECUTION)
            service = _make_l3_service(tmp, integration_owner=INTEGRATION_OWNER_EXECUTION)

            # Load v1.0.0 and confirm G1
            engine.load_project(FIXTURE_V1)
            engine.apply_gate_decision("xiyou-nverguo", "G1", {})
            sess_v1 = engine.get_session("xiyou-nverguo")
            bundle_v1 = engine._get_bundle(sess_v1)
            state_v1 = engine._load_e1_e8_state(sess_v1, bundle_v1)

            # Seed a real v1.0.0 TotalMerger repo commit for TG-BOOTSTRAP-TECH and TG-GDD-M01
            merger = service._get_total_merger(required=True)
            merger._ensure_integration("xiyou-nverguo", "v1.0.0", session=sess_v1, bundle=bundle_v1)
            repo_v1 = merger.repo_path("xiyou-nverguo", "v1.0.0")
            git_v1 = merger._git("xiyou-nverguo", "v1.0.0")

            # Write TECH-001 files into v1.0.0 TotalMerger repo and record MERGED
            tech_rel = "game/index.html"
            tech_bytes = b"<!doctype html><html><body>v1 tech skeleton</body></html>\n"
            (repo_v1 / tech_rel).parent.mkdir(parents=True, exist_ok=True)
            (repo_v1 / tech_rel).write_bytes(tech_bytes)
            tech_sha = hashlib.sha256(tech_bytes).hexdigest()
            git_v1._run_git(["add", "-A"])
            git_v1._run_git(["commit", "-m", "v1 tech merge"])
            tech_commit_v1 = main_head(git_v1)
            tech_tree_v1 = tree_files_of_commit(git_v1, tech_commit_v1)

            merger.store.insert_package({
                "project_id": "xiyou-nverguo",
                "spec_version": "v1.0.0",
                "group_id": "TG-BOOTSTRAP-TECH",
                "package_sha256": stable_json_sha256({"v": 1, "g": "TG-BOOTSTRAP-TECH"}),
                "candidate_id": str(uuid4()),
                "merge_revision": 1,
                "status": TotalPackageStatus.MERGED.value,
                "integration_base": tech_commit_v1,
                "candidate_commit": tech_commit_v1,
                "candidate_tree": tech_commit_v1,
                "receipt": {"verification_mode": "real", "tree_files": tech_tree_v1},
                "payload": {},
            })

            # Also merge one NAR task in v1.0.0 that remains unchanged in v1.1.0 (for half-reused group R-02)
            diff_v2 = load_handoff_bundle(FIXTURE_V2).diff_summary
            unchanged_ids = set(diff_v2.changes.unchanged_ids)
            reused_prod_tid = None
            reused_prod_gid = None
            for gid, entry in state_v1["plan"]["groups"].items():
                if entry["group_kind"] != "production":
                    continue
                for tid in entry["task_ids"]:
                    t = sess_v1.tasks[tid]
                    if (t.req_id in unchanged_ids or tid in unchanged_ids) and len(entry["task_ids"]) >= 2:
                        reused_prod_tid = tid
                        reused_prod_gid = gid
                        break
                if reused_prod_tid:
                    break
            self.assertIsNotNone(reused_prod_tid, "Fixture v1.1.0 should have an unchanged production task")

            prod_task_v1 = sess_v1.tasks[reused_prod_tid]
            prod_scope_dir = prod_task_v1.writable_paths[0].rstrip("/")
            prod_rel = f"{prod_scope_dir}/index.yaml"
            prod_bytes = b"items:\n  - id: N1\n    speaker: narrator\n    text: ok\n"
            (repo_v1 / prod_rel).parent.mkdir(parents=True, exist_ok=True)
            (repo_v1 / prod_rel).write_bytes(prod_bytes)
            prod_sha = hashlib.sha256(prod_bytes).hexdigest()
            git_v1._run_git(["add", "-A"])
            git_v1._run_git(["commit", "-m", f"v1 {reused_prod_gid} merge"])
            prod_commit_v1 = main_head(git_v1)
            prod_tree_v1 = tree_files_of_commit(git_v1, prod_commit_v1)

            merger.store.insert_package({
                "project_id": "xiyou-nverguo",
                "spec_version": "v1.0.0",
                "group_id": reused_prod_gid,
                "package_sha256": stable_json_sha256({"v": 1, "g": reused_prod_gid}),
                "candidate_id": str(uuid4()),
                "merge_revision": 1,
                "status": TotalPackageStatus.MERGED.value,
                "integration_base": tech_commit_v1,
                "candidate_commit": prod_commit_v1,
                "candidate_tree": prod_commit_v1,
                "receipt": {"verification_mode": "real", "tree_files": prod_tree_v1},
                "payload": {},
            })

            # Mark TG-BOOTSTRAP-TECH and reused_prod_gid MILESTONE_ACTIVE in L2 v1.0.0
            sess_v1.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
            sess_v1.tasks["TECH-001"].last_commit = tech_commit_v1
            sess_v1.tasks["TECH-001"].artifacts = [ArtifactFile(path=tech_rel, sha256=tech_sha)]
            prod_task_v1.state = TaskStatus.SUCCEEDED
            prod_task_v1.last_commit = prod_commit_v1
            prod_task_v1.artifacts = [ArtifactFile(path=prod_rel, sha256=prod_sha)]
            state_v1["dispatched"]["TG-BOOTSTRAP-TECH"] = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "status": "MILESTONE_ACTIVE",
                "task_ids": ["TECH-001"],
                "receipt": {"candidate_commit": tech_commit_v1, "candidate_tree": tech_commit_v1, "tree_files": tech_tree_v1, "verification_mode": "real"},
            }
            state_v1["dispatched"][reused_prod_gid] = {
                "group_id": reused_prod_gid,
                "status": "MILESTONE_ACTIVE",
                "task_ids": list(state_v1["plan"]["groups"][reused_prod_gid]["task_ids"]),
                "receipt": {"candidate_commit": prod_commit_v1, "candidate_tree": prod_commit_v1, "tree_files": prod_tree_v1, "verification_mode": "real"},
            }
            engine._save_e1_e8_state("xiyou-nverguo", state_v1)
            engine.store.save_session(sess_v1)

            # Upgrade v1.0.0 -> v1.1.0
            sess_v2, mode = engine.load_project(FIXTURE_V2)
            self.assertEqual(mode, "UPGRADE")
            self.assertEqual(sess_v2.spec_version, "v1.1.0")
            self.assertEqual(sess_v2.parent_version, "v1.0.0")
            self.assertEqual(sess_v2.tasks["TECH-001"].state, TaskStatus.SUCCEEDED)
            self.assertEqual(sess_v2.tasks["TECH-001"].delta_tag, "REUSED")

            # Verify L2 persisted carried_reused_tasks credentials and did NOT self-activate in execution mode
            bundle_v2 = engine._get_bundle(sess_v2)
            state_v2 = engine._load_e1_e8_state(sess_v2, bundle_v2)
            self.assertIn("TECH-001", state_v2.get("carried_reused_tasks") or {})
            self.assertNotIn("TG-BOOTSTRAP-TECH", state_v2.get("dispatched") or {})

            # Wave 1 dispatch on v1.1.0: L2 sends 0-Token carried-baseline grant for TG-BOOTSTRAP-TECH to L3
            d1 = engine.dispatch_ready_groups("xiyou-nverguo")
            self.assertIn("TG-BOOTSTRAP-TECH", d1["dispatched_groups"])
            state_after_d1 = engine._load_e1_e8_state(engine.get_session("xiyou-nverguo"), bundle_v2)
            self.assertEqual(state_after_d1["dispatched"]["TG-BOOTSTRAP-TECH"]["status"], "DISPATCHED")
            self.assertTrue(state_after_d1["dispatched"]["TG-BOOTSTRAP-TECH"].get("carried_baseline"))
            self.assertEqual(engine.get_session("xiyou-nverguo").budget.calls_reserved, 0)

            # Bridge to L3: L3 accepts parent_version="v1.0.0", materializes TECH-001 into v1.1.0 repo, emits carried_merge_receipt
            _bridge_l2_to_l3(channel, service, engine.get_session("xiyou-nverguo"), bundle_v2)
            repo_v2 = merger.repo_path("xiyou-nverguo", "v1.1.0")
            self.assertTrue((repo_v2 / tech_rel).is_file(), "TECH-001 file must exist in v1.1.0 TotalMerger repo")
            self.assertEqual(compute_file_sha256(repo_v2 / tech_rel), tech_sha)
            self.assertIn("TG-BOOTSTRAP-TECH", merger.merged_groups("xiyou-nverguo", "v1.1.0"))
            # Verify cryptographic release history passes on the materialized v1.1.0 commit!
            from execution_plane.release_evidence import verify_release_history
            git_v2 = merger._git("xiyou-nverguo", "v1.1.0")
            v2_head = main_head(git_v2)
            v2_pkgs = merger.store.list_packages("xiyou-nverguo", "v1.1.0")
            verify_release_history(git_v2, v2_head, v2_pkgs)

            # L2 syncs carried_merge_receipt -> TG-BOOTSTRAP-TECH becomes MILESTONE_ACTIVE
            sync_res = engine.sync_execution("xiyou-nverguo")
            self.assertIn("TG-BOOTSTRAP-TECH", sync_res["received_deliveries"])
            state_synced = engine._load_e1_e8_state(engine.get_session("xiyou-nverguo"), bundle_v2)
            self.assertEqual(state_synced["dispatched"]["TG-BOOTSTRAP-TECH"]["status"], "MILESTONE_ACTIVE")
            self.assertTrue(state_synced["dispatched"]["TG-BOOTSTRAP-TECH"].get("carried_merge_receipt"))

            # Wave 2 dispatch on v1.1.0: downstream production groups unlock (no missing_active_groups!)
            d2 = engine.dispatch_ready_groups("xiyou-nverguo")
            self.assertIn(reused_prod_gid, d2["dispatched_groups"])
            self.assertNotIn("TG-BOOTSTRAP-TECH", ((d2.get("dispatch_blockers") or {}).get(reused_prod_gid) or {}).get("missing_active_groups") or [])

            # If reused_prod_tid was reused in v1.1.0, assert L2 did NOT flip it to RUNNING and L3 hydrates it to APPROVED
            sess_after_d2 = engine.get_session("xiyou-nverguo")
            if sess_after_d2.tasks[reused_prod_tid].delta_tag == "REUSED":
                self.assertEqual(sess_after_d2.tasks[reused_prod_tid].state, TaskStatus.SUCCEEDED)
                _bridge_l2_to_l3(channel, service, sess_after_d2, bundle_v2)
                snap_l3 = service.snapshot(sess_after_d2, bundle_v2)
                l3_grp = snap_l3["groups"][reused_prod_gid]
                self.assertEqual(l3_grp["items"][reused_prod_tid]["state"], "APPROVED")
                self.assertEqual(l3_grp["items"][reused_prod_tid]["carried_from_version"], "v1.0.0")
                # Dirty sibling stays QUEUED (not falsely APPROVED)
                dirty_siblings = [
                    tid for tid in state_synced["plan"]["groups"][reused_prod_gid]["task_ids"]
                    if tid != reused_prod_tid and sess_after_d2.tasks[tid].delta_tag != "REUSED"
                ]
                for dtid in dirty_siblings:
                    self.assertEqual(l3_grp["items"][dtid]["state"], "QUEUED")

    def test_r03_anti_fake_green_blocks_solo_only_and_hash_tampering(self) -> None:
        """R-03: solo_only or tampered SHA-256 MUST NOT activate reused group (forced dirty rerun)."""
        with tempfile.TemporaryDirectory(prefix="batch_b_r03_") as td:
            tmp = Path(td)
            # Case A: solo_only (status != MILESTONE_ACTIVE) is forced DIRTY_RERUN on upgrade
            engine, _ = _make_l2_engine(tmp / "case_a", integration_owner=INTEGRATION_OWNER_ORCHESTRATOR)
            engine.load_project(FIXTURE_V1)
            engine.apply_gate_decision("xiyou-nverguo", "G1", {})
            sess_v1 = engine.get_session("xiyou-nverguo")
            bundle_v1 = engine._get_bundle(sess_v1)
            state_v1 = engine._load_e1_e8_state(sess_v1, bundle_v1)

            sess_v1.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
            sess_v1.tasks["TECH-001"].last_commit = "a" * 40
            sess_v1.tasks["TECH-001"].artifacts = [ArtifactFile(path="game/index.html", sha256="b" * 64)]
            # Group NOT MILESTONE_ACTIVE (only DISPATCHED -> solo_only!)
            state_v1["dispatched"]["TG-BOOTSTRAP-TECH"] = {"group_id": "TG-BOOTSTRAP-TECH", "status": "DISPATCHED"}
            engine._save_e1_e8_state("xiyou-nverguo", state_v1)
            engine.store.save_session(sess_v1)

            sess_v2, _ = engine.load_project(FIXTURE_V2)
            self.assertEqual(sess_v2.tasks["TECH-001"].delta_tag, "DIRTY_RERUN")
            self.assertNotEqual(sess_v2.tasks["TECH-001"].state, TaskStatus.SUCCEEDED)
            self.assertTrue(any("DELTA_REUSE_BLOCKED" in w for w in sess_v2.warnings))

            # Case B: orchestrator mode with MILESTONE_ACTIVE but tampered file hash on main -> downgrades to DIRTY_RERUN
            engine_b, _ = _make_l2_engine(tmp / "case_b", integration_owner=INTEGRATION_OWNER_ORCHESTRATOR)
            engine_b.load_project(FIXTURE_V1)
            engine_b.apply_gate_decision("xiyou-nverguo", "G1", {})
            sb1 = engine_b.get_session("xiyou-nverguo")
            bb1 = engine_b._get_bundle(sb1)
            stb1 = engine_b._load_e1_e8_state(sb1, bb1)

            main_ws = engine_b.workspace_mgr.main_workspace("xiyou-nverguo")
            (main_ws / "game").mkdir(parents=True, exist_ok=True)
            (main_ws / "game" / "index.html").write_text("<h1>original</h1>", encoding="utf-8")
            orig_sha = compute_file_sha256(main_ws / "game" / "index.html")
            git_b = engine_b.workspace_mgr.git_for("xiyou-nverguo")
            git_b._run_git(["add", "-A"])
            git_b._run_git(["commit", "-m", "v1 tech landed"])
            ok_h, h_out = git_b._run_git(["rev-parse", "HEAD"])
            self.assertTrue(ok_h)
            c_commit = h_out.strip()
            sb1.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
            sb1.tasks["TECH-001"].last_commit = c_commit
            sb1.tasks["TECH-001"].artifacts = [ArtifactFile(path="game/index.html", sha256=orig_sha)]
            stb1["dispatched"]["TG-BOOTSTRAP-TECH"] = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "status": "MILESTONE_ACTIVE",
                "receipt": {"candidate_commit": c_commit, "tree_files": {"game/index.html": orig_sha}},
            }
            engine_b._save_e1_e8_state("xiyou-nverguo", stb1)
            engine_b.store.save_session(sb1)

            sb2, _ = engine_b.load_project(FIXTURE_V2)
            self.assertEqual(sb2.tasks["TECH-001"].delta_tag, "REUSED")
            # Tamper main workspace file AFTER upgrade
            (main_ws / "game" / "index.html").write_text("<h1>TAMPERED</h1>", encoding="utf-8")
            engine_b.dispatch_ready_groups("xiyou-nverguo")
            sb2_after = engine_b.get_session("xiyou-nverguo")
            self.assertEqual(sb2_after.tasks["TECH-001"].delta_tag, "DIRTY_RERUN")
            self.assertTrue(any("CARRIED_REUSE_HASH_MISMATCH" in w for w in sb2_after.warnings))

            # Case C: TotalMerger.materialize_carried_group rejects hash mismatch on parent Git repo
            merger_c = TotalMerger(tmp / "case_c_l3")
            merger_c._ensure_integration("proj-c", "v1.0.0")
            r_v1 = merger_c.repo_path("proj-c", "v1.0.0")
            g_v1 = merger_c._git("proj-c", "v1.0.0")
            (r_v1 / "game").mkdir(parents=True, exist_ok=True)
            (r_v1 / "game" / "index.html").write_bytes(b"real content")
            g_v1._run_git(["add", "-A"])
            g_v1._run_git(["commit", "-m", "v1 real"])
            c_head = main_head(g_v1)
            merger_c.store.insert_package({
                "project_id": "proj-c",
                "spec_version": "v1.0.0",
                "group_id": "TG-BOOTSTRAP-TECH",
                "package_sha256": "1" * 64,
                "candidate_id": str(uuid4()),
                "merge_revision": 1,
                "status": TotalPackageStatus.MERGED.value,
                "integration_base": c_head,
                "candidate_commit": c_head,
                "candidate_tree": c_head,
                "receipt": {"verification_mode": "real"},
                "payload": {},
            })
            with self.assertRaises(IntegrationError) as ctx:
                merger_c.materialize_carried_group(
                    "proj-c",
                    "v1.1.0",
                    parent_version="v1.0.0",
                    group_id="TG-BOOTSTRAP-TECH",
                    group_entry={"group_id": "TG-BOOTSTRAP-TECH", "task_ids": ["TECH-001"], "item_policies": {"TECH-001": {"write_scope": ["game/"]}}},
                    carried_reused_tasks={
                        "TECH-001": {
                            "from_spec_version": "v1.0.0",
                            "source_group_id": "TG-BOOTSTRAP-TECH",
                            "candidate_commit": c_head,
                            "write_scope": ["game/"],
                            "file_hashes": {"game/index.html": "f" * 64},  # WRONG HASH!
                        }
                    },
                )
            self.assertEqual(ctx.exception.code, "ERR_CARRIED_HASH_MISMATCH")

    def test_r04_waived_group_waiting_decision_warning_arch_carry_and_ccr_resolve(self) -> None:
        """R-04: SKIPPED(waiver=True) activates without deadlock, WAITING_DECISION emits
        explicit warning, architecture_plan carries over to v1.1.0, and L1_CHANGE CCR auto-resolves."""
        with tempfile.TemporaryDirectory(prefix="batch_b_r04_") as td:
            tmp = Path(td)
            engine, _ = _make_l2_engine(tmp, integration_owner=INTEGRATION_OWNER_ORCHESTRATOR)
            engine.load_project(FIXTURE_V1)
            engine.apply_gate_decision("xiyou-nverguo", "G1", {})
            sess_v1 = engine.get_session("xiyou-nverguo")
            bundle_v1 = engine._get_bundle(sess_v1)
            state_v1 = engine._load_e1_e8_state(sess_v1, bundle_v1)

            # Seed an executable architecture plan for v1.0.0
            first_prod_t = next(t for t in sess_v1.tasks.values() if t.kind.value in ("SYS", "NAR", "ART", "AUD") and t.gdd_ref)
            arch_plan = {
                "schema_version": "arch-plan/v1",
                "spec_version": "v1.0.0",
                "modules": [
                    {
                        "module_id": "M01",
                        "title": "主模块",
                        "gdd_ref": first_prod_t.gdd_ref,
                        "task_ids": [first_prod_t.task_id],
                    }
                ],
                "tasks": [{"task_id": first_prod_t.task_id}],
                "cross_links": [],
                "xintegr": [],
            }
            save_architecture(
                engine._architecture_path("xiyou-nverguo"),
                ArchitecturePlanResult(
                    plan=arch_plan,
                    meta={"spec_version": "v1.0.0", "project_id": "xiyou-nverguo", "source": "llm"},
                ),
            )

            # Seed an open L1_CHANGE CCR in v1.0.0 e1_e8_state.json
            state_v1["criteria_change_requests"] = {
                "CCR-001": {
                    "request_id": "CCR-001",
                    "status": "AWAITING_DECISION",
                    "base_spec_version": "v1.0.0",
                    "request": {"request_id": "CCR-001", "change_type": "L1_CHANGE", "task_id": first_prod_t.task_id},
                }
            }
            # Put TECH-001 as SKIPPED(waiver=True) and an unchanged task as WAITING_DECISION
            diff_v2 = load_handoff_bundle(FIXTURE_V2).diff_summary
            unchanged_ids = set(diff_v2.changes.unchanged_ids)
            wd_task = next(
                t for t in sess_v1.tasks.values()
                if t.task_id != "TECH-001" and (t.req_id in unchanged_ids or t.task_id in unchanged_ids)
            )
            sess_v1.tasks["TECH-001"].state = TaskStatus.SKIPPED
            sess_v1.tasks["TECH-001"].skip = SkipInfo(waiver=True, reason="waived bootstrap")
            wd_task.state = TaskStatus.WAITING_DECISION
            wd_task.decision_kind = DecisionKind.REQUIREMENT_DEFECT

            engine._save_e1_e8_state("xiyou-nverguo", state_v1)
            engine.store.save_session(sess_v1)

            # Upgrade v1.0.0 -> v1.1.0
            sess_v2, _ = engine.load_project(FIXTURE_V2)

            # 1) Architecture carried to v1.1.0 (not None!)
            carried_arch = engine._get_architecture("xiyou-nverguo", "v1.1.0")
            self.assertIsNotNone(carried_arch)
            self.assertEqual(carried_arch["modules"][0]["module_id"], "M01")

            # 2) Open L1_CHANGE CCR carried over and auto-RESOLVED
            ccrs = engine.criteria_change_requests("xiyou-nverguo")
            self.assertIn("CCR-001", ccrs)
            self.assertEqual(ccrs["CCR-001"]["status"], "RESOLVED")
            self.assertTrue(ccrs["CCR-001"].get("resolved_by_l1"))

            # 3) Retained WAITING_DECISION emitted explicit warning
            self.assertTrue(
                any("DELTA_RETAINED_WAITING_DECISION" in w and wd_task.task_id in w for w in sess_v2.warnings),
                sess_v2.warnings,
            )

            # 4) Fully waived TG-BOOTSTRAP-TECH activates cleanly on dispatch and unblocks downstream
            res = engine.dispatch_ready_groups("xiyou-nverguo")
            state_v2 = engine._load_e1_e8_state(engine.get_session("xiyou-nverguo"))
            self.assertEqual(state_v2["dispatched"]["TG-BOOTSTRAP-TECH"]["status"], "MILESTONE_ACTIVE")
            self.assertTrue(state_v2["dispatched"]["TG-BOOTSTRAP-TECH"].get("waived"))
            self.assertTrue(
                len(res.get("dispatched_groups") or []) >= 1,
                f"Downstream groups should dispatch after waived bootstrap activates: {res}",
            )


if __name__ == "__main__":
    unittest.main()

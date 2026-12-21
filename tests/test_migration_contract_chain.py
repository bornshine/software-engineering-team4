"""任务 1：G2 迁移重发布须保留验收契约变更链（前缀、版本、L3 恢复）。"""

from __future__ import annotations

from copy import deepcopy
import hashlib
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from uuid import uuid4

import yaml

from tests.test_handoff_integrity import _rehash_manifest

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.acceptance_contract import (
    apply_independent_review_plan,
    apply_withdrawal_plan,
    compile_contract,
    contract_context,
    republish_contract,
    validated_predecessors,
)
from se_contracts.check_registry import build_project_check_config
from se_contracts.hashing import stable_json_sha256
from se_contracts.release_plan import (
    approved_scenario_files,
    l3_task_edges,
    publish_plan,
)
from se_contracts.schemas import OrchestratorError, TaskKind
from se_contracts.write_scope import get_scenario_dir

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"


def _plan_with_hash(plan):
    plan["plan_sha256"] = stable_json_sha256(
        {k: v for k, v in plan.items() if k != "plan_sha256"})
    return plan


def _resign_plan(plan):
    contract = plan["acceptance"]["acceptance_basis"]["acceptance_contract"]
    basis = plan["acceptance"]["acceptance_basis"]
    basis["acceptance_contract_sha256"] = stable_json_sha256(contract)
    plan["acceptance"]["acceptance_basis_sha256"] = stable_json_sha256(basis)
    return _plan_with_hash(plan)


class TestMigrationRepublishChain(unittest.TestCase):
    def setUp(self):
        self.tid = "AUD-001"
        self.gid = "TG-M1"
        self.contract = compile_contract(
            [{"task_id": self.tid, "req_id": self.tid, "kind": "AUD"}],
            {self.tid: SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC8] [TARGET range=2~4] Loop length is 3 seconds.",
                "The loop seam has no click.",
            ])},
            {"check_config_sha256": "c" * 64},
            {"files": {}},
            handoff_version="v1",
        )
        self.basis = {
            "acceptance_contract": self.contract,
            "acceptance_contract_sha256": stable_json_sha256(self.contract),
            "envelope_policy": {"policy_id": "L2_ENVELOPE_POLICY/v1", "enabled": True,
                                "task_kinds": ["AUD"], "max_auto_approvals": 2},
            "scenario_approval": {"version": 2, "approved_by": "fixture", "files": {}},
        }
        self.plan = _plan_with_hash({
            "plan_version": 2,
            "groups": {self.gid: {"group_id": self.gid, "task_ids": [self.tid]}},
            "task_edges": {self.tid: []},
            "acceptance": {
                "acceptance_basis": self.basis,
                "acceptance_basis_sha256": stable_json_sha256(self.basis),
            },
        })
        ctx = contract_context(self.plan, self.tid)
        self.item = ctx["acceptance_items"][0]
        self.target_request = {
            "request_id": str(uuid4()), "task_id": self.tid, "ac_id": self.item["ac_id"],
            "source_req_id": self.tid, "source_ac_id": "AUD-001-AC8",
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": "Loop length is 3 seconds.",
            "proposed_standard": "Loop length is 4 seconds.",
            "change_type": "IN_ENVELOPE_TARGET",
            "replacement_verification": "Measure full duration.",
            "preserved_invariants": "Keep loop seam.",
            "risk_and_impact": "One local ambience clip.",
            "reproduction": "The duration check recorded the observed length.",
            "attempt": 1, "attempt_count": 1, "attempted_solutions": ["Regenerate clip."],
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav", "sha256": "a" * 64}],
        }
        self.measure_request = {
            **self.target_request,
            "change_type": "EQUIVALENT_MEASUREMENT",
            "proposed_standard": "Loop length stays 4 seconds, measured across the full seam.",
            "replacement_verification": "Full-seam duration and zero-click replay.",
        }

    def _review(self, plan, request):
        return {
            "reviewer": "reviewer-1", "reviewer_role": "independent_qa",
            "decision": "APPROVE",
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav", "sha256": "b" * 64}],
            "scope": {"task_id": self.tid, "group_id": self.gid, "ac_id": request["ac_id"]},
            "reason": "Equivalent measurement independently verified.",
            "expected_plan_sha256": plan["plan_sha256"],
            "expected_acceptance_basis_sha256": plan["acceptance"]["acceptance_basis_sha256"],
        }

    def _chained_plan(self):
        from se_contracts.acceptance_contract import advance_acceptance_plan

        measure = {
            **self.measure_request,
            "request_id": str(uuid4()),
            "original_standard": "Loop length is 3 seconds.",
            "proposed_standard": "Loop length is 3 seconds, measured across full seam.",
        }
        reviewed = apply_independent_review_plan(
            self.plan, measure, self._review(self.plan, measure), "AUD",
            at="2026-12-21T09:00:00Z", group_id=self.gid, authorization_id="a1")
        ctx = contract_context(reviewed, self.tid)
        target2 = {
            **self.target_request,
            "request_id": str(uuid4()),
            "original_standard": "Loop length is 3 seconds, measured across full seam.",
            "proposed_standard": "Loop length is 4 seconds, measured across full seam.",
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
        }
        approved = advance_acceptance_plan(
            reviewed, target2, "AUD", at="2026-12-21T10:00:00Z",
            group_id=self.gid, authorization_id="a2")
        withdrawn = apply_withdrawal_plan(
            approved, withdrawal_id=str(uuid4()),
            withdraws_change_id=target2["request_id"],
            task_id=self.tid, group_id=self.gid, ac_id=self.item["ac_id"],
            authorization_id="a3", at="2026-12-21T11:00:00Z",
            actor="human_director", signature="human-sig-1",
            reason="Human withdraws the target adjustment.",
            expected_previous_plan_sha256=approved["plan_sha256"],
            expected_previous_basis_sha256=approved["acceptance"]["acceptance_basis_sha256"])
        return withdrawn, measure

    def test_republish_preserves_chain_version_and_replays(self):
        chained, measure = self._chained_plan()
        old_contract = chained["acceptance"]["acceptance_basis"]["acceptance_contract"]
        self.assertEqual(old_contract["version"], 4)
        self.assertEqual(len(old_contract["change_log"]), 3)
        fresh = compile_contract(
            [{"task_id": self.tid, "req_id": self.tid, "kind": "AUD"}],
            {self.tid: SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC8] [TARGET range=2~4] Loop length is 3 seconds.",
                "The loop seam has no click.",
            ])},
            {"check_config_sha256": "c" * 64},
            {"files": {}},
            handoff_version="v1.0.1",
        )
        republished = republish_contract(
            fresh, old_contract, actor="human_director", signature="manifest-sha",
            reason="G2 migration republish", at="2026-12-21T12:00:00Z")
        self.assertEqual(republished["version"], 5)
        self.assertEqual(republished["change_log"][:3], old_contract["change_log"])
        self.assertEqual(republished["change_log"][-1]["kind"], "MIGRATION_REPUBLISH")
        self.assertEqual(republished["change_log"][-1]["actor"], "human_director")
        # 生效条款保留（复核后的等价测量标准），check_ref 刷新为新注册表。
        target = republished["tasks"][self.tid][0]
        self.assertEqual(target["observable_statement"],
                         "Loop length is 3 seconds, measured across full seam.")
        self.assertEqual(target["check_ref"]["check_config_sha256"], "c" * 64)
        self.assertEqual(republished["handoff_version"], "v1.0.1")
        # 构造新计划并重放整条链。
        migrated = deepcopy(chained)
        migrated["plan_version"] += 1
        basis = migrated["acceptance"]["acceptance_basis"]
        basis["acceptance_contract"] = republished
        basis["acceptance_contract_sha256"] = stable_json_sha256(republished)
        basis["scenario_approval"]["version"] = migrated["plan_version"]
        migrated["acceptance"]["acceptance_basis_sha256"] = stable_json_sha256(basis)
        _plan_with_hash(migrated)
        original = compile_contract(
            [{"task_id": self.tid, "req_id": self.tid, "kind": "AUD"}],
            {self.tid: SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC8] [TARGET range=2~4] Loop length is 3 seconds.",
                "The loop seam has no click.",
            ])},
            {"check_config_sha256": "c" * 64},
            {"files": {}},
            handoff_version="v1",
        )
        predecessors = validated_predecessors(
            migrated, original, {self.tid: SimpleNamespace(kind="AUD")})
        self.assertEqual(len(predecessors), 4)
        self.assertEqual(predecessors[0], self.plan["plan_sha256"])
        # 篡改前缀必须被拒收。
        tampered = deepcopy(migrated)
        tampered_contract = tampered["acceptance"]["acceptance_basis"]["acceptance_contract"]
        tampered_contract["change_log"][0]["request"] = deepcopy(measure)
        tampered_contract["change_log"][0]["request"]["proposed_standard"] = "Hacked 9 seconds."
        _resign_plan(tampered)
        with self.assertRaises((ValueError, OrchestratorError)):
            validated_predecessors(
                tampered, original, {self.tid: SimpleNamespace(kind="AUD")})

    def test_republish_rejects_l1_drift_and_bad_signature(self):
        chained, _measure = self._chained_plan()
        old_contract = chained["acceptance"]["acceptance_basis"]["acceptance_contract"]
        drifted = compile_contract(
            [{"task_id": self.tid, "req_id": self.tid, "kind": "AUD"}],
            {self.tid: SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC8] [TARGET range=2~4] Loop length is 3 seconds.",
                "The loop seam is now clickable.",
            ])},
            {"check_config_sha256": "c" * 64},
            {"files": {}},
            handoff_version="v1",
        )
        with self.assertRaises(OrchestratorError) as drift:
            republish_contract(
                drifted, old_contract, actor="human_director", signature="manifest-sha",
                reason="G2 migration republish", at="2026-12-21T12:00:00Z")
        self.assertEqual(drift.exception.code, "ERR_ACCEPTANCE_CONTRACT_L1_DRIFT")
        fresh = compile_contract(
            [{"task_id": self.tid, "req_id": self.tid, "kind": "AUD"}],
            {self.tid: SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC8] [TARGET range=2~4] Loop length is 3 seconds.",
                "The loop seam has no click.",
            ])},
            {"check_config_sha256": "c" * 64},
            {"files": {}},
            handoff_version="v1",
        )
        with self.assertRaises(OrchestratorError) as sig:
            republish_contract(
                fresh, old_contract, actor="L2_ENVELOPE_POLICY/v1", signature="x",
                reason="unauthorized", at="2026-12-21T12:00:00Z")
        self.assertEqual(sig.exception.code, "ERR_CONTRACT_MIGRATION_SIGNATURE")


class _MigrationHarness(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        (self.base / "workspace_template").mkdir(parents=True, exist_ok=True)
        cfg = {
            "workspace_root": str(self.base / "ws"),
            "policy": {"max_attempts": 3, "human_spot_check": []},
            "state_root": str(self.base / "orch"),
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000,
                       "per_attempt_call_cap": 40},
            "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
            "envelope_policy": {PROJECT: {"enabled": True, "task_kinds": ["AUD"]}},
        }
        fixture = self.base / "handoff" / PROJECT / "v1.0.0"
        shutil.copytree(FIXTURE, fixture)
        requirements = fixture / "requirements" / "audio_requirements.yaml"
        audio = yaml.safe_load(requirements.read_text(encoding="utf-8"))
        audio["stage_deliverables"][0]["acceptance_criteria"].append(
            "[TARGET range=2~4] 环境提示间隔目标为 3 秒。")
        requirements.write_text(
            yaml.safe_dump(audio, allow_unicode=True, sort_keys=False), encoding="utf-8")
        _rehash_manifest(fixture)
        self.engine = OrchestratorEngine(
            cfg, base_dir=ROOT, force_mock=True,
            channel=InMemoryExecutionChannel(blob_root=self.base / "blobs"),
            integration_owner="execution")
        session, _mode = self.engine.load_project(fixture, engine_plugin_id="html5-web")
        self.engine.apply_gate_decision(PROJECT, "G1", {
            "action": "confirm", "tech_profile": session.tech_profile.model_dump(mode="json")})
        session = self.engine.get_session(PROJECT)
        bundle = self.engine._get_bundle(session)
        state = self.engine._load_e1_e8_state(session, bundle)
        plan = state["plan"]
        plan["revision_seq"] = 2
        files = {}
        for entry in plan["groups"].values():
            for tid in entry["task_ids"]:
                task = session.tasks[tid]
                if task.kind == TaskKind.SYS and task.req_id:
                    rel = f"{get_scenario_dir(task.req_id)}index.yaml"
                    content = "scenarios: []\n"
                    files[rel] = {"content": content,
                                  "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()}
        approval = {"version": 2, "approved_by": "harness", "files": files,
                    "manifest_sha256": stable_json_sha256(files)}
        check_config = build_project_check_config(
            session, bundle, self.engine.config, self.engine.base_dir)
        published = publish_plan(
            session, {**plan, "task_edges": l3_task_edges(plan["task_edges"])},
            bundle=bundle, check_config=check_config, scenario_approval=approval,
            envelope_policy={"enabled": True, "task_kinds": ["AUD"]})
        plan["published_plan"] = published
        self.gid = "TG-GDD-M01"
        plan["groups"][self.gid]
        state["dispatched"][self.gid] = {
            "group_id": self.gid, "group_kind": "production",
            "authorization_id": str(uuid4()), "revision_seq": plan["revision_seq"],
            "status": "DISPATCHED", "task_ids": list(plan["groups"][self.gid]["task_ids"]),
            "acceptance_binding": {
                "plan_sha256": published["plan_sha256"],
                "acceptance_basis_sha256":
                    published["acceptance"]["acceptance_basis_sha256"]},
        }
        self.engine._save_e1_e8_state(PROJECT, state)
        self.state = state
        self.session = session
        self.bundle = bundle
        self.published = published


class TestL3AdoptsMigrationRepublish(_MigrationHarness):
    def test_l3_adopts_migrated_plan_with_chain(self):
        from execution_plane.service import ExecutionService
        from se_contracts.acceptance_contract import apply_recorded_acceptance_change

        session = self.engine.get_session(PROJECT)
        bundle = self.engine._get_bundle(session)
        plan = self.state["plan"]
        old_contract = self.published["acceptance"]["acceptance_basis"]["acceptance_contract"]
        fresh = compile_contract(
            [{"task_id": tid, "req_id": session.tasks[tid].req_id,
              "kind": session.tasks[tid].kind.value}
             for g in plan["groups"].values() for tid in g["task_ids"]],
            {d.req_id: d for d in bundle.system_requirements.stage_deliverables},
            self.published["acceptance"]["acceptance_basis"]["check_registry"],
            self.published["acceptance"]["acceptance_basis"]["scenario_approval"],
            handoff_version=bundle.manifest.spec_version,
        )
        migration_entry = {
            "kind": "MIGRATION_REPUBLISH", "change_id": str(uuid4()),
            "at": "2026-12-21T12:00:00Z", "actor": "human_director",
            "signature": "manifest-sha", "reason": "G2 migration republish",
            "previous_contract_version": old_contract["version"],
            "previous_contract_sha256": stable_json_sha256(old_contract),
            "previous_handoff_version": old_contract.get("handoff_version"),
            "handoff_version": fresh.get("handoff_version"), "differences": [],
        }
        new_contract = deepcopy(old_contract)
        new_contract["version"] = old_contract["version"] + 1
        new_contract["change_log"] = deepcopy(old_contract["change_log"]) + [migration_entry]
        plan["revision_seq"] += 1
        files = deepcopy(self.published["acceptance"]["acceptance_basis"]["scenario_approval"]["files"])
        approval = {"version": plan["revision_seq"], "approved_by": "human_director",
                    "files": files, "manifest_sha256": stable_json_sha256(files),
                    "supersedes_plan_sha256": self.published["plan_sha256"]}
        check_config = build_project_check_config(
            session, bundle, self.engine.config, self.engine.base_dir)
        # publish with previous contract triggers republish; for test we assert the chain is kept
        migrated = publish_plan(
            session, {**plan, "task_edges": l3_task_edges(plan["task_edges"])},
            bundle=bundle, check_config=check_config, scenario_approval=approval,
            envelope_policy={"enabled": True, "task_kinds": ["AUD"]},
            previous_contract=old_contract,
            migration={k: migration_entry[k] for k in ("actor", "signature", "reason", "at")})
        self.assertEqual(
            migrated["acceptance"]["acceptance_basis"]["acceptance_contract"]["change_log"][:-1],
            old_contract["change_log"])
        self.assertEqual(
            migrated["acceptance"]["acceptance_basis"]["acceptance_contract"]["version"],
            old_contract["version"] + 1)
        l3_plan = {
            "published_plan": self.published,
            "graph_sha256": self.published["plan_sha256"],
            "revision_seq": self.published["plan_version"],
            "dispatched": {},
        }
        adopted = ExecutionService._adopt_plan_migration(
            None, l3_plan, migrated, session, bundle, grant_group_id=self.gid)
        self.assertEqual(adopted["published_plan"], migrated)
        self.assertEqual(adopted["plan_migrations"][-1]["plan_version"],
                         migrated["plan_version"])
        # replay matches for record helper
        replayed = apply_recorded_acceptance_change(
            self.published, migrated["acceptance"]["acceptance_basis"]
            ["acceptance_contract"]["change_log"][-1], None)
        # recorded entry differs by change_id generated in publish, so compare replay structure
        self.assertEqual(replayed["plan_version"], migrated["plan_version"])
        self.assertEqual(
            replayed["acceptance"]["acceptance_basis"]["acceptance_contract"]["tasks"],
            migrated["acceptance"]["acceptance_basis"]["acceptance_contract"]["tasks"])
        self.assertEqual(approved_scenario_files(migrated) is not None, True)


if __name__ == "__main__":
    unittest.main()

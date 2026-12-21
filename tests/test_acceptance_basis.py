"""P0「同一份完成依据」回归：acceptance_basis + L3 完成态回写 L2。

覆盖：
- publish_plan 把检查注册表/check_config、逐任务 AC、场景清单、组规则
  冻结进 acceptance_basis，basis_sha 纳入 plan_sha；validate 全一致校验，
  篡改/判据漂移拒绝；
- 旧计划（三键 acceptance）兼容放行且证据显式标 legacy；
- L3 passed+AWAITING_TOTAL_ACCEPTANCE -> L2 AWAITING_RELEASE + 完成投影
  + 报告引用，RELEASED -> L2 RELEASED，幂等；passed 但 COLLECTING 不投影；
- total_merger 快照 qa_final 摘要带验收证据引用。
"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest

from execution_plane.total_merger import TotalMerger
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.hashing import stable_json_sha256
from se_contracts.release_plan import (
    publish_plan,
    published_acceptance_evidence,
    runtime_task,
    scenario_approval_binding,
    approved_scenario_files,
    validate_published_plan,
)
from se_contracts.schemas import OrchestratorError, ProjectState, TaskKind, TaskRecord, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


def _task(tid, kind, deps=(), req_id=None):
    return TaskRecord(task_id=tid, title=tid, kind=kind, dev_stage="DEV_STAGE_2",
                      role="ROLE_SYS_DEV", depends_on=list(deps), req_id=req_id,
                      writable_paths=[f"game/src/{tid.lower()}.js"],
                      scenario_paths=[f"game/tests/scenarios/{tid.lower()}/case.json"]
                      if kind == TaskKind.SYS else [])


def _session():
    tasks = {
        "TECH-001": _task("TECH-001", TaskKind.TECH),
        "SYS-001": _task("SYS-001", TaskKind.SYS, ["TECH-001"], req_id="SYS-001"),
        "INTEG-RUNTIME": runtime_task(["SYS-001"], engine="html5-web"),
        "QA-FINAL": _task("QA-FINAL", TaskKind.QA_FINAL, ["INTEG-RUNTIME"]),
    }
    return NS(project_id="p", spec_version="v1", canonical_sha256="h" * 64,
              tech_profile=NS(engine_plugin_id="html5-web"), tasks=tasks)


def _plan():
    return {"revision_seq": 1, "groups": {
        "TG-BOOTSTRAP-TECH": {"group_id": "TG-BOOTSTRAP-TECH", "required": True,
                              "task_ids": ["TECH-001"], "depends_on": []},
        "TG-M01": {"group_id": "TG-M01", "required": True,
                   "task_ids": ["SYS-001"], "depends_on": ["TG-BOOTSTRAP-TECH"]},
        "TG-INTEG-RUNTIME": {"group_id": "TG-INTEG-RUNTIME", "required": True,
                             "task_ids": ["INTEG-RUNTIME"], "depends_on": ["TG-M01"]},
    }, "task_edges": {"TECH-001": [], "SYS-001": ["TECH-001"],
                      "INTEG-RUNTIME": ["SYS-001"], "QA-FINAL": ["INTEG-RUNTIME"]}}


def _bundle(ac_texts=("玩家可移动", "撞墙停下")):
    def table(items):
        return NS(stage_deliverables=items)
    return NS(
        system_requirements=table([NS(req_id="SYS-001", linked_gdd_ref="GDD-M01",
                                      acceptance_criteria=list(ac_texts))]),
        narrative_requirements=table([]), art_requirements=table([]),
        audio_requirements=table([]))


def _check_config(config_sha="c" * 64):
    return {
        "config_sha256": config_sha, "check_version": "orch-check/1.0.0",
        "registry_schema_version": "execution-check-registry/v1",
        "registry_version": "1.0.0", "registry_sha256": "r" * 64,
        "checks": [{"id": f"CHK-{i}"} for i in range(27)],
        "scenario_sources": [{
            "req_id": "SYS-001", "gdd_ref": "GDD-M01",
            "scenario_dir": "game/tests/scenarios/sys-001/",
            "scenario_index": "game/tests/scenarios/sys-001/index.yaml",
            "ac_ids": ["SYS-001-AC1", "SYS-001-AC2"],
            "authored_by": "orchestrator_independent_qa"}],
    }


def _resign(published):
    out = deepcopy(published)
    out["plan_sha256"] = stable_json_sha256(
        {k: v for k, v in out.items() if k != "plan_sha256"})
    return out


class TestAcceptanceBasisPlan(unittest.TestCase):
    def setUp(self):
        self.session = _session()
        self.published = publish_plan(self.session, _plan(), bundle=_bundle(),
                                      check_config=_check_config())

    def test_basis_contents_and_validate(self):
        acc = self.published["acceptance"]
        basis = acc["acceptance_basis"]
        self.assertEqual(acc["acceptance_basis_sha256"], stable_json_sha256(basis))
        registry = basis["check_registry"]
        self.assertEqual(registry["source"], "project_check_config")
        self.assertEqual(registry["check_config_sha256"], "c" * 64)
        self.assertEqual(registry["registry_version"], "1.0.0")
        self.assertEqual(registry["check_count"], 27)
        entries = {e["task_id"]: e for e in basis["task_acceptance"]["tasks"]}
        self.assertEqual(set(entries), {"TECH-001", "SYS-001", "INTEG-RUNTIME"})
        self.assertEqual(entries["SYS-001"]["ac_ids"], ["SYS-001-AC1", "SYS-001-AC2"])
        self.assertEqual(entries["SYS-001"]["criteria_sha256"],
                         stable_json_sha256(["玩家可移动", "撞墙停下"]))
        self.assertEqual(basis["scenarios"]["source"], "check_config")
        self.assertEqual(basis["scenarios"]["sources"][0]["req_id"], "SYS-001")
        self.assertEqual(basis["group_rules"]["required_groups"],
                         ["TG-BOOTSTRAP-TECH", "TG-INTEG-RUNTIME", "TG-M01"])
        self.assertEqual(validate_published_plan(self.session, self.published),
                         self.published)
        validate_published_plan(self.session, self.published, bundle=_bundle(),
                                check_config=_check_config())
        evidence = published_acceptance_evidence(self.published)
        self.assertTrue(evidence["acceptance_basis_valid"])
        self.assertFalse(evidence["legacy_plan"])
        self.assertEqual(evidence["check_config_sha256"], "c" * 64)
        binding = scenario_approval_binding(
            self.published, contract_plan_sha256=self.published["plan_sha256"],
            scenario_files={})
        self.assertEqual(binding["acceptance_basis_sha256"],
                         acc["acceptance_basis_sha256"])
        self.assertFalse(binding["legacy_plan"])

    def test_basis_in_plan_sha_and_drift_changes_it(self):
        legacy_like = publish_plan(self.session, _plan())
        self.assertNotEqual(legacy_like["plan_sha256"], self.published["plan_sha256"])
        drifted = publish_plan(self.session, _plan(), bundle=_bundle(("改过的 AC",)),
                               check_config=_check_config())
        self.assertNotEqual(
            drifted["acceptance"]["acceptance_basis_sha256"],
            self.published["acceptance"]["acceptance_basis_sha256"])
        other_registry = publish_plan(self.session, _plan(), bundle=_bundle(),
                                      check_config=_check_config("d" * 64))
        self.assertNotEqual(
            other_registry["acceptance"]["acceptance_basis_sha256"],
            self.published["acceptance"]["acceptance_basis_sha256"])
        # 发布侧全量复算：判据漂移（AC 变更）后旧计划不再通过。
        with self.assertRaises(OrchestratorError):
            validate_published_plan(self.session, self.published,
                                    bundle=_bundle(("改过的 AC",)),
                                    check_config=_check_config())

    def test_tampered_basis_rejected_even_when_resigned(self):
        tampered = deepcopy(self.published)
        tampered["acceptance"]["acceptance_basis"]["task_acceptance"]["tasks"][1][
            "criteria_count"] = 99
        with self.assertRaises(OrchestratorError):
            validate_published_plan(self.session, _resign(tampered))
        # 连 basis_sha 一起重签，组规则与 groups 不符仍拒绝。
        tampered2 = deepcopy(self.published)
        basis = tampered2["acceptance"]["acceptance_basis"]
        basis["group_rules"]["required_groups"] = ["TG-M01"]
        tampered2["acceptance"]["acceptance_basis_sha256"] = stable_json_sha256(basis)
        with self.assertRaises(OrchestratorError):
            validate_published_plan(self.session, _resign(tampered2))
        # 半套 basis（只有 sha 无本体）拒绝。
        partial = deepcopy(self.published)
        del partial["acceptance"]["acceptance_basis"]
        with self.assertRaises(OrchestratorError):
            validate_published_plan(self.session, _resign(partial))

    def test_legacy_plan_compatible_and_marked(self):
        legacy = _resign({**self.published, "acceptance": {
            "engine": "html5-web", "handoff_sha256": "h" * 64,
            "scenarios": "approved-by-plan"}})
        self.assertEqual(validate_published_plan(self.session, legacy), legacy)
        evidence = published_acceptance_evidence(legacy)
        self.assertTrue(evidence["legacy_plan"])
        self.assertIsNone(evidence["acceptance_basis_sha256"])
        binding = scenario_approval_binding(
            legacy, contract_plan_sha256=legacy["plan_sha256"], scenario_files={})
        self.assertTrue(binding["legacy_plan"])
        self.assertIsNone(binding["acceptance_basis_sha256"])

    def test_unavailable_check_config_explicit(self):
        published = publish_plan(self.session, _plan(),
                                 check_config_error="registry missing")
        registry = published["acceptance"]["acceptance_basis"]["check_registry"]
        self.assertEqual(registry["source"], "unavailable")
        self.assertIsNone(registry["check_config_sha256"])
        self.assertEqual(registry["unavailable_reason"], "registry missing")
        self.assertTrue(registry["check_version"])
        validate_published_plan(self.session, published)


class _SnapshotChannel(InMemoryExecutionChannel):
    mode = "http"

    def __init__(self, snapshot, **kwargs):
        super().__init__(**kwargs)
        self.snapshot = snapshot

    def _request(self, method, path, body=None):
        if method == "GET" and path == f"/projects/{PROJECT}/execution":
            return self.snapshot
        raise AssertionError(f"unexpected channel request: {method} {path}")


def _l3_snapshot(state, *, passed=True):
    qa = {
        "schema_version": "1.0", "head_commit": "a" * 40, "head_tree": "b" * 40,
        "passed": passed, "release_eligible": True, "verification_mode": "real",
        "rework_generation": 2, "blocking_reasons": [], "release_blockers": [],
        "verified_at": "2026-12-20T00:00:00Z", "check_version": "orch-check/1.0.0",
        "plan_sha256": "p" * 64, "acceptance_basis_sha256": "e" * 64,
        "check_config_sha256": "c" * 64, "legacy_plan": False,
    }
    integration = {"owner": "execution", "state": state,
                   "head_commit": "a" * 40, "head_commit_short": "aaaaaaa",
                   "head_tree": "b" * 40, "qa_final": qa}
    if state in ("AWAITING_TOTAL_ACCEPTANCE", "RELEASED"):
        integration["final_delivery"] = {
            "release_tag": "release/v1.0.0" if state == "RELEASED" else None,
            "qa_final_report": {**qa, "acceptance_evidence": {
                "plan_sha256": "p" * 64, "acceptance_basis_sha256": "e" * 64,
                "check_config_sha256": "c" * 64, "legacy_plan": False}},
        }
    return {"project_id": PROJECT, "spec_version": SPEC,
            "integration_owner": "execution", "groups": [],
            "integration": integration}


def bind_snapshot_basis(engine, snapshot):
    """Attach the approved basis and completed report to a synthetic snapshot."""
    session = engine.get_session(PROJECT)
    state = engine._load_e1_e8_state(session)
    plan = state["plan"]
    published = plan.get("published_plan")
    if approved_scenario_files(published) is None:
        from se_contracts.release_plan import l3_task_edges
        from se_contracts.write_scope import get_scenario_dir
        files = {}
        for entry in plan["groups"].values():
            for tid in entry["task_ids"]:
                task = session.tasks[tid]
                if task.kind == TaskKind.SYS and task.req_id:
                    rel = f"{get_scenario_dir(task.req_id)}index.yaml"
                    files[rel] = {"content": "fixture", "sha256": sha256(b"fixture").hexdigest()}
        approval = {"version": plan["revision_seq"], "approved_by": "fixture", "files": files,
                    "manifest_sha256": stable_json_sha256(files)}
        published = publish_plan(
            session, {**plan, "task_edges": l3_task_edges(plan["task_edges"])},
            bundle=engine._get_bundle(session), check_config=_check_config(), scenario_approval=approval)
        plan["published_plan"] = published
        engine._save_e1_e8_state(PROJECT, state)
    qa = snapshot["integration"]["qa_final"]
    evidence = published_acceptance_evidence(published)
    snapshot["plan"] = {"graph_sha256": evidence["plan_sha256"]}
    qa.update({key: evidence[key] for key in (
        "plan_version", "plan_sha256", "check_config_sha256", "acceptance_basis_sha256")})
    qa["current_rework_generation"] = qa["rework_generation"]
    snapshot["integration"].update(head_commit=qa["head_commit"], head_tree=qa["head_tree"],
                                   rework_generation=qa["rework_generation"])
    delivery = snapshot["integration"].get("final_delivery")
    if delivery is not None:
        report = {**qa, "acceptance_evidence": evidence}
        delivery["qa_final_report"] = report
        if delivery["release_tag"]:
            delivery["release_receipt"] = {
                **{key: qa[key] for key in ("plan_sha256", "acceptance_basis_sha256", "head_commit",
                                           "head_tree", "rework_generation")},
                "release_tag": delivery["release_tag"], "qa_final_sha256": stable_json_sha256(report),
            }
    return evidence


class TestL3CompletionProjection(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="acceptance_basis_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _engine(self, channel):
        cfg = {"state_root": str(self.root / "state"),
               "workspace_root": str(self.root / "workspace"),
               "policy": {"max_attempts": 3, "human_spot_check": []},
               "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000,
                          "per_attempt_call_cap": 40},
               "test_mode": {"all_workers_mock": True,
                             "allow_mock_verification_for_tests": True}}
        engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True,
                                    channel=channel,
                                    integration_owner="execution")
        engine.load_project(FIXTURE)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return engine

    def test_passed_awaiting_then_released_projects_to_l2(self):
        channel = _SnapshotChannel(_l3_snapshot("COLLECTING"),
                                   blob_root=self.root / "blobs")
        engine = self._engine(channel)
        bind_snapshot_basis(engine, channel.snapshot)
        # passed 但 L3 未达完成态：不投影（假完成防线）。
        res = engine.sync_execution(PROJECT)
        self.assertFalse(res["l3_qa_sync"]["changed"])
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.RUNNING)

        channel.snapshot = _l3_snapshot("AWAITING_TOTAL_ACCEPTANCE")
        evidence = bind_snapshot_basis(engine, channel.snapshot)
        channel.snapshot["integration"]["qa_final"]["plan_sha256"] = "0" * 64
        self.assertEqual(engine.sync_execution(PROJECT)["l3_qa_sync"]["ignored_reason"], "qa_evidence_drift")
        bind_snapshot_basis(engine, channel.snapshot)
        res = engine.sync_execution(PROJECT)
        self.assertTrue(res["l3_qa_sync"]["changed"])
        self.assertTrue(res["l3_qa_sync"]["completed"])
        self.assertEqual(res["project_state"], "AWAITING_RELEASE")
        session = engine.get_session(PROJECT)
        self.assertEqual(session.project_state, ProjectState.AWAITING_RELEASE)
        self.assertEqual(session.tasks["QA-FINAL"].state, TaskStatus.SUCCEEDED)
        self.assertEqual(session.tasks["QA-FINAL"].last_commit, "a" * 40)
        self.assertTrue(session.qa_final_report_ref)
        report_path = engine.store.project_dir(PROJECT) / session.qa_final_report_ref
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertTrue(report["passed"])
        self.assertEqual(report["acceptance_basis_sha256"], evidence["acceptance_basis_sha256"])
        self.assertEqual(report["source"], "l3_execution_snapshot")
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["l3_completion"]["integration_state"],
                         "AWAITING_TOTAL_ACCEPTANCE")
        self.assertEqual(status["l3_completion"]["report_ref"],
                         session.qa_final_report_ref)
        self.assertEqual(status["qa_final"]["passed"], True)
        types = [ev["event_type"] for ev in engine.store.read_events(PROJECT)]
        self.assertIn("QA_FINAL_PASSED", types)

        # 同一完成快照重复同步幂等。
        res2 = engine.sync_execution(PROJECT)
        self.assertFalse(res2["l3_qa_sync"]["changed"])
        self.assertEqual(engine.get_session(PROJECT).project_state,
                         ProjectState.AWAITING_RELEASE)

        # L3 RELEASED -> L2 RELEASED。
        channel.snapshot = _l3_snapshot("RELEASED")
        bind_snapshot_basis(engine, channel.snapshot)
        res3 = engine.sync_execution(PROJECT)
        self.assertTrue(res3["l3_qa_sync"]["changed"])
        self.assertEqual(engine.get_session(PROJECT).project_state,
                         ProjectState.RELEASED)
        status = engine.get_runtime_status(PROJECT)
        self.assertEqual(status["l3_completion"]["release_tag"], "release/v1.0.0")
        res4 = engine.sync_execution(PROJECT)
        self.assertFalse(res4["l3_qa_sync"]["changed"])

    def test_compiled_basis_rejects_strength_or_coverage_drift(self):
        snapshot = _l3_snapshot("COLLECTING")
        engine = self._engine(_SnapshotChannel(snapshot, blob_root=self.root / "blobs"))
        bind_snapshot_basis(engine, snapshot)
        session = engine.get_session(PROJECT)
        bundle = engine._get_bundle(session)
        plan = engine._load_e1_e8_state(session)["plan"]["published_plan"]
        validate_published_plan(session, plan, bundle=bundle, check_config=_check_config())
        for mutate in (lambda items: items.pop(), lambda items: items[0].update(strength="ADVISORY")):
            with self.subTest(mutate=mutate):
                tampered = deepcopy(plan)
                basis = tampered["acceptance"]["acceptance_basis"]
                contract = basis["acceptance_contract"]
                mutate(contract["tasks"]["SYS-001"])
                basis["acceptance_contract_sha256"] = stable_json_sha256(contract)
                tampered["acceptance"]["acceptance_basis_sha256"] = stable_json_sha256(basis)
                with self.assertRaises(OrchestratorError):
                    validate_published_plan(session, _resign(tampered), bundle=bundle)

    def test_integration_receipt_projection_ignores_reordered_or_wrong_plan(self):
        channel = InMemoryExecutionChannel(blob_root=self.root / "blobs")
        engine = self._engine(channel)
        completed = _l3_snapshot("RELEASED")
        bind_snapshot_basis(engine, completed)
        wrong = {**completed, "serial": 3, "plan": {"graph_sha256": "stale"}}
        channel.push_from_execution(PROJECT, SPEC, "execution_integration_receipt", {**completed, "serial": 2})
        channel.push_from_execution(PROJECT, SPEC, "execution_integration_receipt", wrong)
        old = _l3_snapshot("COLLECTING")
        bind_snapshot_basis(engine, old)
        channel.push_from_execution(PROJECT, SPEC, "execution_integration_receipt", {**old, "serial": 1})
        result = engine.sync_execution(PROJECT)
        self.assertEqual(result["project_state"], "RELEASED")
        self.assertEqual(result["rejected_count"], 1)
        self.assertFalse(engine.sync_execution(PROJECT)["l3_qa_sync"]["changed"])


class TestTotalMergerAcceptanceEvidence(unittest.TestCase):
    def test_snapshot_summary_carries_evidence_and_provider_evidence(self):
        published = publish_plan(_session(), _plan(), bundle=_bundle(),
                                 check_config=_check_config())
        plan = {"published_plan": published, "groups": published["groups"]}
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(tmp, release_plan_provider=lambda *_: plan)
            evidence = merger._acceptance_evidence("p", "v1")
            self.assertEqual(evidence["acceptance_basis_sha256"],
                             published["acceptance"]["acceptance_basis_sha256"])
            self.assertTrue(evidence["acceptance_basis_valid"])
            merger._ensure_integration("p", "v1")
            merger.store.update_integration("p", "v1", qa_final_report={
                "project_id": "p", "spec_version": "v1", "passed": True,
                "head_commit": "a" * 40, "head_tree": "b" * 40,
                "check_version": "orch-check/1.0.0",
                "plan_sha256": published["plan_sha256"],
                "acceptance_basis_sha256": evidence["acceptance_basis_sha256"],
                "check_config_sha256": "c" * 64,
                "acceptance_evidence": evidence,
            })
            snap = merger.snapshot_projection("p", "v1")
            qa = snap["qa_final"]
            self.assertEqual(qa["acceptance_basis_sha256"],
                             evidence["acceptance_basis_sha256"])
            self.assertEqual(qa["plan_sha256"], published["plan_sha256"])
            self.assertEqual(qa["check_config_sha256"], "c" * 64)
            self.assertFalse(qa["legacy_plan"])


if __name__ == "__main__":
    unittest.main()

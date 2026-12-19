import json

from execution_plane.service import OrchestratorError, stable_json_sha256
from orchestrator.delegation_contract import validate_merge_audit_receipt
from se_contracts.integration import IntegrationError
from tests.test_l3_release_hard_gate import CASE, GRAPH
from tests.test_total_merger import BOOT, M01_CORE, PROJECT, SPEC, DirectMergerFixture
from tests.test_v6_delegation_adapter import DelegatedChainFixture, make_directives


class TestExpectedGroups(DirectMergerFixture):
    def test_plan_controls_completion_even_with_stale_expected(self):
        merger = self.driver.merger
        groups = {BOOT: {"required": True}, M01_CORE: {"required": False}}
        plan = {"groups": groups, "graph_sha256": GRAPH,
                "published_plan": {"groups": groups, "acceptance": {"engine": "html5-web"}}}
        merger.release_plan_provider = lambda *_: plan
        for invalid in (None, [], [BOOT], [BOOT, M01_CORE, "extra"]):
            with self.assertRaises(IntegrationError):
                merger.set_expected_groups(PROJECT, SPEC, invalid)
        merger.set_expected_groups(PROJECT, SPEC, list(groups))
        merger.store.update_integration(PROJECT, SPEC, expected_groups=[BOOT])
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        self.assertEqual(merger._completion_blockers(PROJECT, SPEC)[1], [M01_CORE])
        merger.release_contracts = [{
            "project_id": PROJECT, "spec_version": SPEC, "approval_id": "fixture",
            "plan_sha256": GRAPH, "scenario_files": {}, "scenario_sha256": stable_json_sha256({}),
            "required_groups": [BOOT], "optional_groups": [M01_CORE],
            "engine": "html5-web", "html_cases": [CASE],
        }]
        self.assertEqual(merger._completion_blockers(PROJECT, SPEC), ({}, [], 1))
        del plan["published_plan"]
        self.assertEqual(merger._completion_blockers(PROJECT, SPEC)[1], [M01_CORE])
        with self.assertRaises(IntegrationError):
            merger.set_expected_groups(PROJECT, SPEC, [BOOT])
        with self.assertRaises(IntegrationError):
            merger.declare_complete(PROJECT, SPEC, declared_by="test")
        merger.release_plan_provider = None
        with self.assertRaises(IntegrationError):
            merger.declare_complete(PROJECT, SPEC, declared_by="test")


class TestServiceGroups(DelegatedChainFixture):
    def test_full_draft_only(self):
        groups = [g["group_id"] for g in self.snapshot()["plan"]["groups"]]
        for invalid in (None, [], [BOOT], groups + ["extra"]):
            with self.assertRaises(OrchestratorError):
                self.cmd("set_expected_groups", expected_groups=invalid)
        self.cmd("set_expected_groups", expected_groups=groups)
        self.assertEqual(set(self.integration()["expected_groups"]), set(groups))

    def test_reject_rework_deliver_receive(self):
        self.cmd("dispatch", BOOT, **make_directives())

        def deliver():
            self.produce_all(BOOT)
            self.cmd("candidate", BOOT)
            self.cmd("deliver", BOOT)
            self.cmd("receive", BOOT)
            delivery = self.group(BOOT)["delivery"]
            self.assertEqual(delivery["status"], "MILESTONE_ACTIVE")
            return delivery

        old = deliver()
        manifest_path = self.total_repo() / ".se-total.json"
        before = json.loads(manifest_path.read_text())
        self.cmd("reject_total", rejected_by="human_director", audit_id="bounce",
                 rejected_group_ids=[BOOT], reason="重新验证")
        merger = self.rt.service._total_merger
        with self.assertRaises(IntegrationError):
            merger.submit_package(PROJECT, SPEC, BOOT, old["package_sha256"], old["candidate_id"])
        new = deliver()
        after = json.loads(manifest_path.read_text())
        self.assertGreater(after["rework_generation"], before["rework_generation"])
        for key in ("candidate_id", "package_sha256"):
            self.assertEqual(after["packages"][0][key], new[key])
        for key in ("candidate_id", "package_sha256", "candidate_commit"):
            self.assertNotEqual(old[key], new[key], key)
        receipt = new["merge_audit_receipt"]
        self.assertEqual(receipt["candidate_id"], new["candidate_id"])
        self.assertEqual(receipt["artifact_manifest_sha256"], new["manifest_sha256"])
        self.assertEqual(receipt["git_commit_sha"], new["candidate_commit"])
        self.cmd("receive", BOOT)
        events = self.delivered_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["payload"]["merge_audit_receipt"], receipt)
        manifest = self.group(BOOT)["manifest"]
        bindings = dict(group_id=BOOT, authorization_id=manifest["authorization_id"],
                        revision_seq=manifest["revision_seq"], task_ids=["TECH-001"],
                        candidate_id=new["candidate_id"], baseline=new["integration_base"],
                        manifest_sha256=new["manifest_sha256"],
                        verification_evidence=new["verification_evidence"],
                        config={"delegation": {"mode": "delegated", "target_branch": "bornshinenew"}})
        audit = validate_merge_audit_receipt(receipt, **bindings)
        self.assertTrue(audit["valid"], audit["errors"])
        self.assertFalse(validate_merge_audit_receipt(old["merge_audit_receipt"], **bindings)["valid"])

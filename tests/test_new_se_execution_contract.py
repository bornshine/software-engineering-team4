"""Round-trip the shipped delegated configuration over a local signed spool."""

import gc
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from orchestrator.engine import OrchestratorEngine, plan_architecture
from run_all import _load_base_yaml, configure_execution_integration
from se_contracts.hashing import delivery_index_matches, stable_json_sha256
from tests.test_total_merger import BOOT, FIXTURE, PROJECT, ROOT, SPEC, ServiceChainFixture


class TestNewSEExecutionContract(ServiceChainFixture):
    def _new_runtime(self, extra_config=None):
        self.addCleanup(gc.collect)
        l2 = _load_base_yaml(ROOT / "orchestrator_runtime.yaml")
        l2.update(
            state_root=str(self.root / "l2"),
            workspace_root=str(self.root / "workspace"),
            dag_architect={"mode": "deterministic"},
            test_mode={"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        )
        l3 = {"state_root": str(self.state_root)}
        configure_execution_integration(l2, l3, ROOT)
        common = {
            "project_id": PROJECT, "spec_version": SPEC, "channel_id": uuid4().hex,
            "directory": str(self.root / "spool"), "protocol": "exec-protocol/v2",
        }
        env = patch.dict(os.environ, SE_TEST_L2_KEY="a" * 64, SE_TEST_L3_KEY="b" * 64)
        env.start()
        self.addCleanup(env.stop)
        l2["execution_remote"] = dict(common, role="orchestrator",
                                      send_key_env="SE_TEST_L2_KEY", receive_key_env="SE_TEST_L3_KEY")
        l3["execution_remote"] = dict(common, role="execution",
                                      send_key_env="SE_TEST_L3_KEY", receive_key_env="SE_TEST_L2_KEY")
        self.eng = OrchestratorEngine(l2, base_dir=ROOT, force_mock=True)
        def plan_with_hard_edge(*args, **kwargs):
            result = plan_architecture(*args, **kwargs)
            modules = result.plan["modules"]
            upstream, follower = modules[0]["task_ids"][0], modules[1]["task_ids"][0]
            task = next(t for t in result.plan["tasks"] if t["task_id"] == follower)
            task["depends_on"] = sorted(set(task["depends_on"]) | {upstream})
            return result

        with patch("orchestrator.engine.plan_architecture", side_effect=plan_with_hard_edge):
            # 与 ServiceChainFixture 的 L3 会话显式同一引擎，测试不依赖
            # 本机 .studio_engine_plugins.json 中用户选择的默认引擎。
            self.eng.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
        self.eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return super()._new_runtime({**l3, "execution_templates": []})

    def _dispatch_bootstrap(self):
        dispatched = self.eng.dispatch_ready_groups(PROJECT)
        self.assertEqual(dispatched["dispatched_groups"], [BOOT])
        sync = self.cmd("sync")
        self.assertEqual(sync["errors"], [], sync)
        self.assertIsNotNone(self.group(BOOT))

    def test_new_se_merge_receipt_and_modular_dispatch(self):
        self._dispatch_bootstrap()
        self.produce_all(BOOT)
        self.cmd("candidate", BOOT)
        candidate = self.group(BOOT)["candidate"]
        self.cmd("deliver", BOOT)
        self.cmd("receive", BOOT)
        delivery = self.group(BOOT)["delivery"]
        self.assertEqual(delivery["merge_revision"], 0)
        self.assertEqual(delivery["package_sha256"], candidate["package_sha256"])
        self.assertEqual(delivery["merge_audit_receipt"]["target_branch"], "new-SE")
        self.assertNotEqual(delivery["baseline"], delivery["integration_base"])

        published = self.cmd("sync")
        self.assertEqual(published["errors"], [], published)
        sync = self.eng.sync_execution(PROJECT)
        self.assertEqual(sync["errors"], [], sync)
        self.assertIn(BOOT, sync["received_deliveries"])
        receipt = self.eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        self.assertEqual(receipt["verification_mode"], "delegated_receipt")
        self.assertFalse(receipt["release_eligible"])
        self.eng.activate_milestone(PROJECT, BOOT)
        ack = self.cmd("sync")
        self.assertEqual(ack["errors"], [], ack)
        self.assertEqual(self.group(BOOT)["delivery"]["e8_audit"]["status"], "TECH_ACCEPTED")

        state = self.eng._load_e1_e8_state(self.eng._load_session(PROJECT))
        l2_groups = state["plan"]["groups"]
        l3_groups = {entry["group_id"]: entry for entry in self.snapshot()["plan"]["groups"]}
        modular = [g for g in l2_groups.values() if g.get("architecture_module_id")]
        self.assertTrue(any(g["group_id"] != f"TG-{g['gdd_ref']}" for g in modular))
        self.assertTrue(any(set(g["depends_on"]) - {BOOT} for g in modular))
        for group in modular:
            peer = l3_groups[group["group_id"]]
            self.assertEqual(peer["task_ids"], group["task_ids"])
            self.assertEqual(peer["depends_on"], group["depends_on"])
        dispatched = self.eng.dispatch_ready_groups(PROJECT)["dispatched_groups"]
        self.assertTrue(dispatched)
        sync = self.cmd("sync")
        self.assertEqual(sync["errors"], [], sync)
        self.assertTrue(all(self.group(gid) for gid in dispatched))

    def test_missing_receipt_returns_e8_rejection_to_execution(self):
        self.rt.service.delegation_target_branch = None
        self._dispatch_bootstrap()
        self.produce_all(BOOT)
        self.cmd("candidate", BOOT)
        self.cmd("deliver", BOOT)
        published = self.cmd("sync")
        self.assertEqual(published["errors"], [], published)
        sync = self.eng.sync_execution(PROJECT)
        self.assertEqual(sync["errors"], [], sync)
        self.assertIn(BOOT, sync["received_deliveries"])
        receipt = self.eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["failure"]["code"], "DELEGATED_RECEIPT_REQUIRED")
        ack = self.cmd("sync")
        self.assertEqual(ack["errors"], [], ack)
        self.assertEqual(self.group(BOOT)["delivery"]["status"], "TECH_REJECTED")


    def _request_missing_receipt(self):
        # Exercise delegated delivery even when the local defaults select legacy E8.
        self.eng.config.setdefault("delegation", {})["target_branch"] = "new-SE"
        self.rt.service.delegation_target_branch = "new-SE"
        self._dispatch_bootstrap()
        prior_auth = self.group(BOOT)["manifest"]["authorization_id"]
        self.produce_all(BOOT)
        self.cmd("candidate", BOOT)
        self.cmd("deliver", BOOT)
        with patch("execution_plane.total_merger.build_merge_audit_receipt",
                   side_effect=ValueError("receipt generation failed")) as mint:
            self.cmd("receive", BOOT)
        mint.assert_called()
        delivery = self.group(BOOT)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE")
        self.assertNotIn("merge_audit_receipt", delivery)
        self.assertEqual(self.cmd("sync")["errors"], [])
        self.assertIn(BOOT, self.eng.sync_execution(PROJECT)["received_deliveries"])
        receipt = self.eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["failure"]["code"], "DELEGATED_RECEIPT_REQUIRED")
        self.assertTrue(receipt["retryable"])
        request = receipt["resend_request"]
        self.assertEqual(request["kind"], "merge_audit_receipt")
        self.assertEqual(request["group_id"], BOOT)
        for field in ("candidate_id", "package_sha256"):
            self.assertEqual(request[field], delivery[field])
        return prior_auth

    def test_missing_receipt_resend_remints_receipt_and_is_accepted(self):
        self._request_missing_receipt()
        self.assertEqual(self.cmd("sync")["errors"], [])
        delivery = self.group(BOOT)["delivery"]
        self.assertTrue(delivery.get("merge_audit_receipt"), delivery["delegation"])
        self.assertEqual(delivery["delegation"]["receipt_status"], "generated")
        self.assertIn(BOOT, self.eng.sync_execution(PROJECT)["received_deliveries"])
        receipt = self.eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        self.assertEqual(receipt["verification_mode"], "delegated_receipt")

    def test_failed_receipt_remint_allows_redispatch(self):
        prior_auth = self._request_missing_receipt()
        with patch("execution_plane.total_adapter.build_merge_audit_receipt",
                   side_effect=ValueError("remint failed")):
            self.assertEqual(self.cmd("sync")["errors"], [])
        self.assertIn(BOOT, self.eng.sync_execution(PROJECT)["received_deliveries"])
        receipt = self.eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["verdict"], "TECH_REJECTED")
        self.assertEqual(receipt["failure"]["code"], "DELEGATED_RECEIPT_REMINT_FAILED")
        self.assertEqual(receipt["failure"]["evidence"]["receipt_errors"], ["remint failed"])
        self.assertNotIn("retryable", receipt)
        self.assertNotIn("resend_request", receipt)
        self.assertEqual(self.eng.dispatch_ready_groups(PROJECT)["dispatched_groups"], [BOOT])
        replay = self.cmd("sync")
        self.assertEqual(replay["errors"], [], replay)
        self.assertNotEqual(self.group(BOOT)["manifest"]["authorization_id"], prior_auth)


class TestDeliveryIndex(unittest.TestCase):
    def test_candidate_digest_compatibility(self):
        index = {"items": {}, "bindings": [], "baseline": "baseline", "manifest_sha256": "manifest"}
        initial = {**index, "package_sha256": stable_json_sha256(index)}
        self.assertTrue(delivery_index_matches({**initial, "merge_revision": 0}))
        legacy = {**index, "merge_revision": 3}
        legacy["package_sha256"] = stable_json_sha256(legacy)
        self.assertTrue(delivery_index_matches(legacy))
        self.assertTrue(delivery_index_matches({**legacy, "merge_revision": 1, "package_index_merge_revision": 3}))
        repackaged = {**index, "package_revision": 2}
        repackaged["package_sha256"] = stable_json_sha256(repackaged)
        self.assertTrue(delivery_index_matches({**repackaged, "merge_revision": 1}))
        self.assertFalse(delivery_index_matches({**repackaged, "package_revision": 3, "merge_revision": 2}))
        self.assertFalse(delivery_index_matches({**initial, "bindings": ["tampered"], "merge_revision": 0}))

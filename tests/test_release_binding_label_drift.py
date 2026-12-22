"""approval 标签漂移不得使已合流回执失效；实质漂移/伪造仍拒绝。

现场（2026-12-22 batch2）：续跑换 SE_BATCH_LABEL 后契约 approval_id
由 ...-b2-20261222 变为 ...-one-click-door-godot-b2，plan/scenario
不变，5 个已合流组回执绑定旧标签，QA-FINAL 前置误报
active_candidate_receipt_invalid[TG-BOOTSTRAP-TECH]。
"""
import copy
import unittest

from execution_plane.release_contract import ReleaseContract
from se_contracts.hashing import stable_json_sha256


def _contract(**overrides):
    config = {
        "project_id": "one-click-door-godot-b2", "spec_version": "v1.0.0",
        "approval_id": "godot-fullchain-release-review-one-click-door-godot-b2",
        "plan_sha256": "5" * 64, "scenario_files": {},
        "scenario_sha256": stable_json_sha256({}),
        "required_groups": ["TG-BOOTSTRAP-TECH", "TG-INTEG-RUNTIME"],
        "optional_groups": [],
        "group_required_files": {"TG-INTEG-RUNTIME": ["game/project.godot"]},
        "engine": "godot4-2d", "html_cases": [],
        "godot_cases": [{"id": "outcome", "steps": [
            {"id": "finish", "action": "finish",
             "before": "playing", "after": "won", "outcome": "win"}]}],
        "godot_executable": "/opt/godot", "browser_executable": None,
        "audit_backfill": {}, "superseded_plan_sha256s": [],
    }
    config.update(overrides)
    return ReleaseContract.model_validate(config)


class BindingMatchesTest(unittest.TestCase):
    def setUp(self):
        self.contract = _contract()
        self.old = _contract(
            approval_id="godot-fullchain-release-review-b2-20261222")

    def test_exact_identity_matches(self):
        self.assertTrue(self.contract.binding_matches(self.contract.identity))

    def test_label_only_drift_matches(self):
        # 旧契约与当前契约除 approval_id 外逐字段相同：可重算证明。
        self.assertNotEqual(self.old.identity, self.contract.identity)
        self.assertTrue(self.contract.binding_matches(self.old.identity))

    def test_substantive_drift_rejected(self):
        # 任一实质字段变化后，旧回执绑定不再匹配当前契约，
        # 须走 audit_backfill 真复验重绑，不得靠标签兼容放行。
        drifts = [
            {"required_groups": ["TG-BOOTSTRAP-TECH"], "group_required_files": {}},
            {"optional_groups": ["TG-M05"]},
            {"group_required_files": {"TG-INTEG-RUNTIME": ["game/src/main.gd"]}},
            {"godot_cases": [{"id": "outcome", "steps": [
                {"id": "finish", "action": "finish",
                 "before": "playing", "after": "lost", "outcome": "loss"}]}]},
            {"godot_executable": "/opt/other-godot"},
            {"audit_backfill": {"a" * 40: "backfill-1"}},
            {"superseded_plan_sha256s": ["6" * 64]},
            {"plan_sha256": "7" * 64},
            {"scenario_files": {"game/tests/scenarios/x/index.yaml": "8" * 64},
             "scenario_sha256": stable_json_sha256(
                 {"game/tests/scenarios/x/index.yaml": "8" * 64})},
            {"spec_version": "v2.0.0"},
            {"project_id": "other-project"},
        ]
        for drift in drifts:
            with self.subTest(drift=drift):
                current = _contract(**drift)
                self.assertFalse(current.binding_matches(self.old.identity))

    def test_forged_or_tampered_binding_rejected(self):
        binding = copy.deepcopy(self.old.identity)
        for mutate in (
            lambda b: b.update(contract_sha256="0" * 64),
            lambda b: b.update(plan_sha256="0" * 64),
            lambda b: b.update(scenario_sha256="0" * 64),
            lambda b: b.update(approval_id=""),
            lambda b: b.update(approval_id="x" * 129),
            lambda b: b.update(approval_id=None),
            lambda b: b.pop("contract_sha256"),
            lambda b: b.update(extra="field"),
        ):
            forged = copy.deepcopy(binding)
            mutate(forged)
            self.assertFalse(self.contract.binding_matches(forged), forged)
        for forged in (None, {}, "identity", [], 42):
            self.assertFalse(self.contract.binding_matches(forged))


if __name__ == "__main__":
    unittest.main()

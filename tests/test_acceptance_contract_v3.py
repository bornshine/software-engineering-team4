from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

from orchestrator.engine import apply_l3_rework_sync
from se_contracts.acceptance_contract import (
    advance_acceptance_plan, check_envelope, compile_contract, contract_context, normalize_envelope_policy,
    validate_change_request, validated_predecessors,
)
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.level2_qa import _l2_excerpt_budget, collect_artifact_excerpts
from se_contracts.schemas import OrchestratorError


class TestCompiledAcceptance(TestCase):
    def setUp(self):
        self.tid = "AUD-001"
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
            "envelope_policy": normalize_envelope_policy({"enabled": True, "task_kinds": ["AUD"]}),
            "scenario_approval": {"version": 2, "approved_by": "fixture", "files": {}},
        }
        self.plan = {"acceptance": {"acceptance_basis": self.basis,
                                    "acceptance_basis_sha256": stable_json_sha256(self.basis)},
                     "groups": {"TG-M1": {"task_ids": [self.tid]}}, "plan_version": 2}
        self.plan["plan_sha256"] = stable_json_sha256(self.plan)
        ctx = contract_context(self.plan, self.tid)
        self.item = ctx["acceptance_items"][0]
        self.request = {
            "request_id": str(uuid4()), "task_id": self.tid, "ac_id": self.item["ac_id"],
            "source_req_id": self.tid, "source_ac_id": "AUD-001-AC8",
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": "Loop length is 3 seconds.", "proposed_standard": "Loop length is 4 seconds.",
            "change_type": "IN_ENVELOPE_TARGET", "replacement_verification": "Measure full duration.",
            "preserved_invariants": "Keep loop seam.", "risk_and_impact": "One local ambience clip.",
            "reproduction": "The duration check recorded the observed length.",
            "attempt": 1, "attempt_count": 1, "attempted_solutions": ["Regenerate clip."],
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav", "sha256": "a" * 64}],
        }

    def test_target_is_bound_to_explicit_source_and_frozen_policy(self):
        self.assertEqual(self.item["ac_id"], "AUD-001-AC1")
        self.assertEqual(self.item["source_ac_id"], "AUD-001-AC8")
        self.assertEqual(self.contract["tasks"][self.tid][1]["strength"], "HARD")
        item = validate_change_request(self.request, self.plan, self.tid)
        self.assertEqual(check_envelope(self.plan, self.request, item, "AUD"), "target_in_envelope")
        for proposed, reason in (
            ("Loop length is 5 seconds.", "target_outside_range"),
            ("Loop length is 4 minutes.", "measurement_changed"),
        ):
            request = {**self.request, "proposed_standard": proposed}
            self.assertEqual(check_envelope(self.plan, request, item, "AUD"), reason)
        self.assertEqual(check_envelope(self.plan, self.request, {**item, "strength": "HARD"}, "AUD"),
                         "hard_criterion")
        self.basis["envelope_policy"] = normalize_envelope_policy({})
        self.assertEqual(check_envelope(self.plan, self.request, item, "AUD"), "policy_disabled")

    def test_stale_or_unsubstantiated_ccr_rejected(self):
        for request in (
            {**self.request, "acceptance_basis_sha256": "old"},
            {**self.request, "evidence": []},
            {**self.request, "source_ac_id": "wrong"},
        ):
            with self.assertRaises(OrchestratorError):
                validate_change_request(request, self.plan, self.tid)

    def test_evolution_replays_from_the_original_approved_version(self):
        options = {"at": "2026-12-21T00:00:00Z", "group_id": "TG-M1", "authorization_id": "a1"}
        revised = advance_acceptance_plan(self.plan, self.request, "AUD", **options)
        original = self.plan["plan_sha256"]
        tasks = {self.tid: SimpleNamespace(kind="AUD")}
        self.assertEqual(validated_predecessors(revised, self.contract, tasks), [original])
        ctx = contract_context(revised, self.tid)
        self.assertEqual(ctx["acceptance_criteria"][0]["text"], "Loop length is 4 seconds.")
        self.assertNotEqual(revised["plan_sha256"], original)
        with self.assertRaises(OrchestratorError):
            advance_acceptance_plan(revised, self.request, "AUD", **options)
        revised["groups"]["TG-M1"]["required"] = False
        with self.assertRaises((ValueError, OrchestratorError)):
            validated_predecessors(revised, self.contract, tasks)


class TestReworkReceipt(TestCase):
    def test_current_revocation_only_applies_once(self):
        binding = {"plan_sha256": "p", "acceptance_basis_sha256": "b"}
        record = {"status": "MILESTONE_ACTIVE", "authorization_id": "a1", "task_ids": ["SYS-1"],
                  "acceptance_binding": binding, "delivery_meta": {"package_sha256": "package"}}
        receipt = {**binding, "authorization_id": "a1", "rework_id": "r1",
                   "revoked_package_sha256": "package", "rework_generation": 2, "task_ids": ["SYS-1"]}
        for patch in ({"authorization_id": "old"}, {"plan_sha256": "old"},
                      {"rework_generation": 1}, {"revoked_package_sha256": "old"}, {}):
            snap = {"TG-M1": {"blockers": ["SYS-1"], "release_rework_receipt": {**receipt, **patch}}}
            rec = {"TG-M1": {**record}}
            self.assertEqual(bool(apply_l3_rework_sync(rec, snap, integration_state="REWORK",
                                                       rework_generation=2)), not patch)
            self.assertFalse(apply_l3_rework_sync(rec, snap, integration_state="REWORK", rework_generation=2))


class TestExcerptEvidence(TestCase):
    def test_compiled_review_scales_and_prioritizes_required_file(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            names = [f"a{i}.js" for i in range(5)] + ["z.test.js"]
            for name in names:
                (root / name).write_text("x" * 35000, encoding="utf-8")
            ctx = {"acceptance_contract_sha256": "digest", "output_contract": {"required_files": [names[-1]]}}
            excerpts, _ = collect_artifact_excerpts(root, names, **_l2_excerpt_budget(ctx, root, names))
            test = excerpts[0]
            self.assertEqual(test["path"], names[-1])
            self.assertFalse(test["truncated"])
            self.assertEqual(test["file_sha256"], compute_file_sha256(root / names[-1]))
            self.assertTrue(excerpts[-1]["truncated"])

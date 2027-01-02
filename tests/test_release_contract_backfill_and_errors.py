"""Regression tests for Track 1B:
1. Audited automatic reverification backfill for legacy real MERGED packages whose
   release_receipt has release_binding=None (both explicit and auto-derived contracts).
2. Strict negative gates: mismatched non-None release_binding, mock packages,
   solo_only packages, and failed reverification are NEVER auto-backfilled or passed.
3. _service_total.py structured IntegrationError passthrough (integration_code,
   blockers, missing_expected_groups, message) while preserving ERR_EXEC_CONFLICT / HTTP 409.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane._service_total import _ServiceTotalMixin
from execution_plane.release_evidence import build_candidate_receipt
from execution_plane.total_merger import TotalMerger
from execution_plane.total_verify import (
    ensure_bundle,
    ensure_session,
    ensure_task,
    head_tree,
    main_head,
    run_git,
)
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.integration import (
    ERR_TOTAL_NOT_COMPLETE,
    ERR_TOTAL_QA_FINAL_NOT_PASSED,
    IntegrationError,
)
from se_contracts.release_plan import publish_plan
from se_contracts.schemas import OrchestratorError
from se_contracts.seam_governance import ERR_SEAM_RECEIPTS_MISSING_OR_FAILED

PROJECT = "legacy-backfill-fixture"
SPEC = "v1"
PATH = "game/src/main.js"
CASE = {
    "id": "finish",
    "steps": [
        {
            "id": "click-finish",
            "click": "#go",
            "selector": "#state",
            "before": "playing",
            "after": "won",
            "outcome": "win",
        }
    ],
}


class LegacyUnboundBackfillTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="track1b-backfill-")
        self.addCleanup(tmp.cleanup)
        self.tmp_root = Path(tmp.name)
        self.plan = {"graph_sha256": "a" * 64, "groups": {"BOOT": {}}}
        self.config = {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "approval_id": "fixture-approval",
            "plan_sha256": "a" * 64,
            "scenario_files": {},
            "scenario_sha256": stable_json_sha256({}),
            "required_groups": ["BOOT"],
            "optional_groups": [],
            "engine": "html5-web",
            "html_cases": [CASE],
        }
        self.merger = TotalMerger(
            self.tmp_root,
            release_contracts=[self.config],
            release_plan_provider=lambda *_: self.plan,
        )
        self.merger._ensure_integration(PROJECT, SPEC)
        self.git = self.merger._git(PROJECT, SPEC)
        self.repo = self.git.repo_dir

    def _freeze_plan(self):
        session, _ = ensure_session(PROJECT, SPEC, None)
        session.tech_profile.engine_plugin_id = "html5-web"
        session.tech_profile.engine_selection_source = "explicit_request"
        ensure_task(session, "QA-FINAL")
        ensure_task(session, "TECH-BOOT")
        bundle, _ = ensure_bundle(PROJECT, SPEC, None, session)
        groups = {
            "BOOT": {
                "group_id": "BOOT",
                "required": True,
                "task_ids": ["TECH-BOOT"],
                "depends_on": [],
            }
        }
        approval = {
            "version": 1,
            "approved_by": "fixture",
            "files": {},
            "manifest_sha256": stable_json_sha256({}),
        }
        published = publish_plan(
            session,
            {
                "revision_seq": 1,
                "groups": groups,
                "task_edges": {tid: list(task.depends_on) for tid, task in session.tasks.items()},
            },
            bundle=bundle,
            scenario_approval=approval,
            check_config={"config_sha256": "b" * 64, "registry_version": "fixture", "checks": []},
        )
        self.plan.update(published_plan=published, groups=groups, graph_sha256=published["plan_sha256"])
        self.merger.release_contracts[0]["plan_sha256"] = published["plan_sha256"]
        return session, bundle

    def _commit_merged_package(
        self,
        session,
        bundle,
        *,
        verification_mode: str = "real",
        bind_contract=None,
        solo_only: bool = False,
    ):
        base = main_head(self.git)
        target = self.repo / PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("export const ready = true;\n", encoding="utf-8")
        run_git(self.git, ["add", "--", "game"])
        run_git(self.git, ["commit", "-m", "BOOT legacy merge"])
        commit = main_head(self.git)
        sha = compute_file_sha256(target)

        manifest = {
            "authorization_id": "boot-auth-1",
            "revision_seq": 1,
            "graph_sha256": self.plan["graph_sha256"],
        }
        self.plan.setdefault("dispatched", {})["BOOT"] = {"manifest": manifest}
        auth = {**manifest, "manifest_sha256": stable_json_sha256(manifest)}
        entry = {
            "group_id": "BOOT",
            "group_kind": "bootstrap",
            "task_ids": ["TECH-BOOT"],
            "release_authorization": auth,
        }
        if solo_only:
            entry["solo_only"] = True
        files = [{"path": PATH, "sha256": sha}]
        artifacts = {"TECH-BOOT": {"version": 1, "files": files}}
        row = {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "group_id": "BOOT",
            "package_sha256": stable_json_sha256(artifacts),
            "candidate_id": "BOOT-candidate",
            "candidate_commit": commit,
            "integration_base": base,
            "candidate_tree": head_tree(self.git, commit),
            "status": "MERGED",
            "payload": {
                "group_entry": entry,
                "artifacts": artifacts,
                "session": session.model_dump(mode="json"),
                "bundle": bundle.model_dump(mode="json"),
            },
        }
        outcome = SimpleNamespace(
            candidate_commit=commit,
            integration_base=base,
            candidate_tree=row["candidate_tree"],
            managed_outputs=[],
            tree_files={PATH: sha},
            verification=[{"check_id": "initial", "result": "PASS"}],
            l1_reports={"TECH-BOOT": {"passed": True}},
            l2_reports={"TECH-BOOT": {"decision": "PASS"}},
        )
        proof = build_candidate_receipt(
            self.git,
            row,
            outcome,
            entry,
            artifacts,
            [],
            {},
            contract=bind_contract,
        )
        if bind_contract is not None:
            self.merger._bind_acceptance_receipt(proof, bind_contract, PROJECT, SPEC, outcome)
        receipt = {
            "release_receipt": proof,
            "verification_mode": verification_mode,
            "tree_files": {PATH: sha},
            "l1_reports": outcome.l1_reports,
            "l2_reports": outcome.l2_reports,
        }
        if solo_only:
            receipt["solo_only"] = True
        row["receipt"] = receipt
        self.merger.store.insert_package(row)
        return row, commit

    def test_legacy_unbound_real_merged_package_auto_backfills_and_passes_gate(self):
        session, bundle = self._freeze_plan()
        # Merged while no ReleaseContract was wired -> release_binding is None
        row, commit = self._commit_merged_package(session, bundle, verification_mode="real", bind_contract=None)
        self.assertIsNone(row["receipt"]["release_receipt"]["release_binding"])

        # Switch to auto-derived contract (empty explicit release_contracts) to match production path
        self.merger.release_contracts = []
        contract = self.merger._release_contract(PROJECT, SPEC)
        self.assertEqual(contract.audit_backfill, {})

        verified = SimpleNamespace(
            verdict="TECH_ACCEPTED",
            verification_mode="real",
            candidate_commit=commit,
            l1_reports={"TECH-BOOT": {"passed": True}},
            l2_reports={"TECH-BOOT": {"decision": "PASS"}},
            verification=[{"check_id": "reverify", "result": "PASS"}],
        )
        with patch("execution_plane.total_merger.verify_package", return_value=verified) as reverify:
            self.merger._backfill_release_receipts(PROJECT, SPEC, contract, session, bundle, {"model": "real-qa"})
            reverify.assert_called_once()
            # Idempotent: second call must not re-run verify_package
            self.merger._backfill_release_receipts(PROJECT, SPEC, contract, session, bundle, {"model": "real-qa"})
            reverify.assert_called_once()

        stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
        proof = stored["receipt"]["release_receipt"]
        self.assertEqual(proof["origin"], "audit_backfill")
        self.assertEqual(proof["backfill_reason"], "legacy_unbound_merged_package")
        self.assertEqual(stored["receipt"]["backfill_reason"], "legacy_unbound_merged_package")
        self.assertTrue(contract.binding_matches(proof["release_binding"]))

        events = self.merger.store.list_events(
            PROJECT, SPEC, event_type="total_legacy_receipt_backfilled", limit=None
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["backfill_reason"], "legacy_unbound_merged_package")
        self.assertEqual(events[0]["payload"]["group_id"], "BOOT")

        # Release gate now passes cleanly against the exact same authoritative contract
        _, gate = self.merger._release_gate(PROJECT, SPEC, self.git, commit)
        self.assertEqual(gate["approval_id"], contract.approval_id)

    def test_mismatched_non_null_release_binding_is_never_auto_overwritten(self):
        session, bundle = self._freeze_plan()
        old_contract = self.merger._release_contract(PROJECT, SPEC)
        row, commit = self._commit_merged_package(
            session, bundle, verification_mode="real", bind_contract=old_contract
        )
        self.assertIsNotNone(row["receipt"]["release_receipt"]["release_binding"])

        # Change a substantive field on the current contract so binding no longer matches
        drifted_case = json.loads(json.dumps(CASE))
        drifted_case["steps"][0]["selector"] = "#different-state"
        self.merger.release_contracts[0]["html_cases"] = [drifted_case]
        new_contract = self.merger._release_contract(PROJECT, SPEC)
        self.assertFalse(new_contract.binding_matches(row["receipt"]["release_receipt"]["release_binding"]))

        with patch("execution_plane.total_merger.verify_package") as reverify:
            self.merger._backfill_release_receipts(PROJECT, SPEC, new_contract, session, bundle, {"model": "real-qa"})
            reverify.assert_not_called()

        stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
        self.assertEqual(stored["receipt"]["release_receipt"]["origin"], "native")
        with self.assertRaises(IntegrationError) as err:
            self.merger._release_gate(PROJECT, SPEC, self.git, commit)
        self.assertEqual(err.exception.code, ERR_TOTAL_QA_FINAL_NOT_PASSED)
        self.assertEqual(err.exception.evidence["reason"], "active_candidate_receipt_invalid")

    def test_mock_and_solo_only_unbound_packages_are_never_auto_backfilled(self):
        for label, kwargs in (
            ("mock_mode", {"verification_mode": "mock", "solo_only": False}),
            ("solo_only", {"verification_mode": "real", "solo_only": True}),
        ):
            with self.subTest(case=label):
                self.setUp()
                session, bundle = self._freeze_plan()
                row, commit = self._commit_merged_package(session, bundle, bind_contract=None, **kwargs)
                contract = self.merger._release_contract(PROJECT, SPEC)
                with patch("execution_plane.total_merger.verify_package") as reverify:
                    self.merger._backfill_release_receipts(
                        PROJECT, SPEC, contract, session, bundle, {"model": "real-qa"}
                    )
                    reverify.assert_not_called()
                stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
                self.assertIsNone(stored["receipt"]["release_receipt"]["release_binding"])
                with self.assertRaises(IntegrationError) as err:
                    self.merger._release_gate(PROJECT, SPEC, self.git, commit)
                self.assertEqual(err.exception.code, ERR_TOTAL_QA_FINAL_NOT_PASSED)
                self.assertEqual(err.exception.evidence["reason"], "active_candidate_receipt_invalid")

    def test_failed_reverification_blocks_legacy_unbound_backfill(self):
        session, bundle = self._freeze_plan()
        row, commit = self._commit_merged_package(session, bundle, verification_mode="real", bind_contract=None)
        contract = self.merger._release_contract(PROJECT, SPEC)
        rejected = SimpleNamespace(
            verdict="TECH_REJECTED",
            verification_mode="real",
            candidate_commit=commit,
            failure="scenario assertion failed",
        )
        with patch("execution_plane.total_merger.verify_package", return_value=rejected) as reverify:
            with self.assertRaises(IntegrationError) as err:
                self.merger._backfill_release_receipts(
                    PROJECT, SPEC, contract, session, bundle, {"model": "real-qa"}
                )
            reverify.assert_called_once()
        self.assertEqual(err.exception.code, ERR_TOTAL_QA_FINAL_NOT_PASSED)
        self.assertEqual(err.exception.evidence["reason"], "backfill_reverification_failed")
        stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
        self.assertIsNone(stored["receipt"]["release_receipt"]["release_binding"])

    def test_auto_contract_legacy_html_cases_binding_rebinds_deterministically(self):
        from execution_plane.release_contract import ReleaseContract
        from execution_plane.total_merger import derive_auto_release_contract
        from se_contracts.entry_contract import default_html_cases

        session, bundle = self._freeze_plan()
        auto_contract = derive_auto_release_contract(
            PROJECT,
            SPEC,
            self.plan,
            state_events={"states": [
                {"id": "ST_GAME_PHASE",
                 "value_type": "enum(READY|PLAYING|WON|LOST)"}
            ]},
            system_declarations=[{"initial_state": {"ST_GAME_PHASE": "READY"}}],
        )
        self.assertIsNotNone(auto_contract)
        legacy_dump = auto_contract.model_dump(mode="json")
        legacy_dump["html_cases"] = default_html_cases()
        legacy_contract = ReleaseContract.model_validate(legacy_dump)
        self.assertNotEqual(
            legacy_contract.identity["contract_sha256"],
            auto_contract.identity["contract_sha256"],
        )

        row, commit = self._commit_merged_package(
            session,
            bundle,
            verification_mode="real",
            bind_contract=legacy_contract,
        )
        proof_before = row["receipt"]["release_receipt"]
        old_receipt_sha = proof_before["receipt_sha256"]
        self.assertTrue(auto_contract.binding_matches(proof_before["release_binding"]))
        self.assertFalse(auto_contract.binding_matches_current(proof_before["release_binding"]))
        self.assertEqual(
            auto_contract.auto_legacy_binding_profile(proof_before["release_binding"]),
            "auto_html_cases_default_single_click_v1",
        )

        with patch("execution_plane.total_merger.verify_package") as reverify:
            self.merger._backfill_release_receipts(
                PROJECT, SPEC, auto_contract, session, bundle, {"model": "real-qa"}
            )
            reverify.assert_not_called()

        stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
        proof = stored["receipt"]["release_receipt"]
        self.assertEqual(proof["origin"], "native")
        self.assertTrue(auto_contract.binding_matches_current(proof["release_binding"]))
        self.assertEqual(
            proof["auto_contract_compat"]["legacy_html_cases_profile"],
            "auto_html_cases_default_single_click_v1",
        )
        self.assertEqual(
            proof["auto_contract_compat"]["from_contract_sha256"],
            legacy_contract.identity["contract_sha256"],
        )
        self.assertEqual(
            proof["auto_contract_compat"]["to_contract_sha256"],
            auto_contract.identity["contract_sha256"],
        )
        self.assertEqual(
            stored["receipt"]["auto_contract_compat_previous_receipt_sha256"],
            old_receipt_sha,
        )
        self.assertEqual(
            proof["receipt_sha256"],
            stable_json_sha256(
                {k: v for k, v in proof.items() if k != "receipt_sha256"}
            ),
        )
        # Preserved evidence/authorization untouched.
        self.assertEqual(proof["authorization"], proof_before["authorization"])
        self.assertEqual(stored["receipt"]["l1_reports"], row["receipt"]["l1_reports"])
        self.assertEqual(stored["receipt"]["l2_reports"], row["receipt"]["l2_reports"])

        events = self.merger.store.list_events(
            PROJECT, SPEC, event_type="total_auto_contract_receipt_rebound", limit=None
        )
        self.assertEqual(len(events), 1)
        payload = events[0]["payload"]
        self.assertEqual(payload["group_id"], "BOOT")
        self.assertEqual(
            payload["legacy_html_cases_profile"],
            "auto_html_cases_default_single_click_v1",
        )
        self.assertEqual(payload["reason"], "auto_derived_html_cases_version_drift")
        self.assertTrue(payload["audit_id"].startswith("auto-compat-BOOT-"))

        # Idempotent: second call performs no new rebind and no LLM call.
        with patch("execution_plane.total_merger.verify_package") as reverify2:
            self.merger._backfill_release_receipts(
                PROJECT, SPEC, auto_contract, session, bundle, {"model": "real-qa"}
            )
            reverify2.assert_not_called()
        events_again = self.merger.store.list_events(
            PROJECT, SPEC, event_type="total_auto_contract_receipt_rebound", limit=None
        )
        self.assertEqual(len(events_again), 1)

        # Release gate no longer fails on the binding; it reaches its remaining
        # authorization/evidence/history checks and passes them.
        with patch.object(self.merger, "_release_contract", return_value=auto_contract):
            _, gate = self.merger._release_gate(PROJECT, SPEC, self.git, commit)
        self.assertEqual(gate["approval_id"], auto_contract.approval_id)

    def test_auto_contract_substantive_drift_still_rejected(self):
        from execution_plane.release_contract import ReleaseContract
        from execution_plane.total_merger import derive_auto_release_contract
        from se_contracts.entry_contract import default_html_cases

        session, bundle = self._freeze_plan()
        auto_contract = derive_auto_release_contract(
            PROJECT,
            SPEC,
            self.plan,
            state_events={"states": [
                {"id": "ST_GAME_PHASE",
                 "value_type": "enum(READY|PLAYING|WON|LOST)"}
            ]},
            system_declarations=[{"initial_state": {"ST_GAME_PHASE": "READY"}}],
        )
        legacy_dump = auto_contract.model_dump(mode="json")
        legacy_dump["html_cases"] = default_html_cases()
        legacy_binding = ReleaseContract.model_validate(legacy_dump).identity
        # Changing any substantive field (required groups) must not match the
        # legacy auto html_cases compatibility path.
        drifted_dump = auto_contract.model_dump(mode="json")
        drifted_dump["required_groups"] = ["BOOT", "EXTRA-GROUP"]
        drifted = ReleaseContract.model_validate(drifted_dump)
        self.assertFalse(drifted.binding_matches(legacy_binding))
        self.assertFalse(drifted.binding_matches_current(legacy_binding))
        self.assertIsNone(drifted.auto_legacy_binding_profile(legacy_binding))
        # Custom html_cases is not a frozen legacy profile either.
        custom_dump = legacy_dump
        custom_dump["html_cases"] = [{
            "id": "real-entry-outcome",
            "steps": [{
                "id": "click-game-start",
                "click": "#different-start",
                "selector": "#different-state",
                "before": "playing", "after": "won", "outcome": "win",
            }],
        }]
        custom_binding = ReleaseContract.model_validate(custom_dump).identity
        self.assertFalse(auto_contract.binding_matches(custom_binding))


class ServiceTotalErrorPassthroughTest(unittest.TestCase):
    class _StubService(_ServiceTotalMixin):
        def __init__(self, exc: IntegrationError) -> None:
            self._exc = exc

        def _call_merger(self, merger, method_name, *args, **kwargs):
            raise self._exc

        def _submit_total_package(self, *args, **kwargs):
            raise self._exc

    def test_total_project_phase_b_preserves_structured_blockers_and_integration_code(self):
        orig = IntegrationError(
            ERR_TOTAL_NOT_COMPLETE,
            "QA-FINAL 前置不满足：尚未完成（清单未齐且未宣布交完）或存在阻塞包。",
            {
                "blocking_groups": ["TG-GDD-M02"],
                "blockers": {"RELEASE_CONTRACT_REQUIRED": []},
                "missing_expected": ["TG-GDD-M02"],
                "merged_count": 8,
            },
        )
        svc = self._StubService(orig)
        with self.assertRaises(OrchestratorError) as ctx:
            svc._total_project_phase_b(
                object(),
                ("proj-1", "v1.0.0"),
                {},
                None,
                None,
                "run_qa_final",
                {"triggered_by": "tester"},
            )
        err = ctx.exception
        self.assertEqual(err.code, "ERR_EXEC_CONFLICT")
        self.assertEqual(err.details["code"], ERR_TOTAL_NOT_COMPLETE)
        self.assertEqual(err.details["integration_code"], ERR_TOTAL_NOT_COMPLETE)
        self.assertEqual(err.details["blockers"], {"RELEASE_CONTRACT_REQUIRED": []})
        self.assertEqual(err.details["missing_expected_groups"], ["TG-GDD-M02"])
        self.assertEqual(err.details["blocking_groups"], ["TG-GDD-M02"])
        self.assertEqual(err.details["merged_count"], 8)
        self.assertEqual(err.details["message"], str(orig))
        self.assertEqual(err.details["evidence"], orig.evidence)
        self.assertIn("RELEASE_CONTRACT_REQUIRED", err.message)
        self.assertIn("TG-GDD-M02", err.message)

    def test_total_project_phase_b_preserves_seam_receipt_blockers(self):
        orig = IntegrationError(
            ERR_SEAM_RECEIPTS_MISSING_OR_FAILED,
            "QA-FINAL 前置不满足：当前 head 缺少必需的接缝 PASS 回执 ['XINTEG-STATIC-01']。",
            {
                "blocking_checkpoints": ["XINTEG-STATIC-01"],
                "blockers": {"SEAM_RECEIPTS_MISSING_OR_FAILED": ["XINTEG-STATIC-01"]},
            },
        )
        svc = self._StubService(orig)
        with self.assertRaises(OrchestratorError) as ctx:
            svc._total_project_phase_b(
                object(),
                ("proj-1", "v1.0.0"),
                {},
                None,
                None,
                "declare_complete",
                {"declared_by": "tester"},
            )
        err = ctx.exception
        self.assertEqual(err.code, "ERR_EXEC_CONFLICT")
        self.assertEqual(err.details["integration_code"], ERR_SEAM_RECEIPTS_MISSING_OR_FAILED)
        self.assertEqual(err.details["blockers"], {"SEAM_RECEIPTS_MISSING_OR_FAILED": ["XINTEG-STATIC-01"]})
        self.assertEqual(err.details["blocking_checkpoints"], ["XINTEG-STATIC-01"])
        self.assertEqual(err.details["message"], str(orig))

    def test_total_group_phase_b_preserves_structured_conflict_details(self):
        orig = IntegrationError(
            ERR_TOTAL_QA_FINAL_NOT_PASSED,
            "原提交或原授权无法审计核验，须重建候选。",
            {"reason": "backfill_authorization_unverifiable", "group_id": "BOOT"},
        )
        svc = self._StubService(orig)
        with self.assertRaises(OrchestratorError) as ctx:
            svc._total_group_phase_b(
                object(),
                ("proj-1", "v1.0.0"),
                {},
                {"group_id": "BOOT"},
                None,
                None,
                "receive",
                {},
                {"package_sha256": "c" * 64},
            )
        err = ctx.exception
        self.assertEqual(err.code, "ERR_EXEC_CONFLICT")
        self.assertEqual(err.details["integration_code"], ERR_TOTAL_QA_FINAL_NOT_PASSED)
        self.assertEqual(err.details["reason"], "backfill_authorization_unverifiable")
        self.assertEqual(err.details["group_id"], "BOOT")
        self.assertEqual(err.details["message"], str(orig))


if __name__ == "__main__":
    unittest.main()

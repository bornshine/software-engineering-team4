"""Release proof tests use disposable Git repos and a real local browser."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from execution_plane.server import ExecutionHTTPServer, StandaloneExecutionRuntime
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.schemas import Level2Report, OrchestratorError, ProjectState

from execution_plane.html_release_entry import _browser_executable, run_html_entry
from execution_plane.integ_runtime import static_violations, system_declarations_for
from execution_plane.release_contract import BrowserCase
from execution_plane.release_evidence import (
    build_candidate_receipt,
    create_verified_tag,
    optional_withdrawal_paths,
    verify_release_history,
    verify_scenario_binding,
)
from execution_plane.total_merger import (
    TotalMerger,
    _backfill_exception_is_machine_failure,
    _backfill_outcome_is_machine_failure,
    _delegated_evidence_ref_drift_only,
)
from execution_plane.total_verify import approved_scenario_scope, ensure_bundle, ensure_session, ensure_task, head_tree, main_head, run_git
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.release_plan import approved_scenario_files, publish_plan, require_frozen_context, stage_approved_scenarios, validate_published_plan
from se_contracts.schemas import SessionState
from se_contracts.scenario_runner import author_scenarios_for_sys
from se_contracts.integration import (
    ERR_TOTAL_STATE_CONFLICT,
    IntegrationError,
    PackageFailure,
    QaFinalReport,
)


PROJECT = "release-fixture"
SPEC = "v1"
GRAPH = "a" * 64
PATH = "game/src/main.js"
CASE = {
    "id": "finish",
    "steps": [{"id": "click-finish", "click": "#go", "selector": "#state",
               "before": "playing", "after": "won", "outcome": "win"}],
}
INDEX = ('<button id="go" data-testid="game-start">Finish</button>'
         '<output id="state" data-testid="game-state" data-game-state="playing">playing</output>'
         '<script type="module" src="./src/main.js"></script>')
ENTRY = ('document.querySelector("#go").addEventListener("click", (e) => {'
         'if (e.isTrusted) { const el = document.querySelector("#state");'
         ' el.textContent = "won"; el.dataset.gameState = "won"; } });')


class ReleaseHistoryTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = {
            "project_id": PROJECT, "spec_version": SPEC, "approval_id": "fixture-approval",
            "plan_sha256": GRAPH, "scenario_files": {}, "scenario_sha256": stable_json_sha256({}),
            "required_groups": ["BOOT"], "optional_groups": ["OPTIONAL"],
            "engine": "html5-web", "html_cases": [CASE],
        }
        self.plan = {"graph_sha256": GRAPH, "groups": {"BOOT": {}, "OPTIONAL": {}}}
        self.merger = TotalMerger(temporary.name, release_contracts=[self.config],
                                  release_plan_provider=lambda *_: self.plan)
        self.merger._ensure_integration(PROJECT, SPEC)
        self.git = self.merger._git(PROJECT, SPEC)
        self.repo = self.git.repo_dir
        self.contract = self.merger._release_contract(PROJECT, SPEC)

    def _freeze_plan(self):
        session, _ = ensure_session(PROJECT, SPEC, None)
        session.tech_profile.engine_plugin_id = "html5-web"
        session.tech_profile.engine_selection_source = "explicit_request"
        ensure_task(session, "QA-FINAL")
        for gid in self.plan["groups"]:
            ensure_task(session, f"TECH-{gid}")
        bundle, _ = ensure_bundle(PROJECT, SPEC, None, session)
        groups = {gid: {"group_id": gid, "required": gid == "BOOT", "task_ids": [f"TECH-{gid}"], "depends_on": []}
                  for gid in self.plan["groups"]}
        approval = {"version": 1, "approved_by": "fixture", "files": {},
                    "manifest_sha256": stable_json_sha256({})}
        plan = publish_plan(session, {"revision_seq": 1, "groups": groups,
                                      "task_edges": {tid: list(task.depends_on)
                                                     for tid, task in session.tasks.items()}},
                            bundle=bundle, scenario_approval=approval,
                            check_config={"config_sha256": "b" * 64, "registry_version": "fixture", "checks": []})
        self.plan.update(published_plan=plan, groups=groups, graph_sha256=plan["plan_sha256"])
        self.merger.release_contracts[0]["plan_sha256"] = plan["plan_sha256"]
        self.contract = self.merger._release_contract(PROJECT, SPEC)
        return session, bundle

    def _commit_package(self, group, text, base_sha=None, previous=None, html=False,
                        managed=None):
        base = main_head(self.git)
        path = self.repo / PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        files = [{"path": PATH, "sha256": compute_file_sha256(path)}]
        if base_sha is not None:
            files[0]["base_sha256"] = base_sha
        if html:
            index = self.repo / "game/index.html"
            index.write_text(INDEX, encoding="utf-8")
            files.append({"path": "game/index.html", "sha256": compute_file_sha256(index)})
        managed = dict(managed or {})
        for rel, (declared_sha, final_text) in managed.items():
            target = self.repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(final_text, encoding="utf-8")
            files.append({"path": rel, "sha256": declared_sha})
        run_git(self.git, ["add", "--", "game"])
        run_git(self.git, ["commit", "-m", group])
        commit = main_head(self.git)
        sha = compute_file_sha256(path)
        manifest = {"authorization_id": group + "-approval", "graph_sha256": self.plan["graph_sha256"]}
        self.plan.setdefault("dispatched", {})[group] = {"manifest": manifest}
        auth = {**manifest, "manifest_sha256": stable_json_sha256(manifest)}
        entry = {"release_authorization": auth}
        artifacts = {"TASK": {"version": 1, "files": files}}
        row = {"project_id": PROJECT, "spec_version": SPEC, "group_id": group,
               "package_sha256": stable_json_sha256(artifacts), "candidate_id": group + "-candidate",
               "candidate_commit": commit, "integration_base": base,
               "candidate_tree": head_tree(self.git, commit), "status": "MERGED",
               "payload": {"group_entry": entry, "artifacts": artifacts}}
        tree_files = {PATH: sha, **{rel: compute_file_sha256(self.repo / rel) for rel in managed}}
        outcome = SimpleNamespace(
            candidate_commit=commit, integration_base=base, candidate_tree=row["candidate_tree"],
            managed_outputs=list(managed), tree_files=tree_files,
            verification=[{"result": "PASS"}],
            l1_reports={f"TECH-{group}": {"passed": True}},
            l2_reports={f"TECH-{group}": {"decision": "PASS"}},
        )
        proof = build_candidate_receipt(self.git, row, outcome, entry, artifacts, [],
                                        previous or {}, contract=self.contract)
        if self.plan.get("published_plan"):
            self.merger._bind_acceptance_receipt(proof, self.contract, PROJECT, SPEC, outcome)
        row["receipt"] = {"release_receipt": proof, "verification_mode": "real",
                          "l1_reports": outcome.l1_reports, "l2_reports": outcome.l2_reports}
        self.merger.store.insert_package(row)
        return row, sha

    def test_authorized_shared_write_keeps_both_receipts(self):
        first, sha = self._commit_package("BOOT", "first")
        second, _ = self._commit_package("OPTIONAL", "second", sha, {PATH: {"group_id": "BOOT"}})
        history = verify_release_history(self.git, main_head(self.git), [first, second])
        self.assertEqual(len(history["receipts"]), 2)
        self.assertEqual(history["last_writes"][PATH]["group_id"], "OPTIONAL")
        with self.assertRaises(IntegrationError) as error:
            optional_withdrawal_paths(history, "BOOT")
        self.assertEqual(error.exception.evidence["reason"], "optional_withdrawal_shared_path")

    def test_missing_or_incorrect_shared_base_is_rejected(self):
        self._commit_package("BOOT", "first")
        for invalid in (None, "0" * 64):
            with self.subTest(base=invalid), self.assertRaises(IntegrationError) as error:
                self._commit_package("OPTIONAL", f"second {invalid}", invalid,
                                     {PATH: {"group_id": "BOOT"}})
            self.assertEqual(error.exception.evidence["reason"], "shared_path_base_mismatch")

    def test_unauthorized_commit_and_missing_receipt_are_rejected(self):
        row, _ = self._commit_package("BOOT", "first")
        with self.assertRaises(IntegrationError) as error:
            verify_release_history(self.git, main_head(self.git), [{**row, "receipt": {}}])
        self.assertEqual(error.exception.evidence["reason"], "release_receipt_missing")
        (self.repo / PATH).write_text("out of band", encoding="utf-8")
        run_git(self.git, ["commit", "-am", "untracked authorization"])
        with self.assertRaises(IntegrationError) as error:
            verify_release_history(self.git, main_head(self.git), [row])
        self.assertEqual(error.exception.evidence["reason"], "release_receipt_missing")

    def test_tag_transaction_refuses_stale_main(self):
        row, _ = self._commit_package("BOOT", "first")
        run_git(self.git, ["commit", "--allow-empty", "-m", "advance concurrent main"])
        with self.assertRaises(IntegrationError) as error:
            create_verified_tag(self.git, "release/v1", row["candidate_commit"])
        self.assertEqual(error.exception.evidence["reason"], "release_tag_transaction_failed")
        self.assertEqual(run_git(self.git, ["tag", "--list"]), "")

    def test_approved_scenario_is_checked_against_git_bytes(self):
        scene = self.repo / "game/tests/scenarios/sys-001/index.yaml"
        scene.parent.mkdir(parents=True)
        scene.write_text("scenarios: []\n", encoding="utf-8")
        run_git(self.git, ["add", "--", "game"])
        run_git(self.git, ["commit", "-m", "fixture scenario"])
        path = scene.relative_to(self.repo).as_posix()
        head = main_head(self.git)
        verify_scenario_binding(self.git, head, {path: compute_file_sha256(scene)}, complete=True)
        with self.assertRaises(IntegrationError) as error:
            verify_scenario_binding(self.git, head, {path: "0" * 64}, complete=True)
        self.assertEqual(error.exception.evidence["reason"], "release_scenario_digest_mismatch")

    def test_configured_group_rejects_missing_output(self):
        self.merger.release_contracts[0]["group_required_files"] = {"BOOT": ["game/tests/required.mjs"]}
        self.contract = self.merger._release_contract(PROJECT, SPEC)
        with self.assertRaises(IntegrationError) as error:
            self._commit_package("BOOT", "first")
        self.assertEqual(error.exception.evidence["reason"], "release_required_output_missing")

    def test_case_insensitive_tree_path_collision_is_rejected(self):
        def git(*args, input_bytes=None):
            proc = subprocess.run(
                ["git", *args], cwd=self.repo, input=input_bytes,
                capture_output=True, timeout=15,
            )
            self.assertEqual(
                proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace")
            )
            return proc.stdout.decode("utf-8").strip()

        blob = git("hash-object", "-w", "--stdin", input_bytes=b"{}\n")

        def mktree(entries):
            data = "".join(
                f"{mode} {kind} {oid}\t{name}\n" for mode, kind, oid, name in entries
            ).encode("utf-8")
            return git("mktree", input_bytes=data)

        upper = mktree([("100644", "blob", blob, "SYS-001_system.json")])
        lower = mktree([("100644", "blob", blob, "sys-001_system.json")])
        systems = mktree([
            ("040000", "tree", upper, "SYS-001"),
            ("040000", "tree", lower, "sys-001"),
        ])
        src = mktree([("040000", "tree", systems, "systems")])
        game = mktree([("040000", "tree", src, "src")])
        root = mktree([("040000", "tree", game, "game")])
        commit = git("commit-tree", root, "-m", "case-insensitive path collision")
        with self.assertRaises(IntegrationError) as error:
            verify_scenario_binding(self.git, commit, {}, complete=False)
        self.assertEqual(
            error.exception.evidence["reason"], "ambiguous_release_tree_path"
        )

    def test_legacy_null_candidate_commit_cannot_publish(self):
        row, _ = self._commit_package("BOOT", "first")
        head = main_head(self.git)
        legacy_receipt = {
            "verdict": "TECH_ACCEPTED",
            "status": "MERGED",
            "project_id": PROJECT,
            "spec_version": SPEC,
            "group_id": "BOOT",
            "package_sha256": row["package_sha256"],
            "candidate_commit": None,
            "candidate_tree": row["candidate_tree"],
            "integration_base": row["integration_base"],
        }
        stored = self.merger.store.update_package(
            PROJECT, SPEC, "BOOT", row["package_sha256"],
            candidate_commit=None,
            receipt=legacy_receipt,
        )
        # 回执本身可解析，但历史记录没有候选提交绑定，发布门必须拒绝且不动 main。
        self.assertIsNotNone(self.merger._stored_receipt(stored))
        with self.assertRaises(IntegrationError) as error:
            self.merger._publish_pending(
                PROJECT, SPEC, stored, approved_by="fixture"
            )
        self.assertEqual(error.exception.code, ERR_TOTAL_STATE_CONFLICT)
        self.assertEqual(error.exception.evidence, {"group_id": "BOOT"})
        self.assertEqual(main_head(self.git), head)

    def test_failed_optional_is_rolled_back_with_receipt(self):
        self._freeze_plan()
        boot, sha = self._commit_package("BOOT", "first")
        option, _ = self._commit_package("OPTIONAL", "second", sha, {PATH: {"group_id": "BOOT"}})
        self.merger.store.update_package(PROJECT, SPEC, "OPTIONAL", option["package_sha256"],
                                         status="REJECTED", failure={"code": "bad_optional"})
        self.merger._withdraw_failed_optionals(PROJECT, SPEC, self.contract)
        head = main_head(self.git)
        self.assertEqual((self.repo / PATH).read_text(encoding="utf-8"), "first")
        self.assertEqual(len(self.merger._release_withdrawals(PROJECT, SPEC)), 1)
        self.merger._withdraw_failed_optionals(PROJECT, SPEC, self.contract)
        self.assertEqual(main_head(self.git), head)
        _, gate = self.merger._release_gate(PROJECT, SPEC, self.git, head)
        self.assertEqual(gate["approval_id"], self.contract.approval_id)
        self.assertNotEqual(boot["candidate_commit"], head)

    def test_release_gate_tolerates_approval_label_drift_only(self):
        # 续跑换批次标签重生成契约：approval_id 变、实质不变时，
        # 已合流回执不得被发布门误拒（2026-12-22 batch2 TECH 现场）；
        # 实质字段（入口用例）一变仍须拒绝，走 audit_backfill 重绑。
        self._freeze_plan()
        row, _ = self._commit_package("BOOT", "first")
        head = row["candidate_commit"]
        self.merger.release_contracts[0]["approval_id"] = "renamed-batch-approval"
        _, gate = self.merger._release_gate(PROJECT, SPEC, self.git, head)
        self.assertEqual(gate["approval_id"], "renamed-batch-approval")
        drifted = json.loads(json.dumps(CASE))
        drifted["steps"][0]["selector"] = "#other-state"
        self.merger.release_contracts[0]["html_cases"] = [drifted]
        with self.assertRaises(IntegrationError) as error:
            self.merger._release_gate(PROJECT, SPEC, self.git, head)
        self.assertEqual(error.exception.evidence["reason"],
                         "active_candidate_receipt_invalid")
        self.assertEqual(error.exception.evidence["group_id"], "BOOT")

    def test_accept_rejects_qa_without_real_entry_before_any_tag(self):
        self._freeze_plan()
        self._commit_package("BOOT", "first")
        head = main_head(self.git)
        tree = head_tree(self.git, head)
        report = QaFinalReport(project_id=PROJECT, spec_version=SPEC, head_commit=head, head_tree=tree,
                               verification_mode="real", passed=True, release_eligible=True)
        self.merger.store.update_integration(
            PROJECT, SPEC, qa_final_report=report.model_dump(mode="json"), state="AWAITING_TOTAL_ACCEPTANCE")
        with self.assertRaises(IntegrationError) as error:
            self.merger.accept_total(PROJECT, SPEC, approved_by="fixture")
        self.assertEqual(error.exception.evidence["reason"], "real_entry_evidence_missing_or_stale")
        self.assertEqual(run_git(self.git, ["tag", "--list"]), "")

    def test_audit_backfill_reverifies_original_authorization(self):
        session, bundle = self._freeze_plan()
        row, sha = self._commit_package("BOOT", "first")
        commit = row["candidate_commit"]
        self.merger.release_contracts[0]["audit_backfill"] = {commit: "backfill-approval"}
        contract = self.merger._release_contract(PROJECT, SPEC)
        manifest = {"authorization_id": "source-authorization", "revision_seq": 1,
                    "graph_sha256": self.plan["graph_sha256"]}
        self.plan["dispatched"] = {"BOOT": {"manifest": manifest}}
        payload = row["payload"]
        payload["session"] = session.model_dump(mode="json")
        payload["bundle"] = bundle.model_dump(mode="json")
        payload["group_entry"]["release_authorization"] = {**manifest, "manifest_sha256": "1" * 64}
        original = {"verification_mode": "real", "tree_files": {PATH: sha}}
        self.merger.store.update_package(PROJECT, SPEC, "BOOT", row["package_sha256"],
                                         payload=payload, receipt=original)
        with self.assertRaises(IntegrationError) as error:
            self.merger._backfill_release_receipts(PROJECT, SPEC, contract, session, bundle, {"model": "fixture"})
        self.assertEqual(error.exception.evidence["reason"], "backfill_authorization_unverifiable")
        payload["group_entry"]["release_authorization"]["manifest_sha256"] = stable_json_sha256(manifest)
        self.merger.store.update_package(PROJECT, SPEC, "BOOT", row["package_sha256"], payload=payload)
        verified = SimpleNamespace(verdict="TECH_ACCEPTED", verification_mode="real", candidate_commit=commit,
                                   l1_reports={"TECH-BOOT": {"passed": True}},
                                   l2_reports={"TECH-BOOT": {"decision": "PASS"}},
                                   verification=[{"check_id": "fixture-recheck", "result": "PASS"}])
        with patch("execution_plane.total_merger.verify_package", return_value=verified) as reverify:
            self.merger._backfill_release_receipts(PROJECT, SPEC, contract, session, bundle, {"model": "fixture"})
            reverify.assert_called_once()
        stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
        self.assertEqual(stored["receipt"]["release_receipt"]["origin"], "audit_backfill")
        self.assertEqual(stored["receipt"]["release_receipt"]["audit_id"], "backfill-approval")
        self.merger._release_gate(PROJECT, SPEC, self.git, commit)

    def test_audit_backfill_original_authorization_after_redispatch(self):
        # 组在计划迁移后被重派单（新 authorization/revision/graph）时，
        # 旧提交的原授权与当前 manifest 必然不同；回填须按合流当时证据链
        # （superseded 图链 + 委托回执 + 原生回执）核验原授权，而不是
        # 要求原授权等于当前派单。未被契约承认的旧 graph 仍拒绝。
        session, bundle = self._freeze_plan()
        row, sha = self._commit_package("BOOT", "first")
        commit = row["candidate_commit"]
        old_graph = "d" * 64
        old_manifest = {"authorization_id": "old-authorization", "revision_seq": 1,
                        "graph_sha256": old_graph}
        old_auth = {**old_manifest, "manifest_sha256": stable_json_sha256(old_manifest)}
        payload = row["payload"]
        payload["session"] = session.model_dump(mode="json")
        payload["bundle"] = bundle.model_dump(mode="json")
        payload["group_entry"] = {
            "group_id": "BOOT", "task_ids": ["TECH-BOOT"],
            "release_authorization": old_auth,
            "v6": {"authorization_id": "old-authorization", "revision_seq": 1,
                   "artifact_manifest_sha256": old_auth["manifest_sha256"],
                   "task_ids": ["TECH-BOOT"],
                   "delegation": {"effective_mode": "delegated",
                                  "target_branch": "new-SE"}},
        }
        checks = [{"name": "fixture-check", "status": "PASS",
                   "evidence_ref": "total-verify:fixture"}]
        verification_evidence = {"checks": checks}
        delegated = {
            "schema_version": "merge-audit-receipt/v1",
            "candidate_id": row["candidate_id"], "group_id": "BOOT",
            "authorization_id": "old-authorization", "revision_seq": 1,
            "integration_base": row["integration_base"],
            "git_commit_sha": commit, "git_tree_sha": row["candidate_tree"],
            "target_branch": "new-SE", "merged_by": "execution@local",
            "merged_at": "2026-12-20T00:00:00Z", "task_ids": ["TECH-BOOT"],
            "verification_summary": {"total": 1, "passed": 1, "failed": 0,
                                     "skipped": 0, "checks": checks},
            "evidence_sha256": stable_json_sha256(verification_evidence),
            "artifact_manifest_sha256": old_auth["manifest_sha256"],
        }
        native = dict(row["receipt"]["release_receipt"])
        native["authorization"] = old_auth
        native.pop("receipt_sha256", None)
        native["receipt_sha256"] = stable_json_sha256(native)
        original = {"verification_mode": "real", "tree_files": {PATH: sha},
                    "release_receipt": native,
                    "merge_audit_receipt": delegated,
                    "verification_evidence": verification_evidence}
        self.merger.store.update_package(PROJECT, SPEC, "BOOT", row["package_sha256"],
                                         payload=payload, receipt=original)
        # 当前派单已是新授权（重派单），与原授权不同。
        new_manifest = {"authorization_id": "new-authorization", "revision_seq": 7,
                        "graph_sha256": self.plan["graph_sha256"]}
        self.plan["dispatched"] = {"BOOT": {"manifest": new_manifest}}
        self.merger.release_contracts[0]["audit_backfill"] = {commit: "backfill-approval"}
        # 旧 graph 未进运营承认的 superseded 链：拒绝。
        contract = self.merger._release_contract(PROJECT, SPEC)
        with self.assertRaises(IntegrationError) as error:
            self.merger._backfill_release_receipts(
                PROJECT, SPEC, contract, session, bundle, {"model": "fixture"})
        self.assertEqual(error.exception.evidence["reason"],
                         "backfill_authorization_unverifiable")
        # 承认 superseded 链后，按原证据链核验通过并复验重建回执，
        # 回执保留原授权（不冒充当前派单授权）。
        self.merger.release_contracts[0]["superseded_plan_sha256s"] = [old_graph]
        contract = self.merger._release_contract(PROJECT, SPEC)
        verified = SimpleNamespace(
            verdict="TECH_ACCEPTED", verification_mode="real", candidate_commit=commit,
            l1_reports={"TECH-BOOT": {"passed": True}},
            l2_reports={"TECH-BOOT": {"decision": "PASS"}},
            verification=[{"check_id": "fixture-recheck", "result": "PASS"}])
        with patch("execution_plane.total_merger.verify_package",
                   return_value=verified) as reverify:
            self.merger._backfill_release_receipts(
                PROJECT, SPEC, contract, session, bundle, {"model": "fixture"})
            reverify.assert_called_once()
        stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
        proof = stored["receipt"]["release_receipt"]
        self.assertEqual(proof["origin"], "audit_backfill")
        self.assertEqual(proof["authorization"], old_auth)
        self.assertEqual(stored["receipt"]["backfill_original_authorization"], old_auth)

    def test_audit_backfill_evidence_ref_drift_compat_and_tamper_rejected(self):
        # dirty 复验覆盖 verification_evidence 致委托回执仅
        # evidence_ref 漂移：身份绑定+原生回执全验时兼容；
        # check 状态被篡改（非漂移）仍拒绝，不免核验。
        session, bundle = self._freeze_plan()
        row, sha = self._commit_package("BOOT", "first")
        commit = row["candidate_commit"]
        old_graph = "d" * 64
        old_manifest = {"authorization_id": "old-authorization", "revision_seq": 1,
                        "graph_sha256": old_graph}
        old_auth = {**old_manifest, "manifest_sha256": stable_json_sha256(old_manifest)}
        payload = row["payload"]
        payload["session"] = session.model_dump(mode="json")
        payload["bundle"] = bundle.model_dump(mode="json")
        payload["group_entry"] = {
            "group_id": "BOOT", "task_ids": ["TECH-BOOT"],
            "release_authorization": old_auth,
            "v6": {"authorization_id": "old-authorization", "revision_seq": 1,
                   "artifact_manifest_sha256": old_auth["manifest_sha256"],
                   "task_ids": ["TECH-BOOT"],
                   "delegation": {"effective_mode": "delegated",
                                  "target_branch": "new-SE"}},
        }
        checks = [{"name": "fixture-check", "status": "PASS",
                   "evidence_ref": "total-verify:fixture:aaaa"}]
        delegated = {
            "schema_version": "merge-audit-receipt/v1",
            "candidate_id": row["candidate_id"], "group_id": "BOOT",
            "authorization_id": "old-authorization", "revision_seq": 1,
            "integration_base": row["integration_base"],
            "git_commit_sha": commit, "git_tree_sha": row["candidate_tree"],
            "target_branch": "new-SE", "merged_by": "execution@local",
            "merged_at": "2026-12-20T00:00:00Z", "task_ids": ["TECH-BOOT"],
            "verification_summary": {"total": 1, "passed": 1, "failed": 0,
                                     "skipped": 0, "checks": checks},
            "evidence_sha256": stable_json_sha256({"checks": checks}),
            "artifact_manifest_sha256": old_auth["manifest_sha256"],
        }
        native = dict(row["receipt"]["release_receipt"])
        native["authorization"] = old_auth
        native.pop("receipt_sha256", None)
        native["receipt_sha256"] = stable_json_sha256(native)
        self.plan["dispatched"] = {"BOOT": {"manifest": {
            "authorization_id": "new-authorization", "revision_seq": 7,
            "graph_sha256": self.plan["graph_sha256"]}}}
        self.merger.release_contracts[0]["audit_backfill"] = {commit: "backfill-approval"}
        self.merger.release_contracts[0]["superseded_plan_sha256s"] = [old_graph]
        contract = self.merger._release_contract(PROJECT, SPEC)

        def store_with(current_checks):
            original = {"verification_mode": "real", "tree_files": {PATH: sha},
                        "release_receipt": native,
                        "merge_audit_receipt": delegated,
                        "verification_evidence": {"checks": current_checks}}
            self.merger.store.update_package(PROJECT, SPEC, "BOOT",
                                             row["package_sha256"],
                                             payload=payload, receipt=original)

        # 篡改：check 状态改 FAIL——非漂移，拒绝。
        store_with([{"name": "fixture-check", "status": "FAIL",
                     "evidence_ref": "total-verify:fixture:bbbb"}])
        with self.assertRaises(IntegrationError) as error:
            self.merger._backfill_release_receipts(
                PROJECT, SPEC, contract, session, bundle, {"model": "fixture"})
        self.assertEqual(error.exception.evidence["reason"],
                         "backfill_authorization_unverifiable")
        # 仅 evidence_ref 漂移：兼容核验通过并复验重建。
        store_with([{"name": "fixture-check", "status": "PASS",
                     "evidence_ref": "total-verify:fixture:bbbb"}])
        verified = SimpleNamespace(
            verdict="TECH_ACCEPTED", verification_mode="real", candidate_commit=commit,
            l1_reports={"TECH-BOOT": {"passed": True}},
            l2_reports={"TECH-BOOT": {"decision": "PASS"}},
            verification=[{"check_id": "fixture-recheck", "result": "PASS"}])
        with patch("execution_plane.total_merger.verify_package",
                   return_value=verified):
            self.merger._backfill_release_receipts(
                PROJECT, SPEC, contract, session, bundle, {"model": "fixture"})
        stored = self.merger.store.get_package(PROJECT, SPEC, "BOOT", row["package_sha256"])
        self.assertEqual(stored["receipt"]["release_receipt"]["origin"], "audit_backfill")
        # helper 负例：check 增删不算漂移。
        self.assertFalse(_delegated_evidence_ref_drift_only(
            ["verification_evidence.checks 与回执 verification_summary.checks 不一致"],
            delegated, {"checks": []}))

    def test_approved_plan_drift_or_unsupported_engine_is_rejected(self):
        self._commit_package("BOOT", "first")
        head = main_head(self.git)
        with self.assertRaises(IntegrationError) as error:
            self.merger._release_gate(PROJECT, SPEC, self.git, head, engine="godot4-2d")
        self.assertEqual(error.exception.evidence["reason"], "release_entry_unsupported")
        self.plan["graph_sha256"] = "b" * 64
        with self.assertRaises(IntegrationError) as error:
            self.merger._release_gate(PROJECT, SPEC, self.git, head)
        self.assertEqual(error.exception.evidence["reason"], "release_plan_changed")

    def test_formal_paths_reject_missing_basis_and_stale_qa_inputs(self):
        self.merger.require_published_plan = True
        self.merger.qa_config = {"model": "fixture-review", "mode": "real"}
        with self.assertRaises(IntegrationError):
            self.merger.set_expected_groups(PROJECT, SPEC, ["BOOT", "OPTIONAL"])
        with self.assertRaises(IntegrationError) as error:
            self.merger.declare_complete(PROJECT, SPEC, declared_by="fixture")
        self.assertIn("APPROVED_ACCEPTANCE_BASIS_REQUIRED", error.exception.evidence["blockers"])

        session, bundle = self._freeze_plan()
        with self.assertRaises(IntegrationError) as error:
            self.merger._frozen_scenarios(PROJECT, SPEC, session, bundle, True)
        self.assertEqual(error.exception.evidence["reason"], "synthetic_context")
        stale = session.model_copy(update={"canonical_sha256": "a" * 64})
        with self.assertRaises(IntegrationError):
            self.merger._frozen_scenarios(PROJECT, SPEC, stale, bundle, False)
        self.merger.check_config_provider = lambda *_: {"config_sha256": "drifted"}
        with self.assertRaises(IntegrationError) as error:
            self.merger._frozen_scenarios(PROJECT, SPEC, session, bundle, False)
        self.assertEqual(error.exception.evidence["reason"], "check_config_drift")

    def test_real_html_qa_binds_history_and_checks_before_tag(self):
        try:
            _browser_executable(None)
        except RuntimeError as exc:
            self.skipTest(str(exc))
        session, bundle = self._freeze_plan()
        self.merger.qa_config = {"model": "fixture-review", "mode": "real"}
        self.merger.require_published_plan = True
        session.tech_profile.runtime_harness = {
            "build": f'"{sys.executable}" -c "from pathlib import Path; assert Path(\'src/main.js\').is_file()"',
            "smoke": f'"{sys.executable}" -c "from pathlib import Path; assert \'#go\' in Path(\'src/main.js\').read_text()"',
            "perf_probe": f'"{sys.executable}" -c "from time import perf_counter; assert perf_counter() > 0"',
            "save_load_roundtrip": f'"{sys.executable}" -c "import json; assert json.loads(json.dumps([1])) == [1]"',
        }
        manifest = {"authorization_id": "fixture-boot", "graph_sha256": self.plan["graph_sha256"]}
        self.plan["dispatched"] = {"BOOT": {"manifest": manifest}}
        entry = {"group_id": "BOOT", "group_kind": "bootstrap", "task_ids": ["TECH-BOOT"],
                 "release_authorization": {**manifest, "manifest_sha256": stable_json_sha256(manifest)}}
        review = Level2Report(decision="PASS", reviewer_model="fixture-review")

        def merge(version):
            contents = {PATH: ENTRY + "\n" + ("// Local interactive entry.\n" * 20) + str(version) + ";",
                        "game/index.html": INDEX,
                        "game/package.json": json.dumps({"type": "module", "scripts": {
                            "build": session.tech_profile.runtime_harness["build"],
                            "test": session.tech_profile.runtime_harness["smoke"]}})}
            files = [{"path": path, "text": value, "sha256": sha256(value.encode()).hexdigest()}
                     for path, value in contents.items()]
            artifacts = {"TECH-BOOT": {"version": version, "files": files}}
            digest = stable_json_sha256(artifacts)
            self.merger.submit_package(PROJECT, SPEC, "BOOT", digest, f"fixture-{version}",
                                       group_entry=entry, artifacts=artifacts, session=session, bundle=bundle)
            receipt = self.merger.run_merge(PROJECT, SPEC, "BOOT", digest)
            self.assertEqual(receipt.verdict, "TECH_ACCEPTED", receipt.model_dump())
            return receipt

        with (
            patch("execution_plane.total_verify.run_level2_qa", return_value=review),
            patch("execution_plane.total_merger.run_level2_qa", return_value=review),
        ):
            first = merge(1)
            self.merger.declare_complete(PROJECT, SPEC, declared_by="fixture")
            before = self.merger.run_qa_final(PROJECT, SPEC, session=session, bundle=bundle)
            self.assertTrue(before.release_eligible, before.model_dump())
            self.merger.reject_total(PROJECT, SPEC, rejected_by="fixture", reason="revision needed")
            self.plan["dispatched"]["BOOT"]["revoked_deliveries"] = [
                {"package_sha256": first.package_sha256}]
            with self.assertRaises(IntegrationError):
                self.merger.run_merge(PROJECT, SPEC, "BOOT", first.package_sha256)
            second = merge(2)
            self.assertNotEqual(first.candidate_commit, second.candidate_commit)
            self.merger.declare_complete(PROJECT, SPEC, declared_by="fixture")
            report = self.merger.run_qa_final(PROJECT, SPEC, session=session, bundle=bundle)
        self.assertGreater(report.rework_generation, before.rework_generation)
        self.assertTrue(report.release_eligible, report.model_dump())
        self.assertEqual(run_git(self.git, ["tag", "--list"]), "")
        channel = InMemoryExecutionChannel(blob_root=self.repo.parent / "projection-blobs")
        channel.mode = "http"
        channel._request = lambda *_: {
            "spec_version": SPEC,
            "integration": self.merger.snapshot_projection(PROJECT, SPEC),
            "plan": {"graph_sha256": self.plan["graph_sha256"]},
        }
        engine = OrchestratorEngine(
            {"state_root": str(self.repo.parent / "l2"), "workspace_root": str(self.repo.parent / "l2-ws")},
            channel=channel, force_mock=True, integration_owner="execution")
        session.project_state = ProjectState.RUNNING
        engine.store.save_session(session)
        engine._bundles[f"{PROJECT}@{SPEC}:{session.canonical_sha256}"] = bundle
        engine._save_e1_e8_state(PROJECT, {
            "spec_version": SPEC, "plan": self.plan, "dispatched": {}, "pending_deliveries": {},
        })
        self.assertEqual(engine.sync_execution(PROJECT)["project_state"], "AWAITING_RELEASE")
        final = self.merger.accept_total(PROJECT, SPEC, approved_by="fixture")
        self.assertEqual(run_git(self.git, ["rev-parse", final.release_tag]), report.head_commit)
        self.assertEqual(final.head_tree, report.head_tree)
        self.assertEqual(engine.sync_execution(PROJECT)["project_state"], "RELEASED")
        self.assertFalse(engine.sync_execution(PROJECT)["l3_qa_sync"]["changed"])


    def test_managed_injection_override_of_declared_file_is_receipted(self):
        declared_sha = "1" * 64
        final_text = '{}</n'
        row, _ = self._commit_package(
            "BOOT", "first",
            managed={"game/package.json": (declared_sha, final_text)},
        )
        history = verify_release_history(self.git, main_head(self.git), [row])
        change = row["receipt"]["release_receipt"]["changes"]["game/package.json"]
        self.assertEqual(change["writer"], "merger_managed")
        self.assertEqual(change["managed_over_declared_sha256"], declared_sha)
        self.assertEqual(change["after_sha256"], compute_file_sha256(self.repo / "game/package.json"))
        self.assertEqual(len(history["receipts"]), 1)

    def test_verified_tag_created_atomically_in_real_repo(self):
        row, _ = self._commit_package("BOOT", "first")
        head = main_head(self.git)
        create_verified_tag(self.git, "release/v1", head)
        self.assertEqual(run_git(self.git, ["rev-parse", "release/v1^{commit}"]), head)
        self.assertEqual(run_git(self.git, ["cat-file", "-t", "release/v1"]), "commit")

    def test_accept_rejects_polluted_worktree_before_tag(self):
        self._commit_package("BOOT", "first")
        head = main_head(self.git)
        tree = head_tree(self.git, head)
        report = QaFinalReport(project_id=PROJECT, spec_version=SPEC, head_commit=head, head_tree=tree,
                               verification_mode="real", passed=True, release_eligible=True)
        self.merger.store.update_integration(
            PROJECT, SPEC, qa_final_report=report.model_dump(mode="json"),
            state="AWAITING_TOTAL_ACCEPTANCE", head_commit=head, head_tree=tree)
        (self.repo / "game/polluted.txt").write_text("dirty", encoding="utf-8")
        with self.assertRaises(IntegrationError) as error:
            self.merger.accept_total(PROJECT, SPEC, approved_by="fixture")
        self.assertEqual(error.exception.code, "PROJECT_DIRTY")
        self.assertEqual(run_git(self.git, ["tag", "--list"]), "")


class BrowserEntryTest(unittest.TestCase):
    def test_real_local_browser_click_passes_and_empty_entry_fails(self):
        try:
            browser = _browser_executable(None)
        except RuntimeError as exc:
            self.skipTest(str(exc))
        case = BrowserCase.model_validate(CASE)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            game = root / "game"
            (game / "src").mkdir(parents=True)
            (game / "index.html").write_text(
                INDEX, encoding="utf-8")
            entry = game / "src" / "main.js"
            entry.write_text(ENTRY, encoding="utf-8")
            self.assertEqual(run_html_entry(root, [case], browser_executable=browser),
                             [{"case": "finish", "step": "click-finish", "outcome": "win"}])
            entry.write_text("// empty runtime wiring", encoding="utf-8")
            with self.assertRaises(AssertionError):
                run_html_entry(root, [case], browser_executable=browser)


class TestPublishedPlanLoopback(unittest.TestCase):
    """Real loopback E1/E8 protocol: E1 carries the versioned/digested plan."""

    def test_bootstrap_plan_edges_authorization_and_missing_group_rejection(self):
        fixture = Path(__file__).resolve().parents[1] / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
        with TemporaryDirectory(prefix="published_plan_loopback_") as tmp:
            base = Path(tmp)
            shared = base / "shared_blobs"
            shared.mkdir(parents=True, exist_ok=True)
            exec_rt = StandaloneExecutionRuntime(
                {"state_root": str(base / "exec"), "execution_http_bridge": True,
                 "shared_blob_dir": str(shared), "integration_owner": "execution",
                 "delegation": {"target_branch": "new-SE"}},
                base_dir=Path(__file__).resolve().parents[1], force_mock=True,
            )
            server = ExecutionHTTPServer(("127.0.0.1", 0), exec_rt, Path(__file__).resolve().parents[1] / "frontend")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                engine = OrchestratorEngine(
                    {"state_root": str(base / "orch"), "workspace_root": str(base / "ws"),
                     "execution_url": f"http://127.0.0.1:{server.server_port}",
                     "shared_blob_dir": str(shared), "delegation": {"target_branch": "new-SE"},
                     "delegated_git_root": str(base / "exec" / "total_integration"),
                     "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True}},
                    base_dir=Path(__file__).resolve().parents[1], force_mock=True,
                    integration_owner="execution",
                )
                session, _ = engine.load_project(fixture, engine_plugin_id="html5-web")
                pid = session.project_id
                engine.apply_gate_decision(
                    pid, "G1", {"action": "confirm", "tech_profile": session.tech_profile.model_dump(mode="json")})
                state = engine._load_e1_e8_state(engine.get_session(pid))
                published = state["plan"]["published_plan"]
                self.assertEqual(published["schema_version"], "release-plan/v1")
                self.assertEqual(published["plan_version"], 1)
                contents = {k: v for k, v in published.items() if k != "plan_sha256"}
                self.assertEqual(published["plan_sha256"], stable_json_sha256(contents))
                self.assertIn("TG-INTEG-RUNTIME", published["groups"])
                self.assertTrue(published["groups"]["TG-INTEG-RUNTIME"]["required"])
                self.assertEqual(
                    published["task_edges"]["INTEG-RUNTIME"],
                    sorted(tid for tid, task in session.tasks.items()
                           if task.kind.value in {"SYS", "NAR", "ART", "AUD"} and tid != "INTEG-RUNTIME"),
                )
                def author_locally(*args, **kwargs):
                    kwargs["is_mock_mode"] = True
                    return author_scenarios_for_sys(*args, **kwargs)

                with (
                    patch.object(engine, "is_mock_mode", return_value=False),
                    patch("orchestrator.engine.author_scenarios_for_sys", side_effect=author_locally),
                ):
                    proposal = engine.dispatch_ready_groups(pid)
                    self.assertTrue(proposal.get("scenario_approval_required"), proposal)
                    self.assertEqual(proposal["dispatched_groups"], [])
                    self.assertTrue(proposal["scenario_files"])
                    with self.assertRaises(OrchestratorError):
                        engine.apply_gate_decision(pid, "G2", {
                            "action": "approve_scenarios", "manifest_sha256": "0" * 64})
                    engine.apply_gate_decision(pid, "G2", {
                        "action": "approve_scenarios", "manifest_sha256": proposal["manifest_sha256"]})
                    state = engine._load_e1_e8_state(engine.get_session(pid))
                    published = state["plan"]["published_plan"]
                    self.assertEqual(published["plan_version"], 2)
                    self.assertEqual(set(approved_scenario_files(published)), set(proposal["scenario_files"]))
                    dispatched = engine.dispatch_ready_groups(pid)
                self.assertEqual(dispatched.get("dispatched_groups"), ["TG-BOOTSTRAP-TECH"])
                state = engine._load_e1_e8_state(engine.get_session(pid))
                snap = exec_rt.get_snapshot(pid)
                l3_plan = snap["plan"]
                self.assertEqual(l3_plan["graph_sha256"], published["plan_sha256"])
                self.assertEqual(l3_plan["revision_seq"], published["plan_version"])
                stored_plan = exec_rt.service.release_plan(pid, session.spec_version)
                self.assertEqual(stored_plan["published_plan"], published)
                self.assertEqual(set(stored_plan["groups"]), set(published["groups"]))
                self.assertEqual(stored_plan["task_edges"], published["task_edges"])
                validate_published_plan(exec_rt._sessions[pid], published)
                require_frozen_context(published, exec_rt._sessions[pid], engine._get_bundle(engine.get_session(pid)))
                group = snap["groups"]["TG-BOOTSTRAP-TECH"]
                self.assertEqual(group["manifest"]["revision_seq"], published["plan_version"])
                self.assertEqual(group["manifest"]["graph_sha256"], published["plan_sha256"])
                self.assertEqual(group["manifest"]["groups"][0]["group_id"], "TG-BOOTSTRAP-TECH")
                self.assertEqual(
                    group["manifest"]["authorization_id"],
                    state["dispatched"]["TG-BOOTSTRAP-TECH"]["authorization_id"],
                )
                # 漏组反例：已发布权威计划下少传一个组必须拒绝。
                with self.assertRaises(OrchestratorError) as error:
                    exec_rt.apply_command(pid, "set_expected_groups", {
                        "command_id": str(uuid4()), "spec_version": session.spec_version,
                        "expected_groups": list(published["groups"])[:-1],
                    })
                self.assertEqual(error.exception.code, "ERR_EXEC_CONFLICT")
                # 首个 bootstrap 真实 loopback 交付使用委托回执（指向 new-SE 本地分支）。
                boot = exec_rt.autorun_group(pid, group_id="TG-BOOTSTRAP-TECH", approve_pending=True, max_workers=1)
                self.assertTrue(boot.get("delivered"), boot.get("errors"))
                exec_rt.poll_protocol(pid)
                engine.sync_execution(pid)
                receipt = engine.receive_e8_package(pid, "TG-BOOTSTRAP-TECH")
                self.assertEqual(receipt.get("verdict"), "TECH_ACCEPTED", receipt)
                self.assertEqual(receipt.get("verification_mode"), "delegated_receipt")
                self.assertTrue(receipt.get("merge_audit_receipt"))

                rejected = exec_rt.apply_command(pid, "reject_total", {
                    "command_id": str(uuid4()), "spec_version": session.spec_version,
                    "rejected_by": "fixture", "audit_id": "fixture-rework",
                    "reason": "Request a new bootstrap revision", "rejected_task_ids": ["TECH-001"],
                })
                self.assertEqual(rejected["integration_action"]["status"], "REWORK")
                resynced = engine.sync_execution(pid)
                self.assertEqual(resynced["rework_redispatched"]["TG-BOOTSTRAP-TECH"]["dispatched_groups"],
                                 ["TG-BOOTSTRAP-TECH"], resynced)
                revised = exec_rt.autorun_group(pid, group_id="TG-BOOTSTRAP-TECH",
                                               approve_pending=True, max_workers=1)
                self.assertTrue(revised.get("delivered"), revised.get("errors"))
                exec_rt.poll_protocol(pid)
                engine.sync_execution(pid)
                new_receipt = engine.receive_e8_package(pid, "TG-BOOTSTRAP-TECH")
                self.assertEqual(new_receipt.get("verdict"), "TECH_ACCEPTED", new_receipt)
                self.assertNotEqual(new_receipt["package_sha256"], receipt["package_sha256"])
                self.assertNotEqual(new_receipt["candidate_commit"], receipt["candidate_commit"])
                self.assertTrue(new_receipt.get("merge_audit_receipt"))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


class TestGenericRuntimeStaticGate(unittest.TestCase):
    def test_static_gate_derives_system_declarations_without_xiyou_paths(self):
        bundle = SimpleNamespace(system_requirements=SimpleNamespace(stage_deliverables=[
            SimpleNamespace(req_id="SYS-010"), SimpleNamespace(req_id="SYS-011")]))
        declarations = system_declarations_for(bundle=bundle)
        self.assertEqual(declarations, [
            "game/src/systems/sys-010/sys-010_system.json",
            "game/src/systems/sys-011/sys-011_system.json",
        ])
        test_text = (
            "import { readFileSync } from 'node:fs';\n"
            "const a = JSON.parse(readFileSync('../../src/systems/sys-010/sys-010_system.json', 'utf8'));\n"
            "const b = JSON.parse(readFileSync('../../src/systems/sys-011/sys-011_system.json', 'utf8'));\n"
            "console.log(a, b);\n"
        )
        files = [
            {"path": "game/src/main.js", "text": (
                "import { createRuntime } from './platform/rule_runtime.mjs';\n"
                "export { createRuntime };\n"
                "export const systems = [];\n"
                "const btn = typeof document !== 'undefined' && document.querySelector"
                " ? document.querySelector('[data-testid=\"game-start\"]') : null;\n"
                "const stateEl = typeof document !== 'undefined' && document.querySelector"
                " ? document.querySelector('[data-testid=\"game-state\"]') : null;\n"
                "let progress = 0;\n"
                "if (btn && stateEl) {\n"
                "  btn.addEventListener('click', () => {\n"
                "    progress += 1;\n"
                "    stateEl.dataset.gameState = progress >= 1 ? 'won' : 'playing';\n"
                "  });\n"
                "}\n"
            )},
            {"path": "game/index.html", "text": (
                '<!doctype html><html><body>'
                '<button data-testid="game-start" type="button">开始</button>'
                '<output data-testid="game-state" data-game-state="playing"></output>'
                '<script type="module" src="./src/main.js"></script>'
                '</body></html>'
            )},
            {"path": "game/tests/integration/runtime_integration.test.mjs", "text": test_text},
            {"path": "game/tests/integration/main_dom_smoke.test.mjs", "text": "console.log('ok');\n"},
        ]
        self.assertEqual(static_violations(files, system_declarations=declarations), [])


class TestApprovedScenarioScope(unittest.TestCase):
    """P0-2 负例：场景注入按组作用域收窄。"""

    def _session(self):
        session = SessionState(
            project_id="scope-fixture", spec_version="v1",
            canonical_sha256="0" * 64, scope_tier="test", handoff_dir="")
        ensure_task(session, "TECH-001",
                    group_entry={"group_kind": "bootstrap", "task_ids": ["TECH-001"]})
        ensure_task(session, "SYS-001",
                    group_entry={"group_kind": "production", "task_ids": ["SYS-001"]})
        ensure_task(session, "SYS-002",
                    group_entry={"group_kind": "production", "task_ids": ["SYS-002"]})
        return session

    @staticmethod
    def _approved(*req_ids):
        files = {}
        for req_id in req_ids:
            content = f"scenario: {req_id}\n"
            files[f"game/tests/scenarios/{req_id.lower()}/index.yaml"] = {
                "content": content,
                "sha256": sha256(content.encode("utf-8")).hexdigest(),
            }
        return files

    def test_bootstrap_empty_scope_injects_nothing(self):
        # bootstrap 无 SYS 任务：作用域为空是定义语义，不注入任何场景，
        # 否则 TECH 候选树被无关场景污染、E8 回执同步失败（P0-2）。
        with TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            approved = self._approved("SYS-001", "SYS-002")
            scope = approved_scenario_scope(
                workdir, self._session(),
                {"group_id": "TG-BOOTSTRAP-TECH", "group_kind": "bootstrap",
                 "task_ids": ["TECH-001"]},
                approved)
            self.assertEqual(scope["req_ids"], [])
            self.assertEqual(len(scope["skipped_unrelated_scenarios"]), 2)
            staged = stage_approved_scenarios(
                workdir, approved, scope["req_ids"], replace_stale=True)
            self.assertEqual(staged, [])
            self.assertFalse((workdir / "game/tests/scenarios").exists())

    def test_stale_existing_scenario_replaced_unrelated_not_added(self):
        # 旧基线已有过期场景（digest mismatch）仍被 replace 到批准内容；
        # 树中不存在的无关场景不被新增。
        with TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            approved = self._approved("SYS-001", "SYS-002")
            stale_rel = "game/tests/scenarios/sys-001/index.yaml"
            stale_path = workdir / stale_rel
            stale_path.parent.mkdir(parents=True)
            stale_path.write_text("scenario: STALE\n", encoding="utf-8")
            scope = approved_scenario_scope(
                workdir, self._session(),
                {"group_id": "TG-BOOTSTRAP-TECH", "group_kind": "bootstrap",
                 "task_ids": ["TECH-001"]},
                approved)
            self.assertEqual(scope["stale_replace_req_ids"], ["SYS-001"])
            self.assertEqual(scope["req_ids"], ["SYS-001"])
            staged = stage_approved_scenarios(
                workdir, approved, scope["req_ids"], replace_stale=True)
            self.assertEqual(staged, [stale_rel])
            self.assertEqual(compute_file_sha256(stale_path),
                             approved[stale_rel]["sha256"])
            self.assertFalse(
                (workdir / "game/tests/scenarios/sys-002/index.yaml").exists())

    def test_group_scope_only_own_sys(self):
        with TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            approved = self._approved("SYS-001", "SYS-002")
            scope = approved_scenario_scope(
                workdir, self._session(),
                {"group_id": "TG-GDD-M01-CORE", "group_kind": "production",
                 "task_ids": ["SYS-001"]},
                approved)
            self.assertEqual(scope["req_ids"], ["SYS-001"])
            staged = stage_approved_scenarios(
                workdir, approved, scope["req_ids"], replace_stale=True)
            self.assertEqual(
                staged, ["game/tests/scenarios/sys-001/index.yaml"])
            self.assertFalse(
                (workdir / "game/tests/scenarios/sys-002/index.yaml").exists())


class BackfillRetryClassificationTest(unittest.TestCase):
    """audit_backfill 重试只认结构化机器失败；语义 REJECTED 不重试，
    failure 文本含 502/429 等数字子串（哈希/数值）不得误判传输类。"""

    def test_semantic_rejection_with_digit_substrings_not_retried(self):
        outcome = SimpleNamespace(
            verdict="TECH_REJECTED",
            failure=PackageFailure(
                code="E8_L2_QA_FAILED",
                detail="L2 QA 判定失败：door_progress 增量 0.502 与哈希 a429b502 不符",
                evidence={"l2_failures": ["[SYS-002] 推进量 0.5/0.25/0.125 硬编码"]},
            ),
        )
        self.assertFalse(_backfill_outcome_is_machine_failure(outcome))

    def test_machine_outcome_retried(self):
        for failure in (
            PackageFailure(code="E8_L2_QA_MODEL_FAILED", detail="qa transport"),
            PackageFailure(code="E8_L2_QA_FAILED", detail="x",
                           evidence={"verdict": "NO_VERDICT"}),
            PackageFailure(code="E8_L2_QA_FAILED", detail="x",
                           retryable=True, machine_failure=True),
        ):
            outcome = SimpleNamespace(verdict="TECH_REJECTED", failure=failure)
            self.assertTrue(_backfill_outcome_is_machine_failure(outcome), failure)

    def test_exception_classification_is_structural(self):
        self.assertTrue(_backfill_exception_is_machine_failure(
            IntegrationError("E8_L2_QA_MODEL_FAILED", "transport")))
        self.assertTrue(_backfill_exception_is_machine_failure(ConnectionError("reset")))
        self.assertTrue(_backfill_exception_is_machine_failure(TimeoutError()))
        # 语义异常文本含数字子串不算传输类。
        self.assertFalse(_backfill_exception_is_machine_failure(
            RuntimeError("candidate 502429 rejected: door_progress 0.502")))
        self.assertFalse(_backfill_exception_is_machine_failure(
            IntegrationError(ERR_TOTAL_STATE_CONFLICT, "state conflict 429")))


if __name__ == "__main__":
    unittest.main()

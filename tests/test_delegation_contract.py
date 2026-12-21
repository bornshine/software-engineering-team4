"""v6 execution-layer delegation contract tests.

Covers:
1. delivery_directive v1 structure / mode switching;
2. merge_audit_receipt validation (binding + evidence checks, tamper rejection);
3. delegated E8 receipt audit path in the engine (real git sandbox, no L2 rebuild/merge),
   and the DELEGATED_RECEIPT_REQUIRED / DELEGATED_RECEIPT_INVALID rejection paths.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from se_contracts.hashing import stable_json_sha256
from se_contracts.state_owner import force_rmtree, utc_now_iso

from orchestrator.delegation_contract import (
    DELIVERY_DIRECTIVE_SCHEMA,
    MERGE_AUDIT_RECEIPT_SCHEMA,
    build_delivery_directive,
    evidence_sha256,
    normalize_delegation_config,
    validate_merge_audit_receipt,
)
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.schemas import OrchestratorError

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


def _make_config(root: Path, *, delegation: dict | None = None) -> dict:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True},
    }
    if delegation is not None:
        cfg["delegation"] = delegation
    return cfg


def _receipt_fixture(**overrides) -> tuple[dict, dict]:
    checks = [{"name": "self.check.unit", "status": "PASS", "evidence_ref": "evidence://self/1"}]
    evidence = {"group_id": "G-1", "checks": checks}
    base = {
        "schema_version": MERGE_AUDIT_RECEIPT_SCHEMA,
        "candidate_id": "cand-1",
        "group_id": "G-1",
        "authorization_id": "auth-1",
        "revision_seq": 7,
        "integration_base": "a" * 40,
        "git_commit_sha": "b" * 40,
        "git_tree_sha": "c" * 40,
        "target_branch": "main",
        "merged_by": "execution-layer",
        "merged_at": utc_now_iso(),
        "task_ids": ["SYS-001", "NAR-001"],
        "verification_summary": {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "checks": checks},
        "artifact_manifest_sha256": "d" * 64,
        "evidence_sha256": evidence_sha256(evidence),
    }
    base.update(overrides)
    if "evidence_sha256" not in overrides and (
        "verification_summary" in overrides or evidence != {"group_id": "G-1", "checks": checks}
    ):
        base["evidence_sha256"] = evidence_sha256(evidence)
    return base, evidence


def _validate(receipt: dict, evidence: dict, **overrides):
    kwargs = dict(
        group_id="G-1",
        authorization_id="auth-1",
        revision_seq=7,
        task_ids=["SYS-001", "NAR-001"],
        baseline="a" * 40,
        manifest_sha256="d" * 64,
        candidate_id="cand-1",
        verification_evidence=evidence,
        config={"delegation": {"target_branch": "main"}},
    )
    kwargs.update(overrides)
    return validate_merge_audit_receipt(receipt, **kwargs)


class TestDelegationContractUnit(unittest.TestCase):
    def test_directive_defaults_to_delegated(self) -> None:
        cfg = normalize_delegation_config({})
        self.assertEqual(cfg["mode"], "delegated")
        self.assertTrue(cfg["l2_keeps_e8_gate"])
        directive = build_delivery_directive(
            group_id="G-1",
            group_kind="production",
            task_ids=["SYS-001"],
            spec_version=SPEC,
            spec_commit="e" * 40,
            architecture_directive={"module_ids": ["M01"], "xintegr_targets": [{"node_id": "XINTEG-M01-M02"}]},
            config={"delegation": {"target_branch": "release"}},
        )
        self.assertEqual(directive["schema_version"], DELIVERY_DIRECTIVE_SCHEMA)
        self.assertEqual(directive["mode"], "delegated")
        self.assertEqual(directive["delegation"]["owner"], "execution_layer")
        self.assertEqual(set(directive["delegation"]["capabilities_required"]), {"self_verify", "self_merge", "self_commit"})
        self.assertEqual(directive["responsibilities"]["merge"]["target_branch"], "release")
        self.assertEqual(directive["responsibilities"]["receipt"]["schema_version"], MERGE_AUDIT_RECEIPT_SCHEMA)
        self.assertIn("merge_audit_receipt", directive["responsibilities"]["receipt"]["transport"])
        self.assertIn("verification_evidence", directive["responsibilities"]["receipt"]["transport"])
        self.assertEqual(directive["coordination"]["cross_module_tasks"], ["XINTEG-M01-M02"])

    def test_legacy_mode_keeps_old_posture(self) -> None:
        directive = build_delivery_directive(
            group_id="G-1", group_kind="production", task_ids=["SYS-001"], spec_version=SPEC,
            spec_commit="e" * 40, config={"delegation": {"mode": "legacy"}},
        )
        self.assertEqual(directive["mode"], "legacy")
        self.assertIn("legacy E1/E8", directive["delegation"]["posture"])

    def test_valid_receipt_passes(self) -> None:
        receipt, evidence = _receipt_fixture()
        result = _validate(receipt, evidence)
        self.assertTrue(result["valid"], result["errors"])
        self.assertEqual(result["receipt"]["schema_version"], MERGE_AUDIT_RECEIPT_SCHEMA)

    def test_tampered_evidence_digest_fails(self) -> None:
        receipt, evidence = _receipt_fixture()
        receipt["evidence_sha256"] = "0" * 64
        result = _validate(receipt, evidence)
        self.assertFalse(result["valid"])
        self.assertTrue(any("evidence_sha256" in e for e in result["errors"]), result["errors"])

    def test_tampered_evidence_checks_fail(self) -> None:
        receipt, evidence = _receipt_fixture()
        bad_evidence = {"group_id": "G-1", "checks": [{"name": "self.check.unit", "status": "FAIL", "evidence_ref": "x"}]}
        receipt["evidence_sha256"] = evidence_sha256(bad_evidence)
        result = _validate(receipt, bad_evidence)
        self.assertFalse(result["valid"])
        self.assertTrue(any("verification_evidence.checks" in e for e in result["errors"]), result["errors"])

    def test_binding_mismatches_fail(self) -> None:
        receipt, evidence = _receipt_fixture()
        self.assertFalse(_validate(receipt, evidence, authorization_id="other")["valid"])
        self.assertFalse(_validate(receipt, evidence, group_id="G-2")["valid"])
        self.assertFalse(_validate(receipt, evidence, revision_seq=8)["valid"])
        self.assertFalse(_validate(receipt, evidence, task_ids=["SYS-001"])["valid"])
        self.assertFalse(_validate(receipt, evidence, baseline="f" * 40)["valid"])
        self.assertFalse(_validate(receipt, evidence, manifest_sha256="e" * 64)["valid"])
        self.assertFalse(_validate(receipt, evidence, candidate_id="cand-2")["valid"])
        self.assertFalse(_validate(receipt, evidence, config={"delegation": {"target_branch": "dev"}})["valid"])

    def test_summary_invariants(self) -> None:
        bad_cases = [
            {"total": 2, "passed": 1, "failed": 0, "skipped": 0, "checks": [{"name": "a", "status": "PASS", "evidence_ref": "r"}]},
            {"total": 1, "passed": 1, "failed": 0, "skipped": 1, "checks": [{"name": "a", "status": "PASS", "evidence_ref": "r"}]},
            {"total": 1, "passed": 0, "failed": 1, "skipped": 0, "checks": [{"name": "a", "status": "FAIL", "evidence_ref": "r"}]},
            {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "checks": []},
            {"total": 1, "passed": 1, "failed": 0, "skipped": 0, "checks": [{"name": "a", "status": "PASS", "evidence_ref": ""}]},
        ]
        for summary in bad_cases:
            evidence = {"group_id": "G-1", "checks": summary["checks"]}
            receipt, _ = _receipt_fixture(verification_summary=summary, evidence_sha256=evidence_sha256(evidence))
            result = _validate(receipt, evidence)
            self.assertFalse(result["valid"], f"should reject {summary}")
            self.assertTrue(result["errors"])

    def test_missing_or_wrong_types_fail(self) -> None:
        receipt, evidence = _receipt_fixture()
        missing = dict(receipt)
        missing.pop("git_commit_sha")
        self.assertFalse(_validate(missing, evidence)["valid"])
        wrong_seq, _ = _receipt_fixture(revision_seq="7")
        self.assertFalse(_validate(wrong_seq, evidence)["valid"])
        wrong_hex, _ = _receipt_fixture(git_tree_sha="XYZ")
        self.assertFalse(_validate(wrong_hex, evidence)["valid"])
        self.assertFalse(_validate("not-a-dict", evidence)["valid"])
        self.assertFalse(_validate(receipt, None)["valid"])
        self.assertFalse(_validate(receipt, {"group_id": "G-1"})["valid"])


class TestDelegatedE8Engine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="rjgc_delegation_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _new_engine(self, **delegation) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        ch = InMemoryExecutionChannel(blob_root=self._tmp / "blobs")
        cfg = _make_config(self._tmp, delegation={"mode": "delegated", "target_branch": "main", **delegation})
        eng = OrchestratorEngine(cfg, base_dir=REPO_ROOT, force_mock=True, channel=ch)
        return eng, ch

    def _bootstrap_dispatch(self, eng: OrchestratorEngine, ch: InMemoryExecutionChannel) -> dict:
        eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        eng.dispatch_ready_groups(PROJECT)
        payload = ch.sent_events[-1]["event"]["payload"]
        return {"group_id": payload["group_id"], "authorization_id": payload["authorization_id"],
                "revision_seq": payload["revision_seq"],
                "task_ids": list(payload["manifest"]["groups"][0]["task_ids"])}

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8")
        if proc.returncode != 0:
            raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
        return proc.stdout.strip()

    def _commit_delivery(self, eng: OrchestratorEngine, gid: str) -> tuple[str, str, str]:
        """Simulate the execution layer committing its merged work on main."""
        repo = Path(eng.workspace_mgr.git_for(PROJECT).repo_dir)
        base = self._git(repo, "rev-parse", "HEAD")
        probe = repo / "game" / "src" / "delegated_probe.txt"
        probe.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("delegated delivery probe\n", encoding="utf-8")
        self._git(repo, "add", "-A")
        self._git(repo, "-c", "user.name=exec-layer", "-c", "user.email=exec@local", "commit", "-m", "delegated delivery")
        commit = self._git(repo, "rev-parse", "HEAD")
        tree = self._git(repo, "rev-parse", "HEAD^{tree}")
        self.assertNotEqual(commit, base)
        return base, commit, tree

    def _build_payload(self, multi: dict, base: str, commit: str, tree: str, *, tamper: str = "") -> tuple[dict, dict]:
        gid = multi["group_id"]
        probe_text = "delegated delivery probe\n"
        probe_sha = hashlib.sha256(probe_text.encode("utf-8")).hexdigest()
        rel = "game/src/delegated_probe.txt"
        files = {rel: probe_sha}
        item_sha = stable_json_sha256(files)
        entries = [{"path": rel, "sha256": probe_sha, "text": probe_text}]
        artifacts = {}
        items = {}
        for tid in multi["task_ids"]:
            artifacts[tid] = {"artifact_id": tid, "version": 1, "sha256": item_sha, "files": entries}
            items[tid] = {"artifact_version": 1, "sha256": item_sha, "files": files}
        manifest_sha = stable_json_sha256({"group_id": gid, "files": files})
        package = {"items": items, "bindings": [], "baseline": base, "manifest_sha256": manifest_sha}
        checks = [
            {"name": "self.unit.build", "status": "PASS", "evidence_ref": "evidence://delegated/unit"},
            {"name": "self.smoke", "status": "PASS", "evidence_ref": "evidence://delegated/smoke"},
        ]
        evidence = {"group_id": gid, "checks": checks, "runner": "execution-layer"}
        receipt = {
            "schema_version": MERGE_AUDIT_RECEIPT_SCHEMA,
            "candidate_id": "cand-delegated-1",
            "group_id": gid,
            "authorization_id": multi["authorization_id"],
            "revision_seq": multi["revision_seq"],
            "integration_base": base,
            "git_commit_sha": commit,
            "git_tree_sha": tree,
            "target_branch": "main",
            "merged_by": "execution-layer",
            "merged_at": utc_now_iso(),
            "task_ids": list(multi["task_ids"]),
            "verification_summary": {"total": 2, "passed": 2, "failed": 0, "skipped": 0, "checks": checks},
            "evidence_sha256": evidence_sha256(evidence),
            "artifact_manifest_sha256": manifest_sha,
        }
        if tamper == "evidence":
            receipt["evidence_sha256"] = "0" * 64
        elif tamper == "commit":
            receipt["git_commit_sha"] = "1" * 40
        elif tamper == "branch":
            receipt["target_branch"] = "main"
        payload = {
            "group_id": gid,
            "authorization_id": multi["authorization_id"],
            "candidate_id": "cand-delegated-1",
            "package_sha256": stable_json_sha256(package),
            "items": package["items"],
            "bindings": package["bindings"],
            "baseline": base,
            "manifest_sha256": manifest_sha,
            "status": "DELIVERED",
            "delivered_at": utc_now_iso(),
            "merge_audit_receipt": receipt,
            "verification_evidence": evidence,
        }
        return payload, artifacts

    def test_delegated_delivery_receipt_audit_skips_rebuild_and_merge(self) -> None:
        eng, ch = self._new_engine()
        multi = self._bootstrap_dispatch(eng, ch)
        gid = multi["group_id"]
        base, commit, tree = self._commit_delivery(eng, gid)
        payload, artifacts = self._build_payload(multi, base, commit, tree)
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts})
        sync = eng.sync_execution(PROJECT)
        self.assertEqual(sync.get("errors"), [], sync)
        self.assertIn(gid, sync.get("received_deliveries") or [], sync)
        receipt = eng.receive_e8_package(PROJECT, gid)
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        self.assertEqual(receipt.get("verification_mode"), "delegated_receipt", receipt)
        self.assertNotIn("build_smoke", receipt)  # L2 did not rebuild
        self.assertEqual(receipt["candidate_commit"], commit)
        self.assertEqual(receipt["candidate_tree"], tree)
        self.assertEqual(receipt["merge_audit_receipt"]["git_commit_sha"], commit)
        # main must not have moved during receive (L2 did not merge)
        repo = Path(eng.workspace_mgr.git_for(PROJECT).repo_dir)
        self.assertEqual(self._git(repo, "rev-parse", "HEAD"), commit)
        milestone = eng.activate_milestone(PROJECT, gid)
        self.assertEqual(milestone["status"], "MILESTONE_ACTIVE")
        self.assertEqual(milestone["candidate_commit"], commit)
        self.assertEqual(self._git(repo, "rev-parse", "HEAD"), commit)
        self.assertTrue(eng._load_session(PROJECT).tasks[multi["task_ids"][0]].state.value == "SUCCEEDED")

    def test_tampered_receipt_is_rejected_without_rebuild(self) -> None:
        eng, ch = self._new_engine()
        multi = self._bootstrap_dispatch(eng, ch)
        gid = multi["group_id"]
        base, commit, tree = self._commit_delivery(eng, gid)
        payload, artifacts = self._build_payload(multi, base, commit, tree, tamper="evidence")
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts})
        eng.sync_execution(PROJECT)
        receipt = eng.receive_e8_package(PROJECT, gid)
        self.assertEqual(receipt["verdict"], "TECH_REJECTED", receipt)
        self.assertEqual((receipt.get("failure") or {}).get("code"), "DELEGATED_RECEIPT_INVALID")
        with self.assertRaises(Exception):
            eng.activate_milestone(PROJECT, gid)

    def test_git_ground_truth_rejects_commit_not_in_target_branch(self) -> None:
        eng, ch = self._new_engine()
        multi = self._bootstrap_dispatch(eng, ch)
        gid = multi["group_id"]
        base, commit, tree = self._commit_delivery(eng, gid)
        payload, artifacts = self._build_payload(multi, base, commit, tree, tamper="commit")
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts})
        eng.sync_execution(PROJECT)
        receipt = eng.receive_e8_package(PROJECT, gid)
        self.assertEqual(receipt["verdict"], "TECH_REJECTED", receipt)
        failure = receipt.get("failure") or {}
        self.assertEqual(failure.get("code"), "DELEGATED_RECEIPT_INVALID")
        self.assertIn("Git 核验失败", str(failure.get("detail")))

    def test_receive_without_pending_delivery_is_conflict_not_legacy_disabled(self) -> None:
        # fullchain14 回归：owner=execution、委托模式、l2_keeps_e8_gate
        # 取默认值 True 时，pending 为空（总合流拒收未发回执）曾误报
        # ERR_INTEGRATION_OWNER_DISABLED「旧路径已禁用」，掩盖真实原因。
        eng, ch = self._new_engine()  # 不传 l2_keeps_e8_gate -> 默认 True
        self.assertEqual(eng.integration_owner, "execution")
        self.assertTrue(eng._delegation_config()["l2_keeps_e8_gate"])
        multi = self._bootstrap_dispatch(eng, ch)
        with self.assertRaises(OrchestratorError) as ctx:
            eng.receive_e8_package(PROJECT, multi["group_id"])
        self.assertEqual(ctx.exception.code, "ERR_EXEC_CONFLICT")
        self.assertIn("pending_deliveries", ctx.exception.message)
        self.assertEqual(ctx.exception.details.get("delegation_mode"), "delegated")

    def test_missing_receipt_is_rejected_when_l2_gate_disabled(self) -> None:
        eng, ch = self._new_engine(l2_keeps_e8_gate=False)
        multi = self._bootstrap_dispatch(eng, ch)
        gid = multi["group_id"]
        base, commit, tree = self._commit_delivery(eng, gid)
        payload, artifacts = self._build_payload(multi, base, commit, tree)
        payload.pop("merge_audit_receipt")
        payload.pop("verification_evidence")
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": artifacts})
        sync = eng.sync_execution(PROJECT)
        self.assertEqual(sync.get("errors"), [], sync)
        receipt = eng.receive_e8_package(PROJECT, gid)
        self.assertEqual(receipt["verdict"], "TECH_REJECTED", receipt)
        self.assertEqual((receipt.get("failure") or {}).get("code"), "DELEGATED_RECEIPT_REQUIRED")

    def test_missing_receipt_requests_resend_and_resent_package_is_accepted(self) -> None:
        # 波48-60 TG-M03 补发链闭环：缺回执拒收须带 resend_request、
        # 可重试不清返工、清 delivery_meta；L3 补发同包（带回执）
        # 到达后 sync 刷新 pending、receive 接受。
        eng, ch = self._new_engine(l2_keeps_e8_gate=False)
        multi = self._bootstrap_dispatch(eng, ch)
        gid = multi["group_id"]
        base, commit, tree = self._commit_delivery(eng, gid)
        payload, artifacts = self._build_payload(multi, base, commit, tree)
        stripped = dict(payload)
        stripped.pop("merge_audit_receipt")
        stripped.pop("verification_evidence")
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", stripped,
                               attachment={"artifacts": artifacts})
        eng.sync_execution(PROJECT)
        receipt = eng.receive_e8_package(PROJECT, gid)
        self.assertEqual(receipt["verdict"], "TECH_REJECTED", receipt)
        self.assertTrue(receipt.get("retryable"), receipt)
        resend = receipt.get("resend_request") or {}
        self.assertEqual(resend.get("kind"), "merge_audit_receipt")
        self.assertEqual(resend.get("package_sha256"), payload["package_sha256"])
        self.assertEqual(resend.get("candidate_id"), payload["candidate_id"])
        state = eng._load_e1_e8_state(eng._load_session(PROJECT))
        disp = state["dispatched"][gid]
        self.assertNotIn("delivery_meta", disp)
        self.assertEqual(
            (disp.get("receipt_resend_requested") or {}).get("package_sha256"),
            payload["package_sha256"])
        # L3 补发同一候选包并带回执
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload,
                               attachment={"artifacts": artifacts})
        sync = eng.sync_execution(PROJECT)
        self.assertEqual(sync.get("errors"), [], sync)
        self.assertIn(gid, sync.get("received_deliveries") or [], sync)
        receipt2 = eng.receive_e8_package(PROJECT, gid)
        self.assertEqual(receipt2["verdict"], "TECH_ACCEPTED", receipt2)
        state = eng._load_e1_e8_state(eng._load_session(PROJECT))
        self.assertNotIn("receipt_resend_requested", state["dispatched"][gid])

    def test_forged_receipt_still_rejected_without_resend(self) -> None:
        # 负例：回执存在但伪造（证据摘要不符）走 INVALID，不发
        # resend_request、不清 delivery_meta。
        eng, ch = self._new_engine(l2_keeps_e8_gate=False)
        multi = self._bootstrap_dispatch(eng, ch)
        gid = multi["group_id"]
        base, commit, tree = self._commit_delivery(eng, gid)
        payload, artifacts = self._build_payload(multi, base, commit, tree, tamper="evidence")
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload,
                               attachment={"artifacts": artifacts})
        eng.sync_execution(PROJECT)
        receipt = eng.receive_e8_package(PROJECT, gid)
        self.assertEqual(receipt["verdict"], "TECH_REJECTED", receipt)
        self.assertEqual((receipt.get("failure") or {}).get("code"), "DELEGATED_RECEIPT_INVALID")
        self.assertNotIn("resend_request", receipt)
        state = eng._load_e1_e8_state(eng._load_session(PROJECT))
        self.assertIn("delivery_meta", state["dispatched"][gid])


if __name__ == "__main__":
    unittest.main()

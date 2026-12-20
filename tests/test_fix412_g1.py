"""fix412 items 4/5/6 regression tests (mock only, no real API).

4. PAUSE/REVOKE_SPEC must gate 接单 (group_dispatched), 领取 (claim) and
   提交 (submit); claims are bound to the authorization generation.
5. The authorized write scope is intersected with the local scope and
   persisted on the item, so generation/package verification reject
   artifacts outside the authorized scope.
6. Rework bumps a rework generation bound to the completion record and
   QA-FINAL report; a same-head pre-rework report cannot pass accept_total,
   a fresh completion + QA-FINAL under the new generation can.
"""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane import StandaloneExecutionRuntime
from execution_plane.artifacts import artifact_file
from execution_plane.total_verify import head_tree
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration import QaFinalReport
from se_contracts.schemas import OrchestratorError
from se_contracts.write_scope import intersect_write_scopes
try:
    from tests.test_total_merger import BOOT, M01_CORE, PROJECT, SPEC, ServiceChainFixture
except ModuleNotFoundError:
    from test_total_merger import BOOT, M01_CORE, PROJECT, SPEC, ServiceChainFixture

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _RemoteBootFixture(unittest.TestCase):
    """Execution-role runtime receiving E1 grants over _receive_remote."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="fix412-g1-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rt = StandaloneExecutionRuntime(
            {"state_root": str(self.root / "l3"), "execution_http_bridge": True},
            base_dir=ROOT, force_mock=True,
        )
        self.session = self.rt.load_handoff(
            FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        self.bundle = self.rt._bundles[PROJECT]
        self.key = (PROJECT, SPEC)
        with closing(self.rt.service._connect()) as db, db:
            draft = self.rt.service._draft(self.session, self.bundle)
            plan = {**draft, "dispatched": {}}
            self.rt.service._save(db, self.key, plan)
        self.revision_seq = plan["revision_seq"]
        self.seq = 0
        self.auth = str(uuid4())

    def send(self, event_type, payload, attachment=None):
        self.seq += 1
        attachment = attachment or {}
        event = {
            "event_id": str(uuid4()), "event_type": event_type,
            "interface_version": "exec-v2", "source": "orchestrator",
            "project_id": PROJECT, "spec_version": SPEC,
            "emitted_at": "2026-12-18T00:00:00Z", "emitted_by": "orchestrator",
            "payload": payload,
        }
        digest = stable_json_sha256(
            {"seq": self.seq, "event": event, "attachment": attachment})
        with closing(self.rt.service._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                self.rt.service._receive_remote(
                    db, self.key, self.session, self.bundle,
                    self.seq, event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise
        # Mirror the production flush points (sync_remote / HTTP bridge).
        self.rt.service._flush_total_rework_invalidations()

    def dispatch_boot(self, write_scopes=None, auth=None):
        attachment = {
            "handoff_dir": str(FIXTURE), "engine_plugin_id": "html5-web",
            "engine_selection_source": "test", "baseline": "test-baseline",
            "head_commit": "0" * 40, "tech_commit": None, "external_tasks": {},
            "write_scopes": write_scopes or {"TECH-001": ["game/"]},
            "task_contexts": {"TECH-001": {"task_id": "TECH-001"}},
        }
        self.send("group_dispatched", {
            "group_id": BOOT, "group_kind": "bootstrap",
            "authorization_id": auth or self.auth,
            "revision_seq": self.revision_seq,
        }, attachment)

    def control(self, action, **payload):
        self.send("execution_control", {"action": action, **payload})

    def item(self):
        return self.rt.get_snapshot(PROJECT)["groups"][BOOT]["items"]["TECH-001"]

    def claim(self):
        return self.rt.apply_command(PROJECT, "claim", {
            "command_id": str(uuid4()), "spec_version": SPEC, "group_id": BOOT,
            "authorization_id": self.auth, "task_id": "TECH-001",
            "expected_revision": self.item()["state_revision"],
        })

    def submit(self):
        item = self.item()
        claim = item.get("claim") or {}
        return self.rt.apply_command(PROJECT, "submit", {
            "command_id": str(uuid4()), "spec_version": SPEC, "group_id": BOOT,
            "authorization_id": self.auth, "task_id": "TECH-001",
            "expected_revision": item["state_revision"],
            "generation": claim.get("generation"),
            "claim_token": claim.get("token"),
        })


class TestPauseRevokeGate(_RemoteBootFixture):
    def test_pause_blocks_claim_and_submit_then_resume_restores(self):
        self.dispatch_boot()
        self.control("PAUSE", reason="预算暂停")
        self.assertFalse(self.item()["can_claim"])
        with self.assertRaises(OrchestratorError) as raised:
            self.claim()
        self.assertIn("暂停", str(raised.exception))

        self.control("RESUME")
        self.claim()
        self.assertEqual(self.item()["state"], "EXECUTING")

        self.control("PAUSE", reason="再次暂停")
        with self.assertRaises(OrchestratorError) as raised:
            self.submit()
        self.assertIn("暂停", str(raised.exception))
        self.assertEqual(self.item()["state"], "EXECUTING")

        self.control("RESUME")
        self.submit()
        self.assertIn(self.item()["state"],
                      {"APPROVED", "PENDING_GOD", "SCREEN_REJECTED"})

    def test_revoke_blocks_old_authorization_claim_submit_and_redispatch(self):
        self.dispatch_boot()
        self.claim()
        self.control("REVOKE_SPEC")
        # In-flight claim is cleared and the item returns to QUEUED, but the
        # revoked authorization must not claim the next generation.
        self.assertEqual(self.item()["state"], "QUEUED")
        self.assertIsNone(self.item()["claim"])
        with self.assertRaises(OrchestratorError) as raised:
            self.claim()
        self.assertIn("撤销", str(raised.exception))
        with self.assertRaises(OrchestratorError):
            self.submit()
        # 接单: a fresh grant under the revoked spec is refused too.
        with self.assertRaises(OrchestratorError) as raised:
            self.dispatch_boot(auth=str(uuid4()))
        self.assertIn("撤销", str(raised.exception))

    def test_submit_rejects_claim_from_old_authorization_generation(self):
        self.dispatch_boot()
        self.claim()
        # Simulate revoke + re-grant bumping the authorization generation
        # while a stale claim survives on the item.
        with closing(self.rt.service._connect()) as db, db:
            plan = self.rt.service._load(db, self.key)
            plan["authorization_generation"] = (
                int(plan.get("authorization_generation") or 0) + 1)
            self.rt.service._save(db, self.key, plan)
        with self.assertRaises(OrchestratorError) as raised:
            self.submit()
        self.assertIn("旧授权世代", str(raised.exception))


class TestAuthorizedWriteScopeIntersection(_RemoteBootFixture):
    def test_intersect_write_scopes_matrix(self):
        self.assertEqual(
            intersect_write_scopes(["game/src/"], ["game/"]), ["game/src/"])
        self.assertEqual(
            intersect_write_scopes(["game/"], ["game/src/"]), ["game/src/"])
        self.assertEqual(
            intersect_write_scopes(["game/src/main.js"], ["game/"]),
            ["game/src/main.js"])
        self.assertEqual(
            intersect_write_scopes(["game/src/"], ["game/data/"]), [])
        self.assertEqual(
            intersect_write_scopes(["game/src/", "game/data/"], ["game/"]),
            ["game/src/", "game/data/"])

    def test_authorized_scope_persisted_and_package_verification_enforces_it(self):
        # Orchestrator authorizes game/src/ only; local scope is game/.
        self.dispatch_boot(write_scopes={"TECH-001": ["game/src/"]})
        item = self.item()
        self.assertEqual(item["write_scope"], ["game/src/"])
        self.assertEqual(item["authorized_write_scope"], ["game/src/"])

        def package_index_for(path):
            with closing(self.rt.service._connect()) as db:
                plan = self.rt.service._load(db, self.key)
            group = plan["dispatched"][BOOT]
            entry = group["items"]["TECH-001"]
            raw = b"// artifact\n"
            sha = hashlib.sha256(raw).hexdigest()
            entry["state"] = "APPROVED"
            entry["versions"] = [{
                "artifact_id": "TECH-001", "version": 1,
                "sha256": stable_json_sha256({path: sha}),
                "files": [artifact_file(path, sha, raw)],
                "bindings": [],
                "checks": [{"check_id": "T", "result": "PASS"}],
                "producer": "deterministic_mock", "worker_mode": "mock",
                "verification_mode": "mock",
            }]
            return self.rt.service._package_index(group)

        # Inside the authorized scope: deliverable.
        index = package_index_for("game/src/main.js")
        self.assertIn("game/src/main.js", index["items"]["TECH-001"]["files"])
        # Inside the wider local game/ but outside the authorization: refused.
        with self.assertRaises(OrchestratorError):
            package_index_for("game/evil.js")


class TestReworkGenerationReleaseGate(ServiceChainFixture):
    def _new_runtime(self, extra_config=None):
        tpl = self.root / "two_groups_v2.yaml"
        tpl.write_text(
            "schema_version: execution-template/v2\n"
            "project_id: xiyou-nverguo\n"
            "spec_versions: [v1.0.0, v1.1.0]\n"
            "example: true\n"
            "groups:\n"
            "  - group_id: TG-BOOTSTRAP-TECH\n"
            "    group_kind: bootstrap\n"
            "    checkpoint: TG-BOOTSTRAP-TECH-M0\n"
            "    items:\n"
            "      - {task_id: TECH-001, rigidity: AUTO}\n"
            "  - group_id: TG-GDD-M01-CORE\n"
            "    group_kind: production\n"
            "    checkpoint: TG-GDD-M01-CORE-M1\n"
            "    depends_on: [TG-BOOTSTRAP-TECH]\n"
            "    items:\n"
            "      - {task_id: SYS-001, rigidity: AUTO}\n"
            "      - {task_id: NAR-001, rigidity: RIGID, landing: required}\n",
            encoding="utf-8",
        )
        cfg = {"execution_templates": [str(tpl)]}
        cfg.update(extra_config or {})
        return super()._new_runtime(cfg)

    def _real_report(self, head, generation):
        # accept_total now also enforces the release-entry evidence gate
        # (covered end-to-end by test_l3_release_hard_gate).  This fixture
        # builds mock packages, so it isolates the rework-generation half:
        # the contract/gate below are the minimal shape accept_total still
        # verifies, while the report carries the matching real-tree evidence.
        merger = self.rt.service._get_total_merger()
        tree = head_tree(merger._git(PROJECT, SPEC), head)
        return QaFinalReport(
            project_id=PROJECT, spec_version=SPEC, head_commit=head,
            head_tree=tree,
            passed=True, release_eligible=True, verification_mode="real",
            rework_generation=generation, upstream_mock_groups=[],
            triggered_by="human_director",
            plan_sha256="b" * 64,
            acceptance_basis_sha256="a" * 64,
            release_evidence={
                "approval_id": "fix412-release-gate", "engine": "html5-web",
                "entry": "game/index.html",
                "acceptance_basis_sha256": "a" * 64,
                "head_commit": head, "head_tree": tree,
                "entry_result": "PASS",
                "steps": [{"case": "c1", "step": "s1", "outcome": "win"}],
            },
        )

    def test_same_head_rework_invalidates_old_qa_new_generation_releases(self):
        self.cmd("set_expected_groups", expected_groups=[BOOT, M01_CORE])
        self.merge_group(BOOT)
        self.merge_group(M01_CORE)
        self.cmd("run_qa_final", triggered_by="human_director",
                 actor="human_director")
        merger = self.rt.service._get_total_merger()
        head = self.integration()["head_commit"]
        self.assertEqual(self.integration()["state"], "AWAITING_TOTAL_ACCEPTANCE")
        old_generation = int(
            merger.store.get_integration(PROJECT, SPEC)["rework_generation"])
        gate_contract = SimpleNamespace(
            engine="html5-web", identity={"approval_id": "fix412-release-gate"},
            html_cases=[SimpleNamespace(id="c1", steps=[SimpleNamespace(id="s1", outcome="win")])])
        gate = {"approval_id": "fix412-release-gate", "acceptance_basis_sha256": "a" * 64}
        self._exercise_rework_generation(
            merger, head, old_generation, gate_contract, gate)

    def _exercise_rework_generation(
            self, merger, head, old_generation, gate_contract, gate):
        # Real-mode report object (mock QA evidence itself never releases).
        merger.store.update_integration(
            PROJECT, SPEC,
            qa_final_report=self._real_report(head, old_generation).model_dump(mode="json"),
            state="AWAITING_TOTAL_ACCEPTANCE")

        # Rework reopens the group in the plan; head does not move.
        session, _bundle = self.rt._require_project(PROJECT)
        rework = self.rt.service.reject_release(
            session, {"SYS-001"}, "human_director", "返工：期望写错", {})
        self.assertIsNotNone(rework)
        self.assertIsNone(self.group(M01_CORE)["delivery"])
        self.assertEqual(self.integration()["head_commit"], head)
        new_generation = int(
            merger.store.get_integration(PROJECT, SPEC)["rework_generation"])
        self.assertGreater(new_generation, old_generation)

        # Old acceptance cannot release, even if state is forced back to
        # AWAITING with the same head and the old-generation report.
        with self.assertRaises(Exception):
            self.cmd("accept_total", approved_by="human_director",
                     actor="human_director", audit_id=f"audit-{uuid4().hex[:8]}")
        merger.store.update_integration(
            PROJECT, SPEC,
            qa_final_report=self._real_report(head, old_generation).model_dump(mode="json"),
            completion={"mode": "declared", "by": "human_director",
                        "at": "2026-12-18T00:00:00Z",
                        "rework_generation": old_generation},
            state="AWAITING_TOTAL_ACCEPTANCE")
        with self.assertRaises(Exception) as raised:
            with patch.object(merger, "_release_gate", return_value=(gate_contract, gate)), \
                    patch.object(merger, "_release_contract", return_value=gate_contract), \
                    patch.object(merger, "_frozen_scenarios", return_value={}):
                self.cmd("accept_total", approved_by="human_director",
                         actor="human_director", audit_id=f"audit-{uuid4().hex[:8]}")
        details = getattr(raised.exception, "details", {}) or {}
        self.assertEqual(details.get("code"), "TOTAL_QA_FINAL_NOT_PASSED", details)
        self.assertNotEqual(self.integration()["state"], "RELEASED")

        # New generation: re-produce, re-merge, fresh completion + QA-FINAL.
        merger.store.update_integration(
            PROJECT, SPEC, completion=None, state="REWORK")
        self.produce_all(M01_CORE)
        self.cmd("candidate", M01_CORE)
        self.cmd("deliver", M01_CORE)
        self.cmd("receive", M01_CORE)
        self.assertEqual(self.group(M01_CORE)["delivery"]["status"],
                         "MILESTONE_ACTIVE")
        self.cmd("run_qa_final", triggered_by="human_director",
                 actor="human_director")
        integration = self.integration()
        self.assertEqual(integration["state"], "AWAITING_TOTAL_ACCEPTANCE")
        qa = integration.get("qa_final") or {}
        self.assertTrue(qa.get("passed"), qa)
        self.assertEqual(qa.get("rework_generation"), new_generation, qa)
        head = integration["head_commit"]
        merger.store.update_integration(
            PROJECT, SPEC,
            qa_final_report=self._real_report(head, new_generation).model_dump(mode="json"),
            state="AWAITING_TOTAL_ACCEPTANCE")
        with patch.object(merger, "_release_gate", return_value=(gate_contract, gate)), \
                patch.object(merger, "_release_contract", return_value=gate_contract), \
                patch.object(merger, "_frozen_scenarios", return_value={}):
            self.cmd("accept_total", approved_by="human_director",
                     actor="human_director", audit_id=f"audit-{uuid4().hex[:8]}")
        self.assertEqual(self.integration()["state"], "RELEASED")


if __name__ == "__main__":
    unittest.main()

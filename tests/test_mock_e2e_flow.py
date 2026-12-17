"""Regression tests for the --mock three-layer debugging flow.

Covered:
- L3 MockWorker produces engine-aware, L1-qualified skeletons marked ``MOCK PRODUCED``
  (html5-web / web-canvas-ts / godot4-2d) that pass real L1 + deliverable audit checks.
- Real mode (is_mock_mode=False) still rejects placeholder echo scripts.
- End-to-end mock flow (engine + MockWorker + bridge): bootstrap E8 is TECH_ACCEPTED with
  receipt ``verification_mode=mock``; all production groups are accepted; QA-FINAL may
  report ``passed=true`` for designer debugging while ``release_eligible=false``; G4
  refuses release with ``ERR_RELEASE_REQUIRES_REAL_VERIFICATION`` and the project never
  reaches RELEASED.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from execution_plane.artifacts import artifact_file
from execution_plane.mock_producer import MockWorker
from orchestrator.deliverable_audit import audit_deliverable
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.context import pack_task_context
from se_contracts.hashing import canonical_file_bytes, compute_file_sha256, stable_json_sha256
from se_contracts.handoff import load_handoff_bundle
from se_contracts.level1 import run_level1_checks
from se_contracts.schemas import (
    ArtifactFile,
    ArtifactManifest,
    OrchestratorError,
    ProjectState,
    TaskKind,
    TaskStatus,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
BOOT = "TG-BOOTSTRAP-TECH"


def _engine_config(root: Path, *, require_real_e8: bool = True) -> dict:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_verifier": {"mode": "api", "vision": True, "timeout_sec": 60},
        "policy": {
            "max_attempts": 3,
            "human_spot_check": ["AUD"],
            "oversized_task_hours": 16,
        },
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "execution_integration": {
            "checks": {
                "require_real_e8": require_real_e8,
                "deliverable_audit_at_e8": True,
            }
        },
    }


def _produce_group_artifacts_with_mock_worker(
    engine: OrchestratorEngine,
    project_id: str,
    group_id: str,
    *,
    blob_store=None,
) -> tuple[dict, dict]:
    """Run the real MockWorker against the dispatched group and package an E8 delivery."""
    sess = engine.get_session(project_id)
    bundle = load_handoff_bundle(Path(sess.handoff_dir))
    overview = engine.get_execution_overview(project_id)
    entry = overview["plan"]["groups"][group_id]

    artifacts: dict = {}
    items_index: dict = {}
    landing_sources = [
        tid
        for tid in entry["task_ids"]
        if ((entry.get("item_policies") or {}).get(tid) or {}).get("landing") == "required"
    ]
    with tempfile.TemporaryDirectory(prefix="mock-e2e-l3-") as tmp:
        root = Path(tmp)
        for tid in entry["task_ids"]:
            task = sess.tasks[tid]
            ctx = pack_task_context(sess, bundle, task)
            ctx["attempt"] = 1
            ctx["injected_faults"] = []
            res = MockWorker(task.role).run(ctx, root, 30)
            assert res.ok and res.manifest is not None, f"MockWorker failed for {tid}: {res.error_message}"
            files = []
            fmap = {}
            for af in res.manifest.files:
                raw = canonical_file_bytes(root / af.path)
                sha = compute_file_sha256(root / af.path)
                files.append(artifact_file(af.path, sha, raw, blob_store=blob_store, force_external=bool(blob_store)))
                fmap[af.path] = sha
            artifacts[tid] = {
                "artifact_id": tid,
                "version": 1,
                "sha256": stable_json_sha256(fmap),
                "files": files,
                "bindings": [],
                "checks": [{"check_id": "L3.ITEM.L1", "result": "PASS"}],
                "producer": "deterministic_mock",
                "worker_mode": "mock",
                "verification_mode": "mock",
            }
            items_index[tid] = {
                "artifact_version": 1,
                "sha256": artifacts[tid]["sha256"],
                "files": fmap,
                "verification_mode": "mock",
            }
        for source_tid in landing_sources:
            landing_tid = f"SYS-LND-{source_tid}"
            rel = f"game/data/landings/{source_tid.lower()}/landing.json"
            raw = json.dumps({source_tid: 1}, ensure_ascii=False, sort_keys=True).encode("utf-8")
            sha = hashlib.sha256(raw).hexdigest()
            files = [artifact_file(rel, sha, raw, blob_store=blob_store, force_external=bool(blob_store))]
            fmap = {rel: sha}
            artifacts[landing_tid] = {
                "artifact_id": landing_tid,
                "version": 1,
                "sha256": stable_json_sha256(fmap),
                "files": files,
                "bindings": [{"source_task_id": source_tid, "artifact_id": landing_tid}],
                "checks": [{"check_id": "L3.LANDING", "result": "PASS"}],
                "producer": "deterministic_mock",
                "worker_mode": "mock",
                "verification_mode": "mock",
            }
            items_index[landing_tid] = {
                "artifact_version": 1,
                "sha256": artifacts[landing_tid]["sha256"],
                "files": fmap,
                "verification_mode": "mock",
            }

    package = {
        "items": items_index,
        "bindings": [],
        "baseline": "mock-e2e-baseline",
        "manifest_sha256": stable_json_sha256({"items": items_index}),
    }
    package_sha = stable_json_sha256(package)
    auth_id = str((overview.get("dispatched", {}).get(group_id) or {}).get("authorization_id") or "")
    delivery_payload = {
        "group_id": group_id,
        "authorization_id": auth_id,
        "candidate_id": f"cand-{group_id}",
        "package_sha256": package_sha,
        "items": items_index,
        "bindings": package["bindings"],
        "baseline": package["baseline"],
        "manifest_sha256": package["manifest_sha256"],
        "status": "DELIVERED",
    }
    return delivery_payload, artifacts


class TestMockE2EFlow(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="mock-e2e-")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _new_engine(
        self,
        *,
        engine_plugin_id: str = "html5-web",
        force_mock: bool = True,
        root: Path | None = None,
    ):
        root = root or self.root
        channel = InMemoryExecutionChannel(blob_root=root / "blobs")
        engine = OrchestratorEngine(
            _engine_config(root),
            base_dir=ROOT,
            force_mock=force_mock,
            channel=channel,
integration_owner="orchestrator")
        engine.load_project(FIXTURE, engine_plugin_id=engine_plugin_id, force_new_project=True)
        engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return engine, channel

    # ------------------------------------------------------------------
    # Defect 1: mock TECH artifacts must be engine-aware and qualified
    # ------------------------------------------------------------------
    def test_mock_tech_artifacts_pass_real_l1_and_audit_per_engine(self) -> None:
        for idx, engine_id in enumerate(("html5-web", "web-canvas-ts", "godot4-2d")):
            with self.subTest(engine=engine_id):
                engine, _ = self._new_engine(
                    engine_plugin_id=engine_id, root=self.root / f"engine-{idx}"
                )
                sess = engine.get_session(PROJECT)
                bundle = engine._get_bundle(sess)
                task = sess.tasks["TECH-001"]
                ctx = pack_task_context(sess, bundle, task)
                ctx["attempt"] = 1
                ctx["injected_faults"] = []
                workdir = self.root / f"tech-{idx}"
                res = MockWorker(task.role).run(ctx, workdir, 30)
                self.assertTrue(res.ok and res.manifest is not None, res.error_message)
                rels = [f.path for f in res.manifest.files]
                self.assertTrue(rels, "mock TECH 必须产出文件")
                # 每个文本产物头部标注 MOCK PRODUCED，明确不可发布（JSON 无注释语法，改用字段标记）
                for rel in rels:
                    suffix = Path(rel).suffix.lower()
                    text = (workdir / rel).read_text(encoding="utf-8")
                    if suffix == ".json":
                        parsed = json.loads(text)
                        if Path(rel).name == "package.json":
                            self.assertEqual(parsed.get("verification_mode"), "mock", f"{rel} 缺少 verification_mode=mock")
                    elif suffix in {".html", ".js", ".mjs", ".ts", ".css", ".gd", ".godot", ".tscn"}:
                        self.assertIn("MOCK PRODUCED", text, f"{rel} 缺少 MOCK PRODUCED 标记")
                # 真实口径 L1 检查必须通过（合格可过 L1 检查）
                manifest = ArtifactManifest(
                    task_id=task.task_id,
                    attempt=1,
                    files=[
                        ArtifactFile(path=f.path, sha256=compute_file_sha256(workdir / f.path))
                        for f in res.manifest.files
                    ],
                )
                report = run_level1_checks(
                    sess,
                    bundle,
                    task,
                    manifest,
                    workdir,
                    [f.path for f in manifest.files],
                    is_mock_mode=False,
                )
                self.assertTrue(report.passed, report.failed_checks)
                by_id = {rec.check_id: rec for rec in report.check_records}
                self.assertEqual(by_id["TECH.SUBSTANTIVE.OUTPUTS"].result, "PASS")
                # 交付物真实性审计也必须通过（避免空壳/占位脚本）
                audit = audit_deliverable(sess, workdir)
                self.assertTrue(audit["passed"], audit["errors"])
                self.assertIn("verification_mode=mock", res.manifest.summary)

    def test_real_mode_still_rejects_placeholder_scripts(self) -> None:
        engine, _ = self._new_engine(engine_plugin_id="html5-web")
        sess = engine.get_session(PROJECT)
        bundle = engine._get_bundle(sess)
        task = sess.tasks["TECH-001"]
        workdir = self.root / "placeholder-tech"
        (workdir / "game" / "src").mkdir(parents=True)
        pkg = workdir / "game" / "package.json"
        pkg.write_text(
            json.dumps({"name": "stub", "scripts": {"build": "echo build-ok", "test": "echo test-ok"}}),
            encoding="utf-8",
        )
        entry = workdir / "game" / "src" / "main.ts"
        entry.write_text("export const ENGINE_READY = true;\n", encoding="utf-8")
        manifest = ArtifactManifest(
            task_id=task.task_id,
            attempt=1,
            files=[
                ArtifactFile(path="game/package.json", sha256=compute_file_sha256(pkg)),
                ArtifactFile(path="game/src/main.ts", sha256=compute_file_sha256(entry)),
            ],
        )
        report = run_level1_checks(
            sess,
            bundle,
            task,
            manifest,
            workdir,
            [f.path for f in manifest.files],
            is_mock_mode=False,
        )
        self.assertFalse(report.passed)
        by_id = {rec.check_id: rec for rec in report.check_records}
        self.assertEqual(by_id["TECH.SUBSTANTIVE.OUTPUTS"].result, "FAIL")
        joined = " ".join(report.failed_checks)
        self.assertIn("占位空壳命令", joined)
        self.assertIn("缺少 html5-web 实质入口文件", joined)

    # ------------------------------------------------------------------
    # End-to-end mock flow: bootstrap -> production -> QA-FINAL -> G4
    # ------------------------------------------------------------------
    def test_mock_e2e_bootstrap_accepts_as_mock_and_blocks_release(self) -> None:
        engine, channel = self._new_engine(engine_plugin_id="html5-web", force_mock=True)

        # 1) BOOTSTRAP：TECH_ACCEPTED 且回执 verification_mode=mock
        d1 = engine.dispatch_ready_groups(PROJECT)
        self.assertEqual(d1["dispatched_groups"], [BOOT])
        payload, artifacts = _produce_group_artifacts_with_mock_worker(
            engine, PROJECT, BOOT, blob_store=channel.blob_store
        )
        channel.push_from_execution(PROJECT, "v1.0.0", "task_package_delivered", payload, attachment={"artifacts": artifacts})
        synced = engine.sync_execution(PROJECT)
        self.assertEqual(synced["received_deliveries"], [BOOT], synced)
        receipt = engine.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        self.assertEqual(receipt.get("verification_mode"), "mock", receipt)
        self.assertIs(receipt.get("release_eligible"), False, receipt)
        self.assertTrue(receipt.get("l1_reports"), receipt)
        engine.activate_milestone(PROJECT, BOOT)

        # 2) 生产组：逐个接收（mock 口径）、批准 AUD 抽检并生效
        guard = 0
        while guard < 10:
            guard += 1
            dispatched = engine.dispatch_ready_groups(PROJECT)
            groups = dispatched.get("dispatched_groups") or []
            if not groups:
                break
            for gid in groups:
                p, arts = _produce_group_artifacts_with_mock_worker(
                    engine, PROJECT, gid, blob_store=channel.blob_store
                )
                channel.push_from_execution(
                    PROJECT, "v1.0.0", "task_package_delivered", p, attachment={"artifacts": arts}
                )
                engine.sync_execution(PROJECT)
                rec = engine.receive_e8_package(PROJECT, gid)
                self.assertEqual(rec["verdict"], "TECH_ACCEPTED", (gid, rec))
                self.assertEqual(rec.get("verification_mode"), "mock", (gid, rec))
                sess_now = engine.get_session(PROJECT)
                for tid, task in sess_now.tasks.items():
                    if (
                        task.decision_kind is not None
                        and task.state == TaskStatus.WAITING_DECISION
                        and getattr(task.decision_kind, "value", "") == "SPOT_CHECK"
                    ):
                        engine.apply_gate_decision(
                            PROJECT,
                            "G2",
                            {"task_id": tid, "action": "approve_spot_check", "actor": "human_director"},
                        )
                engine.activate_milestone(PROJECT, gid)
        self.assertEqual(engine.dispatch_ready_groups(PROJECT).get("dispatched_groups"), [])
        sess_after_groups = engine.get_session(PROJECT)
        for task in sess_after_groups.tasks.values():
            if task.kind == TaskKind.INTEG:
                self.assertEqual(task.state, TaskStatus.SUCCEEDED, task.task_id)

        # 3) QA-FINAL：mock 调试允许 passed=true，但 release_eligible=false
        qa_res = engine.run_qa_final(PROJECT)
        report = qa_res["report"]
        self.assertIs(qa_res["passed"], True, report)
        self.assertIs(report["passed"], True, report)
        self.assertIs(qa_res["release_eligible"], False, report)
        self.assertIs(report["release_eligible"], False, report)
        self.assertEqual(report["verification_mode"], "mock", report)
        self.assertEqual(qa_res["project_state"], "AWAITING_RELEASE", report)
        self.assertIn("mock_mode_not_release_eligible", report.get("release_blockers", []), report)
        self.assertEqual(engine.get_session(PROJECT).project_state, ProjectState.AWAITING_RELEASE)

        # 4) G4：必须明确返回 ERR_RELEASE_REQUIRES_REAL_VERIFICATION，且项目不得 RELEASED
        with self.assertRaises(OrchestratorError) as ctx:
            engine.apply_gate_decision(PROJECT, "G4", {"action": "approve_release", "actor": "human_director"})
        self.assertEqual(ctx.exception.code, "ERR_RELEASE_REQUIRES_REAL_VERIFICATION", ctx.exception.message)
        self.assertEqual((ctx.exception.details or {}).get("verification_mode"), "mock")
        self.assertNotEqual(engine.get_session(PROJECT).project_state, ProjectState.RELEASED)


if __name__ == "__main__":
    unittest.main()

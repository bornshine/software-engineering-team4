"""L2 Orchestrator Control-Plane & Verification-Plane bridge test suite (zero L3 production imports)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

import yaml

from se_contracts.check_registry import load_check_registry, validate_evidence_record
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.protocol import ArtifactBlobStore, encode_artifact_entry
from se_contracts.scenario_runner import author_scenarios_for_sys
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError, TaskStatus
from se_contracts.state_owner import force_rmtree

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.server import OrchestratorHTTPServer

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"


def _make_config(root: Path, *, extra: dict | None = None) -> dict:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True},
    }
    if extra:
        cfg.update(extra)
    return cfg


def _build_tech_delivery(auth_id: str, blob_store: ArtifactBlobStore | None = None) -> tuple[dict, dict]:
    html_index = "<!doctype html><html><body><script type=\"module\" src=\"./src/main.js\"></script></body></html>\n"
    main_js = (
        "// html5-web playable entry for formal E8 fixture\n"
        "export const ready = true;\n"
        + ("// filler line for substantive entry size check\n" * 20)
    )
    files_raw = {
        "game/package.json": json.dumps(
            {
                "name": "xiyou-nverguo",
                "version": "1.0.0",
                "type": "module",
                "scripts": {
                    "build": "node -e \"console.log('build ok')\"",
                    "test": "node -e \"console.log('test ok')\"",
                },
            },
            indent=2,
        )
        + "\n",
        "game/index.html": html_index,
        "game/src/main.js": main_js,
    }
    entries = []
    file_hashes = {}
    for rel, text in files_raw.items():
        raw = text.encode("utf-8")
        sha = stable_json_sha256(text) if False else __import__("hashlib").sha256(raw).hexdigest()
        file_hashes[rel] = sha
        if blob_store is not None:
            entries.append(encode_artifact_entry(rel, sha, raw, blob_store=blob_store, force_external=True))
        else:
            entries.append({"path": rel, "sha256": sha, "text": text})
    item_sha = stable_json_sha256(file_hashes)
    artifacts = {
        "TECH-001": {
            "artifact_id": "TECH-001",
            "version": 1,
            "sha256": item_sha,
            "files": entries,
        }
    }
    package = {
        "items": {"TECH-001": {"artifact_version": 1, "sha256": item_sha, "files": file_hashes}},
        "bindings": [],
        "baseline": "bridge-baseline",
        "manifest_sha256": stable_json_sha256({"group_id": BOOT, "files": file_hashes}),
    }
    pkg_sha = stable_json_sha256(package)
    payload = {
        "group_id": BOOT,
        "authorization_id": auth_id,
        "candidate_id": "cand-boot-01",
        "package_sha256": pkg_sha,
        "items": package["items"],
        "bindings": package["bindings"],
        "baseline": package["baseline"],
        "manifest_sha256": package["manifest_sha256"],
        "status": "DELIVERED",
    }
    return payload, artifacts


class TestOrchestratorExecutionBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="orch_bridge_v2_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _new_engine(self, extra: dict | None = None) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        ch = InMemoryExecutionChannel(blob_root=self._tmp / "blobs")
        eng = OrchestratorEngine(_make_config(self._tmp, extra=extra), base_dir=REPO_ROOT, force_mock=True, channel=ch, integration_owner="orchestrator")
        return eng, ch

    def test_1_handoff_contract_baseline_and_27_check_config(self) -> None:
        eng, ch = self._new_engine(
            extra={
                "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
                "execution_integration": {"checks": {"require_real_e8": True}},
            }
        )
        eng.load_project(FIXTURE_V1, engine_plugin_id="web-canvas-ts")
        eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})

        # Dispatch & activate BOOTSTRAP so tech_commit exists
        eng.dispatch_ready_groups(PROJECT)
        auth_id = ch.sent_events[-1]["event"]["payload"]["authorization_id"]
        payload, arts = _build_tech_delivery(auth_id, ch.blob_store)
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": arts})
        eng.sync_execution(PROJECT)
        rec = eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(rec["verdict"], "TECH_ACCEPTED", rec)
        # 非显式 allow_mock_verification_for_tests 时，mock 测试引擎仍必须走真实构建冒烟与真实 L1 检查。
        # 但进程本身是 mock：回执必须如实标 verification_mode="mock"（不得因 require_real_e8 改标 real）。
        self.assertEqual(rec.get("verification_mode"), "mock", rec)
        self.assertEqual((rec.get("build_smoke") or {}).get("result"), "PASS", rec)
        self.assertEqual((rec.get("build_smoke") or {}).get("run_mode"), "REAL", rec)
        eng.activate_milestone(PROJECT, BOOT)

        baseline = eng.get_project_baseline(PROJECT)
        self.assertEqual(baseline["git_branch"], "main")
        self.assertTrue(baseline["is_clean"])
        self.assertTrue(baseline["isolated_import_ready"])
        self.assertTrue(baseline["tech_commit"])
        self.assertTrue(baseline["contracts_files"]["contracts/state_events.json"])

        check_cfg = eng.get_project_check_config(PROJECT, persist=True)
        self.assertEqual(check_cfg["schema_version"], "project_check_config/v1")
        self.assertEqual(len(check_cfg["checks"]), 27)
        registry = load_check_registry(REPO_ROOT)
        self.assertEqual([c["id"] for c in check_cfg["checks"]], [c["id"] for c in registry["checks"]])
        self.assertTrue(check_cfg["stage_governance"]["G4"]["retains_release_sign_authority"])
        self.assertEqual(len(check_cfg["scenario_sources"]), 2)
        # Persisting check_config into .orchestrator/evidence must NOT dirty Git workspace
        self.assertTrue(eng.get_project_baseline(PROJECT)["is_clean"])

        contract = eng.get_execution_handoff_contract(PROJECT)
        self.assertEqual(contract["schema_version"], "orchestrator_execution_handoff/v2")
        auth_pol = contract["policy"]["authority"]
        self.assertEqual(auth_pol["e1_dispatch_issuer"], "orchestrator")
        self.assertEqual(auth_pol["e8_tech_receive_issuer"], "orchestrator")
        self.assertEqual(auth_pol["e8_milestone_activation_issuer"], "orchestrator")
        self.assertEqual(auth_pol["g4_approver"], "human_director")
        self.assertFalse(contract["policy"]["architecture"]["orchestrator_produces_game_artifacts"])
        self.assertTrue(contract["write_scope_ceilings"]["SYS-001"])

    def test_2_formal_e8_real_build_smoke_and_base_drift_guard(self) -> None:
        eng, ch = self._new_engine(
            extra={
                "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
                "execution_integration": {"checks": {"require_real_e8": True}},
            }
        )
        eng.load_project(FIXTURE_V1, engine_plugin_id="web-canvas-ts")
        py = f'"{sys.executable}"'
        eng.apply_gate_decision(
            PROJECT,
            "G1",
            {
                "option": "confirm",
                "tech_profile": {
                    "runtime_harness": {
                        "build": f"{py} ../verify_e8.py build",
                        "smoke": f"{py} ../verify_e8.py smoke",
                    }
                },
            },
        )
        root = eng.workspace_mgr.main_workspace(PROJECT)
        (root / "verify_e8.py").write_text(
            "import os, subprocess, sys\n"
            "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
            "print(sys.argv[1], head)\n"
            "sys.exit(int(sys.argv[1] == 'smoke' and os.getenv('SE_TEST_FAIL_E8_SMOKE') == '1'))\n",
            encoding="utf-8",
            newline="\n",
        )
        git = eng.workspace_mgr.git_for(PROJECT)
        self.assertTrue(git._run_git(["add", "-A"])[0])
        self.assertTrue(git._run_git(["commit", "-m", "Add verify_e8 script"])[0])

        eng.dispatch_ready_groups(PROJECT)
        auth_id = ch.sent_events[-1]["event"]["payload"]["authorization_id"]
        payload, arts = _build_tech_delivery(auth_id, ch.blob_store)
        ch.push_from_execution(PROJECT, SPEC, "task_package_delivered", payload, attachment={"artifacts": arts})
        eng.sync_execution(PROJECT)

        # 1. Smoke failure -> TECH_REJECTED, cannot activate
        with patch.dict(os.environ, {"SE_TEST_FAIL_E8_SMOKE": "1"}):
            failed = eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(failed["verdict"], "TECH_REJECTED", failed)
        self.assertEqual(failed["failure"]["code"], "E8_BUILD_SMOKE_FAILED")
        with self.assertRaises(OrchestratorError):
            eng.activate_milestone(PROJECT, BOOT)

        # 2. Clean pass -> TECH_ACCEPTED with REAL PASS build+smoke, main still unchanged
        base = eng.get_project_baseline(PROJECT)["git_head"]
        acc = eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(acc["verdict"], "TECH_ACCEPTED", acc)
        self.assertEqual(acc.get("verification_mode"), "mock", acc)
        self.assertEqual(acc["build_smoke"]["result"], "PASS")
        self.assertEqual(acc["build_smoke"]["run_mode"], "REAL")
        self.assertEqual(eng.get_project_baseline(PROJECT)["git_head"], base)

        # 3. Advance main behind receipt's back -> activate MUST fail with BASE_CHANGED
        self.assertTrue(git._run_git(["commit", "--allow-empty", "-m", "Concurrent drift"])[0])
        with self.assertRaises(OrchestratorError) as ctx:
            eng.activate_milestone(PROJECT, BOOT)
        self.assertIn("工程 HEAD 已变化", str(ctx.exception))

        # 4. Re-receive on new base & activate cleanly
        acc2 = eng.receive_e8_package(PROJECT, BOOT)
        self.assertEqual(acc2["verdict"], "TECH_ACCEPTED", acc2)
        act = eng.activate_milestone(PROJECT, BOOT)
        self.assertEqual(act["status"], "MILESTONE_ACTIVE")
        self.assertEqual(eng.get_project_baseline(PROJECT)["git_head"], acc2["candidate_commit"])

    def test_3_l1_art_size_palette_and_file_ref_evidence(self) -> None:
        eng, _ = self._new_engine()
        sess, _ = eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        sess = eng.get_session(PROJECT)
        bundle = eng._get_bundle(sess)
        art_task = sess.tasks["ART-001"]
        workdir = self._tmp / "art_check"
        art_dir = workdir / "game/assets/art/art-001"
        art_dir.mkdir(parents=True, exist_ok=True)
        # Wrong size (32x32 vs declared 128x128) + out-of-palette color #FF00FF
        svg_path = art_dir / "bad.svg"
        svg_path.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><rect fill="#FF00FF"/></svg>\n', encoding="utf-8")
        idx_path = art_dir / "index.yaml"
        idx_path.write_text(
            yaml.safe_dump(
                {
                    "items": [
                        {
                            "asset_id": "ART-001-01",
                            "req_id": "ART-001",
                            "file": "game/assets/art/art-001/bad.svg",
                            "kind": "sprite",
                            "size_px": [128, 128],
                            "source_route": "procedural",
                        },
                        {
                            "asset_id": "ART-001-02",
                            "req_id": "ART-001",
                            "file": "game/assets/art/art-001/missing.svg",
                            "kind": "sprite",
                            "size_px": [128, 128],
                            "source_route": "procedural",
                        },
                    ]
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        manifest = ArtifactManifest(
            task_id="ART-001",
            attempt=1,
            files=[
                ArtifactFile(path="game/assets/art/art-001/index.yaml", sha256=compute_file_sha256(idx_path)),
                ArtifactFile(path="game/assets/art/art-001/bad.svg", sha256=compute_file_sha256(svg_path)),
            ],
        )
        rep = run_level1_checks(sess, bundle, art_task, manifest, workdir, [f.path for f in manifest.files], is_mock_mode=False)
        self.assertFalse(rep.passed)
        by_id = {r.check_id: r for r in rep.check_records}
        self.assertEqual(by_id["ART.SIZE"].result, "FAIL")
        self.assertEqual(by_id["ART.PALETTE"].result, "FAIL")
        self.assertEqual(by_id["FILE.REF.EXISTS"].result, "FAIL")
        for rec in rep.check_records:
            self.assertEqual(validate_evidence_record(rec.model_dump(mode="json")), [])

    def test_4_contract_protection_invariants(self) -> None:
        eng, ch = self._new_engine()
        eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        eng.dispatch_ready_groups(PROJECT)
        auth_id = ch.sent_events[-1]["event"]["payload"]["authorization_id"]

        # Attempt to overwrite contracts/state_events.json inside TECH-001 E8 delivery -> MUST reject!
        rogue_text = '{"tampered": true}\n'
        rogue_sha = __import__("hashlib").sha256(rogue_text.encode("utf-8")).hexdigest()
        rogue_files = {"contracts/state_events.json": rogue_sha}
        rogue_item_sha = stable_json_sha256(rogue_files)
        artifacts = {
            "TECH-001": {
                "artifact_id": "TECH-001",
                "version": 1,
                "sha256": rogue_item_sha,
                "files": [
                    {"path": "contracts/state_events.json", "sha256": rogue_sha, "text": rogue_text},
                ],
            }
        }
        rogue_package = {
            "items": {"TECH-001": {"artifact_version": 1, "sha256": rogue_item_sha, "files": rogue_files}},
            "bindings": [],
            "baseline": "rogue-baseline",
            "manifest_sha256": stable_json_sha256({"group_id": BOOT, "files": rogue_files}),
        }
        payload = {
            "group_id": BOOT,
            "authorization_id": auth_id,
            "candidate_id": "cand-rogue",
            "package_sha256": stable_json_sha256(rogue_package),
            "items": rogue_package["items"],
            "bindings": rogue_package["bindings"],
            "baseline": rogue_package["baseline"],
            "manifest_sha256": rogue_package["manifest_sha256"],
            "status": "DELIVERED",
        }
        rec = eng.receive_e8_package(PROJECT, BOOT, delivery_payload=payload, artifacts=artifacts)
        self.assertEqual(rec["verdict"], "TECH_REJECTED")
        self.assertEqual(rec["failure"]["code"], "WRITE_SCOPE")

    def test_5_http_control_plane_endpoints_and_async_jobs(self) -> None:
        eng, _ = self._new_engine()
        eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})

        with OrchestratorHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "frontend") as srv:
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_port}"

            def req(path: str, body: dict | None = None) -> tuple[int, dict]:
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Content-Type": "application/json"} if data is not None else {}
                try:
                    with urllib.request.urlopen(urllib.request.Request(base + path, data=data, headers=headers), timeout=15) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    with e:
                        return e.code, json.loads(e.read().decode("utf-8"))

            try:
                code, health = req("/api/health")
                self.assertEqual(code, 200)
                self.assertEqual(health["layer"], "orchestrator_control_plane")

                code, hc = req(f"/api/projects/{PROJECT}/handoff-contract")
                self.assertEqual(code, 200)
                self.assertEqual(hc["schema_version"], "orchestrator_execution_handoff/v2")

                code, bl = req(f"/api/projects/{PROJECT}/baseline")
                self.assertEqual(code, 200)
                self.assertTrue(bl["is_clean"])

                code, cc = req(f"/api/projects/{PROJECT}/checks/config")
                self.assertEqual(code, 200)
                self.assertEqual(len(cc["checks"]), 27)

                code, ev = req(f"/api/projects/{PROJECT}/evidence")
                self.assertEqual(code, 200)
                self.assertIn("evidence", ev)

                code, rs = req(f"/api/projects/{PROJECT}/runtime-status")
                self.assertEqual(code, 200)
                self.assertEqual(rs["project_state"], "RUNNING")

                # QA-only settings exist; legacy /api/settings/workers is gone (404)
                code, qa = req("/api/settings/qa-model")
                self.assertEqual(code, 200)
                self.assertEqual(qa["layer"], "orchestrator_qa_only")
                self.assertIn("qa_verifier", qa)
                self.assertEqual(list(qa["roles"].keys()), ["ROLE_QA_INTEG"])
                code_old, _ = req("/api/settings/workers")
                self.assertEqual(code_old, 404)

                # Async control job dispatch
                code, job = req(f"/api/projects/{PROJECT}/control-jobs/dispatch", {})
                self.assertEqual(code, 202)
                jid = job["job_id"]
                deadline = time.monotonic() + 10
                status = job
                while time.monotonic() < deadline and status["status"] in ("PENDING", "QUEUED", "RUNNING"):
                    time.sleep(0.05)
                    _, status = req(f"/api/projects/{PROJECT}/control-jobs/{jid}")
                self.assertEqual(status["status"], "SUCCEEDED", status)
                self.assertEqual(status["result"]["dispatched_groups"], [BOOT])
            finally:
                srv.shutdown()
                t.join(timeout=5)


if __name__ == "__main__":
    unittest.main()

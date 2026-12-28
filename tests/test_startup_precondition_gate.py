from __future__ import annotations

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from orchestrator.engine import OrchestratorEngine
from se_contracts.handoff import compute_canonical_sha256
from se_contracts.schemas import OrchestratorError

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _make_engine(tmp_root: Path, *, force_mock: bool = True, extra_cfg: dict | None = None) -> OrchestratorEngine:
    cfg = {
        "state_root": str(tmp_root / "state"),
        "workspace_root": str(tmp_root / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_verifier": {
            "mode": "mock" if force_mock else "api",
            "model": "" if not force_mock else "mock-qa",
            "provider": "openai",
            "vision": False,
        },
        "dag_architect": {"mode": "off"},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": force_mock},
    }
    if extra_cfg:
        cfg.update(extra_cfg)
    return OrchestratorEngine(cfg, base_dir=REPO_ROOT, force_mock=force_mock)


def _rehash_manifest(handoff_dir: Path) -> None:
    from se_contracts.hashing import compute_file_sha256
    from se_contracts.schemas import ManifestFileEntry

    mpath = handoff_dir / "manifest.json"
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    entries = []
    for item in manifest.get("files", []):
        fp = handoff_dir / item["path"]
        if fp.is_file():
            item["sha256"] = compute_file_sha256(fp)
        entries.append(ManifestFileEntry.model_validate(item))
    manifest["canonical_sha256"] = compute_canonical_sha256(entries)
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class StartupPreconditionGateTests(unittest.TestCase):
    def test_refuses_start_when_awaiting_tech_confirm_or_engine_empty(self) -> None:
        with TemporaryDirectory(prefix="se-prestart-g1-") as tmp:
            eng = _make_engine(Path(tmp), force_mock=True)
            sess, _ = eng.load_project(FIXTURE_V1, engine_plugin_id="html5-web")
            pid = sess.project_id
            self.assertEqual(sess.project_state.value, "AWAITING_TECH_CONFIRM")

            snap = eng.get_session_snapshot(pid)
            self.assertIn("prestart_readiness", snap)
            pr = snap["prestart_readiness"]
            self.assertFalse(pr["ready"])
            self.assertFalse(pr["engine_selected"])
            self.assertTrue(pr["model_configured"])
            self.assertTrue(any("技术栈" in r for r in pr["blocking_reasons"]))

            with self.assertRaises(OrchestratorError) as cm_disp:
                eng.dispatch_ready_groups(pid)
            self.assertEqual(cm_disp.exception.code, "ERR_ENGINE_NOT_SELECTED")

            with self.assertRaises(OrchestratorError) as cm_prep:
                eng.prepare_scenarios(pid)
            self.assertEqual(cm_prep.exception.code, "ERR_ENGINE_NOT_SELECTED")

            # Confirm G1 -> RUNNING, then blank engine_plugin_id explicitly -> still blocked.
            eng.apply_gate_decision(pid, "G1", {"actor": "human_director", "engine_plugin_id": "html5-web"})
            running_sess = eng.get_session(pid)
            running_sess.tech_profile.engine_plugin_id = ""
            eng.store.save_session(running_sess)
            with self.assertRaises(OrchestratorError) as cm_empty:
                eng.dispatch_ready_groups(pid)
            self.assertEqual(cm_empty.exception.code, "ERR_ENGINE_NOT_SELECTED")

    def test_live_model_readiness_passes_in_mock_and_blocks_invalid_live_models(self) -> None:
        with TemporaryDirectory(prefix="se-prestart-model-") as tmp:
            mock_eng = _make_engine(Path(tmp) / "mock", force_mock=True)
            ok, reason = mock_eng._check_live_model_readiness()
            self.assertTrue(ok)
            self.assertEqual(reason, "")

            live_eng = _make_engine(Path(tmp) / "live", force_mock=False)
            sess, _ = live_eng.load_project(FIXTURE_V1, engine_plugin_id="html5-web")
            pid = sess.project_id
            live_eng.apply_gate_decision(pid, "G1", {"actor": "human_director", "engine_plugin_id": "html5-web"})

            # 1) Empty / unconfigured QA model in live mode -> blocked
            with patch.object(live_eng.qa_registry, "get_qa_spec", return_value={"mode": "api", "model": ""}):
                ok, reason = live_eng._check_live_model_readiness()
                self.assertFalse(ok)
                self.assertIn("模型中心", reason)
                snap = live_eng.get_session_snapshot(pid)
                self.assertFalse(snap["prestart_readiness"]["ready"])
                self.assertTrue(snap["prestart_readiness"]["engine_selected"])
                self.assertFalse(snap["prestart_readiness"]["model_configured"])
                with self.assertRaises(OrchestratorError) as cm:
                    live_eng.dispatch_ready_groups(pid)
                self.assertEqual(cm.exception.code, "ERR_MODEL_NOT_CONFIGURED")

            # 2) Mock model name in live mode -> blocked
            with patch.object(live_eng.qa_registry, "get_qa_spec", return_value={"mode": "api", "model": "mock-qa"}):
                ok, _ = live_eng._check_live_model_readiness()
                self.assertFalse(ok)

            # 3) Banned model in live mode -> blocked
            with patch.object(live_eng.qa_registry, "get_qa_spec", return_value={"mode": "api", "model": "qwen3.7-plus"}):
                ok, reason = live_eng._check_live_model_readiness()
                self.assertFalse(ok)
                self.assertIn("禁用", reason)

            # 4) Valid live QA model, arch off -> ready
            with patch.object(live_eng.qa_registry, "get_qa_spec", return_value={"mode": "api", "model": "glm-5.4"}):
                with patch.object(live_eng.arch_registry, "get_arch_spec", return_value={"effective_mode": "off", "model": ""}):
                    ok, reason = live_eng._check_live_model_readiness()
                    self.assertTrue(ok)
                    self.assertEqual(reason, "")
                    snap = live_eng.get_session_snapshot(pid)
                    self.assertTrue(snap["prestart_readiness"]["ready"])
                    self.assertEqual(snap["prestart_readiness"]["blocking_reasons"], [])

            # 5) Valid live QA model, arch enabled in api mode with empty model -> blocked
            with patch.object(live_eng.qa_registry, "get_qa_spec", return_value={"mode": "api", "model": "glm-5.4"}):
                with patch.object(live_eng.arch_registry, "get_arch_spec", return_value={"effective_mode": "api", "model": ""}):
                    ok, _ = live_eng._check_live_model_readiness()
                    self.assertFalse(ok)

    def test_target_dev_hours_extraction_and_snapshot_plumbing(self) -> None:
        # 1) Direct extraction from system_requirements.global_constraints
        b_gc = SimpleNamespace(
            system_requirements=SimpleNamespace(global_constraints={"target_dev_hours": 36}),
            gdd_index=None,
            master_gdd_markdown="",
        )
        self.assertEqual(OrchestratorEngine._extract_target_dev_hours_from_bundle(b_gc), 36.0)

        # 2) Extraction from gdd_index pacing_summary
        b_idx = SimpleNamespace(
            system_requirements=SimpleNamespace(global_constraints={}),
            gdd_index=SimpleNamespace(pacing_summary={"target_dev_hours": 18.5}),
            master_gdd_markdown="",
        )
        self.assertEqual(OrchestratorEngine._extract_target_dev_hours_from_bundle(b_idx), 18.5)

        # 3) Extraction from MASTER_GDD.md markdown
        b_md = SimpleNamespace(
            system_requirements=SimpleNamespace(global_constraints={}),
            gdd_index=None,
            master_gdd_markdown="# Demo\n> **体量档位**：`small` · **规定工期**：`24 小时`\n",
        )
        self.assertEqual(OrchestratorEngine._extract_target_dev_hours_from_bundle(b_md), 24.0)

        # 4) Out-of-range rejected
        b_bad = SimpleNamespace(
            system_requirements=SimpleNamespace(global_constraints={"target_dev_hours": 99999}),
            gdd_index=None,
            master_gdd_markdown="",
        )
        self.assertIsNone(OrchestratorEngine._extract_target_dev_hours_from_bundle(b_bad))

        # 5) End-to-end load_project -> get_session_snapshot & get_execution_overview
        with TemporaryDirectory(prefix="se-prestart-hours-") as tmp:
            root = Path(tmp)
            hdir = root / "handoff"
            shutil.copytree(FIXTURE_V1, hdir)
            gdd_path = hdir / "MASTER_GDD.md"
            gdd_path.write_text(
                "> **规定工期**：`48 小时`\n\n" + gdd_path.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            _rehash_manifest(hdir)

            eng = _make_engine(root, force_mock=True)
            sess, _ = eng.load_project(hdir, engine_plugin_id="html5-web")
            pid = sess.project_id
            snap = eng.get_session_snapshot(pid)
            overview = eng.get_execution_overview(pid)
            rt = eng.get_runtime_status(pid)
            self.assertEqual(snap["target_dev_hours"], 48.0)
            self.assertEqual(overview["target_dev_hours"], 48.0)
            self.assertEqual(rt["target_dev_hours"], 48.0)
            self.assertEqual(overview["prestart_readiness"]["engine_plugin_id"], "html5-web")


if __name__ == "__main__":
    unittest.main()

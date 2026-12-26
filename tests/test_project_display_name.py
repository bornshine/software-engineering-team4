"""Tests for Requirement 2: L2 & L3 project display names aligned with L1 (slugs/paths stay English)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from se_contracts.handoff import load_handoff_bundle, resolve_project_display_name
from se_contracts.schemas import Manifest, SessionState
from orchestrator.engine import OrchestratorEngine
from orchestrator.topology import build_project_topology
from execution_plane.server import StandaloneExecutionRuntime


REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class TestProjectDisplayName(unittest.TestCase):
    def test_resolve_project_display_name_priority_and_legacy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "handoff" / "proj-abc123" / "v1.0.0"
            hdir.mkdir(parents=True, exist_ok=True)
            (hdir / "MASTER_GDD.md").write_text("# 《孤岛微光》核心总策划案（MASTER_GDD）\n", encoding="utf-8")
            (hdir / "manifest.json").write_text(json.dumps({"project_id": "proj-abc123"}), encoding="utf-8")

            # 1. Explicit manifest.project_name wins
            self.assertEqual(
                resolve_project_display_name(
                    "proj-abc123",
                    manifest={"project_id": "proj-abc123", "project_name": "灯塔守夜人"},
                    handoff_dir=hdir,
                    base_dir=root,
                ),
                "灯塔守夜人",
            )

            # 2. Legacy manifest without project_name -> read-only lookup of .deliberation/<pid>/session.json
            delib_dir = root / ".deliberation" / "proj-abc123"
            delib_dir.mkdir(parents=True, exist_ok=True)
            (delib_dir / "session.json").write_text(
                json.dumps({"project_id": "proj-abc123", "project_name": "守夜灯塔"}),
                encoding="utf-8",
            )
            self.assertEqual(
                resolve_project_display_name("proj-abc123", handoff_dir=hdir, base_dir=root),
                "守夜灯塔",
            )

            # 3. Without .deliberation -> falls back to MASTER_GDD heading
            shutil.rmtree(delib_dir)
            self.assertEqual(
                resolve_project_display_name("proj-abc123", handoff_dir=hdir, base_dir=root),
                "孤岛微光",
            )

            # 4. Without any display name -> falls back to English slug
            (hdir / "MASTER_GDD.md").write_text("# 《proj-abc123》核心总策划案\n", encoding="utf-8")
            self.assertEqual(
                resolve_project_display_name("proj-abc123", handoff_dir=hdir, base_dir=root),
                "proj-abc123",
            )

    def test_manifest_accepts_optional_project_name_with_extra_forbid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dst = root / "handoff" / "xiyou-nverguo" / "v1.0.0"
            shutil.copytree(FIXTURE_V1, dst)
            mpath = dst / "manifest.json"
            raw = json.loads(mpath.read_text(encoding="utf-8"))
            raw["project_name"] = "西游·女儿国"
            mpath.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

            bundle = load_handoff_bundle(dst)
            self.assertEqual(bundle.manifest.project_id, "xiyou-nverguo")
            self.assertEqual(bundle.manifest.project_name, "西游·女儿国")

            # extra="forbid" must still reject unknown keys
            raw["unexpected_field"] = 123
            with self.assertRaises(Exception):
                Manifest.model_validate(raw)

    def test_l2_and_l3_propagate_display_name_while_preserving_slug(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "handoff" / "xiyou-nverguo" / "v1.0.0"
            shutil.copytree(FIXTURE_V1, hdir)
            mpath = hdir / "manifest.json"
            raw = json.loads(mpath.read_text(encoding="utf-8"))
            raw["project_name"] = "西游记·女儿国"
            mpath.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

            # L2 OrchestratorEngine
            l2_cfg = {
                "state_root": str(root / ".orchestrator"),
                "workspace_root": str(root / "workspace"),
                "handoff_root": str(root / "handoff"),
                "qa_verifier": {"mode": "mock"},
                "dag_architect": {"mode": "deterministic", "enabled": True},
                "test_mode": {"all_workers_mock": True},
            }
            eng = OrchestratorEngine(l2_cfg, base_dir=root, force_mock=True)
            sess, _ = eng.load_project(hdir)
            self.assertEqual(sess.project_id, "xiyou-nverguo")
            self.assertEqual(sess.project_name, "西游记·女儿国")
            self.assertEqual(eng.list_projects()[0]["project_name"], "西游记·女儿国")
            self.assertEqual(eng.get_execution_overview("xiyou-nverguo")["project_name"], "西游记·女儿国")
            self.assertEqual(eng.get_project_evidence("xiyou-nverguo")["project_name"], "西游记·女儿国")

            topo = build_project_topology(
                sess,
                eng._get_bundle(sess),
                eng.get_execution_overview("xiyou-nverguo"),
                architecture=(eng._get_architecture_display("xiyou-nverguo", sess.spec_version) or {}).get("plan"),
            )
            self.assertEqual(topo["project_name"], "西游记·女儿国")
            self.assertEqual(topo["workflow_dag"]["project_name"], "西游记·女儿国")

            # L3 StandaloneExecutionRuntime
            rt = StandaloneExecutionRuntime(
                {"state_root": str(root / ".execution_plane"), "execution_reconcile_interval_seconds": 0},
                base_dir=root,
                force_mock=True,
            )
            try:
                l3_sess = rt.load_handoff(hdir)
                self.assertEqual(l3_sess.project_id, "xiyou-nverguo")
                self.assertEqual(l3_sess.project_name, "西游记·女儿国")
                self.assertEqual(rt.list_projects(), ["xiyou-nverguo"])
                self.assertEqual(
                    rt.list_project_items(),
                    [{"project_id": "xiyou-nverguo", "project_name": "西游记·女儿国"}],
                )
                self.assertEqual(rt.get_snapshot("xiyou-nverguo")["project_name"], "西游记·女儿国")
                self.assertEqual(rt.get_screen("xiyou-nverguo")["project_name"], "西游记·女儿国")
            finally:
                rt.close()

    @unittest.skipUnless((REPO_ROOT / ".deliberation" / "proj-6cd5b6" / "session.json").is_file(), "local proj-6cd5b6 not present")
    def test_real_legacy_proj_6cd5b6_resolves_l1_name(self) -> None:
        hdir = REPO_ROOT / "handoff" / "proj-6cd5b6" / "v1.0.0"
        name = resolve_project_display_name("proj-6cd5b6", handoff_dir=hdir if hdir.is_dir() else None, base_dir=REPO_ROOT)
        self.assertEqual(name, "灯塔守夜人")


if __name__ == "__main__":
    unittest.main()

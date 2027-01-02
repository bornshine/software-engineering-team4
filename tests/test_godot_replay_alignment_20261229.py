"""Godot replay harness alignment regression tests (2026-12-29).

Covers:
1. ``stage_authoritative_replay_harness`` Godot safe staging:
   - missing target writes managed scenario_replay.gd + rule_runtime.gd;
   - stale managed files are auto-refreshed;
   - already up-to-date managed files cause zero writes and return None;
   - unmanaged user scripts and symlinks are never overwritten (return None).
2. ``e8_receiver`` registers sibling ``rule_runtime.gd`` into both
   ``expected_files`` (tree_files) and ``managed_outputs`` after refreshing
   the authoritative Godot replay harness.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from orchestrator import e8_receiver
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.e8_receiver import receive_e8_package
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.hashing import stable_json_sha256
from se_contracts.scenario_runner import (
    MANAGED_GODOT_REPLAY_HARNESS_MARKER,
    MANAGED_GODOT_REPLAY_HARNESS_REL,
    MANAGED_GODOT_RULE_RUNTIME_MARKER,
    refresh_authoritative_replay_harness,
    stage_authoritative_replay_harness,
)
from se_contracts.schemas import CheckEvidenceRecord, Level2Report, VerifyFinding

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
GODOT_REPLAY_CMD = (
    "godot --headless --no-header --path . "
    "--script res://tools/scenario_replay.gd -- {scenario_file}"
)


def _godot_plugin():
    return importlib.import_module("plugins.engines.godot4-2d.plugin")


def _make_engine(root: Path) -> OrchestratorEngine:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "ws"),
        "qa_verifier": {"mode": "mock", "vision": False, "timeout_sec": 30},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }
    channel = InMemoryExecutionChannel(blob_root=root / "blobs")
    engine = OrchestratorEngine(
        cfg, base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator"
    )
    engine.load_project(FIXTURE)
    engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
    return engine


def _pass_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
    return Level2Report(
        decision="PASS",
        reviewer_model="qa-primary",
        findings=[VerifyFinding(ac_id="SYS-001-AC1", result="PASS", evidence="ok")],
    )


def _pass_build_smoke():
    rec = CheckEvidenceRecord(
        check_id="INTEG.BUILD.SMOKE",
        result="PASS",
        run_mode="REAL",
        evidence={"note": "patched in test"},
    )
    return True, rec, None


def _file_entry(path: str, text: str) -> tuple[dict, dict]:
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {"path": path, "sha256": sha, "text": text}, {path: sha}


def _artifact(task_id: str, entries: list[dict], hashes: dict[str, str], version: int = 1) -> dict:
    return {
        "artifact_id": task_id,
        "version": version,
        "sha256": stable_json_sha256(hashes),
        "files": entries,
    }


class TestGodotStageAuthoritativeReplayHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = _godot_plugin()
        self.expected_harness = self.plugin.REPLAY_TEMPLATE
        self.expected_runtime = self.plugin.RULE_RUNTIME_TEMPLATE

    def test_missing_target_writes_managed_godot_harness_and_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="godot_stage_missing_") as tmp:
            workdir = Path(tmp)
            staged = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertEqual(staged, MANAGED_GODOT_REPLAY_HARNESS_REL)
            target = workdir / MANAGED_GODOT_REPLAY_HARNESS_REL
            runtime = target.with_name("rule_runtime.gd")
            self.assertEqual(target.read_text(encoding="utf-8"), self.expected_harness)
            self.assertEqual(runtime.read_text(encoding="utf-8"), self.expected_runtime)
            self.assertIn(MANAGED_GODOT_REPLAY_HARNESS_MARKER, self.expected_harness[:512])
            self.assertIn(MANAGED_GODOT_RULE_RUNTIME_MARKER, self.expected_runtime[:512])

    def test_managed_stale_harness_and_runtime_are_auto_refreshed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="godot_stage_stale_") as tmp:
            workdir = Path(tmp)
            target = workdir / MANAGED_GODOT_REPLAY_HARNESS_REL
            target.parent.mkdir(parents=True, exist_ok=True)
            runtime = target.with_name("rule_runtime.gd")
            target.write_text(
                f"extends SceneTree\n## {MANAGED_GODOT_REPLAY_HARNESS_MARKER}\n# outdated harness\n",
                encoding="utf-8",
                newline="\n",
            )
            runtime.write_text(
                f"extends RefCounted\n## {MANAGED_GODOT_RULE_RUNTIME_MARKER}\n# outdated runtime\n",
                encoding="utf-8",
                newline="\n",
            )
            staged = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertEqual(staged, MANAGED_GODOT_REPLAY_HARNESS_REL)
            self.assertEqual(target.read_text(encoding="utf-8"), self.expected_harness)
            self.assertEqual(runtime.read_text(encoding="utf-8"), self.expected_runtime)

    def test_managed_stale_runtime_only_is_refreshed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="godot_stage_runtime_only_") as tmp:
            workdir = Path(tmp)
            target = workdir / MANAGED_GODOT_REPLAY_HARNESS_REL
            target.parent.mkdir(parents=True, exist_ok=True)
            runtime = target.with_name("rule_runtime.gd")
            target.write_text(self.expected_harness, encoding="utf-8", newline="\n")
            runtime.write_text(
                f"extends RefCounted\n## {MANAGED_GODOT_RULE_RUNTIME_MARKER}\n# outdated runtime\n",
                encoding="utf-8",
                newline="\n",
            )
            staged = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertEqual(staged, MANAGED_GODOT_REPLAY_HARNESS_REL)
            self.assertEqual(target.read_text(encoding="utf-8"), self.expected_harness)
            self.assertEqual(runtime.read_text(encoding="utf-8"), self.expected_runtime)

    def test_up_to_date_managed_files_zero_writes_and_returns_none(self) -> None:
        with tempfile.TemporaryDirectory(prefix="godot_stage_fresh_") as tmp:
            workdir = Path(tmp)
            self.assertEqual(
                stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD),
                MANAGED_GODOT_REPLAY_HARNESS_REL,
            )
            with patch.object(
                Path,
                "write_text",
                side_effect=AssertionError("已是最新的受管 Godot 回放器不应重复写盘"),
            ):
                staged = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertIsNone(staged)

    def test_unmanaged_user_custom_harness_is_never_overwritten(self) -> None:
        custom = "extends SceneTree\n# user custom replay harness\nfunc _init() -> void:\n\tquit(0)\n"
        with tempfile.TemporaryDirectory(prefix="godot_stage_custom_") as tmp:
            workdir = Path(tmp)
            target = workdir / MANAGED_GODOT_REPLAY_HARNESS_REL
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(custom, encoding="utf-8", newline="\n")
            staged = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertIsNone(staged)
            self.assertEqual(target.read_text(encoding="utf-8"), custom)
            self.assertFalse(target.with_name("rule_runtime.gd").exists())

    def test_symlinks_are_never_overwritten(self) -> None:
        with tempfile.TemporaryDirectory(prefix="godot_stage_symlink_") as tmp:
            base = Path(tmp)
            outside = base / "outside_replay.gd"
            outside_text = "extends SceneTree\n# external file must stay untouched\n"
            outside.write_text(outside_text, encoding="utf-8", newline="\n")
            workdir = base / "work"
            target = workdir / MANAGED_GODOT_REPLAY_HARNESS_REL
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                target.symlink_to(outside)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"当前环境无法创建符号链接: {exc}")
            staged = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertIsNone(staged)
            self.assertEqual(outside.read_text(encoding="utf-8"), outside_text)
            self.assertFalse(target.with_name("rule_runtime.gd").exists())

    def test_symlink_guard_returns_none_without_writing(self) -> None:
        """无符号链接权限的 Windows 环境也验证 is_symlink 守卫（不落盘、返回 None）。"""
        with tempfile.TemporaryDirectory(prefix="godot_stage_symlink_mock_") as tmp:
            workdir = Path(tmp)
            target = workdir / MANAGED_GODOT_REPLAY_HARNESS_REL
            target.parent.mkdir(parents=True, exist_ok=True)
            runtime = target.with_name("rule_runtime.gd")
            runtime_text = (
                f"extends RefCounted\n## {MANAGED_GODOT_RULE_RUNTIME_MARKER}\n# custom runtime\n"
            )
            runtime.write_text(runtime_text, encoding="utf-8", newline="\n")
            original_is_symlink = Path.is_symlink

            def _fake_is_symlink(path_obj: Path) -> bool:
                if path_obj == runtime:
                    return True
                return original_is_symlink(path_obj)

            with patch.object(Path, "is_symlink", _fake_is_symlink):
                staged = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertIsNone(staged)
            self.assertFalse(target.exists())
            self.assertEqual(runtime.read_text(encoding="utf-8"), runtime_text)

            target_text = (
                f"extends SceneTree\n## {MANAGED_GODOT_REPLAY_HARNESS_MARKER}\n# stale harness\n"
            )
            target.write_text(target_text, encoding="utf-8", newline="\n")

            def _fake_target_symlink(path_obj: Path) -> bool:
                if path_obj == target:
                    return True
                return original_is_symlink(path_obj)

            with patch.object(Path, "is_symlink", _fake_target_symlink):
                staged2 = stage_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertIsNone(staged2)
            self.assertEqual(target.read_text(encoding="utf-8"), target_text)
            self.assertEqual(runtime.read_text(encoding="utf-8"), runtime_text)

    def test_refresh_mode_overwrites_godot_harness_and_runtime(self) -> None:
        with tempfile.TemporaryDirectory(prefix="godot_refresh_") as tmp:
            workdir = Path(tmp)
            target = workdir / MANAGED_GODOT_REPLAY_HARNESS_REL
            target.parent.mkdir(parents=True, exist_ok=True)
            runtime = target.with_name("rule_runtime.gd")
            target.write_text("// stale\n", encoding="utf-8", newline="\n")
            runtime.write_text("// stale runtime\n", encoding="utf-8", newline="\n")
            refreshed = refresh_authoritative_replay_harness(workdir, GODOT_REPLAY_CMD)
            self.assertEqual(refreshed, MANAGED_GODOT_REPLAY_HARNESS_REL)
            self.assertEqual(target.read_text(encoding="utf-8"), self.expected_harness)
            self.assertEqual(runtime.read_text(encoding="utf-8"), self.expected_runtime)


class TestE8ReceiverRegistersGodotRuleRuntimeSibling(unittest.TestCase):
    def test_receive_e8_registers_rule_runtime_gd_in_expected_and_managed_outputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e8_godot_sibling_") as tmp:
            root = Path(tmp)
            engine = _make_engine(root)
            session = engine.get_session(PROJECT)
            bundle = engine._get_bundle(session)
            task = session.tasks["SYS-001"]
            sys001_inputs = [
                i.id for i in session.state_events.inputs if i.req_id == "SYS-001"
            ]
            sys001_input = sys001_inputs[0]

            ws = engine.workspace_mgr.main_workspace(PROJECT)
            scenario = {
                "schema_version": "scenario/v1",
                "scenario_id": "SYS-001-S01",
                "req_id": "SYS-001",
                "covers": ["SYS-001-AC1"],
                "initial_state": {"ST_WATER_CURSE_STAGE": 0},
                "steps": [{"frame": 1, "actions": [{"input": sys001_input}]}],
                "expect": {
                    "final_state": {"ST_WATER_CURSE_STAGE": 1},
                    "events_include": ["EVT_DRINK_RIVER_WATER"],
                    "events_exclude": [],
                },
            }
            scen_path = ws / "game" / "tests" / "scenarios" / "sys-001" / "index.yaml"
            scen_path.parent.mkdir(parents=True, exist_ok=True)
            scen_path.write_text(
                yaml.safe_dump(
                    {
                        "schema_version": "scenario_bundle/v1",
                        "req_id": "SYS-001",
                        "revision_note": "",
                        "scenarios": [scenario],
                    },
                    allow_unicode=True,
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            git = engine.workspace_mgr.git_for(PROJECT)
            self.assertTrue(git._run_git(["add", "-A"])[0])
            self.assertTrue(git._run_git(["commit", "-m", "Seed scenario for Godot harness test"])[0])
            session.tech_profile.runtime_harness["scenario_replay"] = GODOT_REPLAY_CMD

            impl = {
                "req_id": "SYS-001",
                "inputs": sys001_inputs,
                "states": ["ST_WATER_CURSE_STAGE"],
                "events": ["EVT_DRINK_RIVER_WATER", "EVT_BREAK_CURSE"],
                "transitions": [
                    {
                        "on_input": sys001_input,
                        "when_state": {"ST_WATER_CURSE_STAGE": {"eq": 0}},
                        "set_state": {"ST_WATER_CURSE_STAGE": 1},
                        "emit_events": ["EVT_DRINK_RIVER_WATER"],
                    }
                ],
            }
            impl_rel = "game/src/systems/sys-001/sys-001_system.json"
            impl_text = json.dumps(impl, ensure_ascii=False, indent=2) + "\n"
            entry, hashes = _file_entry(impl_rel, impl_text)
            artifacts = {"SYS-001": _artifact("SYS-001", [entry], hashes)}
            group_entry = {
                "group_id": "TG-GDD-M01-CORE",
                "group_kind": "production",
                "gdd_ref": "GDD-M01",
                "task_ids": ["SYS-001"],
                "item_policies": {
                    "SYS-001": {"write_scope": list(task.writable_paths), "landing": "none"}
                },
            }
            delivery_payload = {
                "group_id": "TG-GDD-M01-CORE",
                "candidate_id": "cand-e8-godot-sibling",
                "package_sha256": "0" * 64,
            }

            with patch.object(e8_receiver, "run_level2_qa", side_effect=_pass_qa), patch.object(
                WorkspaceManager, "run_build_and_smoke", return_value=_pass_build_smoke()
            ):
                receipt = receive_e8_package(
                    engine.workspace_mgr,
                    session,
                    bundle,
                    group_entry=group_entry,
                    delivery_payload=delivery_payload,
                    artifacts=artifacts,
                    qa_config={"model": "qa-primary"},
                    is_mock_mode=True,
                    require_real_e8=False,
                )

            self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
            plugin = _godot_plugin()
            harness_rel = "game/tools/scenario_replay.gd"
            runtime_rel = "game/tools/rule_runtime.gd"
            self.assertIn(harness_rel, receipt["tree_files"])
            self.assertEqual(
                receipt["tree_files"].get(harness_rel),
                hashlib.sha256(plugin.REPLAY_TEMPLATE.encode("utf-8")).hexdigest(),
            )
            expected_runtime_sha = hashlib.sha256(
                plugin.RULE_RUNTIME_TEMPLATE.encode("utf-8")
            ).hexdigest()
            self.assertEqual(receipt["tree_files"].get(runtime_rel), expected_runtime_sha)
            self.assertEqual(receipt["managed_outputs"].get(runtime_rel), expected_runtime_sha)


if __name__ == "__main__":
    unittest.main()

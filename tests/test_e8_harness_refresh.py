"""Regression tests for E8 authoritative replay-harness refresh (evidence 398).

Covers:
1. ``refresh_authoritative_replay_harness`` overwrites a stale managed harness with
   the current authoritative template (when_state operators / act.mode semantics).
2. A production (non-bootstrap) E8 receive refreshes ``game/tools/scenario_replay.mjs``
   in the candidate workdir *before* L1 replay, so a SYS implementation using
   ``when_state: {"ST_...": {"eq": 0}}`` passes instead of producing emitted_events=[].
3. The refreshed managed harness is part of changed_files / tree_files / managed_outputs
   so L2 QA sees the same workdir state that L1 verified.
4. Bootstrap E8 still injects all managed tools and merges package.json scripts.
"""

from __future__ import annotations

import hashlib
import json
import shutil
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
from se_contracts.scenario_runner import refresh_authoritative_replay_harness
from se_contracts.schemas import (
    CheckEvidenceRecord,
    Level2Report,
    VerifyFinding,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
TEMPLATE = ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"
RULE_RUNTIME_TEMPLATE = ROOT / "se_contracts" / "templates" / "rule_runtime.mjs"
NODE = shutil.which("node.exe") or shutil.which("node") or ""
STALE_HARNESS = (
    "#!/usr/bin/env node\n"
    "// STALE bootstrap(v44) harness: strict rule.mode + when_state literal equality\n"
    "console.log(JSON.stringify({passed:false, scenario_id:'', req_id:'', covers:[], errors:['stale harness']}));\n"
)


def _make_engine(root: Path, *, engine_plugin_id: str | None = None) -> OrchestratorEngine:
    cfg = {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "ws"),
        "qa_verifier": {"mode": "mock", "vision": False, "timeout_sec": 30},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }
    channel = InMemoryExecutionChannel(blob_root=root / "blobs")
    engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=channel, integration_owner="orchestrator")
    engine.load_project(FIXTURE, engine_plugin_id=engine_plugin_id)
    g1_body = {"option": "confirm"}
    if engine_plugin_id:
        g1_body["engine_plugin_id"] = engine_plugin_id
    engine.apply_gate_decision(PROJECT, "G1", g1_body)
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
    raw = text.encode("utf-8")
    sha = hashlib.sha256(raw).hexdigest()
    return {"path": path, "sha256": sha, "text": text}, {path: sha}


def _artifact(task_id: str, entries: list[dict], hashes: dict[str, str], version: int = 1) -> dict:
    return {
        "artifact_id": task_id,
        "version": version,
        "sha256": stable_json_sha256(hashes),
        "files": entries,
    }


class TestRefreshHelper(unittest.TestCase):
    def test_refresh_overwrites_stale_managed_harness_only(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e8_refresh_helper_") as tmp:
            work = Path(tmp)
            harness = work / "game" / "tools" / "scenario_replay.mjs"
            harness.parent.mkdir(parents=True, exist_ok=True)
            harness.write_text(STALE_HARNESS, encoding="utf-8", newline="\n")
            sibling = work / "game" / "tools" / "build_check.mjs"
            sibling.write_text("// keep me\n", encoding="utf-8", newline="\n")

            rel = refresh_authoritative_replay_harness(work)

            self.assertEqual(rel, "game/tools/scenario_replay.mjs")
            refreshed = harness.read_text(encoding="utf-8")
            self.assertEqual(refreshed, TEMPLATE.read_text(encoding="utf-8"))
            runtime_text = (work / "game" / "tools" / "rule_runtime.mjs").read_text(encoding="utf-8")
            self.assertEqual(runtime_text, RULE_RUNTIME_TEMPLATE.read_text(encoding="utf-8"))
            combined = refreshed + "\n" + runtime_text
            self.assertIn("ruleMode !== actMode", combined)
            self.assertIn("whenStateConditionMatches", combined)
            self.assertIn('op === "eq"', combined)
            self.assertEqual(sibling.read_text(encoding="utf-8"), "// keep me\n")


@unittest.skipUnless(NODE, "需要 Node.js 执行权威场景回放模板")
class TestProductionE8HarnessRefresh(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e8_refresh_prod_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.engine = _make_engine(self.root)
        self.session = self.engine.get_session(PROJECT)
        self.bundle = self.engine._get_bundle(self.session)
        self.task = self.session.tasks["SYS-001"]

    def _seed_main_workspace(self) -> None:
        ws = self.engine.workspace_mgr.main_workspace(PROJECT)
        sys001_input = next(
            i.id for i in self.session.state_events.inputs if i.req_id == "SYS-001"
        )
        harness = ws / "game" / "tools" / "scenario_replay.mjs"
        harness.parent.mkdir(parents=True, exist_ok=True)
        harness.write_text(STALE_HARNESS, encoding="utf-8", newline="\n")
        (ws / "game" / "package.json").write_text(
            json.dumps(
                {
                    "name": PROJECT,
                    "version": "1.0.0",
                    "type": "module",
                    "private": True,
                    "scripts": {"replay": "node tools/scenario_replay.mjs"},
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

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
        git = self.engine.workspace_mgr.git_for(PROJECT)
        self.assertTrue(git._run_git(["add", "-A"])[0])
        self.assertTrue(git._run_git(["commit", "-m", "Seed stale harness and scenario"])[0])

    def test_production_e8_refreshes_harness_before_l1_and_when_state_eq_passes(self) -> None:
        self._seed_main_workspace()
        sys001_inputs = [
            i.id for i in self.session.state_events.inputs if i.req_id == "SYS-001"
        ]
        sys001_input = sys001_inputs[0]
        self.session.tech_profile.runtime_harness["scenario_replay"] = (
            "node tools/scenario_replay.mjs {scenario_file}"
        )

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
                "SYS-001": {"write_scope": list(self.task.writable_paths), "landing": "none"}
            },
        }
        delivery_payload = {
            "group_id": "TG-GDD-M01-CORE",
            "candidate_id": "cand-e8-refresh",
            "package_sha256": "0" * 64,
        }

        observed: dict = {}
        real_l1 = e8_receiver.run_level1_checks

        def _spy_l1(session_arg, bundle_arg, task_arg, manifest, workdir, changed, **kwargs):
            wd = Path(workdir)
            observed.setdefault(
                "harness_during_l1",
                (wd / "game" / "tools" / "scenario_replay.mjs").read_text(encoding="utf-8"),
            )
            observed.setdefault(
                "rule_runtime_during_l1",
                (wd / "game" / "tools" / "rule_runtime.mjs").read_text(encoding="utf-8"),
            )
            return real_l1(session_arg, bundle_arg, task_arg, manifest, workdir, changed, **kwargs)

        with patch.object(e8_receiver, "run_level1_checks", side_effect=_spy_l1), patch.object(
            e8_receiver, "run_level2_qa", side_effect=_pass_qa
        ), patch.object(WorkspaceManager, "run_build_and_smoke", return_value=_pass_build_smoke()):
            receipt = receive_e8_package(
                self.engine.workspace_mgr,
                self.session,
                self.bundle,
                group_entry=group_entry,
                delivery_payload=delivery_payload,
                artifacts=artifacts,
                qa_config={"model": "qa-primary"},
                is_mock_mode=True,
                require_real_e8=True,
            )

        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        current_template = TEMPLATE.read_text(encoding="utf-8")
        self.assertEqual(observed.get("harness_during_l1"), current_template)
        runtime_template = RULE_RUNTIME_TEMPLATE.read_text(encoding="utf-8")
        self.assertEqual(observed.get("rule_runtime_during_l1"), runtime_template)
        self.assertIn('from "./rule_runtime.mjs"', observed["harness_during_l1"])
        self.assertIn("ruleMode !== actMode", runtime_template)
        self.assertIn("whenStateConditionMatches", runtime_template)
        self.assertIn('op === "eq"', runtime_template)

        l1 = receipt["l1_reports"]["SYS-001"]
        self.assertTrue(l1["passed"], l1)
        replay = l1["details"]["sys_replay"]
        self.assertEqual(replay["run_mode"], "REAL", replay)
        per = replay["per_scenario_results"][0]
        self.assertTrue(per["passed"], per)
        self.assertEqual(per["outcome"], "PASSED", per)
        # 场景断言了 EVT_DRINK_RIVER_WATER 且 passed=true；旧模板会因 when_state
        # 严格相等跳过规则而产出 emitted_events=[]，导致 L1 失败。
        self.assertIn("EVT_DRINK_RIVER_WATER", replay.get("run_log", ""))

        harness_rel = "game/tools/scenario_replay.mjs"
        self.assertIn(harness_rel, receipt["tree_files"])
        self.assertEqual(
            receipt["tree_files"][harness_rel],
            hashlib.sha256(current_template.encode("utf-8")).hexdigest(),
        )
        self.assertIn(harness_rel, receipt["managed_outputs"])
        self.assertIn(harness_rel, l1["details"]["changed_files"])

        # 接收阶段只改隔离候选树；主工作区在人工批准前保持原样。
        main_harness = (
            self.engine.workspace_mgr.main_workspace(PROJECT) / "game" / "tools" / "scenario_replay.mjs"
        )
        self.assertEqual(main_harness.read_text(encoding="utf-8"), STALE_HARNESS)


class TestBootstrapInjectionNotRegressed(unittest.TestCase):
    def test_bootstrap_e8_still_injects_tools_and_merges_package_scripts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e8_refresh_boot_") as tmp:
            root = Path(tmp)
            engine = _make_engine(root, engine_plugin_id="html5-web")
            session = engine.get_session(PROJECT)
            bundle = engine._get_bundle(session)

            package_text = json.dumps(
                {
                    "name": PROJECT,
                    "version": "1.0.0",
                    "type": "module",
                    "private": True,
                    "scripts": {
                        "build": "node tools/build_check.mjs",
                        "test": "node tools/run_smoke_tests.mjs",
                        "replay": "node tools/scenario_replay.mjs",
                    },
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n"
            files = {
                "game/package.json": package_text,
                "game/index.html": '<!doctype html><html><body><script type="module" src="./src/main.js"></script></body></html>\n',
                "game/styles.css": "body { margin: 0; }\n",
                "game/src/main.js": "export const GAME_BOOT = true;\n" * 40,
                "game/tools/build_check.mjs": "console.log('delivery build');\n",
                "game/tools/run_smoke_tests.mjs": "console.log('delivery test');\n",
                "game/tools/scenario_replay.mjs": "console.log('delivery replay');\n",
            }
            entries = []
            hashes = {}
            for rel, text in files.items():
                entry, h = _file_entry(rel, text)
                entries.append(entry)
                hashes.update(h)
            artifacts = {"TECH-001": _artifact("TECH-001", entries, hashes)}
            group_entry = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "group_kind": "bootstrap",
                "gdd_ref": "",
                "task_ids": ["TECH-001"],
                "item_policies": {"TECH-001": {"write_scope": ["game/"], "landing": "none"}},
            }
            delivery_payload = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "candidate_id": "cand-boot-refresh",
                "package_sha256": "1" * 64,
            }

            captured: dict = {}

            def _capture_qa(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
                captured["changed_files"] = list(kwargs.get("changed_files") or [])
                captured["l1_changed_files"] = list((l1.details or {}).get("changed_files") or [])
                captured["package"] = json.loads(
                    (Path(workdir_arg) / "game" / "package.json").read_text(encoding="utf-8")
                )
                captured["tools"] = sorted(
                    p.name for p in (Path(workdir_arg) / "game" / "tools").iterdir() if p.is_file()
                )
                return Level2Report(
                    decision="PASS",
                    reviewer_model="qa-primary",
                    findings=[VerifyFinding(ac_id="TECH-001-AC1", result="PASS", evidence="ok")],
                )

            with patch.object(e8_receiver, "run_level2_qa", side_effect=_capture_qa), patch.object(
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
            expected_tools = {
                "scenario_replay.mjs",
                "build_check.mjs",
                "run_smoke_tests.mjs",
                "perf_probe.mjs",
                "save_load_check.mjs",
                "render_preview.mjs",
                "serve.mjs",
            }
            self.assertTrue(expected_tools.issubset(set(captured["tools"])), captured["tools"])
            expected_rels = {
                "game/package.json",
                "game/tools/scenario_replay.mjs",
                "game/tools/build_check.mjs",
                "game/tools/run_smoke_tests.mjs",
                "game/tools/perf_probe.mjs",
                "game/tools/save_load_check.mjs",
                "game/tools/render_preview.mjs",
                "game/tools/serve.mjs",
            }
            self.assertTrue(expected_rels.issubset(set(captured["changed_files"])))
            self.assertTrue(expected_rels.issubset(set(captured["l1_changed_files"])))
            scripts = captured["package"]["scripts"]
            self.assertTrue(
                {"build", "test", "replay", "perf", "saveload-check", "preview", "start"}.issubset(
                    set(scripts)
                ),
                scripts,
            )
            self.assertEqual(
                (Path(engine.workspace_mgr.main_workspace(PROJECT)) / "game/tools/scenario_replay.mjs").is_file(),
                False,
            )


if __name__ == "__main__":
    unittest.main()

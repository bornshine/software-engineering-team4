"""E8 冒烟按组作用域回归测试（real-e2e 410 / TG-GDD-M01）。

现场：M01 只产出 SYS-001，但冒烟把 61 个场景全跑，SYS-002..SYS-008 因
``缺少系统实现文件 game/src/systems/sys-00X/sys-00X_system.json`` 全部失败，
E8 返回 TECH_REJECTED / E8_BUILD_SMOKE_FAILED。

覆盖：
1. 冒烟模板读取 ``SE_SMOKE_REQ_IDS`` 后只跑白名单 req 的场景（大小写不敏感），
   未设置时保持跑全部；
2. ``run_build_and_smoke`` 只给 smoke 子进程注入 ``SE_SMOKE_REQ_IDS``，build 不注入，
   未传 ``smoke_req_ids`` 的调用方行为不变；
3. E8 对 TG-GDD-M01 组计算出 ``["SYS-001"]`` 并传给 ``run_build_and_smoke``，
   bootstrap 组使用显式隔离令牌（``["TECH-001"]``，绝不退化为全量冒烟）；
4. E8 把受管 ``game/tools/run_smoke_tests.mjs`` 刷新为当前插件模板并纳入
   expected_files / managed_outputs。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from engine_plugins.registry import EnginePluginRegistry
from orchestrator import e8_receiver
from orchestrator.e8_receiver import _group_smoke_req_ids, receive_e8_package
from se_contracts.integration_workspace import SMOKE_SCOPE_ISOLATION_TOKEN
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.state_store import StateStore
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import (
    CheckEvidenceRecord,
    Level2Report,
    SessionState,
    TaskKind,
    TechProfile,
    VerifyFinding,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
PLUGINS_DIR = ROOT / "plugins" / "engines"
NODE = shutil.which("node.exe") or shutil.which("node") or ""
SMOKE_REL = "game/tools/run_smoke_tests.mjs"


def _plugin_tools() -> dict:
    registry = EnginePluginRegistry(
        base_dir=ROOT,
        plugin_dirs=[PLUGINS_DIR],
        settings_path=Path(tempfile.mkdtemp(prefix="e8_smoke_scope_reg_")) / "plugins.json",
    )
    plugin = registry.resolve("html5-web")
    globals_ = getattr(getattr(type(plugin), "inject_harness", None), "__globals__", {}) or {}
    return plugin, globals_.get("TOOL_FILES") or {}


def _html5_session() -> SessionState:
    return SessionState(
        project_id="smoke-scope-proj",
        spec_version="v1.0.0",
        canonical_sha256="0" * 64,
        scope_tier="micro_2d",
        handoff_dir=str(FIXTURE),
        tech_profile=TechProfile(engine_plugin_id="html5-web"),
    )


def _scenario(scenario_id: str, req_id: str) -> dict:
    return {
        "schema_version": "scenario/v1",
        "scenario_id": scenario_id,
        "req_id": req_id,
        "covers": [f"{req_id}-AC1"],
        "initial_state": {"ST_X": 0},
        "steps": [{"frame": 1, "actions": [{"input": "IN_A"}]}],
        "expect": {
            "final_state": {"ST_X": 1},
            "events_include": ["EVT_X"],
            "events_exclude": [],
        },
    }


def _write_scenario_bundle(game: Path, req_id: str, scenarios: list[dict]) -> None:
    scen_dir = game / "tests" / "scenarios" / req_id.lower()
    scen_dir.mkdir(parents=True, exist_ok=True)
    (scen_dir / "index.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "scenario_bundle/v1",
                "req_id": req_id,
                "revision_note": "",
                "scenarios": scenarios,
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def _write_system_impl(game: Path, req_id: str) -> None:
    slug = req_id.lower()
    sys_dir = game / "src" / "systems" / slug
    sys_dir.mkdir(parents=True, exist_ok=True)
    (sys_dir / f"{slug}_system.json").write_text(
        json.dumps(
            {
                "req_id": req_id,
                "inputs": ["IN_A"],
                "states": ["ST_X"],
                "events": ["EVT_X"],
                "transitions": [
                    {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def _run_smoke(game: Path, env_value: str | None) -> tuple[int, dict, str]:
    env = dict(**__import__("os").environ)
    env.pop("SE_SMOKE_REQ_IDS", None)
    if env_value is not None:
        env["SE_SMOKE_REQ_IDS"] = env_value
    proc = subprocess.run(
        [NODE, "tools/run_smoke_tests.mjs"],
        cwd=str(game),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        env=env,
    )
    stdout = (proc.stdout or "").strip()
    last = stdout.splitlines()[-1] if stdout else ""
    try:
        payload = json.loads(last) if last else {}
    except Exception:
        payload = {}
    return proc.returncode, payload, f"{proc.stdout}\n{proc.stderr}"


@unittest.skipUnless(NODE, "需要 Node.js 执行 html5-web 冒烟模板")
class TestSmokeTemplateScope(unittest.TestCase):
    """模板级：SE_SMOKE_REQ_IDS 只跑本组 req 的场景。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e8_smoke_scope_tpl_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.plugin, self.tools = _plugin_tools()
        self.session = _html5_session()
        self.ws = self.root / "ws"
        self.plugin.inject_harness(self.session, self.ws)
        self.game = self.ws / "game"

    def _seed_incident_fixture(self) -> None:
        """复现 410 现场：M01 只产出 SYS-001，SYS-002 尚未生产。"""
        _write_system_impl(self.game, "SYS-001")
        _write_scenario_bundle(self.game, "SYS-001", [_scenario("SYS-001-S01", "SYS-001")])
        _write_scenario_bundle(self.game, "SYS-002", [_scenario("SYS-002-S01", "SYS-002")])

    def test_scoped_smoke_only_runs_group_req_scenarios(self) -> None:
        self._seed_incident_fixture()

        code, payload, output = _run_smoke(self.game, "SYS-001")
        self.assertEqual(code, 0, output)
        self.assertTrue(payload.get("passed"), payload)
        self.assertEqual(payload.get("scenarios_found"), 2, payload)
        self.assertEqual(payload.get("scenarios_run"), 1, payload)
        self.assertEqual(payload.get("skipped_out_of_scope"), 1, payload)
        self.assertEqual(payload.get("scoped_req_ids"), ["SYS-001"], payload)
        self.assertEqual(
            [r.get("scenario_id") for r in payload.get("scenario_results") or []],
            ["SYS-001-S01"],
            payload,
        )

        # 大小写不敏感
        code, payload, output = _run_smoke(self.game, "sys-001")
        self.assertEqual(code, 0, output)
        self.assertTrue(payload.get("passed"), payload)
        self.assertEqual(payload.get("scenarios_run"), 1, payload)
        self.assertEqual(payload.get("skipped_out_of_scope"), 1, payload)

    def test_unscoped_smoke_still_runs_everything(self) -> None:
        self._seed_incident_fixture()

        code, payload, output = _run_smoke(self.game, None)
        self.assertNotEqual(code, 0, output)
        self.assertFalse(payload.get("passed"), payload)
        self.assertEqual(payload.get("scenarios_run"), 2, payload)
        self.assertEqual(payload.get("skipped_out_of_scope"), 0, payload)
        self.assertNotIn("scoped_req_ids", payload)
        errors = " ".join(payload.get("errors") or [])
        self.assertIn("SYS-002-S01", errors)
        self.assertIn("sys-002_system.json", errors)

    def test_scenario_without_req_id_falls_back_to_directory_name(self) -> None:
        _write_system_impl(self.game, "SYS-001")
        bare = _scenario("SYS-001-S02", "")
        bare.pop("req_id")
        _write_scenario_bundle(self.game, "SYS-001", [bare])
        _write_scenario_bundle(self.game, "SYS-002", [_scenario("SYS-002-S01", "SYS-002")])

        code, payload, output = _run_smoke(self.game, "SYS-001")
        self.assertEqual(code, 0, output)
        self.assertTrue(payload.get("passed"), payload)
        self.assertEqual(payload.get("scenarios_run"), 1, payload)
        self.assertEqual(payload.get("skipped_out_of_scope"), 1, payload)


class TestRunBuildAndSmokeScopeEnv(unittest.TestCase):
    """run_build_and_smoke：只给 smoke 子进程注入 SE_SMOKE_REQ_IDS。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e8_smoke_scope_env_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = StateStore(self.root / "state")
        self.manager = WorkspaceManager(
            self.root / "workspace", self.root / "state", self.store.write_evidence_log
        )
        self.session = SessionState(
            project_id="smoke-scope-env",
            spec_version="v1.0.0",
            canonical_sha256="0" * 64,
            scope_tier="micro_2d",
            handoff_dir=str(FIXTURE),
            tech_profile=TechProfile(engine_plugin_id="html5-web"),
        )
        self.target = self.root / "cand"
        self.target.mkdir(parents=True, exist_ok=True)
        (self.target / "probe_env.py").write_text(
            "import os, pathlib, sys\n"
            "pathlib.Path(sys.argv[1]).write_text(os.environ.get('SE_SMOKE_REQ_IDS', '<unset>'), encoding='utf-8')\n",
            encoding="utf-8",
        )
        py = f'"{sys.executable}"'
        self.session.tech_profile.runtime_harness = {
            "build": f"{py} probe_env.py build_env.txt",
            "unit_test": f"{py} probe_env.py smoke_env.txt",
        }

    def _read(self, name: str) -> str:
        return (self.target / name).read_text(encoding="utf-8")

    def test_smoke_scope_env_only_for_smoke_step(self) -> None:
        ok, rec, _log = self.manager.run_build_and_smoke(
            self.session,
            target_dir=self.target,
            stage="TEST",
            target_id="TG-GDD-M01",
            is_mock_mode=False,
            smoke_req_ids=["SYS-001"],
        )
        self.assertTrue(ok, rec.model_dump(mode="json"))
        self.assertEqual(self._read("build_env.txt"), "<unset>")
        self.assertEqual(self._read("smoke_env.txt"), "SYS-001")
        self.assertEqual(rec.evidence.get("smoke_req_ids"), ["SYS-001"])

    def test_default_callers_are_unaffected(self) -> None:
        ok, rec, _log = self.manager.run_build_and_smoke(
            self.session,
            target_dir=self.target,
            stage="TEST",
            target_id="TG-GDD-M01",
            is_mock_mode=False,
        )
        self.assertTrue(ok, rec.model_dump(mode="json"))
        self.assertEqual(self._read("build_env.txt"), "<unset>")
        self.assertEqual(self._read("smoke_env.txt"), "<unset>")
        self.assertNotIn("smoke_req_ids", rec.evidence)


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
    engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=channel)
    engine.load_project(FIXTURE, engine_plugin_id="html5-web")
    engine.apply_gate_decision(PROJECT, "G1", {"option": "confirm", "engine_plugin_id": "html5-web"})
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


class TestE8GroupSmokeScope(unittest.TestCase):
    """E8：按组计算 smoke req ids 并传给 run_build_and_smoke。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="e8_smoke_scope_e8_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.engine = _make_engine(self.root)
        self.session = self.engine.get_session(PROJECT)
        self.bundle = self.engine._get_bundle(self.session)
        self.task = self.session.tasks["SYS-001"]

    def test_group_smoke_req_ids_from_sys_tasks_only(self) -> None:
        self.assertEqual(
            _group_smoke_req_ids(self.session, {"task_ids": ["ART-001", "AUD-001", "NAR-001", "SYS-001"]}),
            ["SYS-001"],
        )
        self.assertEqual(
            _group_smoke_req_ids(self.session, {"task_ids": ["TECH-001"]}), ["TECH-001"]
        )
        self.assertEqual(
            _group_smoke_req_ids(self.session, {"task_ids": ["ART-001", "NAR-002"]}),
            ["ART-001", "NAR-002"],
        )
        self.assertEqual(
            _group_smoke_req_ids(self.session, {}), [SMOKE_SCOPE_ISOLATION_TOKEN]
        )

    def _seed_main_workspace(self) -> None:
        ws = self.engine.workspace_mgr.main_workspace(PROJECT)
        sys001_input = next(
            i.id for i in self.session.state_events.inputs if i.req_id == "SYS-001"
        )
        harness = ws / "game" / "tools" / "scenario_replay.mjs"
        harness.parent.mkdir(parents=True, exist_ok=True)
        harness.write_text("// stale replay harness\n", encoding="utf-8", newline="\n")
        (ws / "game" / "tools" / "run_smoke_tests.mjs").write_text(
            "// stale smoke harness without SE_SMOKE_REQ_IDS\n", encoding="utf-8", newline="\n"
        )
        (ws / "game" / "package.json").write_text(
            json.dumps(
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
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        scen_path = ws / "game" / "tests" / "scenarios" / "sys-001" / "index.yaml"
        scen_path.parent.mkdir(parents=True, exist_ok=True)
        scen_path.write_text(
            yaml.safe_dump(
                {
                    "schema_version": "scenario_bundle/v1",
                    "req_id": "SYS-001",
                    "revision_note": "",
                    "scenarios": [
                        {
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
                    ],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        git = self.engine.workspace_mgr.git_for(PROJECT)
        self.assertTrue(git._run_git(["add", "-A"])[0])
        self.assertTrue(git._run_git(["commit", "-m", "Seed stale harness and scenario"])[0])

    def _production_delivery(self) -> tuple[dict, dict, dict]:
        sys001_input = next(
            i.id for i in self.session.state_events.inputs if i.req_id == "SYS-001"
        )
        impl = {
            "req_id": "SYS-001",
            "inputs": [sys001_input],
            "states": ["ST_WATER_CURSE_STAGE"],
            "events": ["EVT_DRINK_RIVER_WATER"],
            "transitions": [
                {
                    "on_input": sys001_input,
                    "when_state": {"ST_WATER_CURSE_STAGE": {"eq": 0}},
                    "set_state": {"ST_WATER_CURSE_STAGE": 1},
                    "emit_events": ["EVT_DRINK_RIVER_WATER"],
                }
            ],
        }
        entry, hashes = _file_entry(
            "game/src/systems/sys-001/sys-001_system.json",
            json.dumps(impl, ensure_ascii=False, indent=2) + "\n",
        )
        artifacts = {"SYS-001": _artifact("SYS-001", [entry], hashes)}
        group_entry = {
            "group_id": "TG-GDD-M01-CORE",
            "group_kind": "production",
            "gdd_ref": "GDD-M01",
            # 真实 M01 组还含 ART/AUD/NAR 任务；这里只交付 SYS-001 以满足交付集合校验，
            # 混合组的冒烟作用域计算由 _group_smoke_req_ids 单测覆盖。
            "task_ids": ["SYS-001"],
            "item_policies": {
                "SYS-001": {"write_scope": list(self.task.writable_paths), "landing": "none"}
            },
        }
        delivery_payload = {
            "group_id": "TG-GDD-M01-CORE",
            "candidate_id": "cand-e8-smoke-scope",
            "package_sha256": "0" * 64,
        }
        return group_entry, delivery_payload, artifacts

    def test_production_group_passes_sys001_scope_and_refreshes_smoke_harness(self) -> None:
        self._seed_main_workspace()
        group_entry, delivery_payload, artifacts = self._production_delivery()

        captured: dict = {}

        def _capture(session_arg, **kwargs):
            captured.update(kwargs)
            captured["smoke_harness"] = (Path(kwargs["target_dir"]) / SMOKE_REL).read_text(encoding="utf-8")
            return _pass_build_smoke()

        with patch.object(WorkspaceManager, "run_build_and_smoke", side_effect=_capture), patch.object(
            e8_receiver, "run_level2_qa", side_effect=_pass_qa
        ):
            receipt = receive_e8_package(
                self.engine.workspace_mgr,
                self.session,
                self.bundle,
                group_entry=group_entry,
                delivery_payload=delivery_payload,
                artifacts=artifacts,
                qa_config={"model": "qa-primary"},
                is_mock_mode=True,
                require_real_e8=False,
            )

        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        self.assertEqual(captured.get("smoke_req_ids"), ["SYS-001"])

        _plugin, tools = _plugin_tools()
        expected_template = tools[SMOKE_REL]
        self.assertIn("SE_SMOKE_REQ_IDS", expected_template)
        self.assertEqual(captured["smoke_harness"], expected_template)

        expected_sha = hashlib.sha256(expected_template.encode("utf-8")).hexdigest()
        self.assertIn(SMOKE_REL, receipt["tree_files"])
        self.assertEqual(receipt["tree_files"][SMOKE_REL], expected_sha)
        self.assertIn(SMOKE_REL, receipt["managed_outputs"])
        self.assertIn(SMOKE_REL, receipt["l1_reports"]["SYS-001"]["details"]["changed_files"])

        # 接收阶段只改隔离候选树；主工作区在人工批准前保持旧模板。
        main_smoke = self.engine.workspace_mgr.main_workspace(PROJECT) / SMOKE_REL
        self.assertIn("stale smoke harness", main_smoke.read_text(encoding="utf-8"))

    def test_bootstrap_group_uses_explicit_isolation_scope(self) -> None:
        files_raw = {
            "game/package.json": json.dumps(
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
            )
            + "\n",
            "game/index.html": '<!doctype html><html><body><script type="module" src="./src/main.js"></script></body></html>\n',
            "game/styles.css": "body { margin: 0; }\n",
            "game/src/main.js": "export const GAME_BOOT = true;\n" * 40,
            "game/tools/build_check.mjs": "console.log('delivery build');\n",
            "game/tools/run_smoke_tests.mjs": "console.log('delivery test');\n",
            "game/tools/scenario_replay.mjs": "console.log('delivery replay');\n",
        }
        entries = []
        hashes: dict[str, str] = {}
        for rel, text in files_raw.items():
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
            "candidate_id": "cand-boot-smoke-scope",
            "package_sha256": "1" * 64,
        }

        captured: dict = {}

        def _capture(session_arg, **kwargs):
            captured.update(kwargs)
            captured["smoke_harness"] = (Path(kwargs["target_dir"]) / SMOKE_REL).read_text(encoding="utf-8")
            return _pass_build_smoke()

        with patch.object(WorkspaceManager, "run_build_and_smoke", side_effect=_capture), patch.object(
            e8_receiver, "run_level2_qa", side_effect=_pass_qa
        ):
            receipt = receive_e8_package(
                self.engine.workspace_mgr,
                self.session,
                self.bundle,
                group_entry=group_entry,
                delivery_payload=delivery_payload,
                artifacts=artifacts,
                qa_config={"model": "qa-primary"},
                is_mock_mode=True,
                require_real_e8=False,
            )

        self.assertEqual(receipt["verdict"], "TECH_ACCEPTED", receipt)
        self.assertEqual(captured.get("smoke_req_ids"), ["TECH-001"])
        _plugin, tools = _plugin_tools()
        self.assertEqual(captured["smoke_harness"], tools[SMOKE_REL])


if __name__ == "__main__":
    unittest.main()

"""SUP-11 引擎插件集成回归测试。

覆盖：
- TECH-001 输出契约按引擎插件生成，未知引擎回退并带 engine_contract_fallback 标记；
- engine_plugin_id 透传到 writable_paths / output_contract，插件自定义写域生效；
- html5-web build/smoke 真实执行（语法/引用/资源索引/场景回放）且失败能暴露；
- html5-web perf/save_load 无真实实现时返回 NOT_RUN/unsupported 而非伪造数值；
- 引擎插件脚手架对元数据做转义且不自动设为默认引擎。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

import engine_plugins.registry as registry_mod
from engine_plugins.contracts import EnginePluginManifest, GameEnginePlugin
from engine_plugins.registry import EnginePluginRegistry
from orchestrator.dag_builder import build_task_graph, refresh_task_writable_paths
from se_contracts.context import build_output_contract, pack_task_context
from se_contracts.contracts_builder import (
    build_asset_schemas_contract,
    build_state_events_contract,
    get_task_writable_paths,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import (
    SessionState,
    TaskKind,
    TaskRecord,
    TechProfile,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/handoff/xiyou-nverguo/v1.0.0"
PLUGINS_DIR = ROOT / "plugins" / "engines"
NODE = shutil.which("node.exe") or shutil.which("node") or ""


class _CustomPathsPlugin(GameEnginePlugin):
    """测试用插件：为每个工种返回专属写域，验证插件 hook 真正生效。"""

    def manifest(self) -> EnginePluginManifest:
        return EnginePluginManifest(
            plugin_id="custom-paths",
            name="Custom Paths Engine",
            version="0.1.0",
            engine_family="custom",
            entry_point="plugin.py:_CustomPathsPlugin",
        )

    def build_tech_profile(self, bundle, *, engine_config=None) -> TechProfile:
        return TechProfile(
            engine_plugin_id="custom-paths",
            engine_config=dict(engine_config or {}),
            platform="custom",
            language="custom",
            render="2d",
            data_format="json",
            runtime_harness={
                "build": None,
                "unit_test": None,
                "scenario_replay": None,
                "perf_probe": None,
                "save_load_roundtrip": None,
                "render_preview": None,
            },
        )

    def get_task_writable_paths(self, kind, req_id=None, gdd_ref=None):
        return [f"custom/{kind.value.lower()}/"]


def _make_tech_task() -> TaskRecord:
    return TaskRecord(
        task_id="TECH-001",
        title="技术定型与共享契约骨架",
        kind=TaskKind.TECH,
        dev_stage="DEV_STAGE_1",
        role="ROLE_TECH_LEAD",
        priority="P0",
        writable_paths=["game/"],
    )


def _make_session(bundle, tech_profile: TechProfile, tasks: dict | None = None) -> SessionState:
    se_contract, _ = build_state_events_contract(bundle)
    return SessionState(
        project_id=bundle.manifest.project_id,
        spec_version=bundle.manifest.spec_version,
        canonical_sha256=bundle.manifest.canonical_sha256,
        scope_tier=bundle.manifest.scope_tier,
        handoff_dir=str(FIXTURE),
        tech_profile=tech_profile,
        state_events=se_contract,
        asset_schemas=build_asset_schemas_contract(),
        tasks=tasks or {},
    )


def _run_node(game_dir: Path, *args: str) -> tuple[int, dict, str]:
    proc = subprocess.run(
        [NODE, *args],
        cwd=str(game_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    stdout = (proc.stdout or "").strip()
    last = stdout.splitlines()[-1] if stdout else ""
    try:
        payload = json.loads(last) if last else {}
    except Exception:
        payload = {}
    return proc.returncode, payload, f"{proc.stdout}\n{proc.stderr}"


class EnginePluginIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_handoff_bundle(FIXTURE)
        cls.tmp = tempfile.TemporaryDirectory(prefix="se-plugin-integ-")
        cls.root = Path(cls.tmp.name)
        cls.registry = EnginePluginRegistry(
            base_dir=ROOT,
            plugin_dirs=[PLUGINS_DIR],
            settings_path=cls.root / "_plugins.json",
            auto_discover=True,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. TECH 契约按引擎生成 / 未知引擎回退
    # ------------------------------------------------------------------
    def test_01_tech_output_contract_per_engine_and_fallback_marker(self) -> None:
        tech = _make_tech_task()
        expectations = {
            "web-canvas-ts": "game/src/main.ts",
            "html5-web": "game/index.html",
            "godot4-2d": "game/project.godot",
        }
        for engine_id, expected_file in expectations.items():
            contract = build_output_contract(tech, engine_id)
            self.assertIn(expected_file, contract["required_files"], engine_id)
            self.assertEqual(contract["engine_plugin_id"], engine_id)
            self.assertNotIn("engine_contract_fallback", contract)
        # html5 契约必须包含真实 Node 工具脚本
        html5_contract = build_output_contract(tech, "html5-web")
        self.assertIn("game/src/main.js", html5_contract["required_files"])
        self.assertIn("game/tools/scenario_replay.mjs", html5_contract["required_files"])
        # godot 契约不得残留 TS 文件
        godot_contract = build_output_contract(tech, "godot4-2d")
        self.assertNotIn("game/src/main.ts", godot_contract["required_files"])
        self.assertIn("game/tools/scenario_replay.gd", godot_contract["required_files"])

        # 未知引擎回退 web-canvas-ts 并显式标记
        unknown = build_output_contract(tech, "unknown-engine-x")
        self.assertEqual(unknown["engine_plugin_id"], "web-canvas-ts")
        self.assertTrue(unknown.get("engine_contract_fallback"))
        self.assertIn("game/src/main.ts", unknown["required_files"])

        # 未传引擎同样回退且标记
        empty = build_output_contract(tech)
        self.assertTrue(empty.get("engine_contract_fallback"))

    def test_02_pack_task_context_uses_session_engine_plugin_id(self) -> None:
        tech = _make_tech_task()
        session = _make_session(
            self.bundle,
            TechProfile(engine_plugin_id="html5-web"),
            tasks={"TECH-001": tech},
        )
        ctx = pack_task_context(session, self.bundle, tech)
        self.assertEqual(ctx["output_contract"]["engine_plugin_id"], "html5-web")
        self.assertIn("game/index.html", ctx["output_contract"]["required_files"])
        self.assertEqual(ctx["tech_profile_excerpt"]["engine_plugin_id"], "html5-web")

        godot_session = _make_session(
            self.bundle,
            TechProfile(engine_plugin_id="godot4-2d"),
            tasks={"TECH-001": tech},
        )
        ctx2 = pack_task_context(godot_session, self.bundle, tech)
        self.assertIn("game/project.godot", ctx2["output_contract"]["required_files"])

    # ------------------------------------------------------------------
    # 2. engine_plugin_id 传递到 writable paths / dag_builder
    # ------------------------------------------------------------------
    def test_03_engine_plugin_id_propagates_to_writable_paths_and_dag(self) -> None:
        reg = EnginePluginRegistry(
            base_dir=ROOT,
            plugin_dirs=[],
            settings_path=self.root / "_custom_plugins.json",
            auto_discover=False,
        )
        reg.register(_CustomPathsPlugin(), source="programmatic")
        with mock.patch.object(registry_mod, "_GLOBAL_REGISTRY", reg):
            # 直接调用：插件自定义写域生效
            self.assertEqual(
                get_task_writable_paths(TaskKind.SYS, req_id="SYS-001", engine_plugin_id="custom-paths"),
                ["custom/sys/"],
            )
            # 建图：所有任务都携带插件自定义写域
            graph = build_task_graph(self.bundle, engine_plugin_id="custom-paths")
            by_kind = {}
            for task in graph.tasks:
                by_kind.setdefault(task.kind, task)
            self.assertEqual(by_kind[TaskKind.TECH].writable_paths, ["custom/tech/"])
            self.assertEqual(by_kind[TaskKind.SYS].writable_paths, ["custom/sys/"])
            self.assertEqual(by_kind[TaskKind.INTEG].writable_paths, ["custom/integ/"])
            self.assertEqual(by_kind[TaskKind.QA_FINAL].writable_paths, ["custom/qa_final/"])

            # 刷新写域：切回内置 web-canvas-ts 后恢复标准 game/ 路径
            refreshed = refresh_task_writable_paths(graph.tasks, "web-canvas-ts")
            self.assertIn("TECH-001", refreshed)
            tech_task = next(t for t in graph.tasks if t.task_id == "TECH-001")
            self.assertEqual(tech_task.writable_paths, ["game/"])
            sys_task = next(t for t in graph.tasks if t.kind == TaskKind.SYS)
            self.assertEqual(
                sys_task.writable_paths,
                [f"game/src/systems/{sys_task.req_id.lower()}/", f"game/tests/systems/{sys_task.req_id.lower()}/"],
            )

    # ------------------------------------------------------------------
    # 3. html5-web 真实构建 / 冒烟 / NOT_RUN 语义
    # ------------------------------------------------------------------
    def _html5_plugin(self):
        return self.registry.resolve("html5-web")

    def _prepare_html5_workspace(self, name: str) -> tuple[Path, GameEnginePlugin, SessionState]:
        plugin = self._html5_plugin()
        session = _make_session(self.bundle, TechProfile(engine_plugin_id="html5-web"))
        ws = self.root / name
        if ws.exists():
            shutil.rmtree(ws)
        plugin.inject_harness(session, ws)
        return ws, plugin, session

    @unittest.skipUnless(NODE, "需要本机 Node.js 才能执行 html5-web 冒烟")
    def test_04_html5_build_check_exposes_broken_scripts_and_index(self) -> None:
        ws, _plugin, _session = self._prepare_html5_workspace("html5_build")
        game = ws / "game"

        code, payload, output = _run_node(game, "tools/build_check.mjs")
        self.assertEqual(code, 0, output)
        self.assertTrue(payload.get("passed"), payload)

        # 1) main.js 语法损坏 -> build 必须失败
        main_js = game / "src" / "main.js"
        original_main = main_js.read_text(encoding="utf-8")
        main_js.write_text("export const broken = ;\n", encoding="utf-8")
        code, payload, output = _run_node(game, "tools/build_check.mjs")
        self.assertNotEqual(code, 0, output)
        self.assertFalse(payload.get("passed"), payload)
        self.assertTrue(any("main.js" in e for e in payload.get("errors", [])), payload)
        main_js.write_text(original_main, encoding="utf-8")

        # 2) index.html 引用不存在的脚本 -> build 必须失败
        index_html = game / "index.html"
        original_html = index_html.read_text(encoding="utf-8")
        index_html.write_text(
            original_html.replace("</body>", '<script type="module" src="./src/missing.js"></script>\n</body>'),
            encoding="utf-8",
        )
        code, payload, output = _run_node(game, "tools/build_check.mjs")
        self.assertNotEqual(code, 0, output)
        self.assertTrue(any("missing.js" in e for e in payload.get("errors", [])), payload)
        index_html.write_text(original_html, encoding="utf-8")

        # 3) 资源索引引用缺失资源 -> build 必须失败；补齐后恢复通过
        gen = game / "src" / "generated"
        gen.mkdir(parents=True, exist_ok=True)
        (gen / "narrative_index.json").write_text(json.dumps({"items": []}), encoding="utf-8")
        (gen / "audio_index.json").write_text(json.dumps({"items": []}), encoding="utf-8")
        (gen / "art_index.json").write_text(
            json.dumps({"items": [{"asset_id": "A1", "file": "game/assets/art/sys-001/a1.svg"}]}),
            encoding="utf-8",
        )
        (gen / "modules_registry.json").write_text(
            json.dumps({"modules": [{"gdd_id": "GDD-M01", "module_dir": "game/src/modules/gdd-m01/"}]}),
            encoding="utf-8",
        )
        code, payload, output = _run_node(game, "tools/build_check.mjs")
        self.assertNotEqual(code, 0, output)
        errors_text = " ".join(payload.get("errors", []))
        self.assertIn("a1.svg", errors_text)
        self.assertIn("module_binding.json", errors_text)

        art_file = game / "assets" / "art" / "sys-001" / "a1.svg"
        art_file.parent.mkdir(parents=True, exist_ok=True)
        art_file.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
        mod_dir = game / "src" / "modules" / "gdd-m01"
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "module_binding.json").write_text(json.dumps({"bound_events": []}), encoding="utf-8")
        code, payload, output = _run_node(game, "tools/build_check.mjs")
        self.assertEqual(code, 0, output)
        self.assertTrue(payload.get("passed"), payload)

    @unittest.skipUnless(NODE, "需要本机 Node.js 才能执行 html5-web 冒烟")
    def test_05_html5_smoke_runs_real_scenario_replay_and_fails_on_mismatch(self) -> None:
        ws, _plugin, _session = self._prepare_html5_workspace("html5_smoke")
        game = ws / "game"

        sys_dir = game / "src" / "systems" / "sys-001"
        sys_dir.mkdir(parents=True, exist_ok=True)
        (sys_dir / "sys-001_system.json").write_text(
            json.dumps(
                {
                    "req_id": "SYS-001",
                    "inputs": ["IN_A"],
                    "transitions": [
                        {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                    ],
                }
            ),
            encoding="utf-8",
        )
        scenario_bundle = {
            "schema_version": "scenario_bundle/v1",
            "req_id": "SYS-001",
            "revision_note": None,
            "scenarios": [
                {
                    "schema_version": "scenario/v1",
                    "scenario_id": "SYS-001-S01",
                    "req_id": "SYS-001",
                    "covers": ["SYS-001-AC1"],
                    "initial_state": {"ST_X": 0},
                    "steps": [{"frame": 1, "actions": [{"input": "IN_A"}]}],
                    "expect": {
                        "final_state": {"ST_X": 1},
                        "events_include": ["EVT_X"],
                        "events_exclude": [],
                    },
                }
            ],
        }
        scen_dir = game / "tests" / "scenarios" / "sys-001"
        scen_dir.mkdir(parents=True, exist_ok=True)
        scen_index = scen_dir / "index.yaml"
        scen_index.write_text(yaml.safe_dump(scenario_bundle, allow_unicode=True, sort_keys=False), encoding="utf-8")

        code, payload, output = _run_node(game, "tools/run_smoke_tests.mjs")
        self.assertEqual(code, 0, output)
        self.assertTrue(payload.get("passed"), payload)
        self.assertEqual(payload.get("scenarios_run"), 1, payload)
        self.assertEqual(payload.get("scenario_results", [{}])[0].get("scenario_id"), "SYS-001-S01")

        # 断言期望被破坏 -> 真实回放失败必须冒泡为 smoke 失败
        scenario_bundle["scenarios"][0]["expect"]["final_state"]["ST_X"] = 999
        scen_index.write_text(yaml.safe_dump(scenario_bundle, allow_unicode=True, sort_keys=False), encoding="utf-8")
        code, payload, output = _run_node(game, "tools/run_smoke_tests.mjs")
        self.assertNotEqual(code, 0, output)
        self.assertFalse(payload.get("passed"), payload)
        self.assertTrue(any("SYS-001-S01" in e for e in payload.get("errors", [])), payload)

        # 场景引用的系统实现缺失 -> 同样必须失败
        (sys_dir / "sys-001_system.json").unlink()
        code, payload, output = _run_node(game, "tools/run_smoke_tests.mjs")
        self.assertNotEqual(code, 0, output)
        self.assertFalse(payload.get("passed"), payload)

    @unittest.skipUnless(NODE, "需要本机 Node.js 才能执行 html5-web 冒烟")
    def test_06_html5_perf_and_save_load_report_not_run_without_real_impl(self) -> None:
        ws, _plugin, _session = self._prepare_html5_workspace("html5_nonfunc")
        game = ws / "game"

        code, payload, output = _run_node(game, "tools/perf_probe.mjs", "--fps", "60", "--seconds", "2")
        self.assertEqual(code, 0, output)
        self.assertIs(payload.get("passed"), False, payload)
        self.assertEqual(payload.get("result"), "NOT_RUN", payload)
        self.assertEqual(payload.get("run_mode"), "NONE", payload)
        self.assertTrue(payload.get("unsupported"), payload)
        self.assertNotIn("worst_frame_ms", payload)

        code, payload, output = _run_node(game, "tools/save_load_check.mjs")
        self.assertEqual(code, 0, output)
        self.assertIs(payload.get("passed"), False, payload)
        self.assertEqual(payload.get("result"), "NOT_RUN", payload)
        self.assertEqual(payload.get("run_mode"), "NONE", payload)
        self.assertTrue(payload.get("unsupported"), payload)
        self.assertNotIn("bytes", payload)

        # 提供真实实现钩子后转为 REAL 结果，且失败会真失败
        (game / "src" / "perf_probe.mjs").write_text(
            "export function runPerfProbe() { return { passed: true, worst_frame_ms: 4.2 }; }\n",
            encoding="utf-8",
        )
        code, payload, output = _run_node(game, "tools/perf_probe.mjs", "--fps", "60", "--seconds", "2")
        self.assertEqual(code, 0, output)
        self.assertEqual(payload.get("result"), "PASS", payload)
        self.assertEqual(payload.get("run_mode"), "REAL", payload)
        self.assertEqual(payload.get("worst_frame_ms"), 4.2, payload)

        (game / "src" / "perf_probe.mjs").write_text(
            "export function runPerfProbe() { return { passed: false, worst_frame_ms: 99.9 }; }\n",
            encoding="utf-8",
        )
        code, payload, output = _run_node(game, "tools/perf_probe.mjs", "--fps", "60", "--seconds", "2")
        self.assertNotEqual(code, 0, output)
        self.assertEqual(payload.get("result"), "FAIL", payload)

        (game / "src" / "save_load.mjs").write_text(
            "export function saveState(s) { return JSON.stringify(s); }\n"
            "export function loadState(t) { return JSON.parse(t); }\n",
            encoding="utf-8",
        )
        code, payload, output = _run_node(game, "tools/save_load_check.mjs")
        self.assertEqual(code, 0, output)
        self.assertEqual(payload.get("result"), "PASS", payload)
        self.assertEqual(payload.get("run_mode"), "REAL", payload)

    # ------------------------------------------------------------------
    # 4. 脚手架转义 & 不自动设为默认
    # ------------------------------------------------------------------
    def test_07_scaffold_escapes_metadata_and_does_not_override_default(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-scaffold-") as tmp:
            tmp_root = Path(tmp)
            pdir = tmp_root / "plugins" / "engines"
            pdir.mkdir(parents=True)
            reg = EnginePluginRegistry(
                base_dir=ROOT,
                plugin_dirs=[pdir],
                settings_path=tmp_root / "_plugins.json",
                auto_discover=True,
            )
            self.assertEqual(reg.default_plugin_id, "web-canvas-ts")
            evil_name = 'Evil """\nimport os\n# engine'
            evil_author = 'a"b\'c\\\n# injected'
            evil_family = 'x")\n    def hacked(self):\n        return 1\n#'
            sc = reg.scaffold_plugin(
                "evil-engine",
                name=evil_name,
                author=evil_author,
                engine_family=evil_family,
                default_platform='web"\n',
                default_language="js'",
                default_render="2d\\",
                target_root=pdir,
            )
            self.assertEqual(sc["plugin_id"], "evil-engine")
            # 新插件默认启用但不自动覆盖默认引擎
            self.assertEqual(reg.default_plugin_id, "web-canvas-ts")
            self.assertEqual(reg.get_snapshot(probe_env=False)["selection_mode"], "auto")
            self.assertIsNotNone(reg.get("evil-engine"))
            self.assertEqual(reg.get_snapshot(probe_env=False)["load_errors"], [])

            source = (pdir / "evil-engine" / "plugin.py").read_text(encoding="utf-8")
            compile(source, "evil-engine/plugin.py", "exec")
            self.assertNotIn("\nimport os\n", source)
            self.assertNotIn("\n    def hacked(self):", source)
            plugin = reg.get("evil-engine")
            assert plugin is not None
            meta = plugin.manifest()
            self.assertEqual(meta.name, evil_name.strip())
            self.assertEqual(meta.author, evil_author.strip())
            self.assertEqual(meta.engine_family, evil_family.strip())

            # 显式 make_default=True 才允许设为默认
            reg.scaffold_plugin("evil-two", name="Second", target_root=pdir, make_default=True)
            self.assertEqual(reg.default_plugin_id, "evil-two")
            self.assertEqual(reg.get_snapshot(probe_env=False)["selection_mode"], "explicit")


if __name__ == "__main__":
    unittest.main()

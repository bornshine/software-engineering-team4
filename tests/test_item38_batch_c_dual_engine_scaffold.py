"""Item 38 批次 C：双引擎脚手架对齐与反假绿回归测试。

覆盖：
1. html5-web 冒烟脚本真实发现并执行 tests/systems/ 与 tests/integration/ 下测试，
   失败测试必返非零码，且 SE_SMOKE_REQ_IDS 作用域只跑本组 req（大小写不敏感），
   绝不因未合流的下游/他组测试误杀单组合流；
2. BUILD_CHECK_MJS 将 tests/ 下 .js/.mjs 纳入 node --check（跳过 node_modules）；
3. web-canvas-ts 确定性脚手架 tools/run_tests.mjs 真实执行 replay + systems + integration
   并遵守 SE_SMOKE_REQ_IDS 作用域隔离；
4. Godot 4 perf_probe.gd / save_load_check.gd 模板不含伪造常量，无业务模块时诚实输出
   NOT_RUN/unsupported/NONE；有真实钩子时走 REAL 且失败真失败（本机 Godot 可用时实跑）；
5. 引擎默认兜底模板清理后无 RESIDUE_MARKERS 残留，INDEX_HTML_TEMPLATE 补齐
   real-entry/v1 基础节点，FALLBACK_REPLAY_TEMPLATE 与权威模板同源。
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from execution_plane.godot_release_entry import _godot_executable
from execution_plane.integ_runtime import RESIDUE_MARKERS
from se_contracts import tech_scaffold
from se_contracts.tech_scaffold import build_deterministic_web_tech_scaffold

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""
REPLAY_TEMPLATE = ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"
RULE_RUNTIME_TEMPLATE = ROOT / "se_contracts" / "templates" / "rule_runtime.mjs"
RUN_SMOKE_TEMPLATE = ROOT / "se_contracts" / "templates" / "run_smoke_tests.mjs"
RUN_TESTS_TEMPLATE = ROOT / "se_contracts" / "templates" / "web_canvas_ts_run_tests.mjs"


def _load_plugin_module(rel_path: str, module_name: str):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _html5_module():
    return _load_plugin_module(
        "plugins/engines/html5-web/plugin.py", "_item38c_html5_plugin_module"
    )


def _godot_module():
    return _load_plugin_module(
        "plugins/engines/godot4-2d/plugin.py", "_item38c_godot_plugin_module"
    )


def _godot_bin() -> str:
    try:
        exe, _version = _godot_executable()
        if exe:
            return str(exe)
    except Exception:
        pass
    try:
        module = _godot_module()
        selected = module._select_godot_install(None, module._discover_godot_candidates())
        if selected.get("detected") and selected.get("exe"):
            return str(selected["exe"])
    except Exception:
        pass
    return ""


GODOT = _godot_bin()


def _prepare_html5_game(tmp: Path) -> Path:
    module = _html5_module()
    plugin = module.HTML5WebPlugin()
    ws = tmp / "ws"
    session = NS(project_id="item38-batch-c", tech_profile=None)
    plugin.inject_harness(session, ws)
    return ws / "game"


def _write_test_file(game: Path, rel: str, *, failing: bool = False, node_test: bool = True) -> Path:
    target = game / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if node_test:
        body = (
            'import test from "node:test";\n'
            'import assert from "node:assert/strict";\n'
            f'test("{rel}", () => {{\n'
            f'  assert.equal(1, {2 if failing else 1});\n'
            "});\n"
        )
    else:
        body = (
            'import assert from "node:assert/strict";\n'
            f'assert.equal(1, {2 if failing else 1}, "boom {rel}");\n'
        )
    target.write_text(body, encoding="utf-8", newline="\n")
    return target


def _run_node_json(cwd: Path, args: list[str], *, scope: str | None = None) -> tuple[int, dict, str]:
    env = dict(os.environ)
    env.pop("SE_SMOKE_REQ_IDS", None)
    if scope is not None:
        env["SE_SMOKE_REQ_IDS"] = scope
    proc = subprocess.run(
        [NODE, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        env=env,
    )
    stdout = (proc.stdout or "").strip()
    last = stdout.splitlines()[-1] if stdout else ""
    payload: dict = {}
    try:
        parsed = json.loads(last) if last else {}
        if isinstance(parsed, dict):
            payload = parsed
    except Exception:
        payload = {}
    return proc.returncode, payload, f"{proc.stdout}\n{proc.stderr}"


@unittest.skipUnless(NODE, "需要 Node.js 执行 Node 测试与冒烟脚本")
class Html5SmokeAndBuildCheckTests(unittest.TestCase):
    def test_smoke_runs_real_tests_and_enforces_req_scope(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item38c_html5_smoke_") as tmp:
            game = _prepare_html5_game(Path(tmp))
            passing_sys = _write_test_file(game, "tests/systems/sys-001/a.test.mjs")
            failing_sys = _write_test_file(
                game, "tests/systems/sys-002/b.test.mjs", failing=True
            )
            integration = _write_test_file(
                game, "tests/integration/c.test.mjs", failing=False, node_test=False
            )

            # 全量：发现全部 3 个测试，失败测试必须让冒烟返回非零码并点名文件。
            code, payload, output = _run_node_json(game, ["tools/run_smoke_tests.mjs"])
            self.assertNotEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertEqual(payload.get("tests_found"), 3, payload)
            self.assertEqual(payload.get("tests_run"), 3, payload)
            self.assertEqual(payload.get("tests_failed"), 1, payload)
            self.assertIn("tests/systems/sys-002/b.test.mjs", " ".join(payload.get("errors") or []), payload)
            ran = {item.get("file") for item in payload.get("test_results") or []}
            self.assertEqual(
                ran,
                {
                    "tests/systems/sys-001/a.test.mjs",
                    "tests/systems/sys-002/b.test.mjs",
                    "tests/integration/c.test.mjs",
                },
            )

            # 单组作用域：只跑 sys-001，失败的 sys-002 与集成测试必须跳过，绝不误杀。
            code, payload, output = _run_node_json(
                game, ["tools/run_smoke_tests.mjs"], scope="SYS-001"
            )
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)
            self.assertEqual(payload.get("tests_found"), 3, payload)
            self.assertEqual(payload.get("tests_run"), 1, payload)
            self.assertEqual(payload.get("tests_skipped_out_of_scope"), 2, payload)
            self.assertEqual(payload.get("scoped_req_ids"), ["SYS-001"], payload)
            self.assertEqual(
                [item.get("file") for item in payload.get("test_results") or []],
                ["tests/systems/sys-001/a.test.mjs"],
                payload,
            )

            # 大小写不敏感。
            code, payload, output = _run_node_json(
                game, ["tools/run_smoke_tests.mjs"], scope="sys-001"
            )
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)
            self.assertEqual(payload.get("tests_run"), 1, payload)
            self.assertEqual(payload.get("tests_skipped_out_of_scope"), 2, payload)

            # 修复 sys-002，让集成测试失败：全量仍拦截，作用域仍只跑本组。
            _write_test_file(game, "tests/systems/sys-002/b.test.mjs", failing=False)
            _write_test_file(game, "tests/integration/c.test.mjs", failing=True, node_test=False)
            code, payload, output = _run_node_json(game, ["tools/run_smoke_tests.mjs"])
            self.assertNotEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertIn("tests/integration/c.test.mjs", " ".join(payload.get("errors") or []), payload)

            code, payload, output = _run_node_json(
                game, ["tools/run_smoke_tests.mjs"], scope="SYS-001"
            )
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)
            self.assertEqual(payload.get("tests_run"), 1, payload)

            # 显式包含 INTEG-RUNTIME 的集成测试不受单组作用域跳过。
            _write_test_file(
                game, "tests/integration/INTEG-RUNTIME_smoke.test.mjs", failing=False
            )
            code, payload, output = _run_node_json(
                game, ["tools/run_smoke_tests.mjs"], scope="SYS-001"
            )
            self.assertEqual(code, 0, output)
            ran = {item.get("file") for item in payload.get("test_results") or []}
            self.assertEqual(
                ran,
                {
                    "tests/systems/sys-001/a.test.mjs",
                    "tests/integration/INTEG-RUNTIME_smoke.test.mjs",
                },
                payload,
            )
            self.assertEqual(payload.get("tests_found"), 4, payload)
            self.assertEqual(payload.get("tests_run"), 2, payload)

    def test_build_check_checks_tests_syntax_and_skips_node_modules(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item38c_html5_build_") as tmp:
            game = _prepare_html5_game(Path(tmp))
            broken = game / "tests" / "broken.test.mjs"
            broken.parent.mkdir(parents=True, exist_ok=True)
            broken.write_text("export const broken = ;\n", encoding="utf-8", newline="\n")

            code, payload, output = _run_node_json(game, ["tools/build_check.mjs"])
            self.assertNotEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertIn("tests/broken.test.mjs", " ".join(payload.get("errors") or []), payload)

            broken.write_text("export const fixed = 1;\n", encoding="utf-8", newline="\n")
            code, payload, output = _run_node_json(game, ["tools/build_check.mjs"])
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)

            # node_modules 内的坏语法不得被语法门误扫描。
            vendored = game / "tests" / "node_modules" / "dep" / "bad.test.mjs"
            vendored.parent.mkdir(parents=True, exist_ok=True)
            vendored.write_text("export const bad = ;\n", encoding="utf-8", newline="\n")
            code, payload, output = _run_node_json(game, ["tools/build_check.mjs"])
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)


def _minimal_web_ts_scaffold_inputs():
    session = NS(
        project_id="ship-arena",
        spec_version="v1.0.0",
        tech_profile=NS(engine_plugin_id="web-canvas-ts", runtime_harness={}),
        state_events=NS(
            states=[NS(id="ST_HP", value_type="int", default=3, owner_req="SYS-001")],
            events=[NS(id="EVT_HIT", owner_req="SYS-001")],
            inputs=[NS(id="IN_DODGE", req_id="SYS-001")],
            contract_sha256="a" * 64,
        ),
    )
    bundle = NS(
        manifest=NS(project_id="ship-arena", project_name="Ship Arena", spec_version="v1.0.0"),
        system_requirements=NS(stage_deliverables=[]),
        master_gdd_markdown="# Ship Arena\n\nDodge asteroids.\n",
    )
    ctx = {
        "writable_paths": ["game/"],
        "output_contract": {"engine_plugin_id": "web-canvas-ts", "required_files": []},
        "state_event_contract": {
            "states": [{"id": "ST_HP", "value_type": "int", "default": 3, "owner_req": "SYS-001"}],
            "events": [{"id": "EVT_HIT", "owner_req": "SYS-001"}],
            "inputs": [{"id": "IN_DODGE", "req_id": "SYS-001"}],
        },
    }
    return session, bundle, ctx


def _materialize_web_ts_scaffold(game: Path) -> None:
    session, bundle, ctx = _minimal_web_ts_scaffold_inputs()
    scaffold = build_deterministic_web_tech_scaffold(session, bundle, ctx)
    for entry in scaffold["files"]:
        fp = game / entry["path"]
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(entry["content"], encoding="utf-8", newline="\n")


@unittest.skipUnless(NODE, "需要 Node.js 执行 web-canvas-ts 脚手架测试")
class WebCanvasTsRunTestsScaffoldTests(unittest.TestCase):
    def test_scaffold_run_tests_executes_systems_integration_and_scopes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item38c_web_ts_tests_") as tmp:
            ws = Path(tmp)
            _materialize_web_ts_scaffold(ws)
            game = ws / "game"

            runner = game / "tools" / "run_tests.mjs"
            self.assertTrue(runner.is_file(), "scaffold must ship tools/run_tests.mjs")
            pkg = json.loads((game / "package.json").read_text(encoding="utf-8"))
            self.assertEqual(pkg["scripts"]["test"], "node tools/run_tests.mjs")

            # 基线：至少真实执行 tests/replay.test.mjs。
            code, payload, output = _run_node_json(game, ["tools/run_tests.mjs"])
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)
            self.assertEqual(payload.get("engine"), "web-canvas-ts", payload)
            self.assertGreaterEqual(payload.get("tests_run"), 1, payload)
            self.assertIn(
                "tests/replay.test.mjs",
                {item.get("file") for item in payload.get("test_results") or []},
                payload,
            )

            _write_test_file(game, "tests/systems/sys-001/a.test.mjs", failing=False)
            _write_test_file(game, "tests/systems/sys-002/b.test.mjs", failing=True)
            _write_test_file(
                game, "tests/integration/c.test.mjs", failing=False, node_test=False
            )

            # 全量：发现并真实执行 replay + 2 systems + 1 integration，失败必拦截。
            code, payload, output = _run_node_json(game, ["tools/run_tests.mjs"])
            self.assertNotEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertEqual(payload.get("tests_found"), 4, payload)
            self.assertEqual(payload.get("tests_run"), 4, payload)
            self.assertEqual(payload.get("tests_failed"), 1, payload)
            self.assertIn("tests/systems/sys-002/b.test.mjs", " ".join(payload.get("errors") or []), payload)

            # 单组作用域：只跑 sys-001 + replay，跳过 sys-002 与 integration。
            code, payload, output = _run_node_json(
                game, ["tools/run_tests.mjs"], scope="SYS-001"
            )
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)
            self.assertEqual(payload.get("tests_found"), 4, payload)
            self.assertEqual(payload.get("tests_run"), 2, payload)
            self.assertEqual(payload.get("tests_skipped_out_of_scope"), 2, payload)
            self.assertEqual(payload.get("scoped_req_ids"), ["SYS-001"], payload)
            self.assertEqual(
                {item.get("file") for item in payload.get("test_results") or []},
                {"tests/replay.test.mjs", "tests/systems/sys-001/a.test.mjs"},
                payload,
            )

            # 大小写不敏感。
            code, payload, output = _run_node_json(
                game, ["tools/run_tests.mjs"], scope="sys-001"
            )
            self.assertEqual(code, 0, output)
            self.assertEqual(payload.get("tests_run"), 2, payload)

            # 集成测试失败：作用域隔离仍保护单组，全量必须拦截并点名文件。
            _write_test_file(game, "tests/systems/sys-002/b.test.mjs", failing=False)
            _write_test_file(
                game, "tests/integration/c.test.mjs", failing=True, node_test=False
            )
            code, payload, output = _run_node_json(game, ["tools/run_tests.mjs"])
            self.assertNotEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertIn("tests/integration/c.test.mjs", " ".join(payload.get("errors") or []), payload)

            code, payload, output = _run_node_json(
                game, ["tools/run_tests.mjs"], scope="SYS-001"
            )
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)


class GodotAntiFalseGreenTemplateTests(unittest.TestCase):
    def test_templates_delete_fake_constants_and_declare_not_run_contract(self) -> None:
        module = _godot_module()
        perf = module.PERF_PROBE_TEMPLATE
        save = module.SAVE_LOAD_TEMPLATE
        for name, text in (("perf_probe.gd", perf), ("save_load_check.gd", save)):
            self.assertNotIn("0.25 + float", text, name)
            self.assertNotIn('"stage": 2', text, name)
            self.assertNotIn('"passed": true', text, name)
            self.assertIn('"result": "NOT_RUN"', text, name)
            self.assertIn('"run_mode": "NONE"', text, name)
            self.assertIn('"unsupported": true', text, name)
            self.assertIn("quit(0)", text, name)
        self.assertIn("res://src/perf_probe.gd", perf)
        self.assertIn("run_perf_probe", perf)
        self.assertIn("res://src/save_load.gd", save)
        self.assertIn("save_state", save)
        self.assertIn("load_state", save)

    def test_main_gd_template_cleans_shell_comment_and_keeps_bootstrap_contract(self) -> None:
        module = _godot_module()
        main_gd = module.MAIN_GD_TEMPLATE
        self.assertNotIn("Minimal playable shell", main_gd)
        self.assertIn("se_state", main_gd)
        self.assertIn("func se_drive(action: String) -> void", main_gd)
        self.assertIn("rule_runtime.gd", main_gd)
        self.assertIn("严禁直写 se_state", main_gd)
        self.assertIn("transitions", main_gd)

    @unittest.skipUnless(GODOT, "本机未检测到 Godot 4 CLI")
    def test_real_godot_headless_perf_and_save_load_honest_contract(self) -> None:
        module = _godot_module()
        plugin = module.Godot4Plugin()
        with tempfile.TemporaryDirectory(prefix="item38c_godot_headless_") as tmp:
            ws = Path(tmp)
            session = NS(project_id="item38-batch-c-godot", tech_profile=None)
            plugin.inject_harness(session, ws)
            game = ws / "game"

            # 1) 无真实业务模块：诚实 NOT_RUN / NONE / unsupported / passed=false，正常退出。
            code, payload, output = self._run_godot(
                game, "res://tools/perf_probe.gd", ["--fps", "60", "--seconds", "2"]
            )
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertEqual(payload.get("result"), "NOT_RUN", payload)
            self.assertEqual(payload.get("run_mode"), "NONE", payload)
            self.assertIs(payload.get("unsupported"), True, payload)
            self.assertNotIn("worst_frame_ms", payload)

            code, payload, output = self._run_godot(game, "res://tools/save_load_check.gd")
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertEqual(payload.get("result"), "NOT_RUN", payload)
            self.assertEqual(payload.get("run_mode"), "NONE", payload)
            self.assertIs(payload.get("unsupported"), True, payload)

            # 2) 提供真实性能钩子：REAL 实测结果并透传真实数值；失败钩子真失败。
            perf_hook = game / "src" / "perf_probe.gd"
            perf_hook.write_text(
                "extends RefCounted\n\n"
                "func run_perf_probe(_fps: float, _seconds: float) -> Dictionary:\n"
                "\treturn {\"passed\": true, \"worst_frame_ms\": 4.2}\n",
                encoding="utf-8",
                newline="\n",
            )
            code, payload, output = self._run_godot(
                game, "res://tools/perf_probe.gd", ["--fps", "60", "--seconds", "2"]
            )
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)
            self.assertEqual(payload.get("result"), "PASS", payload)
            self.assertEqual(payload.get("run_mode"), "REAL", payload)
            self.assertAlmostEqual(float(payload.get("worst_frame_ms")), 4.2, places=3)

            perf_hook.write_text(
                "extends RefCounted\n\n"
                "func run_perf_probe(_fps: float, _seconds: float) -> Dictionary:\n"
                "\treturn {\"passed\": false, \"worst_frame_ms\": 99.9}\n",
                encoding="utf-8",
                newline="\n",
            )
            code, payload, output = self._run_godot(
                game, "res://tools/perf_probe.gd", ["--fps", "60", "--seconds", "2"]
            )
            self.assertNotEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertEqual(payload.get("result"), "FAIL", payload)
            self.assertEqual(payload.get("run_mode"), "REAL", payload)

            # 3) 提供真实存读档钩子：往返一致 PASS/REAL；损坏往返必须 FAIL/REAL 非零退出。
            save_hook = game / "src" / "save_load.gd"
            save_hook.write_text(
                "extends RefCounted\n\n"
                "func save_state(state: Dictionary) -> String:\n"
                "\treturn JSON.stringify(state)\n\n"
                "func load_state(serialized: String) -> Variant:\n"
                "\treturn JSON.parse_string(serialized)\n",
                encoding="utf-8",
                newline="\n",
            )
            code, payload, output = self._run_godot(game, "res://tools/save_load_check.gd")
            self.assertEqual(code, 0, output)
            self.assertIs(payload.get("passed"), True, payload)
            self.assertEqual(payload.get("result"), "PASS", payload)
            self.assertEqual(payload.get("run_mode"), "REAL", payload)

            save_hook.write_text(
                "extends RefCounted\n\n"
                "func save_state(state: Dictionary) -> Dictionary:\n"
                "\tvar broken := state.duplicate(true)\n"
                "\tbroken[\"state\"] = {\"broken\": true}\n"
                "\treturn broken\n\n"
                "func load_state(data: Variant) -> Variant:\n"
                "\treturn data\n",
                encoding="utf-8",
                newline="\n",
            )
            code, payload, output = self._run_godot(game, "res://tools/save_load_check.gd")
            self.assertNotEqual(code, 0, output)
            self.assertIs(payload.get("passed"), False, payload)
            self.assertEqual(payload.get("result"), "FAIL", payload)
            self.assertEqual(payload.get("run_mode"), "REAL", payload)

    def _run_godot(self, game_dir: Path, script_res: str, extra: list[str] | None = None):
        args = [
            GODOT,
            "--headless",
            "--no-header",
            "--path",
            str(game_dir),
            "--script",
            script_res,
        ]
        if extra:
            args.extend(["--", *extra])
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        payload: dict = {}
        for line in reversed((proc.stdout or "").splitlines()):
            text = line.strip()
            if not (text.startswith("{") and text.endswith("}")):
                continue
            try:
                parsed = json.loads(text)
            except Exception:
                continue
            if isinstance(parsed, dict):
                payload = parsed
                break
        return proc.returncode, payload, f"{proc.stdout}\n{proc.stderr}"


class TemplateCleanlinessAndSourceOfTruthTests(unittest.TestCase):
    def test_html5_templates_clean_words_real_entry_nodes_and_shared_replay(self) -> None:
        module = _html5_module()
        main_js = module.MAIN_JS_TEMPLATE
        self.assertNotIn("保持可运行壳子", main_js)
        self.assertNotIn('phase: "shell"', main_js)
        self.assertNotIn("编辑 src/main.js 开始实现玩法", main_js)

        index_html = module.INDEX_HTML_TEMPLATE
        self.assertIn('data-testid="game-start"', index_html)
        self.assertIn('data-testid="game-state"', index_html)
        self.assertIn('data-game-state="playing"', index_html)
        self.assertIn("./src/main.js", index_html)
        self.assertIn("./styles/theme_tokens.css", index_html)
        self.assertIn("var(--se-page-bg", module.STYLES_CSS)
        self.assertNotIn("#10151c", module.STYLES_CSS)
        self.assertTrue(tech_scaffold.LEGACY_STYLES_CSS_TEMPLATE_SHA256)
        self.assertTrue(tech_scaffold.LEGACY_HTML5_MEDIA_RUNTIME_TEMPLATE_SHA256)

        authoritative = REPLAY_TEMPLATE.read_text(encoding="utf-8")
        self.assertEqual(module.FALLBACK_REPLAY_TEMPLATE, authoritative)
        self.assertEqual(module.RUN_SMOKE_TESTS_MJS, RUN_SMOKE_TEMPLATE.read_text(encoding="utf-8"))
        self.assertEqual(
            tech_scaffold._render_html5_smoke_mjs(),
            module.RUN_SMOKE_TESTS_MJS,
            "tech_scaffold 与 html5-web 插件必须同源输出完整冒烟脚本",
        )
        self.assertEqual(tech_scaffold._render_scenario_replay_mjs(), authoritative)

    def test_all_engine_templates_have_no_residue_markers(self) -> None:
        html5 = _html5_module()
        godot = _godot_module()
        templates: dict[str, str] = {}
        for name in (
            "FALLBACK_REPLAY_TEMPLATE",
            "INDEX_HTML_TEMPLATE",
            "STYLES_CSS",
            "MAIN_JS_TEMPLATE",
            "BUILD_CHECK_MJS",
            "RUN_SMOKE_TESTS_MJS",
            "PERF_PROBE_MJS",
            "SAVE_LOAD_CHECK_MJS",
            "RENDER_PREVIEW_MJS",
            "SERVE_MJS",
        ):
            value = getattr(html5, name)
            self.assertIsInstance(value, str, name)
            templates[f"html5-web.{name}"] = value
        for name in (
            "RULE_RUNTIME_TEMPLATE",
            "REPLAY_TEMPLATE",
            "UNIT_TEST_TEMPLATE",
            "PERF_PROBE_TEMPLATE",
            "SAVE_LOAD_TEMPLATE",
            "RENDER_PREVIEW_TEMPLATE",
            "MAIN_GD_TEMPLATE",
            "MAIN_TSCN_TEMPLATE",
            "PROJECT_GODOT_TEMPLATE",
            "ICON_SVG",
        ):
            value = getattr(godot, name)
            self.assertIsInstance(value, str, name)
            templates[f"godot4-2d.{name}"] = value

        session, bundle, ctx = _minimal_web_ts_scaffold_inputs()
        scaffold_files = build_deterministic_web_tech_scaffold(session, bundle, ctx)["files"]
        self.assertIn("game/styles/theme_tokens.css", {entry["path"] for entry in scaffold_files})
        for entry in scaffold_files:
            templates[f"web-canvas-ts.scaffold:{entry['path']}"] = entry["content"]

        for label, content in templates.items():
            lowered = content.lower()
            for marker in RESIDUE_MARKERS:
                self.assertNotIn(
                    marker.lower(),
                    lowered,
                    f"RESIDUE 残留字样 {marker!r} 出现在 {label}",
                )
        self.assertEqual(
            RUN_TESTS_TEMPLATE.read_text(encoding="utf-8"),
            tech_scaffold._render_web_canvas_ts_run_tests_mjs(),
        )


if __name__ == "__main__":
    unittest.main()

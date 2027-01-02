"""Item 44 Track A regression tests: entry initial state SSOT, scaffold/replay/build,
reference collection, media guidance, .mjs MIME and multi-step browser cases."""

from __future__ import annotations

import json
import importlib.util
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch
from urllib.request import urlopen

from engine_plugins.builtin.web_canvas_ts.plugin import WebCanvasTsPlugin
from execution_plane.html_release_entry import _GameHandler
from execution_plane import integ_runtime as l3_integ
from execution_plane.release_contract import (
    MAX_BROWSER_CASE_STEPS,
    MAX_BROWSER_STEP_REPEAT,
    BrowserCase,
    BrowserStep,
)
from execution_plane.total_merger import derive_auto_release_contract
from se_contracts import integ_runtime_contract as l2_integ
from se_contracts.entry_contract import (
    ENTRY_INITIAL_STATE,
    check_html_entry_contract,
    default_html_cases,
    derive_entry_initial_state,
    derive_html_entry_cases,
    map_phase_token_to_entry_state,
)
from se_contracts import tech_scaffold
from se_contracts.tech_scaffold import build_deterministic_web_tech_scaffold

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""


def _scaffold_inputs(engine_id: str, states: list[dict] | None = None):
    states = states if states is not None else [
        {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|WON|LOST)"},
        {"id": "ST_SCORE", "value_type": "int"},
    ]
    session = NS(
        project_id="item44-trackA",
        spec_version="v1.0.0",
        project_name="Track A Game",
        state_events=NS(
            states=[NS(**item) for item in states],
            events=[NS(id="EVT_GAME_WON", owner_req="SYS-001")],
            inputs=[NS(id="IN_START", req_id="SYS-001")],
            contract_sha256="a" * 64,
        ),
    )
    bundle = NS(
        manifest=NS(project_name="Track A Game", project_id="item44-trackA"),
        system_requirements=NS(stage_deliverables=[]),
        master_gdd_markdown="# Track A Game\n",
    )
    ctx = {
        "writable_paths": ["game/"],
        "output_contract": {"engine_plugin_id": engine_id, "required_files": []},
        "state_event_contract": {
            "states": states,
            "events": [{"id": "EVT_GAME_WON", "owner_req": "SYS-001"}],
            "inputs": [{"id": "IN_START", "req_id": "SYS-001"}],
        },
        "spec_version": "v1.0.0",
    }
    return session, bundle, ctx


def _materialize(ws: Path, engine_id: str, states: list[dict] | None = None) -> dict[str, str]:
    session, bundle, ctx = _scaffold_inputs(engine_id, states)
    scaffold = build_deterministic_web_tech_scaffold(session, bundle, ctx)
    files = {entry["path"]: entry["content"] for entry in scaffold["files"]}
    for rel, content in files.items():
        fp = ws / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8", newline="\n")
    return files


def _run_node(cwd: Path, *args: str, timeout: int = 40):
    return subprocess.run(
        [NODE, *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


class EntryInitialStateDerivationTests(unittest.TestCase):
    def test_three_source_derivations_and_mapping(self):
        # 1) handoff state_events phase enum READY -> ready
        self.assertEqual(
            derive_entry_initial_state(
                state_events={"states": [
                    {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|WON|LOST)"}]},
            ),
            "ready",
        )
        # 2) SYS declaration initial_state PLAYING overrides state_events enum READY
        self.assertEqual(
            derive_entry_initial_state(
                state_events={"states": [
                    {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|WON|LOST)"}]},
                system_declarations=[
                    {"initial_state": {"ST_GAME_PHASE": "PLAYING", "ST_SCORE": 0}}],
            ),
            "playing",
        )
        # 3) no declaration -> default playing
        self.assertEqual(derive_entry_initial_state(), ENTRY_INITIAL_STATE)
        self.assertEqual(derive_entry_initial_state(state_events={"states": []}), "playing")
        # token mapping
        self.assertEqual(map_phase_token_to_entry_state("READY"), "ready")
        self.assertEqual(map_phase_token_to_entry_state("PLAYING"), "playing")
        self.assertEqual(map_phase_token_to_entry_state("LOST_BURST"), "lost")
        self.assertEqual(map_phase_token_to_entry_state("WON"), "won")
        self.assertIsNone(map_phase_token_to_entry_state("NONE"))

    def test_prompt_and_default_cases_follow_derived_initial_state(self):
        from se_contracts.entry_contract import html_entry_contract_prompt

        prompt = html_entry_contract_prompt("ready")
        self.assertIn('data-game-state="ready"', prompt)
        self.assertIn("以 *_system.json 声明 initial_state 为准", prompt)
        cases = default_html_cases("ready", terminal_state="won")
        self.assertEqual(cases[0]["steps"][0]["before"], "ready")
        model = BrowserCase.model_validate(cases[0])
        self.assertEqual(model.steps[-1].after, "won")
        errs = check_html_entry_contract(
            {
                "game/index.html": (
                    '<button data-testid="game-start" type="button">开始</button>'
                    '<output data-testid="game-state" data-game-state="ready"></output>'
                    '<script type="module" src="./src/main.js"></script>'
                ),
                "game/src/main.js": (
                    "const s = document.querySelector('[data-testid=\"game-state\"]');"
                    "document.querySelector('[data-testid=\"game-start\"]')"
                    ".addEventListener('click', () => { s.dataset.gameState = 'won'; });"
                ),
                "contracts/state_events.json": json.dumps({
                    "states": [{
                        "id": "ST_GAME_PHASE",
                        "value_type": "enum(READY|PLAYING|WON|LOST)",
                    }]
                }),
            },
            strict_exact_state=True,
        )
        self.assertEqual(errs, [])


@unittest.skipUnless(NODE, "requires Node.js for scaffold/replay/build tests")
class ScaffoldReplayAndBuildTests(unittest.TestCase):
    def test_scaffold_derives_ready_from_state_events_enum(self):
        with tempfile.TemporaryDirectory(prefix="item44_a_scaf_") as tmp:
            ws = Path(tmp)
            files = _materialize(ws, "web-canvas-ts")
            self.assertIn('data-game-state="ready"', files["game/index.html"])
            self.assertIn("entryState: \"ready\"", files["game/src/main.js"])
            self.assertIn('const SCAFFOLD_INITIAL_STATE = "ready";',
                          files["game/tests/replay.test.mjs"])
            registry = files["game/src/contracts/contract_registry.js"]
            self.assertIn('"ST_GAME_PHASE": "READY"', registry)
            self.assertIn("entry_initial_state", registry)
            self.assertIn("default: ready", files["game/data/save_schema.yaml"])
            proc = _run_node(ws / "game", "--test", "tests/replay.test.mjs")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_scaffold_without_phase_state_defaults_to_playing(self):
        with tempfile.TemporaryDirectory(prefix="item44_a_scaf_") as tmp:
            ws = Path(tmp)
            files = _materialize(ws, "web-canvas-ts", [
                {"id": "ST_HP", "value_type": "int", "default": 3},
            ])
            self.assertIn('data-game-state="playing"', files["game/index.html"])
            self.assertIn("entryState: \"playing\"", files["game/src/main.js"])
            self.assertIn('const SCAFFOLD_INITIAL_STATE = "playing";',
                          files["game/tests/replay.test.mjs"])

    def test_replay_test_three_main_shapes(self):
        # (a) thin entry + ready scaffold -> pass
        with tempfile.TemporaryDirectory(prefix="item44_a_replay_") as tmp:
            ws = Path(tmp)
            _materialize(ws, "web-canvas-ts")
            main_js = ws / "game" / "src" / "main.js"
            main_js.write_text(
                "// thin DOM entry with no contract exports\nexport const booted = true;\n",
                encoding="utf-8", newline="\n")
            proc = _run_node(ws / "game", "--test", "tests/replay.test.mjs")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        # (b) no SYS declaration -> scaffold playing passes
        with tempfile.TemporaryDirectory(prefix="item44_a_replay_") as tmp:
            ws = Path(tmp)
            _materialize(ws, "web-canvas-ts", [{"id": "ST_HP", "value_type": "int"}])
            proc = _run_node(ws / "game", "--test", "tests/replay.test.mjs")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        # (c) SYS declaration initial_state READY overrides scaffold playing:
        #     host returning stale "playing" must FAIL with locatable assertion text,
        #     host returning "ready" must PASS.
        with tempfile.TemporaryDirectory(prefix="item44_a_replay_") as tmp:
            ws = Path(tmp)
            _materialize(ws, "web-canvas-ts", [{"id": "ST_HP", "value_type": "int"}])
            sys_path = ws / "game" / "src" / "systems" / "sys-001" / "sys-001_system.json"
            sys_path.parent.mkdir(parents=True, exist_ok=True)
            sys_path.write_text(json.dumps({
                "initial_state": {"ST_GAME_PHASE": "READY"}, "transitions": []}),
                encoding="utf-8")
            main_js = ws / "game" / "src" / "main.js"
            stale_host = (
                "export function mountHost() { return {}; }\n"
                "export function createGameHost() {\n"
                "  return { store: { state: { entryState: \"playing\" },\n"
                "    stepFrame() { return { tick: 1 }; } } };\n"
                "}\n"
            )
            main_js.write_text(stale_host, encoding="utf-8", newline="\n")
            proc = _run_node(ws / "game", "--test", "tests/replay.test.mjs")
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            combined = proc.stdout + proc.stderr
            self.assertIn("入口初始 entryState 不符", combined)
            self.assertIn("ready", combined)
            self.assertIn("playing", combined)

            ready_host = stale_host.replace('entryState: "playing"', 'entryState: "ready"')
            main_js.write_text(ready_host, encoding="utf-8", newline="\n")
            proc2 = _run_node(ws / "game", "--test", "tests/replay.test.mjs")
            self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)

    def test_build_mjs_never_overwrites_taken_over_main_js_even_with_header(self):
        with tempfile.TemporaryDirectory(prefix="item44_a_build_") as tmp:
            ws = Path(tmp)
            _materialize(ws, "web-canvas-ts")
            game = ws / "game"
            main_js = game / "src" / "main.js"
            rewritten = (
                "// Generated from src/main.ts by tools/build.mjs\n"
                "export const takenOver = true;\n"
                "export function startGame() { return { ok: true }; }\n"
            )
            main_js.write_text(rewritten, encoding="utf-8", newline="\n")
            before = main_js.read_bytes()
            proc = _run_node(game, "tools/build.mjs")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(main_js.read_bytes(), before)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(payload["preserved_existing_entry"], payload)
            self.assertEqual(payload["mode"], "preserved-existing-entry")

            # Untouched generated main.js still matches stripTsToJs(main.ts).
            _materialize(ws, "web-canvas-ts")
            before_clean = main_js.read_bytes()
            proc_clean = _run_node(game, "tools/build.mjs")
            self.assertEqual(proc_clean.returncode, 0, proc_clean.stdout + proc_clean.stderr)
            self.assertEqual(main_js.read_bytes(), before_clean)
            payload_clean = json.loads(proc_clean.stdout.strip().splitlines()[-1])
            self.assertFalse(payload_clean["preserved_existing_entry"], payload_clean)


class ManagedScriptsAndReferenceTests(unittest.TestCase):
    def test_web_canvas_ts_inject_harness_refreshes_managed_scripts(self):
        with tempfile.TemporaryDirectory(prefix="item44_a_inject_") as tmp:
            ws = Path(tmp)
            old_runner = ws / "game" / "tools" / "run_tests.mjs"
            old_runner.parent.mkdir(parents=True, exist_ok=True)
            old_runner.write_text("// old template\nerrors.push(detail.slice(0,400));\n",
                                  encoding="utf-8")
            session = NS(
                project_id="item44-inject",
                tech_profile=NS(engine_plugin_id="web-canvas-ts", runtime_harness={}),
            )
            modified = WebCanvasTsPlugin().inject_harness(session, ws)
            self.assertEqual(modified, sorted(set(modified)))
            self.assertIn("game/tools/run_tests.mjs", modified)
            self.assertEqual(
                old_runner.read_text(encoding="utf-8"),
                (ROOT / "se_contracts" / "templates" / "web_canvas_ts_run_tests.mjs").read_text(
                    encoding="utf-8"),
            )
            pkg = json.loads((ws / "game" / "package.json").read_text(encoding="utf-8"))
            self.assertEqual(pkg["scripts"]["test"], "node tools/run_tests.mjs")
            self.assertEqual(pkg["scripts"]["perf"], "node tools/perf_probe.mjs")
            self.assertEqual(pkg["scripts"]["saveload-check"], "node tools/save_load_check.mjs")
            self.assertEqual(pkg["scripts"]["preview"], "node tools/render_preview.mjs")
            for rel in (
                "game/tools/run_tests.mjs",
                "game/tools/perf_probe.mjs",
                "game/tools/save_load_check.mjs",
                "game/tools/render_preview.mjs",
            ):
                self.assertTrue((ws / rel).is_file(), rel)
            harness = session.tech_profile.runtime_harness
            self.assertEqual(harness["perf_probe"], "npm run perf -- --fps 60 --seconds 30")
            self.assertEqual(harness["save_load_roundtrip"], "npm run saveload-check")
            self.assertIn("npm run preview", harness["render_preview"])

    def test_managed_scaffold_template_refresh_protects_custom_edits(self):
        """旧版 replay/build 模板被刷新；AI/用户改写过（即使保留头部标记）不被覆盖。"""
        old_replay = (
            "// Contract and authoritative replay harness interface test (node:test).\n"
            "// legacy replay template\n"
            "assert.equal(host.store.state.entryState, \"playing\");\n"
        )
        old_build = (
            "// Zero-dependency offline TypeScript-to-ESM builder (Node 20/22/24).\n"
            "// legacy build.mjs (header-based takeover)\n"
        )
        ai_replay = (
            "// Contract and authoritative replay harness interface test (node:test).\n"
            "// AI rewritten custom replay test\n"
            "assert.equal(customCheck(), 42);\n"
        )
        ai_build = (
            "// Zero-dependency offline TypeScript-to-ESM builder (Node 20/22/24).\n"
            "// AI rewritten custom builder\n"
            "console.log(\"custom\");\n"
        )
        legacy_replay = frozenset({tech_scaffold.template_text_sha256(old_replay)})
        legacy_build = frozenset({tech_scaffold.template_text_sha256(old_build)})
        current_replay = tech_scaffold.normalize_template_text(
            tech_scaffold._render_replay_test_mjs("playing")
        )
        current_build = tech_scaffold.normalize_template_text(
            tech_scaffold._render_build_mjs()
        )
        with tempfile.TemporaryDirectory(prefix="item44_a_refresh_") as tmp:
            ws = Path(tmp)
            replay_path = ws / "game" / "tests" / "replay.test.mjs"
            build_path = ws / "game" / "tools" / "build.mjs"
            replay_path.parent.mkdir(parents=True, exist_ok=True)
            build_path.parent.mkdir(parents=True, exist_ok=True)
            replay_path.write_text(old_replay, encoding="utf-8", newline="\n")
            build_path.write_text(old_build, encoding="utf-8", newline="\n")
            session = NS(
                project_id="item44-refresh",
                state_events=None,
                tech_profile=NS(engine_plugin_id="web-canvas-ts", runtime_harness={}),
            )
            with patch.object(
                tech_scaffold, "LEGACY_REPLAY_TEST_TEMPLATE_SHA256", legacy_replay
            ), patch.object(
                tech_scaffold, "LEGACY_BUILD_MJS_TEMPLATE_SHA256", legacy_build
            ):
                modified = WebCanvasTsPlugin().inject_harness(session, ws)
                self.assertIn("game/tests/replay.test.mjs", modified)
                self.assertIn("game/tools/build.mjs", modified)
                self.assertEqual(
                    tech_scaffold.normalize_template_text(
                        replay_path.read_text(encoding="utf-8")
                    ),
                    current_replay,
                )
                self.assertEqual(
                    tech_scaffold.normalize_template_text(
                        build_path.read_text(encoding="utf-8")
                    ),
                    current_build,
                )

                # AI/用户改写过的文件：即使保留框架头部标记也绝不覆盖。
                replay_path.write_text(ai_replay, encoding="utf-8", newline="\n")
                build_path.write_text(ai_build, encoding="utf-8", newline="\n")
                modified2 = WebCanvasTsPlugin().inject_harness(session, ws)
                self.assertNotIn("game/tests/replay.test.mjs", modified2)
                self.assertNotIn("game/tools/build.mjs", modified2)
                self.assertEqual(replay_path.read_text(encoding="utf-8"), ai_replay)
                self.assertEqual(build_path.read_text(encoding="utf-8"), ai_build)

                # 旧版 run_tests.mjs（slice(0,400) 历史模板）同样按哈希白名单刷新。
                old_runner = (
                    "// Zero-dependency Node test runner for web-canvas-ts projects.\n"
                    "// legacy runner with slice(0, 400)\n"
                )
                runner_path = ws / "game" / "tools" / "run_tests.mjs"
                runner_path.write_text(old_runner, encoding="utf-8", newline="\n")
                with patch.object(
                    tech_scaffold,
                    "LEGACY_RUN_TESTS_TEMPLATE_SHA256",
                    frozenset({tech_scaffold.template_text_sha256(old_runner)}),
                ):
                    refreshed_runner = tech_scaffold.refresh_managed_scaffold_files(
                        ws, initial_state="playing"
                    )
                    self.assertEqual(refreshed_runner, ["game/tools/run_tests.mjs"])
                    self.assertEqual(
                        tech_scaffold.normalize_template_text(
                            runner_path.read_text(encoding="utf-8")
                        ),
                        tech_scaffold.normalize_template_text(
                            tech_scaffold._render_web_canvas_ts_run_tests_mjs()
                        ),
                    )

                # 直接校验 helper 的 missing / unchanged / preserved 语义。
                missing_ws = Path(tmp) / "empty"
                missing_ws.mkdir()
                self.assertEqual(
                    tech_scaffold.refresh_managed_scaffold_files(missing_ws), []
                )
                replay_path.write_text(current_replay, encoding="utf-8", newline="\n")
                self.assertEqual(
                    tech_scaffold.refresh_managed_template_file(
                        ws,
                        "game/tests/replay.test.mjs",
                        current_replay,
                        legacy_sha256=legacy_replay,
                        header_marker=tech_scaffold.REPLAY_TEST_TEMPLATE_MARKER,
                    ),
                    "unchanged",
                )

    def test_html5_managed_replay_template_refresh_protects_custom_edits(self):
        old_replay = (
            "// Contract and authoritative replay harness interface test (node:test).\n"
            "// legacy html5 replay template\n"
            "assert.equal(host.store.state.entryState, \"playing\");\n"
        )
        ai_replay = (
            "// Contract and authoritative replay harness interface test (node:test).\n"
            "// AI rewritten html5 replay test\n"
            "assert.ok(true);\n"
        )
        legacy_replay = frozenset({tech_scaffold.template_text_sha256(old_replay)})
        current_replay = tech_scaffold.normalize_template_text(
            tech_scaffold._render_replay_test_mjs("playing")
        )
        module_path = ROOT / "plugins" / "engines" / "html5-web" / "plugin.py"
        spec = importlib.util.spec_from_file_location("_item44_a_html5_refresh", module_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory(prefix="item44_a_html5_refresh_") as tmp:
            ws = Path(tmp)
            replay_path = ws / "game" / "tests" / "replay.test.mjs"
            replay_path.parent.mkdir(parents=True, exist_ok=True)
            replay_path.write_text(old_replay, encoding="utf-8", newline="\n")
            session = NS(
                project_id="item44-html5-refresh",
                state_events=None,
                tech_profile=NS(engine_plugin_id="html5-web", runtime_harness={}),
            )
            with patch.object(
                tech_scaffold, "LEGACY_REPLAY_TEST_TEMPLATE_SHA256", legacy_replay
            ):
                modified = module.HTML5WebPlugin().inject_harness(session, ws)
                self.assertIn("game/tests/replay.test.mjs", modified)
                self.assertEqual(
                    tech_scaffold.normalize_template_text(
                        replay_path.read_text(encoding="utf-8")
                    ),
                    current_replay,
                )
                replay_path.write_text(ai_replay, encoding="utf-8", newline="\n")
                modified2 = module.HTML5WebPlugin().inject_harness(session, ws)
                self.assertNotIn("game/tests/replay.test.mjs", modified2)
                self.assertEqual(replay_path.read_text(encoding="utf-8"), ai_replay)

    def test_browser_and_repair_limits_are_registered_and_shared(self):
        import inspect

        from se_contracts import limits
        from se_contracts.entry_contract import HTML_CASE_MAX_REPEAT_CLICKS
        from execution_plane import release_contract, repair, html_release_entry

        self.assertEqual(limits.get_limit("REPAIR_PATCH_TOTAL_CHARS"), 140_000)
        self.assertEqual(repair.DEFAULT_MAX_PATCH_CHARS, 140_000)
        self.assertEqual(repair.DEFAULT_MAX_PATCH_CHARS, limits.REPAIR_PATCH_TOTAL_CHARS)
        self.assertEqual(release_contract.MAX_BROWSER_CASE_STEPS, limits.MAX_BROWSER_CASE_STEPS)
        self.assertEqual(release_contract.MAX_BROWSER_STEP_REPEAT, limits.MAX_BROWSER_STEP_REPEAT)
        self.assertEqual(release_contract.MAX_BROWSER_STEP_WAIT_MS, limits.MAX_BROWSER_STEP_WAIT_MS)
        self.assertEqual(limits.MAX_BROWSER_CASE_STEPS, 32)
        self.assertEqual(limits.MAX_BROWSER_STEP_REPEAT, 64)
        self.assertEqual(limits.MAX_BROWSER_STEP_WAIT_MS, 5000)
        self.assertEqual(HTML_CASE_MAX_REPEAT_CLICKS, limits.MAX_BROWSER_STEP_REPEAT)
        html_entry_source = inspect.getsource(html_release_entry)
        self.assertIn("se_contracts.limits", html_entry_source)
        self.assertIn("MAX_BROWSER_STEP_REPEAT", html_entry_source)
        self.assertIn("MAX_BROWSER_STEP_WAIT_MS", html_entry_source)

    def test_collect_reference_includes_readonly_contract_test_and_media_sources(self):
        with tempfile.TemporaryDirectory(prefix="item44_a_ref_") as tmp:
            repo = Path(tmp)
            files = _materialize(repo, "web-canvas-ts")
            # Platform media runtime is injected by plugin harness, add it for reference test.
            media_rel = "game/src/platform/html5_media_runtime.mjs"
            media_src = ROOT / "se_contracts" / "templates" / "html5_media_runtime.mjs"
            (repo / media_rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / media_rel).write_text(media_src.read_text(encoding="utf-8"), encoding="utf-8")
            # replay.test.mjs already from scaffold; ensure contracts registry exists.
            self.assertIn("game/src/contracts/contract_registry.js", files)
            self.assertIn("game/tests/replay.test.mjs", files)
            ref = l3_integ.collect_reference(repo, "deadbeef", engine="web-canvas-ts")
            by_path = {entry["path"]: entry for entry in ref["files"]}
            for rel in (
                "game/src/contracts/contract_registry.js",
                "game/tests/replay.test.mjs",
                "game/src/platform/html5_media_runtime.mjs",
            ):
                self.assertIn(rel, by_path, sorted(by_path))
                self.assertTrue(by_path[rel]["text_excerpt"], rel)
            total_chars = sum(len(e.get("text_excerpt") or "") for e in ref["files"])
            self.assertLessEqual(total_chars, l3_integ._TOTAL_CAP)

    def test_runtime_media_guidance_shared_between_plugins(self):
        from engine_plugins.registry import get_engine_plugin_registry

        registry = get_engine_plugin_registry()
        web_guidance = registry.resolve("web-canvas-ts").get_runtime_media_guidance()
        html_guidance = registry.resolve("html5-web").get_runtime_media_guidance()
        self.assertTrue(web_guidance)
        self.assertEqual(web_guidance, html_guidance)
        for token in (
            "drawImage", "AudioContext", "__SE_RUNTIME_TELEMETRY__",
            "renderedSvgCount", "audioPlayedCount", "1280x720", "controls",
            "html5_media_runtime.mjs",
        ):
            self.assertIn(token, web_guidance, token)

    def test_integ_ac_and_produce_rules_carry_entry_export_probe_contracts(self):
        params = {
            "engine": "web-canvas-ts",
            "engine_family": "html",
            "engine_plugin_id": "web-canvas-ts",
            "system_req_ids": ["SYS-101"],
            "narrative_req_ids": [],
            "art_req_ids": [],
            "audio_req_ids": [],
            "event_ids": ["EVT_START"],
            "write_scope": ["game/src/main.js", "game/index.html"],
            "required_files": [
                "game/src/main.js", "game/index.html",
                "game/tests/integration/runtime_integration.test.mjs",
                "game/tests/integration/main_dom_smoke.test.mjs",
            ],
        }
        l3_params = {**params, "engine_family": "html"}
        l2_acs = l2_integ.acceptance_criteria_for(l2_integ.integ_params(
            NS(tech_profile=NS(engine_plugin_id="web-canvas-ts"), tasks={},
               state_events=NS(states=[], events=[], inputs=[])),
            NS(system_requirements=NS(stage_deliverables=[NS(req_id="SYS-101")]),
               narrative_requirements=NS(stage_deliverables=[]),
               art_requirements=NS(stage_deliverables=[]),
               audio_requirements=NS(stage_deliverables=[]),
               gdd_index=NS(modules=[])),
        ))
        l3_acs = l3_integ.acceptance_criteria_for(l3_params)
        self.assertEqual(l2_acs, l3_acs)
        ac3 = next(a["text"] for a in l3_acs if a["ac_id"].endswith("AC3"))
        ac6 = next(a["text"] for a in l3_acs if a["ac_id"].endswith("AC6"))
        for text in (ac3, ac6):
            self.assertIn("initial_state", text)
            self.assertIn("不得覆盖 SYS 声明初值", text)
            self.assertIn("createGameHost", text)
            self.assertIn("createRuntimeCore/startGame/default", text)
        self.assertIn("视口", ac3)
        self.assertIn("__SE_RUNTIME_TELEMETRY__", ac3)
        rules = l3_integ.produce_rules_for(l3_params)
        for needle in (
            "initial_state", "不得覆盖 SYS 声明初值",
            "createGameHost", "createRuntimeCore/startGame/default",
            "不要保留自动生成头", "渲染遥测", "__SE_RUNTIME_TELEMETRY__",
            "1280x720", "AudioContext",
        ):
            self.assertIn(needle, rules, needle)

    def test_html5_fallback_main_template_is_dom_safe_in_node(self):
        path = ROOT / "plugins" / "engines" / "html5-web" / "plugin.py"
        spec = importlib.util.spec_from_file_location("_item44_a_html5_plugin", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        plugin = module
        template = plugin.MAIN_JS_TEMPLATE.replace("__TITLE__", "Safe Title")
        with tempfile.TemporaryDirectory(prefix="item44_a_html5_main_") as tmp:
            target = Path(tmp) / "main.mjs"
            target.write_text(template, encoding="utf-8")
            proc = _run_node(Path(tmp), "-e", f"import({json.dumps(target.as_uri())}).then(() => process.exit(0));")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class HtmlMimeAndBrowserCaseTests(unittest.TestCase):
    def test_game_handler_explicit_mime_types_for_modules_and_media(self):
        expected = {
            ".mjs": "text/javascript",
            ".js": "text/javascript",
            ".svg": "image/svg+xml",
            ".wav": "audio/wav",
            ".css": "text/css",
            ".json": "application/json",
        }
        for ext, mime in expected.items():
            self.assertEqual(_GameHandler.extensions_map.get(ext), mime, ext)
        with tempfile.TemporaryDirectory(prefix="item44_a_mime_") as tmp:
            root = Path(tmp)
            (root / "mod.mjs").write_text("export const ok = true;\n", encoding="utf-8")
            (root / "art.svg").write_text("<svg xmlns=\"http://www.w3.org/2000/svg\"/>",
                                          encoding="utf-8")
            (root / "sfx.wav").write_bytes(b"RIFF")
            from functools import partial

            handler = partial(_GameHandler, directory=str(root))
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                for name, mime in (
                    ("mod.mjs", "text/javascript"),
                    ("art.svg", "image/svg+xml"),
                    ("sfx.wav", "audio/wav"),
                ):
                    with urlopen(f"{base}/{name}", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertTrue(
                            resp.headers.get("Content-Type", "").startswith(mime),
                            (name, resp.headers.get("Content-Type")),
                        )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_multi_step_browser_case_construction_and_schema_relaxation(self):
        cases = derive_html_entry_cases(
            state_events={"states": [
                {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|WON|LOST)"}]},
            initial_state="ready",
            terminal_state="won",
            intermediate_state="playing",
        )
        self.assertEqual(len(cases), 1)
        steps = cases[0]["steps"]
        self.assertEqual(len(steps), 2)
        self.assertEqual(steps[0]["before"], "ready")
        self.assertEqual(steps[0]["after"], "playing")
        self.assertEqual(steps[1]["before"], "playing")
        self.assertEqual(steps[1]["after"], "won")
        self.assertEqual(steps[1]["repeat"], 64)
        self.assertTrue(steps[1]["stop_when_after"])
        self.assertEqual(steps[1]["outcome"], "win")
        parsed = BrowserCase.model_validate(cases[0])
        self.assertEqual(parsed.steps[-1].repeat, MAX_BROWSER_STEP_REPEAT)

        # before == after, keyboard action, wait and repeat are all valid now.
        relaxed = BrowserStep.model_validate({
            "id": "same-state-step",
            "key": "Space",
            "selector": '[data-testid="game-state"]',
            "attribute": "data-game-state",
            "before": "playing",
            "after": "playing",
            "repeat": 3,
            "wait_ms": 50,
        })
        self.assertEqual(relaxed.before, relaxed.after)
        with self.assertRaises(Exception):
            BrowserStep.model_validate({
                "id": "no-action",
                "selector": '[data-testid="game-state"]',
                "before": "playing", "after": "won",
            })
        many = {
            "id": "many",
            "steps": [
                {
                    "id": f"s{idx}", "click": '[data-testid="game-start"]',
                    "selector": '[data-testid="game-state"]',
                    "attribute": "data-game-state",
                    "before": "playing", "after": "playing",
                }
                for idx in range(MAX_BROWSER_CASE_STEPS)
            ],
        }
        self.assertEqual(len(BrowserCase.model_validate(many).steps), MAX_BROWSER_CASE_STEPS)
        too_many = dict(many, steps=[*many["steps"], many["steps"][0]])
        with self.assertRaises(Exception):
            BrowserCase.model_validate(too_many)

    def test_auto_release_contract_derives_multi_step_case_for_ready_games(self):
        from tests.test_release_contract_autoderive_core import _make_approved_plan
        from se_contracts.write_scope import get_scenario_dir

        scenario_rel = f"{get_scenario_dir('SYS-001')}index.yaml"
        scenario_text = (
            "schema_version: scenario_bundle/v2\n"
            "scenarios:\n"
            "- schema_version: scenario/v1\n"
            "  scenario_id: SC-01\n"
            "  initial_state:\n"
            "    ST_GAME_PHASE: READY\n"
            "  steps:\n"
            "  - frame: 1\n"
            "    actions:\n"
            "    - input: IN_START\n"
            "  expect:\n"
            "    final_state:\n"
            "      ST_GAME_PHASE: PLAYING\n"
        )
        published, plan = _make_approved_plan(
            engine="web-canvas-ts",
            include_approval=True,
            scenario_files={scenario_rel: scenario_text},
            with_sys_task=True,
        )
        state_events = {"states": [
            {"id": "ST_GAME_PHASE", "value_type": "enum(READY|PLAYING|WON|LOST)"}]}
        contract = derive_auto_release_contract(
            "auto-contract-fixture", "v1", plan, state_events=state_events,
            system_declarations=[{"initial_state": {"ST_GAME_PHASE": "READY"}}],
        )
        self.assertIsNotNone(contract)
        steps = contract.html_cases[0].steps
        self.assertGreaterEqual(len(steps), 2)
        self.assertEqual(steps[0].before, "ready")
        self.assertEqual(steps[0].after, "playing")
        self.assertEqual(steps[-1].before, "playing")
        self.assertEqual(steps[-1].after, "won")
        self.assertEqual(steps[-1].outcome, "win")
        self.assertGreater(steps[-1].repeat, 1)
        self.assertTrue(steps[-1].stop_when_after)
        # No state_events/system declarations -> fallback to old default.
        published2, plan2 = _make_approved_plan(engine="html5-web", include_approval=True)
        no_state = derive_auto_release_contract(
            "auto-contract-fixture", "v1", plan2,
        )
        self.assertIsNotNone(no_state)
        self.assertEqual(
            [case.model_dump(mode="json") for case in no_state.html_cases],
            default_html_cases(),
        )
        _ = published, published2


if __name__ == "__main__":
    unittest.main()

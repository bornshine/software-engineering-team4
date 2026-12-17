"""Meta tests: mock / empty runs must never be reported as PASS or RELEASED.

这些测试直接调用真实引擎/验证函数并读取真实返回值与报告结构，不对核心逻辑做 monkeypatch：
- mock 模式产生的 QA-FINAL 报告必须 verification_mode=mock 且 passed/release_eligible 为假；
- build_smoke.result=NOT_RUN 或 verification_mode=mock 的发布报告必须被 G4 拒绝；
- 无 transitions 且全 0 的场景回放必须 FAIL（真实模板与 mock 通道皆然）；
- 同义反复（无正向断言）场景必须被拒绝；
- L2 QA 核查 0 文件或缺失文件必须 FAIL，mock 审阅模型必须显式带 mock 标记。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator.engine import (
    OrchestratorEngine,
    _mock_verified_groups,
    _qa_report_has_not_run,
    _qa_report_non_real_checks,
)
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.verifier.level2_qa import run_level2_qa
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.handoff import load_handoff_bundle
from se_contracts.hashing import stable_json_sha256
from se_contracts.scenario_runner import (
    author_scenarios_for_sys,
    find_tautological_scenarios,
    run_scenarios_replay_with_evidence,
    validate_scenarios,
)
from se_contracts.schemas import (
    Level1Report,
    OrchestratorError,
    ProjectState,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    TaskKind,
    TaskRecord,
    TaskStatus,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
NODE = shutil.which("node.exe") or shutil.which("node") or ""
REPLAY_TEMPLATE = ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"


def _make_mock_qa_engine(tmp: Path) -> tuple[OrchestratorEngine, str]:
    """构建一个显式 mock 模式、可跑完真实 run_qa_final 流程的项目（不 patch 核心逻辑）。"""
    cfg = {
        "state_root": str(tmp / "state"),
        "workspace_root": str(tmp / "ws"),
        "qa_verifier": {"mode": "api", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
    }
    engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True)
    sess, _mode = engine.load_project(FIXTURE)
    pid = sess.project_id
    engine.apply_gate_decision(pid, "G1", {"option": "confirm"})
    sess = engine.get_session(pid)
    bundle = engine._get_bundle(sess)
    ws = engine.workspace_mgr.main_workspace(pid)
    game = ws / "game"
    (game / "src").mkdir(parents=True, exist_ok=True)
    for task in sess.tasks.values():
        if task.kind != TaskKind.SYS or not task.req_id:
            continue
        sys_item = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id)
        sc_specs, sc_rels = author_scenarios_for_sys(
            bundle,
            sys_item,
            sess.state_events,
            ws,
            is_mock_mode=True,
            qa_config=engine.qa_registry.get_qa_spec(),
        )
        task.scenario_paths = sc_rels
        assert sc_specs, f"deterministic scenarios missing for {task.req_id}"
        sys_dir = game / "src" / "systems" / task.req_id.lower()
        sys_dir.mkdir(parents=True, exist_ok=True)
        (sys_dir / f"{task.req_id.lower()}_system.json").write_text(
            json.dumps(
                {
                    "req_id": task.req_id,
                    "inputs": [],
                    "states": [s.id for s in sess.state_events.states],
                    "events": [e.id for e in sess.state_events.events],
                }
            ),
            encoding="utf-8",
        )
    (game / "index.html").write_text(
        _html5_index_html(),
        encoding="utf-8",
    )
    (game / "src" / "main.js").write_text(
        _html5_main_js(),
        encoding="utf-8",
    )
    (game / "styles.css").write_text(_html5_styles_css(), encoding="utf-8")
    (game / "package.json").write_text(
        json.dumps(_html5_package_json(pid), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tools = game / "tools"
    tools.mkdir(parents=True, exist_ok=True)
    (tools / "build_check.mjs").write_text(_html5_build_check_mjs(), encoding="utf-8")
    (tools / "run_smoke_tests.mjs").write_text(_html5_smoke_tests_mjs(), encoding="utf-8")
    (tools / "scenario_replay.mjs").write_text(_html5_scenario_replay_mjs(), encoding="utf-8")
    git = engine.workspace_mgr.git_for(pid)
    ok_add, err_add = git._run_git(["add", "-A"])
    assert ok_add, err_add
    ok_commit, err_commit = git._run_git(["commit", "-m", "meta test fixture"])
    assert ok_commit, err_commit
    for tid, task in sess.tasks.items():
        if tid != "QA-FINAL":
            task.state = TaskStatus.SUCCEEDED
    sess.project_state = ProjectState.RUNNING
    engine.store.save_session(sess)
    return engine, pid


# ---------------------------------------------------------------------------
# html5-web 交付契约最小产物（默认引擎插件为 html5-web，QA-FINAL 交付物审计
# 要求 index.html ≥200 字节且引用入口脚本、styles.css、实质 main.js 与 tools/）。
# ---------------------------------------------------------------------------


def _html5_index_html() -> str:
    return (
        "<!doctype html>\n"
        '<html lang="zh-CN">\n'
        "  <head>\n"
        '    <meta charset="utf-8" />\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        "    <title>西游·女儿国 — 零构建原生 HTML5 原型</title>\n"
        '    <link rel="stylesheet" href="./styles.css" />\n'
        "  </head>\n"
        "  <body>\n"
        '    <main id="app">\n'
        '      <h1 class="title">西游·女儿国</h1>\n'
        '      <canvas id="game-canvas" width="640" height="360"></canvas>\n'
        '      <p class="hint">方向键移动，空格交互。</p>\n'
        "    </main>\n"
        '    <script type="module" src="./src/main.js"></script>\n'
        "  </body>\n"
        "</html>\n"
    )


def _html5_styles_css() -> str:
    return (
        ":root { color-scheme: dark; }\n"
        "body { margin: 0; background: #1f2428; color: #f3ede0; font-family: sans-serif; }\n"
        "#app { display: flex; flex-direction: column; align-items: center; gap: 12px; padding: 24px; }\n"
        "#game-canvas { border: 1px solid #b83227; image-rendering: pixelated; }\n"
        ".hint { font-size: 13px; opacity: 0.75; }\n"
    )


def _html5_main_js() -> str:
    """实质入口逻辑（≥800 字节，无引擎空壳模板标记），供 mock QA-FINAL 通过交付物审计。"""
    return (
        "// no-false-green meta fixture: substantive html5-web entry\n"
        "const WORLD = { width: 640, height: 360 };\n"
        "const player = { x: WORLD.width / 2, y: WORLD.height / 2, vx: 0, vy: 0 };\n"
        "const gameState = { frame: 0, running: true, interactions: 0 };\n"
        "\n"
        "export function step(dt, input = {}) {\n"
        "  const speed = 160;\n"
        "  player.vx = (input.right ? 1 : 0) - (input.left ? 1 : 0);\n"
        "  player.vy = (input.down ? 1 : 0) - (input.up ? 1 : 0);\n"
        "  player.x = Math.max(0, Math.min(WORLD.width, player.x + player.vx * speed * dt));\n"
        "  player.y = Math.max(0, Math.min(WORLD.height, player.y + player.vy * speed * dt));\n"
        "  if (input.interact) gameState.interactions += 1;\n"
        "  gameState.frame += 1;\n"
        "  return gameState;\n"
        "}\n"
        "\n"
        "export function draw(ctx, canvas) {\n"
        "  ctx.clearRect(0, 0, canvas.width, canvas.height);\n"
        "  ctx.fillStyle = '#1f2428';\n"
        "  ctx.fillRect(0, 0, canvas.width, canvas.height);\n"
        "  ctx.fillStyle = '#f3ede0';\n"
        "  ctx.fillRect(player.x - 10, player.y - 10, 20, 20);\n"
        "  ctx.fillStyle = '#b83227';\n"
        "  ctx.font = '14px sans-serif';\n"
        "  ctx.fillText(`frame ${gameState.frame}`, 16, 24);\n"
        "}\n"
        "\n"
        "export function startGame(canvas) {\n"
        "  const ctx = canvas.getContext('2d');\n"
        "  let last = 0;\n"
        "  const loop = (now) => {\n"
        "    const dt = Math.min(0.05, (now - last) / 1000 || 0);\n"
        "    last = now;\n"
        "    step(dt);\n"
        "    draw(ctx, canvas);\n"
        "    requestAnimationFrame(loop);\n"
        "  };\n"
        "  requestAnimationFrame(loop);\n"
        "  return gameState;\n"
        "}\n"
        "\n"
        "if (typeof window !== 'undefined') {\n"
        "  window.__GAME__ = { getState: () => gameState, startGame };\n"
        "  window.addEventListener('DOMContentLoaded', () => {\n"
        "    const canvas = document.getElementById('game-canvas');\n"
        "    if (canvas) startGame(canvas);\n"
        "  });\n"
        "}\n"
        "\n"
        "export { gameState, player, WORLD };\n"
    )


def _html5_package_json(pid: str) -> dict:
    return {
        "name": pid,
        "version": "0.1.0",
        "private": True,
        "type": "module",
        "scripts": {
            "build": "node tools/build_check.mjs",
            "test": "node tools/run_smoke_tests.mjs",
            "replay": "node tools/scenario_replay.mjs",
        },
    }


def _html5_build_check_mjs() -> str:
    return (
        "// no-false-green meta fixture: minimal html5-web build check\n"
        'import fs from "node:fs";\n'
        'import path from "node:path";\n'
        'import { spawnSync } from "node:child_process";\n'
        'import { fileURLToPath } from "node:url";\n'
        "\n"
        'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
        "const errors = [];\n"
        'for (const rel of ["index.html", "src/main.js", "styles.css", "package.json"]) {\n'
        "  if (!fs.existsSync(path.join(root, rel))) errors.push(`missing ${rel}`);\n"
        "}\n"
        'const mainJs = path.join(root, "src", "main.js");\n'
        "if (fs.existsSync(mainJs)) {\n"
        '  const res = spawnSync(process.execPath, ["--check", mainJs], { encoding: "utf8" });\n'
        '  if (res.status !== 0) errors.push(`src/main.js syntax error: ${(res.stderr || "").trim()}`);\n'
        "}\n"
        'console.log(JSON.stringify({ passed: errors.length === 0, engine: "html5-web", errors }));\n'
        "process.exit(errors.length ? 1 : 0);\n"
    )


def _html5_smoke_tests_mjs() -> str:
    return (
        "// no-false-green meta fixture: minimal html5-web smoke tests\n"
        'import fs from "node:fs";\n'
        'import path from "node:path";\n'
        'import { fileURLToPath } from "node:url";\n'
        "\n"
        'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
        "const errors = [];\n"
        'for (const rel of ["index.html", "src/main.js", "styles.css"]) {\n'
        "  if (!fs.existsSync(path.join(root, rel))) errors.push(`missing ${rel}`);\n"
        "}\n"
        'if (fs.existsSync(path.join(root, "index.html"))) {\n'
        '  const html = fs.readFileSync(path.join(root, "index.html"), "utf-8");\n'
        "  if (!/src=[\"']\\.\\/src\\/main\\.js[\"']/i.test(html)) errors.push(\"index.html missing ./src/main.js\");\n"
        "}\n"
        'console.log(JSON.stringify({ passed: errors.length === 0, engine: "html5-web", errors }));\n'
        "process.exit(errors.length ? 1 : 0);\n"
    )


def _html5_scenario_replay_mjs() -> str:
    return (
        "// no-false-green meta fixture: minimal replay entry (authoritative harness is injected by E8)\n"
        'import fs from "node:fs";\n'
        'import path from "node:path";\n'
        'import { fileURLToPath } from "node:url";\n'
        "\n"
        'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
        "\n"
        "export function loadSystem(reqId) {\n"
        '  const slug = String(reqId || "").toLowerCase();\n'
        '  const file = path.join(root, "src", "systems", slug, `${slug}_system.json`);\n'
        '  if (!fs.existsSync(file)) return null;\n'
        '  return JSON.parse(fs.readFileSync(file, "utf-8"));\n'
        "}\n"
        "\n"
        "export function evaluateScenario(scenario) {\n"
        "  const impl = loadSystem(scenario && scenario.req_id);\n"
        "  const errors = [];\n"
        "  if (!impl) errors.push(`missing system implementation: ${scenario && scenario.req_id}`);\n"
        "  else if (!Array.isArray(impl.transitions) || impl.transitions.length === 0) {\n"
        '    errors.push("system implementation has no executable transitions");\n'
        "  }\n"
        "  return { passed: errors.length === 0, errors };\n"
        "}\n"
        "\n"
        "export const runScenario = evaluateScenario;\n"
        "export const replayScenario = evaluateScenario;\n"
        "\n"
        'if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {\n'
        "  const scenarioFile = process.argv[2];\n"
        '  const scenario = scenarioFile ? JSON.parse(fs.readFileSync(scenarioFile, "utf-8")) : {};\n'
        "  process.stdout.write(JSON.stringify(evaluateScenario(scenario)) + \"\\n\");\n"
        "}\n"
    )


def _make_live_engine(tmp: Path) -> tuple[OrchestratorEngine, str]:
    cfg = {
        "state_root": str(tmp / "state"),
        "workspace_root": str(tmp / "ws"),
        "qa_verifier": {"mode": "api", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
    }
    engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=False)
    sess, _mode = engine.load_project(FIXTURE)
    pid = sess.project_id
    engine.apply_gate_decision(pid, "G1", {"option": "confirm"})
    return engine, pid


class TestNoFalseGreenQaFinal(unittest.TestCase):
    def test_mock_qa_final_report_is_mock_and_not_pass_or_release_eligible(self) -> None:
        with tempfile.TemporaryDirectory(prefix="no_false_green_qafinal_") as tmp:
            engine, pid = _make_mock_qa_engine(Path(tmp))
            self.assertTrue(engine.is_mock_mode())
            res = engine.run_qa_final(pid)
            report = res["report"]
            self.assertEqual(report.get("verification_mode"), "mock", report)
            self.assertEqual((report.get("build_smoke") or {}).get("result"), "NOT_RUN", report)
            self.assertIn(
                "mock",
                str((report.get("l2_report") or {}).get("reviewer_model", "")).lower(),
                report,
            )
            # mock 调试允许 passed=true，但绝不可标记 release_eligible=true，也绝不能在 G4 发布。
            self.assertIs(res.get("release_eligible"), False, res)
            self.assertIs(
                report.get("release_eligible"),
                False,
                f"mock QA-FINAL 报告不得 release_eligible=true: {report}",
            )
            self.assertIn("mock_mode_not_release_eligible", report.get("release_blockers", []), report)
            with self.assertRaises(OrchestratorError) as g4_ctx:
                engine.apply_gate_decision(pid, "G4", {"action": "approve_release"})
            self.assertEqual(g4_ctx.exception.code, "ERR_RELEASE_REQUIRES_REAL_VERIFICATION")
            self.assertNotEqual(engine.get_session(pid).project_state, ProjectState.RELEASED)
            self.assertNotEqual(
                engine.get_session(pid).project_state,
                ProjectState.RELEASED,
                "mock 报告不得被 G4 发布为 RELEASED",
            )

    def test_not_run_or_mock_report_rejected_by_g4_in_live_mode(self) -> None:
        with tempfile.TemporaryDirectory(prefix="no_false_green_g4_") as tmp:
            engine, pid = _make_live_engine(Path(tmp))
            self.assertFalse(engine.is_mock_mode())
            sess = engine.get_session(pid)
            _branch, head, tree, clean = engine._git_head_and_tree(pid)
            self.assertTrue(head and tree and clean, (head, tree, clean))
            sess.project_state = ProjectState.AWAITING_RELEASE
            qa_task = sess.tasks["QA-FINAL"]
            qa_task.state = TaskStatus.SUCCEEDED
            qa_task.last_commit = head
            base_report = {
                "schema_version": "qa_final_report/v2",
                "project_id": pid,
                "spec_version": sess.spec_version,
                "head_commit": head,
                "head_tree": tree,
                "passed": True,
                "release_eligible": True,
                "blocking_reasons": [],
                "verification_mode": "real",
                "l1_report": {"check_records": []},
                "build_smoke": {"result": "PASS", "run_mode": "REAL"},
                "l2_report": {"decision": "PASS", "reviewer_model": "real-qa"},
            }
            # 辅助函数必须识别 NOT_RUN / 非真实检查。
            self.assertTrue(_qa_report_has_not_run({"build_smoke": {"result": "NOT_RUN"}}))
            self.assertTrue(_qa_report_has_not_run({"l1_report": {"check_records": [{"result": "NOT_RUN"}]}}))
            issues = _qa_report_non_real_checks(
                {
                    "build_smoke": {"result": "NOT_RUN", "run_mode": "NONE"},
                    "l2_report": {"decision": "PASS", "reviewer_model": "mock-heterogeneous-qa"},
                }
            )
            self.assertTrue(any("build_smoke" in x for x in issues), issues)
            self.assertTrue(any("Mock" in x for x in issues), issues)

            # 1) passed=true 但 build_smoke=NOT_RUN 的发布报告必须被 G4 拒绝。
            not_run_report = dict(base_report)
            not_run_report["build_smoke"] = {"result": "NOT_RUN", "run_mode": "NONE"}
            ref = engine.store.write_evidence_json(
                pid, "QA_FINAL_REPORT", "qa_final_not_run.json", not_run_report
            )
            sess.qa_final_report_ref = ref
            engine.store.save_session(sess)
            with self.assertRaises(OrchestratorError) as ctx_not_run:
                engine.apply_gate_decision(pid, "G4", {"action": "approve_release"})
            self.assertIn("NOT_RUN", ctx_not_run.exception.message)

            # 2) verification_mode=mock 但 passed=true 的发布报告必须被 G4 拒绝。
            mock_report = dict(base_report)
            mock_report["verification_mode"] = "mock"
            mock_report["build_smoke"] = {"result": "PASS", "run_mode": "REAL"}
            ref2 = engine.store.write_evidence_json(
                pid, "QA_FINAL_REPORT", "qa_final_mock.json", mock_report
            )
            sess = engine.get_session(pid)
            sess.qa_final_report_ref = ref2
            engine.store.save_session(sess)
            with self.assertRaises(OrchestratorError) as ctx_mock:
                engine.apply_gate_decision(pid, "G4", {"action": "approve_release"})
            self.assertIn("Mock", ctx_mock.exception.message)
            self.assertNotEqual(engine.get_session(pid).project_state, ProjectState.RELEASED)


class TestNoFalseGreenScenarioReplay(unittest.TestCase):
    def test_tautological_scenario_rejected(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        sys_item = bundle.system_requirements.stage_deliverables[0]
        contract, _ = build_state_events_contract(bundle)
        tautology = ScenarioSpec(
            scenario_id=f"{sys_item.req_id}-S01",
            req_id=sys_item.req_id,
            covers=[f"{sys_item.req_id}-AC1"],
            initial_state={"ST_WATER_CURSE_STAGE": 0},
            steps=[ScenarioStep(frame=1, actions=[{"inject_event": "EVT_DRINK_RIVER_WATER"}])],
            # 只有负向断言、终态与初态相同、无 events_include：属于空跑/同义反复。
            expect=ScenarioExpect(
                final_state={"ST_WATER_CURSE_STAGE": 0},
                events_include=[],
                events_exclude=["EVT_DEBATE_EXPOSED"],
            ),
        )
        errors = find_tautological_scenarios([tautology])
        self.assertTrue(errors, "仅有负向断言/无状态变化的场景必须被判为空跑")
        with self.assertRaises(OrchestratorError):
            validate_scenarios([tautology], sys_item, contract)

    def test_mock_replay_without_transitions_or_events_fails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="no_false_green_replay_mock_") as tmp:
            work = Path(tmp)
            sys_dir = work / "game" / "src" / "systems" / "sys-900"
            sys_dir.mkdir(parents=True)
            (sys_dir / "sys-900_system.json").write_text(
                json.dumps({"req_id": "SYS-900", "inputs": ["IN_A"], "transitions": []}),
                encoding="utf-8",
            )
            scenario = ScenarioSpec(
                scenario_id="SYS-900-S01",
                req_id="SYS-900",
                covers=["SYS-900-AC1"],
                initial_state={"ST_X": 0},
                steps=[ScenarioStep(frame=1, actions=[{"input": "IN_A"}])],
                expect=ScenarioExpect(final_state={"ST_X": 1}, events_include=["EVT_X"]),
            )
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [scenario], work, "SYS-900", is_mock_mode=True
            )
            self.assertIs(ok, False, evidence)
            self.assertTrue(errors, evidence)
            self.assertEqual(evidence.get("run_mode"), "MOCK", evidence)
            result = evidence["per_scenario_results"][0]
            self.assertIs(result.get("passed"), False, result)
            self.assertEqual(result.get("final_state"), {"ST_X": 0}, result)
            self.assertEqual(result.get("emitted_events"), [], result)

    @unittest.skipUnless(NODE, "需要 Node.js 执行权威场景回放模板")
    def test_real_replay_template_without_transitions_fails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="no_false_green_replay_real_") as tmp:
            work = Path(tmp)
            sys_dir = work / "src" / "systems" / "sys-900"
            sys_dir.mkdir(parents=True)
            (sys_dir / "sys-900_system.json").write_text(
                json.dumps(
                    {
                        "req_id": "SYS-900",
                        "inputs": ["IN_A"],
                        "states": ["ST_X"],
                        "events": ["EVT_X"],
                        "transitions": [],
                    }
                ),
                encoding="utf-8",
            )
            scenario = ScenarioSpec(
                scenario_id="SYS-900-S01",
                req_id="SYS-900",
                covers=["SYS-900-AC1"],
                initial_state={"ST_X": 0},
                steps=[ScenarioStep(frame=1, actions=[{"input": "IN_A"}])],
                expect=ScenarioExpect(final_state={"ST_X": 1}, events_include=["EVT_X"]),
            )
            replay_cmd = f'"{NODE}" "{REPLAY_TEMPLATE}" {{scenario_file}}'
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [scenario], work, "SYS-900", replay_cmd=replay_cmd, is_mock_mode=False
            )
            self.assertIs(ok, False, evidence)
            self.assertEqual(evidence.get("run_mode"), "REAL", evidence)
            result = evidence["per_scenario_results"][0]
            self.assertEqual(result.get("outcome"), "ASSERTION_FAILED", result)
            self.assertTrue(any("transitions" in e for e in errors), errors)

            # 对照：补上真实 transitions 后同一场景必须真实通过，证明失败不是模板恒假。
            (sys_dir / "sys-900_system.json").write_text(
                json.dumps(
                    {
                        "req_id": "SYS-900",
                        "inputs": ["IN_A"],
                        "states": ["ST_X"],
                        "events": ["EVT_X"],
                        "transitions": [
                            {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            ok2, errors2, evidence2 = run_scenarios_replay_with_evidence(
                [scenario], work, "SYS-900", replay_cmd=replay_cmd, is_mock_mode=False
            )
            self.assertIs(ok2, True, errors2)
            result2 = evidence2["per_scenario_results"][0]
            self.assertEqual(result2.get("outcome"), "PASSED", result2)

    def test_inject_event_echo_tautology_fails_in_mock_and_real(self) -> None:
        """① 无 transitions / 空规则实现 + inject_event 回显 → 必须 FAIL，注入事件不得进入 emitted。"""
        with tempfile.TemporaryDirectory(prefix="no_false_green_echo_") as tmp:
            work = Path(tmp)
            sys_dir = work / "game" / "src" / "systems" / "sys-900"
            sys_dir.mkdir(parents=True)
            scenario = ScenarioSpec(
                scenario_id="SYS-900-S01",
                req_id="SYS-900",
                covers=["SYS-900-AC1"],
                initial_state={"ST_X": 0},
                steps=[ScenarioStep(frame=1, actions=[{"inject_event": "EVT_X"}])],
                expect=ScenarioExpect(final_state={}, events_include=["EVT_X"]),
            )
            # 恒真检测必须识别「期望事件全部由 inject_event 注入提供」。
            tautology = find_tautological_scenarios([scenario])
            self.assertTrue(tautology, "注入事件回显场景必须被标记为恒真")
            self.assertTrue(any("inject_event" in msg for msg in tautology), tautology)

            # mock 通道：无 transitions / 显式空 transitions / 空规则 [{}] 一律 FAIL 且 emitted 为空。
            for impl in (
                {"req_id": "SYS-900", "inputs": [], "states": ["ST_X"], "events": ["EVT_X"]},
                {"req_id": "SYS-900", "inputs": [], "states": ["ST_X"], "events": ["EVT_X"], "transitions": []},
                {"req_id": "SYS-900", "inputs": [], "states": ["ST_X"], "events": ["EVT_X"], "transitions": [{}]},
            ):
                with self.subTest(impl=impl):
                    (sys_dir / "sys-900_system.json").write_text(json.dumps(impl), encoding="utf-8")
                    ok, errors, evidence = run_scenarios_replay_with_evidence(
                        [scenario], work, "SYS-900", is_mock_mode=True
                    )
                    self.assertIs(ok, False, evidence)
                    self.assertTrue(any("inject_event" in e for e in errors), errors)
                    result = evidence["per_scenario_results"][0]
                    self.assertIs(result.get("passed"), False, result)
                    self.assertEqual(result.get("emitted_events"), [], result)
                    self.assertEqual(result.get("injected_events"), ["EVT_X"], result)

            # real 通道（Python 侧前置拦截）：同样必须 FAIL。
            (sys_dir / "sys-900_system.json").write_text(
                json.dumps(
                    {
                        "req_id": "SYS-900",
                        "inputs": [],
                        "states": ["ST_X"],
                        "events": ["EVT_X"],
                        "transitions": [{}],
                    }
                ),
                encoding="utf-8",
            )
            replay_cmd = f'"{NODE}" "{REPLAY_TEMPLATE}" {{scenario_file}}'
            ok_r, errors_r, evidence_r = run_scenarios_replay_with_evidence(
                [scenario], work, "SYS-900", replay_cmd=replay_cmd, is_mock_mode=False
            )
            self.assertIs(ok_r, False, evidence_r)
            self.assertTrue(errors_r, evidence_r)
            self.assertEqual(evidence_r["run_mode"], "REAL", evidence_r)

    def test_real_transitions_produced_events_pass_in_mock_and_real(self) -> None:
        """② 真实 transitions 产生期望事件 → mock 与 real 回放都必须 PASS。"""
        with tempfile.TemporaryDirectory(prefix="no_false_green_real_trans_") as tmp:
            work = Path(tmp)
            sys_dir = work / "game" / "src" / "systems" / "sys-900"
            sys_dir.mkdir(parents=True)
            impl = {
                "req_id": "SYS-900",
                "inputs": ["IN_A"],
                "states": ["ST_X"],
                "events": ["EVT_X"],
                "transitions": [
                    {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                ],
            }
            (sys_dir / "sys-900_system.json").write_text(json.dumps(impl), encoding="utf-8")
            scenario = ScenarioSpec(
                scenario_id="SYS-900-S01",
                req_id="SYS-900",
                covers=["SYS-900-AC1"],
                initial_state={"ST_X": 0},
                steps=[ScenarioStep(frame=1, actions=[{"input": "IN_A"}])],
                expect=ScenarioExpect(final_state={"ST_X": 1}, events_include=["EVT_X"]),
            )
            self.assertEqual(find_tautological_scenarios([scenario]), [])
            ok, errors, evidence = run_scenarios_replay_with_evidence(
                [scenario], work, "SYS-900", is_mock_mode=True
            )
            self.assertIs(ok, True, evidence)
            result = evidence["per_scenario_results"][0]
            self.assertEqual(result.get("final_state"), {"ST_X": 1}, result)
            self.assertEqual(result.get("emitted_events"), ["EVT_X"], result)

            # real 通道：需要 sys json 位于 game/src/systems/...，模板与 mock 同语义。
            replay_cmd = f'"{NODE}" "{REPLAY_TEMPLATE}" {{scenario_file}}'
            if not NODE:
                self.skipTest("需要 Node.js 执行权威场景回放模板")
            ok2, errors2, evidence2 = run_scenarios_replay_with_evidence(
                [scenario], work, "SYS-900", replay_cmd=replay_cmd, is_mock_mode=False
            )
            self.assertIs(ok2, True, errors2)
            self.assertEqual(evidence2["per_scenario_results"][0].get("outcome"), "PASSED", evidence2)

    @unittest.skipUnless(NODE, "需要 Node.js 执行权威场景回放模板")
    def test_mjs_template_inject_event_never_pollutes_emitted(self) -> None:
        """④ mjs 模板同语义：注入事件只作输入、不进入 emitted；缺 transitions 不能靠注入判 PASS。"""
        def run_node(scenario: dict, impl: dict) -> dict:
            with tempfile.TemporaryDirectory(prefix="no_false_green_mjs_") as tmp:
                work = Path(tmp)
                sys_dir = work / "src" / "systems" / "sys-900"
                sys_dir.mkdir(parents=True)
                (sys_dir / "sys-900_system.json").write_text(json.dumps(impl), encoding="utf-8")
                scen_file = work / "scenario.json"
                scen_file.write_text(json.dumps(scenario), encoding="utf-8")
                proc = subprocess.run(
                    [NODE, str(REPLAY_TEMPLATE), str(scen_file)],
                    cwd=str(work),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, (proc.stdout or "") + (proc.stderr or ""))
                return json.loads(proc.stdout.strip().splitlines()[-1])

        base_scenario = {
            "schema_version": "scenario/v1",
            "scenario_id": "SYS-900-S01",
            "req_id": "SYS-900",
            "covers": ["SYS-900-AC1"],
            "initial_state": {"ST_X": 0},
        }
        # (a) 真实 on_event 转移 emit EVT_Y：断言 EVT_Y 可 PASS；emitted 只有 EVT_Y，注入的 EVT_X 不进入。
        out = run_node(
            {
                **base_scenario,
                "steps": [{"frame": 1, "actions": [{"inject_event": "EVT_X"}]}],
                "expect": {"final_state": {}, "events_include": ["EVT_Y"], "events_exclude": ["EVT_X"]},
            },
            {
                "req_id": "SYS-900",
                "inputs": [],
                "states": ["ST_X"],
                "events": ["EVT_X", "EVT_Y"],
                "transitions": [{"on_event": "EVT_X", "emit_events": ["EVT_Y"]}],
            },
        )
        self.assertIs(out.get("passed"), True, out)
        self.assertEqual(out.get("emitted_events"), ["EVT_Y"], out)
        self.assertEqual(out.get("injected_events"), ["EVT_X"], out)

        # (b) 空规则 transitions:[{}] + 注入回显场景 → 必须 FAIL（不得靠注入事件判 PASS）。
        out_echo = run_node(
            {
                **base_scenario,
                "steps": [{"frame": 1, "actions": [{"inject_event": "EVT_X"}]}],
                "expect": {"final_state": {}, "events_include": ["EVT_X"], "events_exclude": []},
            },
            {
                "req_id": "SYS-900",
                "inputs": [],
                "states": ["ST_X"],
                "events": ["EVT_X"],
                "transitions": [{}],
            },
        )
        self.assertIs(out_echo.get("passed"), False, out_echo)
        self.assertTrue(any("inject_event" in e for e in out_echo.get("errors", [])), out_echo)

        # (c) 无 transitions 实现 + 注入回显场景 → 必须 FAIL（缺可执行 transitions）。
        out_no_trans = run_node(
            {
                **base_scenario,
                "steps": [{"frame": 1, "actions": [{"inject_event": "EVT_X"}]}],
                "expect": {"final_state": {}, "events_include": ["EVT_X"], "events_exclude": []},
            },
            {"req_id": "SYS-900", "inputs": [], "states": ["ST_X"], "events": ["EVT_X"]},
        )
        self.assertIs(out_no_trans.get("passed"), False, out_no_trans)
        self.assertTrue(any("transitions" in e for e in out_no_trans.get("errors", [])), out_no_trans)

        # (d) 输入驱动真实 transitions 产生期望事件 → PASS（对照，证明模板非恒假）。
        out_real = run_node(
            {
                **base_scenario,
                "steps": [{"frame": 1, "actions": [{"input": "IN_A"}]}],
                "expect": {"final_state": {"ST_X": 1}, "events_include": ["EVT_X"], "events_exclude": []},
            },
            {
                "req_id": "SYS-900",
                "inputs": ["IN_A"],
                "states": ["ST_X"],
                "events": ["EVT_X"],
                "transitions": [
                    {"on_input": "IN_A", "set_state": {"ST_X": 1}, "emit_events": ["EVT_X"]}
                ],
            },
        )
        self.assertIs(out_real.get("passed"), True, out_real)
        self.assertEqual(out_real.get("emitted_events"), ["EVT_X"], out_real)

    def test_tautological_fallback_scenarios_flagged_and_deterministic_generation_clean(self) -> None:
        """③ 恒真兜底场景（注入事件回显 / 纯注入状态变化）必须被标记并 FAIL；确定性兜底不得生成恒真。"""
        bundle = load_handoff_bundle(FIXTURE)
        sys_item = bundle.system_requirements.stage_deliverables[0]
        contract, _ = build_state_events_contract(bundle)
        # 旧兜底模式：inject_event ev + events_include [ev]
        echo_fallback = ScenarioSpec(
            scenario_id=f"{sys_item.req_id}-S01",
            req_id=sys_item.req_id,
            covers=[f"{sys_item.req_id}-AC1"],
            initial_state={"ST_WATER_CURSE_STAGE": 0},
            steps=[ScenarioStep(frame=1, actions=[{"inject_event": "EVT_DRINK_RIVER_WATER"}])],
            expect=ScenarioExpect(final_state={}, events_include=["EVT_DRINK_RIVER_WATER"]),
        )
        self.assertTrue(find_tautological_scenarios([echo_fallback]))
        with self.assertRaises(OrchestratorError):
            validate_scenarios([echo_fallback], sys_item, contract)

        # 期望状态变化完全由注入造成（无 input 动作）→ 也必须标记恒真。
        inject_state = ScenarioSpec(
            scenario_id=f"{sys_item.req_id}-S02",
            req_id=sys_item.req_id,
            covers=[f"{sys_item.req_id}-AC1"],
            initial_state={"ST_WATER_CURSE_STAGE": 3},
            steps=[
                ScenarioStep(
                    frame=1,
                    actions=[{"inject_event": "EVT_BREAK_CURSE"}, {"inject_event": "EVT_DEBATE_EXPOSED"}],
                )
            ],
            expect=ScenarioExpect(final_state={"ST_WATER_CURSE_STAGE": 0}, events_include=[]),
        )
        self.assertTrue(find_tautological_scenarios([inject_state]))
        self.assertTrue(any("注入" in e for e in find_tautological_scenarios([inject_state])))

        # 确定性兜底生成器：所有生成场景非恒真，且 events_include 不包含任何被注入事件。
        with tempfile.TemporaryDirectory(prefix="no_false_green_fallback_") as tmp:
            for deliverable in bundle.system_requirements.stage_deliverables:
                specs, rels = author_scenarios_for_sys(
                    bundle, deliverable, contract, Path(tmp), is_mock_mode=True, qa_config={}
                )
                self.assertTrue(specs, deliverable.req_id)
                self.assertTrue(rels, deliverable.req_id)
                self.assertEqual(find_tautological_scenarios(specs), [], deliverable.req_id)
                injected = {
                    act["inject_event"]
                    for sc in specs
                    for step in sc.steps
                    for act in step.actions
                    if "inject_event" in act
                }
                for sc in specs:
                    self.assertFalse(
                        set(sc.expect.events_include) & injected,
                        f"{sc.scenario_id} 仍把注入事件当作实现产出证据: {sc.expect.events_include}",
                    )


def _build_tech_delivery(auth_id: str) -> tuple[dict, dict]:
    """真实 html5-web 工程交付（满足真实 L1 实质入口检查），用于验证 E8 回执验证模式口径。"""
    html_index = "<!doctype html><html><body><script type=\"module\" src=\"./src/main.js\"></script></body></html>\n"
    main_js = (
        "// html5-web playable entry for no-false-green E8 fixture\n"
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
        sha = hashlib.sha256(raw).hexdigest()
        file_hashes[rel] = sha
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
        "baseline": "no-false-green-baseline",
        "manifest_sha256": stable_json_sha256({"group_id": "TG-BOOTSTRAP-TECH", "files": file_hashes}),
    }
    payload = {
        "group_id": "TG-BOOTSTRAP-TECH",
        "authorization_id": auth_id,
        "candidate_id": "cand-boot-nfg",
        "package_sha256": stable_json_sha256(package),
        "items": package["items"],
        "bindings": package["bindings"],
        "baseline": package["baseline"],
        "manifest_sha256": package["manifest_sha256"],
        "status": "DELIVERED",
    }
    return payload, artifacts


class TestNoFalseGreenE8ReceiptMockMode(unittest.TestCase):
    def test_mock_process_receipt_is_mock_even_with_require_real_e8(self) -> None:
        """缺陷3：mock 进程 + require_real_e8=true → 回执 mock → _mock_verified_groups 拦截 → QA-FINAL mock → G4 拒绝。"""
        with tempfile.TemporaryDirectory(prefix="no_false_green_e8_") as tmp:
            root = Path(tmp)
            channel = InMemoryExecutionChannel(blob_root=root / "blobs")
            cfg = {
                "state_root": str(root / "state"),
                "workspace_root": str(root / "ws"),
                "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
                "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
                "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
                "execution_integration": {"checks": {"require_real_e8": True}},
            }
            engine = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=channel)
            self.assertTrue(engine.is_mock_mode())
            sess, _ = engine.load_project(FIXTURE)
            pid = sess.project_id
            engine.apply_gate_decision(pid, "G1", {"option": "confirm"})
            engine.dispatch_ready_groups(pid)
            auth_id = channel.sent_events[-1]["event"]["payload"]["authorization_id"]
            payload, arts = _build_tech_delivery(auth_id)
            channel.push_from_execution(
                pid, "v1.0.0", "task_package_delivered", payload, attachment={"artifacts": arts}
            )
            engine.sync_execution(pid)
            rec = engine.receive_e8_package(pid, "TG-BOOTSTRAP-TECH")
            self.assertEqual(rec.get("verdict"), "TECH_ACCEPTED", rec)
            # 即使 require_real_e8=true 强制了真实 L1/构建冒烟，mock 进程回执也必须标 mock。
            self.assertEqual(rec.get("verification_mode"), "mock", rec)
            self.assertEqual((rec.get("build_smoke") or {}).get("run_mode"), "REAL", rec)
            self.assertEqual((rec.get("build_smoke") or {}).get("result"), "PASS", rec)
            l2_reviewer = str(((rec.get("l2_reports") or {}).get("TECH-001") or {}).get("reviewer_model") or "")
            self.assertIn("mock", l2_reviewer.lower(), rec.get("l2_reports"))

            state = engine._load_e1_e8_state(engine.get_session(pid))
            self.assertIn("TG-BOOTSTRAP-TECH", _mock_verified_groups(state), state.get("dispatched"))

            # QA-FINAL 必须被标 mock（upstream_mock_groups 命中），且 G4 拒绝发布。
            sess_now = engine.get_session(pid)
            for tid, task in sess_now.tasks.items():
                if tid != "QA-FINAL":
                    task.state = TaskStatus.SUCCEEDED
            sess_now.project_state = ProjectState.RUNNING
            engine.store.save_session(sess_now)
            res = engine.run_qa_final(pid)
            report = res["report"]
            self.assertEqual(report.get("verification_mode"), "mock", report)
            self.assertIn("TG-BOOTSTRAP-TECH", report.get("upstream_mock_groups", []), report)
            self.assertIs(report.get("release_eligible"), False, report)
            self.assertIs(res.get("release_eligible", report.get("release_eligible")), False, res)
            with self.assertRaises(OrchestratorError):
                engine.apply_gate_decision(pid, "G4", {"action": "approve_release"})
            self.assertNotEqual(engine.get_session(pid).project_state, ProjectState.RELEASED)


class TestNoFalseGreenL2Qa(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="no_false_green_l2qa_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bundle = load_handoff_bundle(FIXTURE)
        self.task = TaskRecord(
            task_id="SYS-001",
            title="系统需求",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_2",
            role="ROLE_SYS_DEV",
            req_id="SYS-001",
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/systems/sys-001/"],
        )
        self.ctx = {
            "acceptance_criteria": [{"ac_id": "SYS-001-AC1", "text": "满足需求"}],
            "attempt": 1,
        }
        self.l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})

    def _run(self, *, is_mock_mode: bool, changed_files: list[str], qa_config: dict | None = None):
        return run_level2_qa(
            self.task,
            self.ctx,
            self.l1,
            self.bundle,
            self.root,
            changed_files=changed_files,
            is_mock_mode=is_mock_mode,
            qa_config=qa_config,
        )

    def test_zero_files_or_missing_files_fail_in_mock_and_live(self) -> None:
        # mock 模式 0 文件必须 FAIL（禁止盲审假绿）。
        rep_zero = self._run(is_mock_mode=True, changed_files=[])
        self.assertEqual(rep_zero.decision, "FAIL", rep_zero.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep_zero.findings), rep_zero.model_dump())

        # mock 模式存在缺失文件必须 FAIL。
        rep_missing = self._run(
            is_mock_mode=True, changed_files=["game/src/systems/sys-001/missing.json"]
        )
        self.assertEqual(rep_missing.decision, "FAIL", rep_missing.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep_missing.findings), rep_missing.model_dump())

        # 真实 API 模式在调用模型前也必须对 0 文件确定性 FAIL（不触网）。
        rep_live_zero = self._run(
            is_mock_mode=False,
            changed_files=[],
            qa_config={"model": "qa", "api_key": "sk-local-test", "api_base": "https://qa.example/v1"},
        )
        self.assertEqual(rep_live_zero.decision, "FAIL", rep_live_zero.model_dump())
        self.assertTrue(any(f.result == "FAIL" for f in rep_live_zero.findings), rep_live_zero.model_dump())

    def test_mock_reviewer_marked_mock_and_real_file_pass(self) -> None:
        rel = "game/src/systems/sys-001/sys-001_system.json"
        fpath = self.root / rel
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(
            json.dumps({"req_id": "SYS-001", "transitions": [{"on_input": "IN_A", "set_state": {"ST_X": 1}}]}),
            encoding="utf-8",
        )
        rep = self._run(is_mock_mode=True, changed_files=[rel])
        self.assertEqual(rep.decision, "PASS", rep.model_dump())
        # mock 审阅必须显式带 mock 标记，绝不能被误认为真实异构 QA 模型。
        self.assertIn("mock", str(rep.reviewer_model).lower(), rep.model_dump())
        self.assertTrue(rep.findings, rep.model_dump())
        self.assertTrue(all(f.result == "PASS" for f in rep.findings), rep.model_dump())


if __name__ == "__main__":
    unittest.main()

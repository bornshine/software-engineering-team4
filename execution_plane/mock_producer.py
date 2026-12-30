from __future__ import annotations

import io
import json
import math
import re
import struct
import time
import wave
from pathlib import Path
from typing import Any, Dict, List
import yaml

from dataclasses import dataclass
from typing import Optional

from se_contracts.hashing import compute_file_sha256
from se_contracts.schemas import ArtifactFile, ArtifactManifest
from se_contracts.write_scope import is_path_allowed

from .integ_runtime import TASK_ID as _INTEG_RUNTIME_TASK_ID


@dataclass
class ProducerResult:
    ok: bool
    manifest: Optional[ArtifactManifest] = None
    error_message: str = ""
    api_calls: int = 0
    cost: float = 0.0
    runtime_sec: float = 0.0


WorkerResult = ProducerResult


def _mock_sys_transitions(
    states: List[str], events: List[str], inputs: List[str]
) -> List[Dict[str, Any]]:
    """生成与确定性验收场景语义一致的 mock 状态迁移规则表（仅使用契约内标识符）。"""
    rules: List[Dict[str, Any]] = []
    first_input = inputs[0] if inputs else None
    second_input = inputs[1] if len(inputs) > 1 else None
    first_event = events[0] if events else None
    if "ST_WATER_CURSE_STAGE" in states and first_input:
        # AC1 因果与确定性场景对齐：先误饮 0→1，再两次隐瞒 →3 并触发暴露。
        rules.append(
            {
                "on_event": "EVT_DRINK_RIVER_WATER",
                "when_state": {"ST_WATER_CURSE_STAGE": 0},
                "set_state": {"ST_WATER_CURSE_STAGE": 1},
            }
        )
        rules.append(
            {
                "on_input": first_input,
                "set_state": {"ST_WATER_CURSE_STAGE": "+1"},
                "clamp": {"ST_WATER_CURSE_STAGE": [0, 3]},
            }
        )
        if "EVT_DEBATE_EXPOSED" in events:
            rules.append(
                {
                    "on_input": first_input,
                    "when_state": {"ST_WATER_CURSE_STAGE": 3},
                    "emit_events": ["EVT_DEBATE_EXPOSED"],
                }
            )
        if second_input and "EVT_BREAK_CURSE" in events:
            rules.append(
                {
                    "on_input": second_input,
                    "set_state": {"ST_WATER_CURSE_STAGE": 0},
                    "emit_events": ["EVT_BREAK_CURSE"],
                }
            )
    if "ST_COURT_SUSPICION" in states and first_input:
        rules.append(
            {
                "on_input": first_input,
                "mode": "valid_proof",
                "set_state": {"ST_COURT_SUSPICION": "-15"},
                "clamp": {"ST_COURT_SUSPICION": [0, 100]},
            }
        )
        bad_rule: Dict[str, Any] = {
            "on_input": first_input,
            "mode": "bad_forged",
            "set_state": {"ST_COURT_SUSPICION": "+25"},
            "clamp": {"ST_COURT_SUSPICION": [0, 100]},
        }
        rules.append(bad_rule)
        if "EVT_DEBATE_EXPOSED" in events:
            # 需求：只有疑心值达到/超过 100 的当帧才暴露；45→70 等中间值
            # 不得触发。规则按顺序求值，此规则读取上一条 bad_rule 更新后的
            # 状态（clamp 后 >=100 等价于 ==100）。
            rules.append(
                {
                    "on_input": first_input,
                    "mode": "bad_forged",
                    "when_state": {"ST_COURT_SUSPICION": {"gte": 100}},
                    "emit_events": ["EVT_DEBATE_EXPOSED"],
                }
            )
    if not rules and first_event:
        # 通用项目：契约输入驱动实现发出其声明的首个业务事件（mode=normal 兼容正向无 mode 场景，
        # 同时让单事件离线反向场景以 mode=inhibited 精准验证事件抑制）。
        for inp in inputs:
            rules.append({"on_input": inp, "mode": "normal", "emit_events": [first_event]})
    return rules


def _build_silent_wav_bytes(duration_sec: float = 1.2, sample_rate: int = 16000) -> bytes:
    """生成合法的无削波单声道 WAV 音频字节，供 L1 音频长度与峰值检验。"""
    n_frames = max(1, int(duration_sec * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            sample = int(8000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _extract_max_chars(deliverable_spec: str) -> int:
    m = re.search(r"≤\s*(\d+)\s*字", deliverable_spec)
    return int(m.group(1)) if m else 120


def _nar_forbidden_lines(ctx: Dict[str, Any]) -> List[str]:
    """从叙事全局约束提取禁用样张原句（与 se_contracts/level1.py 同口径）。"""
    constraints = ctx.get("discipline_global_constraints") or {}
    if not isinstance(constraints, dict):
        return []
    tone = constraints.get("tone_samples") or {}
    examples = tone.get("forbidden_examples") or [] if isinstance(tone, dict) else []
    lines: List[str] = []
    for entry in examples:
        if isinstance(entry, dict):
            line = str(entry.get("line") or "")
            if line:
                lines.append(line)
    return lines


def _nar_safe_text(text: str, limit: int, forbidden_lines: List[str]) -> str:
    """生成非空、满足字数上限且不含禁用样张子串的叙事台词。"""
    max_len = max(1, int(limit or 1))

    def _forbidden(value: str) -> bool:
        return any(ban and ban in value for ban in forbidden_lines)

    candidate = str(text or "")[:max_len]
    if candidate and not _forbidden(candidate):
        return candidate
    for fallback in ("暂无文案", "（无文案）", "文案", "旁白", "无"):
        cand = fallback[:max_len]
        if cand and not _forbidden(cand):
            return cand
    for ch in "文案旁白无说明":
        if ch and not _forbidden(ch):
            return ch[:max_len]
    return "（无）"[:max_len]


MOCK_MARK = "MOCK PRODUCED"


def _mock_header(comment_prefix: str, title: str) -> str:
    """统一在 mock 产物头部标注 MOCK PRODUCED，保证可调试但不可发布。"""
    return f"{comment_prefix} {MOCK_MARK} — {title} (verification_mode=mock; not release-eligible)\n"


def _resolve_engine_id(ctx: Dict[str, Any]) -> str:
    """从任务上下文解析当前引擎插件 ID（优先技术档案，其次产物契约）。"""
    for key in ("tech_profile_excerpt", "tech_profile"):
        tp = ctx.get(key)
        if isinstance(tp, dict):
            eid = str(tp.get("engine_plugin_id") or "").strip().lower()
            if eid:
                return eid
    oc = ctx.get("output_contract")
    if isinstance(oc, dict):
        eid = str(oc.get("engine_plugin_id") or "").strip().lower()
        if eid:
            return eid
    return "web-canvas-ts"


def mock_output_paths(
    kind: str,
    req_id: str,
    *,
    audio_events: int = 0,
    engine_plugin_id: Optional[str] = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Required outputs and optional outputs of the production Mock adapter."""
    if kind == "TECH":
        from se_contracts.deliverable_specs import get_mock_tech_paths

        return get_mock_tech_paths(engine_plugin_id.strip().lower() if engine_plugin_id else None), ()
    slug = req_id.lower()
    if kind == "SYS" and req_id == _INTEG_RUNTIME_TASK_ID:
        # 联调包 mock 必需产出在精确写域内：入口 + index + 两个必备集成
        # 测试（静态门硬要求，缺一整包拒绝）。
        return ("game/src/main.js", "game/index.html"), (
            "game/tests/integration/runtime_integration.test.mjs",
            "game/tests/integration/main_dom_smoke.test.mjs",
        )
    if kind == "SYS":
        # The scenario runner needs the implementation. The unit stub is supplemental.
        return (f"game/src/systems/{slug}/{slug}_system.json",), (f"game/tests/systems/{slug}/{slug}_unit.json",)
    if kind == "NAR":
        return (f"game/data/narrative/{slug}/index.yaml",), ()
    if kind == "ART":
        root = f"game/assets/art/{slug}"
        return (f"{root}/index.yaml", *(f"{root}/{slug}_{idx:02d}.svg" for idx in range(1, 3))), ()
    if kind == "AUD":
        root = f"game/assets/audio/{slug}"
        return (f"{root}/index.yaml", *(f"{root}/{slug}_{idx:02d}.wav" for idx in range(1, max(1, audio_events) + 1))), ()
    raise ValueError(f"Unsupported Mock production kind: {kind}")


class MockWorker:
    """
    §7.4 确定性离线 MockWorker：
    - 秒级在尝试工作区独占目录产出符合 L1 检查规则的真实文件（代码/YAML/SVG/WAV）；
    - 支持注入越界写入、多次失败、场景争议、预算耗尽与合并构建失败，用于单测与看板演练。
    """

    mode = "mock"

    def __init__(self, role: str) -> None:
        self.role = role

    def run(self, ctx: Dict[str, Any], workdir: Path, timeout_sec: int) -> WorkerResult:
        started = time.perf_counter()
        task_id: str = ctx["task_id"]
        kind: str = ctx["kind"]
        attempt: int = int(ctx.get("attempt", 1))
        faults: List[str] = list(ctx.get("injected_faults", []))

        # 支持注入单次故障，例如 fail_attempt_1 / write_violation / scenario_dispute
        if "budget_spike" in faults:
            return WorkerResult(
                ok=True,
                manifest=ArtifactManifest(task_id=task_id, attempt=attempt, files=[], summary="spike", api_calls=99999, cost=9999.0),
                api_calls=99999,
                cost=9999.0,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        if "write_violation" in faults:
            rogue = workdir / "game" / "src" / "rogue_outside.txt"
            rogue.parent.mkdir(parents=True, exist_ok=True)
            rogue.write_text("illegal cross-directory write\n", encoding="utf-8")
            sha = compute_file_sha256(rogue)
            return WorkerResult(
                ok=True,
                manifest=ArtifactManifest(
                    task_id=task_id,
                    attempt=attempt,
                    files=[ArtifactFile(path="game/src/rogue_outside.txt", sha256=sha)],
                    summary="simulated out-of-scope write",
                    api_calls=1,
                    cost=0.01,
                ),
                api_calls=1,
                cost=0.01,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        if "scenario_dispute" in faults and f"scenario_dispute_resolved_{attempt}" not in faults:
            return WorkerResult(
                ok=True,
                manifest=ArtifactManifest(
                    task_id=task_id,
                    attempt=attempt,
                    files=[],
                    scenario_dispute={
                        "scenario_id": f"{task_id}-S01",
                        "reason": "作者质疑验收场景预期状态未考虑同帧破咒优先 ADR-001。",
                    },
                    summary="提出场景争议",
                    api_calls=1,
                    cost=0.01,
                ),
                api_calls=1,
                cost=0.01,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        if "worker_crash" in faults:
            return WorkerResult(
                ok=False,
                error_message="Mock 注入 Worker 进程异常退出",
                api_calls=1,
                cost=0.01,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        produced_files: List[Path] = []
        if kind == "TECH":
            produced_files = self._produce_tech(workdir, ctx)
        elif kind == "SYS":
            produced_files = self._produce_sys(workdir, ctx)
        elif kind == "NAR":
            produced_files = self._produce_nar(workdir, ctx)
        elif kind == "ART":
            produced_files = self._produce_art(workdir, ctx)
        elif kind == "AUD":
            produced_files = self._produce_aud(workdir, ctx)
        elif kind == "INTEG":
            produced_files = self._produce_integ(workdir, ctx)
        elif kind == "QA_FINAL":
            produced_files = []

        # QA_FINAL 的 writable_paths 为空，仅产出摘要，无文件写盘
        artifact_entries: List[ArtifactFile] = []
        for fpath in produced_files:
            rel = fpath.relative_to(workdir).as_posix()
            artifact_entries.append(
                ArtifactFile(
                    path=rel,
                    sha256=compute_file_sha256(fpath),
                    source_route="procedural" if kind in ("ART", "AUD") else None,
                )
            )

        return WorkerResult(
            ok=True,
            manifest=ArtifactManifest(
                task_id=task_id,
                attempt=attempt,
                files=artifact_entries,
                summary=(
                    f"[Mock] 已完成 {task_id} 第 {attempt} 次尝试产出（共 {len(artifact_entries)} 个文件）"
                    " verification_mode=mock; MOCK PRODUCED"
                ),
                api_calls=1,
                cost=0.02,
            ),
            api_calls=1,
            cost=0.02,
            runtime_sec=round(time.perf_counter() - started, 4),
        )

    def _write_text(self, workdir: Path, rel: str, content: str) -> Path:
        path = workdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def _produce_tech(self, workdir: Path, ctx: Dict[str, Any]) -> List[Path]:
        engine_id = _resolve_engine_id(ctx)
        if engine_id == "html5-web":
            return self._produce_tech_html5(workdir)
        if engine_id == "godot4-2d":
            return self._produce_tech_godot(workdir)
        return self._produce_tech_web_canvas_ts(workdir)

    # ------------------------------------------------------------------
    # html5-web：零构建原生 HTML5 + ES Module 入口 + 可执行 Node 工具脚本
    # ------------------------------------------------------------------
    def _produce_tech_html5(self, workdir: Path) -> List[Path]:
        html = (
            "<!doctype html>\n"
            '<html lang="zh-CN">\n'
            "  <head>\n"
            '    <meta charset="utf-8" />\n'
            '    <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
            "    <title>MOCK PRODUCED html5-web skeleton</title>\n"
            '    <link rel="stylesheet" href="./styles.css" />\n'
            "  </head>\n"
            "  <body>\n"
            "    <!-- MOCK PRODUCED — generated by MockWorker for designer debugging only "
            "(verification_mode=mock; not release-eligible) -->\n"
            '    <main id="app">\n'
            '      <canvas id="game-canvas" width="640" height="360"></canvas>\n'
            '      <p class="mock-banner">MOCK PRODUCED skeleton — 仅用于设计者调试，不可发布。</p>\n'
            "    </main>\n"
            '    <script type="module" src="./src/main.js"></script>\n'
            "  </body>\n"
            "</html>\n"
        )
        main_js = (
            _mock_header("//", "html5-web entry generated by MockWorker")
            + 'const TITLE = "MOCK PRODUCED html5-web skeleton";\n'
            "const gameState = {\n"
            "  frame: 0,\n"
            "  player: { x: 160, y: 120, vx: 0, vy: 0 },\n"
            "  collected: 0,\n"
            "  modules: [],\n"
            "  running: true,\n"
            "};\n"
            "\n"
            "function step(dt) {\n"
            "  gameState.frame += 1;\n"
            "  gameState.player.x = Math.max(0, Math.min(640, gameState.player.x + gameState.player.vx * dt));\n"
            "  gameState.player.y = Math.max(0, Math.min(360, gameState.player.y + gameState.player.vy * dt));\n"
            "  gameState.collected += 1;\n"
            "}\n"
            "\n"
            "function draw(ctx, canvas) {\n"
            "  ctx.clearRect(0, 0, canvas.width, canvas.height);\n"
            '  ctx.fillStyle = "#1f2428";\n'
            "  ctx.fillRect(0, 0, canvas.width, canvas.height);\n"
            '  ctx.fillStyle = "#f3ede0";\n'
            "  ctx.fillRect(gameState.player.x - 12, gameState.player.y - 12, 24, 24);\n"
            '  ctx.fillStyle = "#b83227";\n'
            '  ctx.font = "14px sans-serif";\n'
            "  ctx.fillText(`${TITLE} · frame ${gameState.frame}`, 16, 24);\n"
            "}\n"
            "\n"
            "export function startGame() {\n"
            '  if (typeof document === "undefined") return gameState;\n'
            '  const canvas = document.getElementById("game-canvas") || document.createElement("canvas");\n'
            "  canvas.width = canvas.width || 640;\n"
            "  canvas.height = canvas.height || 360;\n"
            '  const ctx = canvas.getContext("2d");\n'
            "  let last = performance.now();\n"
            "  const loop = (now) => {\n"
            "    const dt = Math.min(0.05, (now - last) / 1000);\n"
            "    last = now;\n"
            "    step(dt);\n"
            "    draw(ctx, canvas);\n"
            "    requestAnimationFrame(loop);\n"
            "  };\n"
            "  requestAnimationFrame(loop);\n"
            "  return gameState;\n"
            "}\n"
            "\n"
            'if (typeof window !== "undefined") {\n'
            "  window.__HTML5_GAME__ = { engine: \"html5-web\", title: TITLE, getState: () => gameState, startGame };\n"
            '  window.addEventListener("DOMContentLoaded", () => startGame());\n'
            "}\n"
            "\n"
            "export { gameState, step, draw };\n"
        )
        styles_css = (
            _mock_header("/*", "html5-web styles generated by MockWorker") + " */\n"
            ":root { color-scheme: dark; }\n"
            "body { margin: 0; background: #1f2428; color: #f3ede0; font-family: sans-serif; }\n"
            "#app { display: flex; flex-direction: column; align-items: center; gap: 12px; padding: 24px; }\n"
            "#game-canvas { border: 1px solid #b83227; image-rendering: pixelated; }\n"
            ".mock-banner { font-size: 13px; opacity: 0.8; }\n"
        )
        pkg = {
            "name": "mock-produced-html5-web",
            "version": "0.1.0",
            "private": True,
            "type": "module",
            "mock_produced": True,
            "verification_mode": "mock",
            "scripts": {
                "build": "node tools/build_check.mjs",
                "test": "node tools/run_smoke_tests.mjs",
                "replay": "node tools/scenario_replay.mjs",
            },
        }
        build_check = (
            _mock_header("//", "html5-web build check (mock skeleton)")
            + 'import fs from "node:fs";\n'
            'import path from "node:path";\n'
            'import { spawnSync } from "node:child_process";\n'
            'import { fileURLToPath } from "node:url";\n'
            "\n"
            'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
            "const errors = [];\n"
            'for (const rel of ["index.html", "src/main.js", "styles.css", "package.json"]) {\n'
            "  if (!fs.existsSync(path.join(root, rel))) errors.push(`缺少 ${rel}`);\n"
            "}\n"
            'const mainJs = path.join(root, "src", "main.js");\n'
            "if (fs.existsSync(mainJs)) {\n"
            '  const res = spawnSync(process.execPath, ["--check", mainJs], { encoding: "utf8" });\n'
            '  if (res.status !== 0) errors.push(`src/main.js 语法检查失败: ${(res.stderr || "").trim()}`);\n'
            "}\n"
            'console.log(JSON.stringify({ passed: errors.length === 0, engine: "html5-web", mock_produced: true, errors }));\n'
            "process.exit(errors.length ? 1 : 0);\n"
        )
        smoke_tests = (
            _mock_header("//", "html5-web smoke tests (mock skeleton)")
            + 'import fs from "node:fs";\n'
            'import path from "node:path";\n'
            'import { fileURLToPath } from "node:url";\n'
            "\n"
            'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
            "const errors = [];\n"
            'for (const rel of ["index.html", "src/main.js", "styles.css"]) {\n'
            "  if (!fs.existsSync(path.join(root, rel))) errors.push(`缺少 ${rel}`);\n"
            "}\n"
            'if (fs.existsSync(path.join(root, "index.html"))) {\n'
            '  const html = fs.readFileSync(path.join(root, "index.html"), "utf-8");\n'
            "  if (!/src=[\"']\\.\\/src\\/main\\.js[\"']/i.test(html)) errors.push(\"game/index.html 未引用 ./src/main.js\");\n"
            "}\n"
            'console.log(JSON.stringify({ passed: errors.length === 0, engine: "html5-web", mock_produced: true, errors }));\n'
            "process.exit(errors.length ? 1 : 0);\n"
        )
        replay = self._scenario_replay_mjs()
        return [
            self._write_text(workdir, "game/package.json", json.dumps(pkg, ensure_ascii=False, indent=2) + "\n"),
            self._write_text(workdir, "game/index.html", html),
            self._write_text(workdir, "game/src/main.js", main_js),
            self._write_text(workdir, "game/styles.css", styles_css),
            self._write_text(workdir, "game/tools/build_check.mjs", build_check),
            self._write_text(workdir, "game/tools/run_smoke_tests.mjs", smoke_tests),
            self._write_text(workdir, "game/tools/scenario_replay.mjs", replay),
        ]

    def _scenario_replay_mjs(self) -> str:
        return (
            _mock_header("//", "generic transitions scenario replay stub; E8 bootstrap injects the authoritative harness")
            + 'import fs from "node:fs";\n'
            'import path from "node:path";\n'
            'import { fileURLToPath } from "node:url";\n'
            "\n"
            'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
            "\n"
            "function loadSystem(reqId) {\n"
            '  const slug = String(reqId || "").toLowerCase();\n'
            "  const candidates = [\n"
            '    path.join(root, "src", "systems", slug, `${slug}_system.json`),\n'
            '    path.join(process.cwd(), "src", "systems", slug, `${slug}_system.json`),\n'
            "  ];\n"
            "  for (const file of candidates) {\n"
            '    if (fs.existsSync(file)) return JSON.parse(fs.readFileSync(file, "utf-8"));\n'
            "  }\n"
            "  return null;\n"
            "}\n"
            "\n"
            "function evaluate(scenario) {\n"
            "  const errors = [];\n"
            '  const reqId = String(scenario.req_id || "");\n'
            "  const impl = loadSystem(reqId);\n"
            "  if (!impl) {\n"
            "    return { passed: false, scenario_id: scenario.scenario_id, req_id: reqId, errors: [`缺少系统实现文件: ${reqId}`] };\n"
            "  }\n"
            "  const transitions = Array.isArray(impl.transitions) ? impl.transitions : [];\n"
            "  if (transitions.length === 0) {\n"
            "    return { passed: false, scenario_id: scenario.scenario_id, req_id: reqId, errors: [`系统实现 ${reqId} 缺少可执行 transitions`] };\n"
            "  }\n"
            "  const state = { ...(scenario.initial_state || {}) };\n"
            "  const emitted = [];\n"
            "  for (const step of scenario.steps || []) {\n"
            "    for (const act of step.actions || []) {\n"
            "      for (const rule of transitions) {\n"
            "        if (rule.on_input && rule.on_input !== act.input) continue;\n"
            "        if (rule.on_event && rule.on_event !== act.inject_event) continue;\n"
            "        if (rule.mode && rule.mode !== act.mode) continue;\n"
            "        let matched = true;\n"
            "        for (const [k, v] of Object.entries(rule.when_state || {})) {\n"
            "          if (state[k] !== v) { matched = false; break; }\n"
            "        }\n"
            "        if (!matched) continue;\n"
            "        for (const [k, expr] of Object.entries(rule.set_state || {})) {\n"
            '          if (typeof expr === "string" && (expr.startsWith("+") || expr.startsWith("-"))) {\n'
            "            const cur = Number(state[k] ?? 0);\n"
            "            let nxt = cur + Number(expr);\n"
            "            const bounds = rule.clamp && rule.clamp[k];\n"
            "            if (Array.isArray(bounds) && bounds.length === 2) nxt = Math.max(bounds[0], Math.min(bounds[1], nxt));\n"
            "            state[k] = nxt;\n"
            "          } else {\n"
            "            state[k] = expr;\n"
            "          }\n"
            "        }\n"
            "        const evs = Array.isArray(rule.emit_events) ? rule.emit_events : rule.emit_event ? [rule.emit_event] : [];\n"
            "        for (const ev of evs) emitted.push(String(ev));\n"
            "      }\n"
            "    }\n"
            "  }\n"
            "  const expect = scenario.expect || {};\n"
            "  for (const [k, v] of Object.entries(expect.final_state || {})) {\n"
            "    if (state[k] !== v) errors.push(`期望 ${k}=${JSON.stringify(v)}，实际=${JSON.stringify(state[k])}`);\n"
            "  }\n"
            "  for (const ev of expect.events_include || []) if (!emitted.includes(ev)) errors.push(`期望触发事件 ${ev} 未触发`);\n"
            "  for (const ev of expect.events_exclude || []) if (emitted.includes(ev)) errors.push(`禁用事件 ${ev} 被错误触发`);\n"
            "  return { passed: errors.length === 0, scenario_id: scenario.scenario_id, req_id: reqId, final_state: state, emitted_events: emitted, errors };\n"
            "}\n"
            "\n"
            "const scenPath = process.argv[2];\n"
            "if (!scenPath) {\n"
            '  console.log(JSON.stringify({ passed: false, scenario_id: "", req_id: "", errors: ["缺少 scenario/v1 文件路径参数"] }));\n'
            "  process.exit(0);\n"
            "}\n"
            "let scenario;\n"
            "try {\n"
            '  scenario = JSON.parse(fs.readFileSync(scenPath, "utf-8"));\n'
            "} catch (err) {\n"
            '  console.log(JSON.stringify({ passed: false, scenario_id: "", req_id: "", errors: [`无法解析场景 JSON: ${err.message}`] }));\n'
            "  process.exit(0);\n"
            "}\n"
            "console.log(JSON.stringify(evaluate(scenario)));\n"
        )

    # ------------------------------------------------------------------
    # web-canvas-ts：TS 入口 + tsconfig + node:test 契约测试
    # ------------------------------------------------------------------
    def _produce_tech_web_canvas_ts(self, workdir: Path) -> List[Path]:
        html = (
            "<!doctype html>\n"
            '<html lang="zh-CN">\n'
            "  <head>\n"
            '    <meta charset="utf-8" />\n'
            "    <title>MOCK PRODUCED web-canvas-ts skeleton</title>\n"
            "  </head>\n"
            "  <body>\n"
            "    <!-- MOCK PRODUCED — generated by MockWorker for designer debugging only "
            "(verification_mode=mock; not release-eligible) -->\n"
            '    <canvas id="game-canvas" width="640" height="360"></canvas>\n'
            '    <script type="module" src="./src/main.ts"></script>\n'
            "  </body>\n"
            "</html>\n"
        )
        main_ts = (
            _mock_header("//", "web-canvas-ts entry generated by MockWorker")
            + "export interface PlayerState { x: number; y: number; vx: number; vy: number; }\n"
            "export interface GameState { frame: number; player: PlayerState; score: number; running: boolean; }\n"
            "\n"
            "export const createGameState = (): GameState => ({\n"
            "  frame: 0,\n"
            "  player: { x: 160, y: 120, vx: 0, vy: 0 },\n"
            "  score: 0,\n"
            "  running: true,\n"
            "});\n"
            "\n"
            "export function updateGame(state: GameState, dt: number): GameState {\n"
            "  state.frame += 1;\n"
            "  state.player.x = Math.max(0, Math.min(640, state.player.x + state.player.vx * dt));\n"
            "  state.player.y = Math.max(0, Math.min(360, state.player.y + state.player.vy * dt));\n"
            "  state.score += 1;\n"
            "  return state;\n"
            "}\n"
            "\n"
            "export function renderGame(\n"
            "  ctx: CanvasRenderingContext2D,\n"
            "  state: GameState,\n"
            "  width: number,\n"
            "  height: number,\n"
            "): void {\n"
            "  ctx.clearRect(0, 0, width, height);\n"
            '  ctx.fillStyle = "#1f2428";\n'
            "  ctx.fillRect(0, 0, width, height);\n"
            '  ctx.fillStyle = "#f3ede0";\n'
            "  ctx.fillRect(state.player.x - 12, state.player.y - 12, 24, 24);\n"
            "}\n"
            "\n"
            "export function startGame(): GameState {\n"
            "  const state = createGameState();\n"
            '  if (typeof document === "undefined") return state;\n'
            '  const canvas = document.getElementById("game-canvas") as HTMLCanvasElement | null;\n'
            '  if (!canvas) return state;\n'
            '  const ctx = canvas.getContext("2d");\n'
            "  let last = performance.now();\n"
            "  const loop = (now: number): void => {\n"
            "    const dt = Math.min(0.05, (now - last) / 1000);\n"
            "    last = now;\n"
            "    updateGame(state, dt);\n"
            "    if (ctx) renderGame(ctx, state, canvas.width, canvas.height);\n"
            "    requestAnimationFrame(loop);\n"
            "  };\n"
            "  requestAnimationFrame(loop);\n"
            "  return state;\n"
            "}\n"
        )
        tsconfig = {
            "compilerOptions": {
                "target": "ES2020",
                "module": "ESNext",
                "moduleResolution": "Bundler",
                "strict": True,
                "noEmit": True,
                "lib": ["ES2020", "DOM"],
            },
            "include": ["src/**/*.ts"],
        }
        pkg = {
            "name": "mock-produced-web-canvas-ts",
            "version": "0.1.0",
            "private": True,
            "type": "module",
            "mock_produced": True,
            "verification_mode": "mock",
            "scripts": {
                "build": "node tools/build_check.mjs",
                "test": "node tools/run_smoke_tests.mjs",
                "replay": "node tools/scenario_replay.mjs",
            },
        }
        test_mjs = (
            _mock_header("//", "web-canvas-ts replay contract test (mock skeleton)")
            + 'import test from "node:test";\n'
            'import assert from "node:assert/strict";\n'
            'import fs from "node:fs";\n'
            'import path from "node:path";\n'
            'import { fileURLToPath } from "node:url";\n'
            "\n"
            'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
            "\n"
            'test("mock skeleton files exist", () => {\n'
            '  assert.ok(fs.existsSync(path.join(root, "package.json")));\n'
            '  assert.ok(fs.existsSync(path.join(root, "tsconfig.json")));\n'
            '  assert.ok(fs.existsSync(path.join(root, "src", "main.ts")));\n'
            "});\n"
        )
        build_check = (
            _mock_header("//", "web-canvas-ts build check (mock skeleton)")
            + 'import fs from "node:fs";\n'
            'import path from "node:path";\n'
            'import { fileURLToPath } from "node:url";\n'
            "\n"
            'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
            "const errors = [];\n"
            'for (const rel of ["package.json", "tsconfig.json", "index.html", "src/main.ts", "tests/replay.test.mjs"]) {\n'
            "  if (!fs.existsSync(path.join(root, rel))) errors.push(`缺少 ${rel}`);\n"
            "}\n"
            'try { JSON.parse(fs.readFileSync(path.join(root, "tsconfig.json"), "utf-8")); } catch (err) { errors.push(`tsconfig.json 无效: ${err.message}`); }\n'
            'console.log(JSON.stringify({ passed: errors.length === 0, engine: "web-canvas-ts", mock_produced: true, errors }));\n'
            "process.exit(errors.length ? 1 : 0);\n"
        )
        smoke_tests = (
            _mock_header("//", "web-canvas-ts smoke tests (mock skeleton)")
            + 'import fs from "node:fs";\n'
            'import path from "node:path";\n'
            'import { fileURLToPath } from "node:url";\n'
            "\n"
            'const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");\n'
            "const errors = [];\n"
            'for (const rel of ["index.html", "src/main.ts", "tests/replay.test.mjs"]) {\n'
            "  if (!fs.existsSync(path.join(root, rel))) errors.push(`缺少 ${rel}`);\n"
            "}\n"
            'console.log(JSON.stringify({ passed: errors.length === 0, engine: "web-canvas-ts", mock_produced: true, errors }));\n'
            "process.exit(errors.length ? 1 : 0);\n"
        )
        return [
            self._write_text(workdir, "game/package.json", json.dumps(pkg, ensure_ascii=False, indent=2) + "\n"),
            self._write_text(workdir, "game/tsconfig.json", json.dumps(tsconfig, ensure_ascii=False, indent=2) + "\n"),
            self._write_text(workdir, "game/index.html", html),
            self._write_text(workdir, "game/src/main.ts", main_ts),
            self._write_text(workdir, "game/tests/replay.test.mjs", test_mjs),
            self._write_text(workdir, "game/tools/build_check.mjs", build_check),
            self._write_text(workdir, "game/tools/run_smoke_tests.mjs", smoke_tests),
            self._write_text(workdir, "game/tools/scenario_replay.mjs", self._scenario_replay_mjs()),
        ]

    # ------------------------------------------------------------------
    # godot4-2d：project.godot + 主场景 + GDScript 入口 + 无头工具脚本
    # ------------------------------------------------------------------
    def _produce_tech_godot(self, workdir: Path) -> List[Path]:
        project_godot = (
            "; MOCK PRODUCED — Godot 4 skeleton generated by MockWorker "
            "(verification_mode=mock; not release-eligible)\n"
            "config_version=5\n"
            "\n"
            "[application]\n"
            'config/name="MOCK PRODUCED Godot Skeleton"\n'
            'run/main_scene="res://scenes/main.tscn"\n'
            "\n"
            "[display]\n"
            "window/size/viewport_width=1280\n"
            "window/size/viewport_height=720\n"
        )
        main_tscn = (
            "; MOCK PRODUCED — main scene generated by MockWorker\n"
            "[gd_scene load_steps=2 format=3]\n"
            "\n"
            '[ext_resource type="Script" path="res://src/main.gd" id="1_main"]\n'
            "\n"
            '[node name="Main" type="Node2D"]\n'
            'script = ExtResource("1_main")\n'
        )
        main_gd = (
            _mock_header("#", "Godot 4 entry generated by MockWorker")
            + "extends Node2D\n"
            "\n"
            "var frame_count: int = 0\n"
            "var player_position: Vector2 = Vector2(160, 120)\n"
            "var score: int = 0\n"
            "\n"
            "func _ready() -> void:\n"
            '    print("MOCK PRODUCED Godot skeleton ready")\n'
            "\n"
            "func _process(delta: float) -> void:\n"
            "    frame_count += 1\n"
            "    player_position.x = clamp(player_position.x + 60.0 * delta, 0.0, 1280.0)\n"
            "    queue_redraw()\n"
            "\n"
            "func _draw() -> void:\n"
            '    draw_rect(Rect2(player_position, Vector2(24, 24)), Color("#f3ede0"))\n'
        )
        pkg = {
            "name": "mock-produced-godot4-2d",
            "version": "0.1.0",
            "private": True,
            "mock_produced": True,
            "verification_mode": "mock",
            "description": "MOCK PRODUCED metadata only; Godot project uses no npm build chain",
            "scripts": {
                "build": "godot --headless --path . --editor --quit",
                "test": "godot --headless --path . --script res://tools/run_unit_tests.gd",
            },
        }
        tool_bodies = {
            "game/tools/scenario_replay.gd": (
                _mock_header("#", "Godot scenario replay stub generated by MockWorker")
                + "extends SceneTree\n\n"
                "func _init() -> void:\n"
                '    print(JSON.stringify({"passed": false, "mock_produced": true, "errors": ["mock replay stub"]}))\n'
                "    quit(0)\n"
            ),
            "game/tools/run_unit_tests.gd": (
                _mock_header("#", "Godot unit test stub generated by MockWorker")
                + "extends SceneTree\n\n"
                "func _init() -> void:\n"
                '    var required := ["res://project.godot", "res://scenes/main.tscn", "res://src/main.gd"]\n'
                "    for rel in required:\n"
                "        if not FileAccess.file_exists(rel):\n"
                '            print("missing: ", rel)\n'
                "            quit(1)\n"
                "            return\n"
                '    print("MOCK PRODUCED unit test stub ok")\n'
                "    quit(0)\n"
            ),
            "game/tools/perf_probe.gd": (
                _mock_header("#", "Godot perf probe stub generated by MockWorker")
                + "extends SceneTree\n\n"
                "func _init() -> void:\n"
                '    print(JSON.stringify({"passed": true, "mock_produced": true, "worst_frame_ms": 16.6}))\n'
                "    quit(0)\n"
            ),
            "game/tools/save_load_check.gd": (
                _mock_header("#", "Godot save/load check stub generated by MockWorker")
                + "extends SceneTree\n\n"
                "func _init() -> void:\n"
                '    print(JSON.stringify({"passed": true, "mock_produced": true}))\n'
                "    quit(0)\n"
            ),
        }
        created = [
            self._write_text(workdir, "game/package.json", json.dumps(pkg, ensure_ascii=False, indent=2) + "\n"),
            self._write_text(workdir, "game/project.godot", project_godot),
            self._write_text(workdir, "game/scenes/main.tscn", main_tscn),
            self._write_text(workdir, "game/src/main.gd", main_gd),
        ]
        for rel, body in tool_bodies.items():
            created.append(self._write_text(workdir, rel, body))
        return created

    def _produce_integ_runtime(self, workdir: Path, ctx: Dict[str, Any]) -> List[Path]:
        """联调包 mock 产出：写域内入口/index/集成测试，形状对齐正式口径。

        产物同时满足 real-entry/v1 静态门（game-start/game-state 精确状态、
        动态更新接线）与共享规则运行时引用门（import platform/rule_runtime.mjs）。
        """
        main_js = (
            _mock_header("//", "INTEG-RUNTIME entry generated by MockWorker")
            + 'import { createRuntime } from "./platform/rule_runtime.mjs";\n'
            + "export { createRuntime };\n"
            "export const systems = [];\n"
            "export function adaptPoll(entries, state) {\n"
            "  return entries.map((entry) => {\n"
            "    state.nextSeq = Math.max(state.nextSeq || 0, (entry.seq || 0) + 1);\n"
            "    return { input: entry.id, seq: entry.seq };\n"
            "  });\n"
            "}\n"
            "export function resolveAssetPath(file) {\n"
            '  return String(file || "").replace(/^game\\//, "");\n'
            "}\n"
            "export function selectFeedback(items, state, eventId) {\n"
            "  return (items || []).filter((item) => {\n"
            "    const when = item.when || {};\n"
            "    const binds = item.binds || {};\n"
            "    if (when.event_trigger) return when.event_trigger.event_id === eventId;\n"
            "    if (binds.event_trigger) return binds.event_trigger.event_id === eventId;\n"
            "    const cond = when.state_condition;\n"
            "    if (cond) return (cond.values || []).includes(state[cond.state_id]);\n"
            "    if (binds.state_id) return state[binds.state_id] === binds.value;\n"
            "    return false;\n"
            "  });\n"
            "}\n"
            "export function startGame() {\n"
            '  if (typeof document === "undefined") return { systems, started: false };\n'
            "  let progress = 0;\n"
            '  if (typeof document.querySelector === "function") {\n'
            "    const btn = document.querySelector('[data-testid=\"game-start\"]');\n"
            "    const stateEl = document.querySelector('[data-testid=\"game-state\"]');\n"
            "    if (btn && stateEl) {\n"
            '      stateEl.dataset.gameState = "playing";\n'
            '      btn.addEventListener("click", () => {\n'
            "        progress += 1;\n"
            "        const nextState = progress >= 1 ? \"won\" : \"playing\";\n"
            "        stateEl.dataset.gameState = nextState;\n"
            "      });\n"
            "    }\n"
            "  }\n"
            "  return { systems, started: true };\n"
            "}\n"
            'if (typeof window !== "undefined" && typeof document !== "undefined") {\n'
            '  window.addEventListener("DOMContentLoaded", () => startGame());\n'
            "}\n"
        )
        index_html = (
            "<!doctype html>\n"
            '<html lang="zh-CN">\n'
            "  <head>\n"
            '    <meta charset="utf-8" />\n'
            "    <title>MOCK PRODUCED runtime</title>\n"
            "  </head>\n"
            "  <body>\n"
            f"    <!-- {MOCK_MARK} INTEG-RUNTIME (verification_mode=mock; not release-eligible) -->\n"
            '    <main id="app"></main>\n'
            '    <button data-testid="game-start" type="button">开始</button>\n'
            '    <output data-testid="game-state" data-game-state="playing"></output>\n'
            '    <script type="module" src="./src/main.js"></script>\n'
            "  </body>\n"
            "</html>\n"
        )
        test_mjs = (
            _mock_header("//", "INTEG-RUNTIME integration test generated by MockWorker")
            + 'import { existsSync, readFileSync } from "node:fs";\n'
            'import { adaptPoll, resolveAssetPath, selectFeedback } from "../../src/main.js";\n'
            # 与正式口径一致：只加载真实 *_system.json，禁内嵌自造声明
            # （静态门假声明检查）；mock 环境声明文件可能不在候选树内，
            # 存在才解析校验形状。
            "const loadDecl = (rel) => {\n"
            "  const url = new URL(rel, import.meta.url);\n"
            '  return existsSync(url) ? JSON.parse(readFileSync(url, "utf8")) : null;\n'
            "};\n"
            'const sys001 = loadDecl("../../src/systems/sys-001/sys-001_system.json");\n'
            'const sys002 = loadDecl("../../src/systems/sys-002/sys-002_system.json");\n'
            "for (const decl of [sys001, sys002]) {\n"
            "  if (decl && !Array.isArray(decl.transitions)) process.exit(1);\n"
            "}\n"
            "const state = { ST_EXAMPLE: 1, nextSeq: 0 };\n"
            'const adapted = adaptPoll([{ id: "IN_EXAMPLE", seq: 1 }], state);\n'
            'if (adapted[0].input !== "IN_EXAMPLE" || adapted[0].seq !== 1) process.exit(1);\n'
            'if (resolveAssetPath("game/assets/art/x.svg") !== "assets/art/x.svg") process.exit(1);\n'
            "const picked = selectFeedback(\n"
            '  [{ line_id: "L1", when: { state_condition: { state_id: "ST_EXAMPLE", values: [1] } } }],\n'
            "  state, null);\n"
            "if (picked.length !== 1) process.exit(1);\n"
            'console.log("integ runtime mock integration ok");\n'
        )
        smoke_mjs = (
            _mock_header("//", "INTEG-RUNTIME DOM smoke generated by MockWorker")
            + "globalThis.window = { addEventListener() {} };\n"
            "globalThis.document = {};\n"
            "globalThis.fetch = async () => ({ ok: true, json: async () => ({}) });\n"
            'const main = await import("../../src/main.js");\n'
            "const started = main.startGame();\n"
            "if (!started || started.started !== true) process.exit(1);\n"
            'console.log("integ runtime mock dom smoke ok");\n'
        )
        return [
            self._write_text(workdir, "game/src/main.js", main_js),
            self._write_text(workdir, "game/index.html", index_html),
            self._write_text(
                workdir,
                "game/tests/integration/runtime_integration.test.mjs", test_mjs),
            self._write_text(
                workdir,
                "game/tests/integration/main_dom_smoke.test.mjs", smoke_mjs),
        ]

    def _produce_sys(self, workdir: Path, ctx: Dict[str, Any]) -> List[Path]:
        if ctx.get("task_id") == _INTEG_RUNTIME_TASK_ID:
            return self._produce_integ_runtime(workdir, ctx)
        req = ctx["requirement"]
        req_id: str = req["req_id"]
        (impl_rel,), (unit_rel,) = mock_output_paths("SYS", req_id)
        impl_path = workdir / impl_rel
        impl_path.parent.mkdir(parents=True, exist_ok=True)

        # 生成合法的状态机数据描述与规则实现（只包含契约登记的 ST_/EVT_/IN_ 标识符）
        states = [s["id"] for s in ctx.get("state_event_contract", {}).get("states", [])]
        events = [e["id"] for e in ctx.get("state_event_contract", {}).get("events", [])]
        inputs = [i["id"] for i in ctx.get("state_event_contract", {}).get("inputs", [])]

        impl_data = {
            "req_id": req_id,
            "title": req["title"],
            "states": states,
            "events": events,
            "inputs": inputs,
            # 声明可执行的通用数据驱动状态迁移规则（mock 实现，头部 MOCK PRODUCED 语义由 summary/字段标记）
            "transitions": _mock_sys_transitions(states, events, inputs),
            "mock_produced": True,
            "verification_mode": "mock",
            "business_rules": req.get("business_rules", []),
            "edge_cases": req.get("edge_cases", []),
            "adr_followed": [a["adr_id"] for a in ctx.get("adr_entries", [])],
            # 默认支持从需求原文参数驱动行为（包括 v1.1.0 阈值变更）
            "rule_params": {"suspicion_warn_threshold": 50 if "50" in "".join(req.get("business_rules", [])) else 60},
        }
        impl_path.write_text(json.dumps(impl_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if "writable_paths" in ctx and not is_path_allowed(unit_rel, ctx["writable_paths"]):
            return [impl_path]
        unit_path = workdir / unit_rel
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(
            json.dumps({"req_id": req_id, "self_check": "passed"}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return [impl_path, unit_path]

    def _produce_nar(self, workdir: Path, ctx: Dict[str, Any]) -> List[Path]:
        req = ctx["requirement"]
        req_id: str = req["req_id"]
        (index_rel,), _ = mock_output_paths("NAR", req_id)
        idx_file = workdir / index_rel
        idx_file.parent.mkdir(parents=True, exist_ok=True)

        limit = _extract_max_chars(str(req.get("deliverable_spec") or ""))
        forbidden_lines = _nar_forbidden_lines(ctx)
        items: List[Dict[str, Any]] = []
        seq = 1
        contract = ctx.get("state_event_contract") or {}
        contract_states = [
            st for st in (contract.get("states") or [])
            if isinstance(st, dict) and st.get("id")
        ]
        covered_state_ids: set[str] = set()
        covered_event_ids: set[str] = set()
        for st in contract_states:
            st_id = str(st["id"])
            covered_state_ids.add(st_id)
            if "0..3" in st.get("value_type", ""):
                vals = [1, 2, 3]
            else:
                vals = [10, 50, 85]
            for v in vals:
                txt = _nar_safe_text(
                    f"此间因果印记已至第{v}阶，殿前一言一行皆须谨慎。",
                    limit,
                    forbidden_lines,
                )
                items.append(
                    {
                        "line_id": f"{req_id}-L{seq:02d}",
                        "req_id": req_id,
                        "speaker": "旁白",
                        "text": txt,
                        "when": {"state_condition": {"state_id": st_id, "values": [v]}},
                        "order": seq,
                    }
                )
                seq += 1
        # requirement 声明但被 payload 过滤遗漏的链接状态也要覆盖，避免 NAR.INDEX.COVERAGE 失败。
        for raw_st in req.get("linked_state_ids") or []:
            st_id = str(raw_st or "").strip()
            if not st_id or st_id in covered_state_ids:
                continue
            covered_state_ids.add(st_id)
            items.append(
                {
                    "line_id": f"{req_id}-L{seq:02d}",
                    "req_id": req_id,
                    "speaker": "旁白",
                    "text": _nar_safe_text("暂无文案", limit, forbidden_lines),
                    "when": {"state_condition": {"state_id": st_id, "values": [1]}},
                    "order": seq,
                }
            )
            seq += 1
        for raw_ev in req.get("trigger_event_ids") or []:
            ev = str(raw_ev or "").strip()
            if not ev or ev in covered_event_ids:
                continue
            covered_event_ids.add(ev)
            items.append(
                {
                    "line_id": f"{req_id}-L{seq:02d}",
                    "req_id": req_id,
                    "speaker": "旁白",
                    "text": _nar_safe_text(f"仪轨既定，应象而行（触发 {ev}）。", limit, forbidden_lines),
                    "when": {"event_trigger": {"event_id": ev}},
                    "order": seq,
                }
            )
            seq += 1
        if not items:
            # 纯文案/无状态事件绑定任务（如 NAR-COPY-GUIDE 等）也必须产出一条
            # 严格满足 NAR.L1.v1 的静态条目：NAR index.yaml 要求非空 items 列表；
            # 不伪造未登记的 ST_/EVT_ 标识符，无真实契约状态时 when 使用 {}。
            when: Dict[str, Any] = {}
            if contract_states:
                when = {
                    "state_condition": {
                        "state_id": str(contract_states[0]["id"]),
                        "values": [1],
                    }
                }
            items.append(
                {
                    "line_id": f"{req_id}-L01",
                    "req_id": req_id,
                    "speaker": "旁白",
                    "text": _nar_safe_text("暂无文案", limit, forbidden_lines),
                    "when": when,
                    "order": 1,
                }
            )

        idx_file.write_text(yaml.safe_dump({"items": items}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return [idx_file]

    def _produce_art(self, workdir: Path, ctx: Dict[str, Any]) -> List[Path]:
        req = ctx["requirement"]
        req_id: str = req["req_id"]
        required, _ = mock_output_paths("ART", req_id)
        index_rel, *asset_paths = required
        idx_file = workdir / index_rel
        idx_file.parent.mkdir(parents=True, exist_ok=True)

        palette_dict = ctx.get("discipline_global_constraints", {}).get("color_palette", {})
        colors = list(palette_dict.values()) or ["#F3EDE0", "#1F2428", "#B83227", "#2E6F7E"]
        bg = colors[0]
        ink = colors[1] if len(colors) > 1 else colors[0]
        accent = colors[2] if len(colors) > 2 else ink
        curse = colors[3] if len(colors) > 3 else accent

        items: List[Dict[str, Any]] = []
        created: List[Path] = []
        base_frame_id = f"{req.get('reuse_group') or req_id}-BASE"
        for idx, asset_rel in enumerate(asset_paths, start=1):
            svg_path = workdir / asset_rel
            opacity = round(0.35 + idx * 0.25, 2)
            svg_text = (
                f'<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">\n'
                f'  <rect width="256" height="256" fill="{bg}" />\n'
                f'  <circle cx="128" cy="128" r="{42 + idx * 14}" fill="{curse}" fill-opacity="{opacity}" stroke="{ink}" stroke-width="4" />\n'
                f'  <circle cx="128" cy="128" r="18" fill="{accent}" fill-opacity="0.85" />\n'
                f"</svg>\n"
            )
            svg_path.write_text(svg_text, encoding="utf-8")
            created.append(svg_path)
            entry: Dict[str, Any] = {
                "asset_id": f"{req_id}-A{idx:02d}",
                "req_id": req_id,
                "file": asset_rel,
                "kind": "vector",
                "size_px": [256, 256],
            }
            if req.get("reuse_group"):
                entry["reuse_group"] = req["reuse_group"]
                entry["base_frame_id"] = base_frame_id
            if req.get("linked_state_ids"):
                entry["binds"] = {"state_id": req["linked_state_ids"][0], "value": idx}
            items.append(entry)

        idx_file.write_text(yaml.safe_dump({"items": items}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        created.append(idx_file)
        return created

    def _produce_aud(self, workdir: Path, ctx: Dict[str, Any]) -> List[Path]:
        req = ctx["requirement"]
        req_id: str = req["req_id"]
        triggers = req.get("trigger_event_ids", []) or [None]
        required, _ = mock_output_paths("AUD", req_id, audio_events=len(triggers))
        index_rel, *audio_paths = required
        idx_file = workdir / index_rel
        idx_file.parent.mkdir(parents=True, exist_ok=True)

        spec_text = req.get("deliverable_spec", "")
        m = re.search(r"(\d+(?:\.\d+)?)\s*s", spec_text)
        target_dur = float(m.group(1)) if m else 1.2

        created: List[Path] = []
        items: List[Dict[str, Any]] = []
        for idx, (audio_rel, ev) in enumerate(zip(audio_paths, triggers, strict=True), start=1):
            wav_path = workdir / audio_rel
            wav_path.write_bytes(_build_silent_wav_bytes(duration_sec=target_dur))
            created.append(wav_path)
            entry: Dict[str, Any] = {
                "asset_id": f"{req_id}-S{idx:02d}",
                "req_id": req_id,
                "file": audio_rel,
                "kind": "sfx",
                "duration_sec": target_dur,
            }
            if ev:
                entry["binds"] = {"event_trigger": {"event_id": ev}}
            items.append(entry)

        idx_file.write_text(yaml.safe_dump({"items": items}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        created.append(idx_file)
        return created

    def _produce_integ(self, workdir: Path, ctx: Dict[str, Any]) -> List[Path]:
        gdd_mod = ctx.get("gdd_module") or {}
        requirement = ctx.get("requirement") or {}
        raw_candidates = [
            gdd_mod.get("gdd_id") if isinstance(gdd_mod, dict) else None,
            ctx.get("gdd_ref"),
            requirement.get("gdd_ref") if isinstance(requirement, dict) else None,
            requirement.get("gdd_id") if isinstance(requirement, dict) else None,
            requirement.get("module_id") if isinstance(requirement, dict) else None,
            requirement.get("req_id") if isinstance(requirement, dict) else None,
            ctx.get("module_id"),
            ctx.get("req_id"),
            ctx.get("task_id"),
            requirement.get("task_id") if isinstance(requirement, dict) else None,
        ]
        gdd_id = "GDD-M01"
        for raw_candidate in raw_candidates:
            text = str(raw_candidate or "").strip()
            if not text:
                continue
            matched = re.search(r"GDD-[A-Za-z0-9][A-Za-z0-9._-]*", text)
            if matched:
                gdd_id = matched.group(0)
                break
            matched_short = re.search(r"(?:^|[-_])(M\d+)(?:$|[-_])", text)
            if matched_short:
                gdd_id = f"GDD-{matched_short.group(1)}"
                break
        slug = gdd_id.lower()
        mod_dir = workdir / "game" / "src" / "modules" / slug
        tst_dir = workdir / "game" / "tests" / "integration" / slug
        mod_dir.mkdir(parents=True, exist_ok=True)
        tst_dir.mkdir(parents=True, exist_ok=True)

        events = [
            e["id"] for e in ((ctx.get("state_event_contract") or {}).get("events") or [])
            if isinstance(e, dict) and e.get("id")
        ]
        manifest_path = mod_dir / "module_binding.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "gdd_id": gdd_id,
                    "bound_events": events,
                    "children": [c["task_id"] for c in ctx["requirement"].get("child_deliverables", [])],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        integ_test = tst_dir / "integration_check.json"
        integ_test.write_text(
            json.dumps({"gdd_id": gdd_id, "verified_events": events}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return [manifest_path, integ_test]

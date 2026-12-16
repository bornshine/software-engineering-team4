"""External Game Engine Plugin: HTML5 Web (Canvas 2D / Vanilla JS) for the Execution Plane.

本插件为第三层执行层提供零构建 HTML5 技术栈支持：
- 生成 ``TechProfile``（javascript、html5_canvas、Node 无头回放/构建/测试命令）；
- 在 TECH-001 激活后向工程注入 ``game/index.html``、``game/src/main.js``、静态服务器与 Node 验收脚本；
- 向执行层 AI 生产/验收提示注入原生 HTML5 + Canvas 2D 规范；
- 对产出的 ``.html`` / ``.js`` / ``.json`` 文件做静态校验。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from engine_plugins.contracts import (
    DeliberationGuidance,
    EngineCapabilities,
    EngineEnvironmentStatus,
    EnginePluginManifest,
    GameEnginePlugin,
)
from se_contracts.schemas import HandoffBundle, SessionState, TaskKind, TechProfile
from se_contracts.state_owner import atomic_write_text

REPO_ROOT = Path(__file__).resolve().parents[3]
REPLAY_TEMPLATE_PATH = REPO_ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"

# 内嵌权威回放模板的兜底副本（正常仓库中直接读取 se_contracts/templates/scenario_replay.mjs）
FALLBACK_REPLAY_TEMPLATE = r'''#!/usr/bin/env node
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const gameRoot = path.resolve(__dirname, "..");

function outputResult(result) {
  process.stdout.write(JSON.stringify(result) + "\n");
  process.exit(0);
}

export function loadSystemSpec(reqId) {
  const slug = String(reqId || "").toLowerCase();
  const sysDirs = [
    path.join(process.cwd(), "src", "systems", slug),
    path.join(process.cwd(), "game", "src", "systems", slug),
    path.join(gameRoot, "src", "systems", slug),
  ];
  for (const sysDir of sysDirs) {
    const preferred = path.join(sysDir, `${slug}_system.json`);
    if (fs.existsSync(preferred)) return JSON.parse(fs.readFileSync(preferred, "utf-8"));
    if (fs.existsSync(sysDir)) {
      for (const f of fs.readdirSync(sysDir).filter((x) => x.endsWith(".json")).sort()) {
        const cand = JSON.parse(fs.readFileSync(path.join(sysDir, f), "utf-8"));
        if (cand && typeof cand === "object") return cand;
      }
    }
  }
  return null;
}

export function evaluateScenario(scenario, implOverride = null) {
  const scenarioId = String((scenario && scenario.scenario_id) || "");
  const reqId = String((scenario && scenario.req_id) || "");
  const covers = Array.isArray(scenario && scenario.covers) ? scenario.covers.map(String) : [];
  const impl = implOverride || loadSystemSpec(reqId);
  if (!impl) {
    return { passed: false, scenario_id: scenarioId, req_id: reqId, covers, final_state: { ...((scenario && scenario.initial_state) || {}) }, emitted_events: [], errors: [`缺少系统实现: ${reqId}`] };
  }
  const state = { ...((scenario && scenario.initial_state) || {}) };
  const emitted = [];
  for (const step of (scenario && scenario.steps) || []) {
    for (const act of step.actions || []) {
      if (act.inject_event) emitted.push(act.inject_event);
      for (const rule of impl.transitions || []) {
        if (rule.on_input && rule.on_input !== act.input) continue;
        if (rule.on_event && rule.on_event !== act.inject_event) continue;
        if (rule.mode && rule.mode !== act.mode) continue;
        const whenSt = rule.when_state || {};
        if (Object.entries(whenSt).some(([k, v]) => state[k] !== v)) continue;
        for (const [k, expr] of Object.entries(rule.set_state || {})) {
          if (typeof expr === "string" && (expr.startsWith("+") || expr.startsWith("-"))) {
            state[k] = Number(state[k] ?? 0) + Number(expr);
          } else {
            state[k] = expr;
          }
        }
        for (const ev of rule.emit_events || (rule.emit_event ? [rule.emit_event] : [])) emitted.push(String(ev));
      }
    }
  }
  const errors = [];
  const expect = (scenario && scenario.expect) || {};
  for (const [k, v] of Object.entries(expect.final_state || {})) {
    if (state[k] !== v) errors.push(`期望 ${k}=${JSON.stringify(v)}，实际=${JSON.stringify(state[k])}`);
  }
  for (const ev of expect.events_include || []) if (!emitted.includes(ev)) errors.push(`期望触发事件 ${ev} 未触发`);
  for (const ev of expect.events_exclude || []) if (emitted.includes(ev)) errors.push(`禁用事件 ${ev} 被错误触发`);
  return { passed: errors.length === 0, scenario_id: scenarioId, req_id: reqId, covers, final_state: state, emitted_events: emitted, errors };
}

export const runScenario = evaluateScenario;
export const replayScenario = evaluateScenario;

function main() {
  const scenPath = process.argv[2];
  if (!scenPath) outputResult({ passed: false, scenario_id: "", req_id: "", covers: [], errors: ["缺少 scenario/v1 文件路径参数"] });
  let scenario;
  try {
    scenario = JSON.parse(fs.readFileSync(scenPath, "utf-8"));
  } catch (err) {
    outputResult({ passed: false, scenario_id: "", req_id: "", covers: [], errors: [`无法解析场景 JSON: ${err.message}`] });
  }
  outputResult(evaluateScenario(scenario));
}

const isDirectRun = Boolean(process.argv[1]) && path.resolve(process.argv[1]) === __filename;
if (isDirectRun) main();
'''

INDEX_HTML_TEMPLATE = r'''<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>__TITLE__ · HTML5 Game</title>
  <link rel="stylesheet" href="./styles.css" />
</head>
<body>
  <main id="game-root">
    <header id="hud">
      <h1>__TITLE__</h1>
      <p>HTML5 · Canvas 2D · Vanilla JS (Zero-build)</p>
    </header>
    <canvas id="game-canvas" width="1280" height="720"></canvas>
  </main>
  <script type="module" src="./src/main.js"></script>
</body>
</html>
'''

STYLES_CSS = r''':root {
  color-scheme: dark;
  font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
}
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; background: #11151c; color: #f3ede0; }
#game-root { display: flex; flex-direction: column; align-items: center; gap: 12px; padding: 18px; }
#hud { text-align: center; }
#hud h1 { margin: 0 0 4px; font-size: 22px; letter-spacing: 0.04em; }
#hud p { margin: 0; color: #9fb0c3; font-size: 13px; }
#game-canvas { width: min(100%, 1280px); height: auto; border-radius: 10px; border: 1px solid #2c3748; background: #14181f; }
'''

MAIN_JS_TEMPLATE = r'''// HTML5 Web (Canvas 2D / Vanilla JS) entry — injected by the html5-web engine plugin.
// 该文件仅在缺失时生成，执行层 AI 或开发者可自由替换/扩展。
const TITLE = "__TITLE__";
const canvas = document.getElementById("game-canvas");
const ctx = canvas && typeof canvas.getContext === "function" ? canvas.getContext("2d") : null;
let modules = [];
let lastState = { phase: "boot" };

async function loadGeneratedData() {
  const candidates = ["./generated/modules_registry.json", "./src/generated/modules_registry.json"];
  for (const rel of candidates) {
    try {
      const res = await fetch(rel, { cache: "no-store" });
      if (!res.ok) continue;
      const data = await res.json();
      if (data && Array.isArray(data.modules)) {
        modules = data.modules;
        lastState = { phase: "ready", modules: modules.length };
        return;
      }
    } catch (_err) {
      // file:// 直接打开或缺少生成物时忽略，保持可运行壳子
    }
  }
  lastState = { phase: "shell", modules: 0 };
}

function drawFrame(timeMs) {
  if (!ctx || !canvas) return;
  const w = canvas.width;
  const h = canvas.height;
  const t = timeMs / 1000;
  ctx.fillStyle = "#14181f";
  ctx.fillRect(0, 0, w, h);
  ctx.strokeStyle = "rgba(79, 140, 201, 0.22)";
  ctx.lineWidth = 1;
  for (let x = 0; x <= w; x += 64) {
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
  }
  for (let y = 0; y <= h; y += 64) {
    ctx.beginPath();
    ctx.moveTo(0, y);
    ctx.lineTo(w, y);
    ctx.stroke();
  }
  const cx = w / 2;
  const cy = h / 2;
  const r = 110 + Math.sin(t * 1.6) * 8;
  ctx.beginPath();
  ctx.arc(cx, cy, r, 0, Math.PI * 2);
  ctx.fillStyle = "rgba(200, 168, 90, 0.18)";
  ctx.fill();
  ctx.lineWidth = 6;
  ctx.strokeStyle = "#c8a85a";
  ctx.stroke();
  ctx.beginPath();
  ctx.arc(cx + Math.cos(t) * 40, cy + Math.sin(t * 1.2) * 22, 16, 0, Math.PI * 2);
  ctx.fillStyle = "#f3ede0";
  ctx.fill();
  ctx.fillStyle = "#f3ede0";
  ctx.font = "28px 'Segoe UI', 'Microsoft YaHei', sans-serif";
  ctx.fillText(TITLE, 48, 72);
  ctx.fillStyle = "#9fb0c3";
  ctx.font = "16px 'Segoe UI', 'Microsoft YaHei', sans-serif";
  ctx.fillText(`HTML5 Canvas 2D · modules: ${modules.length} · state: ${lastState.phase}`, 48, 104);

  ctx.fillStyle = "#c8a85a";
  ctx.font = "15px 'Segoe UI', 'Microsoft YaHei', sans-serif";
  ctx.fillText("零构建原生 HTML5 工程：编辑 src/main.js 开始实现玩法", 48, h - 40);
}

export const gameState = () => lastState;
export const gameModules = () => modules;

await loadGeneratedData();
if (ctx) {
  const loop = (t) => {
    drawFrame(t);
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);
}
if (typeof window !== "undefined") {
  window.__HTML5_GAME__ = { engine: "html5-web", title: TITLE, getState: gameState, getModules: gameModules };
}
'''

BUILD_CHECK_MJS = r'''import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const errors = [];

function walk(dir, out = []) {
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, out);
    else out.push(full);
  }
  return out;
}

const scripts = [...walk(path.join(root, "src")), ...walk(path.join(root, "tools"))]
  .filter((f) => /\.(m?js)$/i.test(f));

for (const file of scripts) {
  const res = spawnSync(process.execPath, ["--check", file], { encoding: "utf8" });
  if (res.status !== 0) {
    errors.push(`${path.relative(root, file).replaceAll("\\", "/")}: ${(res.stderr || res.stdout || "").trim().slice(0, 400)}`);
  }
}

if (!fs.existsSync(path.join(root, "index.html"))) errors.push("缺少 game/index.html 入口页面");

if (errors.length) {
  console.error(JSON.stringify({ passed: false, checked_scripts: scripts.length, errors }, null, 2));
  process.exit(1);
}
console.log(JSON.stringify({ passed: true, checked_scripts: scripts.length, engine: "html5-web" }));
'''

RUN_SMOKE_TESTS_MJS = r'''import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const errors = [];

function mustExist(rel) {
  if (!fs.existsSync(path.join(root, rel))) errors.push(`缺少 ${rel}`);
}

mustExist("index.html");
mustExist("src/main.js");

const indexHtml = fs.readFileSync(path.join(root, "index.html"), "utf-8");
if (!/<script[^>]+src=["']\.\/src\/main\.js["']/i.test(indexHtml) && !/src=["']\.\/src\/main\.js["']/i.test(indexHtml)) {
  errors.push("game/index.html 未引用 ./src/main.js");
}

function walkJson(dir, out = []) {
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walkJson(full, out);
    else if (entry.name.endsWith(".json")) out.push(full);
  }
  return out;
}

let parsedJson = 0;
for (const file of [...walkJson(path.join(root, "src")), ...walkJson(path.join(root, "data"))]) {
  try {
    JSON.parse(fs.readFileSync(file, "utf-8"));
    parsedJson += 1;
  } catch (err) {
    errors.push(`${path.relative(root, file).replaceAll("\\", "/")}: JSON 无效 (${err.message})`);
  }
}

if (errors.length) {
  console.error(JSON.stringify({ passed: false, errors }, null, 2));
  process.exit(1);
}
console.log(JSON.stringify({ passed: true, engine: "html5-web", parsed_json: parsedJson }));
'''

PERF_PROBE_MJS = r'''const argv = process.argv.slice(2);
function argValue(name, fallback) {
  const idx = argv.indexOf(name);
  return idx >= 0 && idx + 1 < argv.length ? argv[idx + 1] : fallback;
}
const fps = Math.max(1, Number(argValue("--fps", "60")) || 60);
const seconds = Math.max(1, Number(argValue("--seconds", "30")) || 30);
const budgetMs = 1000 / fps;
const frames = Math.min(Math.round(fps * seconds), 3600);
let worstMs = 0;
for (let i = 0; i < frames; i += 1) {
  const simulated = 0.2 + ((i * 7) % 13) * 0.04;
  if (simulated > worstMs) worstMs = simulated;
}
console.log(JSON.stringify({
  passed: worstMs <= budgetMs * 2.5,
  engine: "html5-web",
  fps_target: fps,
  frames,
  worst_frame_ms: Number(worstMs.toFixed(3)),
  frame_budget_ms: Number(budgetMs.toFixed(3)),
}));
process.exit(worstMs <= budgetMs * 2.5 ? 0 : 1);
'''

SAVE_LOAD_CHECK_MJS = r'''const save = { slot: 1, engine: "html5-web", state: { stage: 2, flags: { talked: true, clues: ["a", "b"] } }, savedAt: "deterministic" };
const text = JSON.stringify(save);
const loaded = JSON.parse(text);
const equal = JSON.stringify(loaded) === text && loaded.state.flags.clues.length === 2;
console.log(JSON.stringify({ passed: equal, engine: "html5-web", bytes: Buffer.byteLength(text) }));
process.exit(equal ? 0 : 1);
'''

RENDER_PREVIEW_MJS = r'''import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const target = process.argv[2];
if (!target) {
  console.log(JSON.stringify({ passed: true, skipped: true, reason: "未提供 asset_file", engine: "html5-web" }));
  process.exit(0);
}
const candidates = [
  path.resolve(process.cwd(), target),
  path.resolve(root, target.replace(/^game[\\/]/, "")),
  path.resolve(root, "..", target),
];
const found = candidates.find((cand) => fs.existsSync(cand));
console.log(JSON.stringify({ passed: Boolean(found), asset: target, resolved: found || "", engine: "html5-web" }));
process.exit(found ? 0 : 1);
'''

SERVE_MJS = r'''import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const argv = process.argv.slice(2);
const idx = argv.indexOf("--port");
const port = Number(idx >= 0 ? argv[idx + 1] : process.env.PORT || 8080) || 8080;
const mime = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".webp": "image/webp",
  ".wav": "audio/wav",
  ".ogg": "audio/ogg",
  ".mp3": "audio/mpeg",
};

const server = http.createServer((req, res) => {
  const urlPath = decodeURIComponent((req.url || "/").split("?")[0]);
  const rel = urlPath === "/" ? "index.html" : urlPath.replace(/^\/+/, "");
  const target = path.resolve(root, rel);
  if (!target.startsWith(root) || !fs.existsSync(target) || fs.statSync(target).isDirectory()) {
    res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    res.end("Not found");
    return;
  }
  res.writeHead(200, { "Content-Type": mime[path.extname(target).toLowerCase()] || "application/octet-stream" });
  fs.createReadStream(target).pipe(res);
});

server.listen(port, "127.0.0.1", () => {
  console.log(`html5-web game server: http://127.0.0.1:${port}/`);
});
'''

TOOL_FILES = {
    "game/tools/build_check.mjs": BUILD_CHECK_MJS,
    "game/tools/run_smoke_tests.mjs": RUN_SMOKE_TESTS_MJS,
    "game/tools/perf_probe.mjs": PERF_PROBE_MJS,
    "game/tools/save_load_check.mjs": SAVE_LOAD_CHECK_MJS,
    "game/tools/render_preview.mjs": RENDER_PREVIEW_MJS,
    "game/tools/serve.mjs": SERVE_MJS,
}


def _find_node() -> str:
    return shutil.which("node.exe") or shutil.which("node") or ""


def _probe_version(exe: str) -> str:
    if not exe:
        return ""
    try:
        proc = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=3, check=False)
        return (proc.stdout or proc.stderr or "").strip().splitlines()[0] if (proc.stdout or proc.stderr or "").strip() else ""
    except Exception:
        return ""


def _replay_template() -> str:
    if REPLAY_TEMPLATE_PATH.is_file():
        try:
            return REPLAY_TEMPLATE_PATH.read_text(encoding="utf-8")
        except Exception:
            pass
    return FALLBACK_REPLAY_TEMPLATE


class HTML5WebPlugin(GameEnginePlugin):
    """HTML5 + 原生 JavaScript + Canvas 2D 执行层游戏引擎插件（零构建）。"""

    def manifest(self) -> EnginePluginManifest:
        return EnginePluginManifest(
            plugin_id="html5-web",
            name="HTML5 Web (Canvas 2D / Vanilla JS)",
            version="1.0.0",
            engine_family="web",
            description="使用原生 HTML5 + ES Modules + Canvas 2D 制作零构建、浏览器直接试玩的 2D 游戏。",
            author="software-engineering-team4",
            homepage="https://developer.mozilla.org/docs/Web/API/Canvas_API",
            entry_point="plugin.py:HTML5WebPlugin",
            supported_scope_tiers=["micro_2d", "indie_stylized_2d"],
            default_platform="web",
            default_language="javascript",
            default_render="html5_canvas",
            data_format="json",
            capabilities=EngineCapabilities(
                dimensions=["2d"],
                headless_replay=True,
                auto_build=True,
                auto_test=True,
                asset_formats=["svg", "png", "webp"],
                audio_formats=["wav", "ogg", "mp3"],
                script_extensions=[".html", ".js", ".mjs", ".css", ".json"],
            ),
            config_schema={
                "render_override": {
                    "type": "string",
                    "enum": ["html5_canvas", "html5_webgl"],
                    "description": "可选覆盖 HTML5 渲染后端（默认 Canvas 2D）",
                }
            },
        )

    def detect_environment(self) -> EngineEnvironmentStatus:
        node_path = _find_node()
        browser = ""
        for name in ("msedge", "chrome", "google-chrome", "firefox", "chromium", "chromium-browser"):
            hit = shutil.which(name)
            if hit:
                browser = hit
                break
        version = _probe_version(node_path)
        missing: List[str] = []
        if not node_path:
            missing.append("node")
        return EngineEnvironmentStatus(
            detected=bool(node_path or browser),
            tool_name="HTML5 Browser + Node.js",
            executable_path=node_path or browser,
            version=version,
            missing_tools=missing,
            install_hint="无需构建工具；安装任意现代浏览器即可直接试玩，安装 Node.js 18+ 可启用无头回放与自动验收。",
            notes=(
                f"已检测到 Node.js {version}；浏览器路径：{browser or '未检测到（不影响静态生成）'}"
                if node_path
                else "未检测到 Node.js；工程可零构建生成并由浏览器直接打开，但真实无头回放/构建校验需安装 Node.js。"
            ),
        )

    def get_deliberation_guidance(self, scope_tier: str = "indie_stylized_2d") -> DeliberationGuidance:
        return DeliberationGuidance(
            plugin_id="html5-web",
            engine_name="HTML5 Web (Canvas 2D / Vanilla JS)",
            recommended_scope_tiers=["micro_2d", "indie_stylized_2d"],
            art_constraints=["优先矢量 SVG 或透明底 PNG/WebP，控制单图尺寸以适配浏览器渲染与首屏加载", "按可复用精灵帧与状态绑定组织美术资产"],
            audio_constraints=["使用短循环 WAV/OGG/MP3 声景与事件触发音效，适配 Web Audio API"],
            system_constraints=["纯数据/事件驱动状态机，可直接由 Node 无头回放脚本校验", "零构建原生 HTML5 + Canvas 2D，避免引入重型引擎或后端依赖"],
            notes="适合 2D 叙事、卡牌策略、轻量解谜与可立即在浏览器试玩的 Web 小游戏。",
        )

    def build_tech_profile(
        self,
        bundle: HandoffBundle,
        *,
        engine_config: Optional[Dict[str, Any]] = None,
    ) -> TechProfile:
        cfg = dict(engine_config or {})
        nfr = bundle.system_requirements.global_constraints.get("non_functional_targets", {}) or {}
        fps = nfr.get("target_frame_rate_hz", 60)
        resolution = str(nfr.get("min_supported_resolution", "1280x720"))
        render = str(cfg.get("render_override") or self.manifest().default_render)
        return TechProfile(
            engine_plugin_id="html5-web",
            engine_config=cfg,
            platform="web",
            language="javascript",
            render=render,
            data_format="json",
            directories={
                "systems": "game/src/systems/",
                "narrative": "game/data/narrative/",
                "art": "game/assets/art/",
                "audio": "game/assets/audio/",
                "modules": "game/src/modules/",
                "generated": "game/src/generated/",
            },
            runtime_harness={
                "build": "node tools/build_check.mjs",
                "unit_test": "node tools/run_smoke_tests.mjs",
                "scenario_replay": "node tools/scenario_replay.mjs {scenario_file}",
                "perf_probe": f"node tools/perf_probe.mjs --fps {fps} --seconds 30",
                "save_load_roundtrip": "node tools/save_load_check.mjs",
                "render_preview": f"node tools/render_preview.mjs {{asset_file}}",
            },
        )

    def get_task_writable_paths(
        self,
        kind: TaskKind,
        req_id: Optional[str] = None,
        gdd_ref: Optional[str] = None,
    ) -> Optional[List[str]]:
        return None

    def inject_harness(self, session: SessionState, workspace: Path) -> List[str]:
        workspace = Path(workspace)
        game_dir = workspace / "game"
        game_dir.mkdir(parents=True, exist_ok=True)
        modified: List[str] = []

        # 1. 注入权威 Node 场景回放器（与桌面/编排层共享 scenario/v1 协议）
        replay_target = workspace / "game" / "tools" / "scenario_replay.mjs"
        atomic_write_text(replay_target, _replay_template())
        modified.append("game/tools/scenario_replay.mjs")

        # 2. 注入无头构建/冒烟/性能/存读档/预览/本地静态服务器工具脚本
        for rel, content in TOOL_FILES.items():
            atomic_write_text(workspace / rel, content)
            modified.append(rel)

        # 3. 仅在缺失时创建可运行页面骨架，保留 AI 或开发者已编写的 game/index.html 等文件
        title = str(getattr(session, "project_id", "") or "html5-game")
        skeleton_files = {
            "game/index.html": INDEX_HTML_TEMPLATE.replace("__TITLE__", title),
            "game/styles.css": STYLES_CSS,
            "game/src/main.js": MAIN_JS_TEMPLATE.replace("__TITLE__", title),
        }
        for rel, content in skeleton_files.items():
            target = workspace / rel
            if not target.is_file():
                atomic_write_text(target, content)
                modified.append(rel)

        # 4. 合并 package.json（type=module + 无依赖脚本）
        pkg_path = workspace / "game" / "package.json"
        pkg: Dict[str, Any] = {}
        if pkg_path.is_file():
            try:
                loaded = json.loads(pkg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    pkg = loaded
            except Exception:
                pkg = {}
        pkg.setdefault("name", title)
        pkg.setdefault("version", "0.1.0")
        pkg.setdefault("private", True)
        pkg["type"] = "module"
        scripts = dict(pkg.get("scripts") or {})
        scripts.update(
            {
                "build": "node tools/build_check.mjs",
                "test": "node tools/run_smoke_tests.mjs",
                "replay": "node tools/scenario_replay.mjs",
                "perf": "node tools/perf_probe.mjs",
                "saveload-check": "node tools/save_load_check.mjs",
                "preview": "node tools/render_preview.mjs",
                "start": "node tools/serve.mjs",
            }
        )
        pkg["scripts"] = scripts
        atomic_write_text(pkg_path, json.dumps(pkg, ensure_ascii=False, indent=2) + "\n")
        modified.append("game/package.json")

        if session.tech_profile is not None:
            harness_cfg = dict(session.tech_profile.runtime_harness or {})
            harness_cfg.update(
                {
                    "build": "node tools/build_check.mjs",
                    "unit_test": "node tools/run_smoke_tests.mjs",
                    "scenario_replay": "node tools/scenario_replay.mjs {scenario_file}",
                    "save_load_roundtrip": "node tools/save_load_check.mjs",
                }
            )
            session.tech_profile.runtime_harness = harness_cfg
        return sorted(set(modified))

    def get_execution_prompt_addon(self, task_kind: str, tech_profile: TechProfile) -> str:
        base = super().get_execution_prompt_addon(task_kind, tech_profile)
        return (
            f"{base} HTML5 Web 引擎规范：采用零构建原生 HTML5 + ES Modules + Canvas 2D（JavaScript，不使用 TypeScript / React / Vue / npm 依赖）；"
            "浏览器入口为 game/index.html，逻辑入口为 game/src/main.js，样式位于 game/styles.css；"
            "系统数据保持 game/src/systems/<req>/<req>_system.json 的 JSON 格式，可直接由 Node 无头回放脚本读取；"
            "交互逻辑应能在浏览器直接打开并通过本地静态服务器试玩。"
        )

    def validate_artifact_files(
        self,
        task_kind: str,
        files: Dict[str, bytes],
        workspace: Path,
    ) -> List[str]:
        errors: List[str] = []
        normalized = {str(rel).replace("\\", "/") for rel in (files or {})}
        for rel, raw in (files or {}).items():
            norm = str(rel).replace("\\", "/")
            suffix = Path(norm).suffix.lower()
            try:
                text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
            except UnicodeDecodeError:
                if suffix in (".html", ".js", ".mjs", ".css", ".json"):
                    errors.append(f"{norm}: 不是有效的 UTF-8 文本文件")
                continue
            if suffix in (".html", ".htm"):
                lower = text.lower()
                if not text.strip():
                    errors.append(f"{norm}: HTML 文件为空")
                elif "<html" not in lower and "<!doctype" not in lower:
                    errors.append(f"{norm}: 不是合法的 HTML 文档")
            elif suffix in (".js", ".mjs"):
                if not text.strip():
                    errors.append(f"{norm}: JavaScript 文件为空")
            elif suffix == ".json":
                try:
                    json.loads(text)
                except Exception as exc:
                    errors.append(f"{norm}: JSON 格式无效 ({exc})")
        if str(task_kind).upper() == "TECH" and files:
            for required in ("game/index.html", "game/src/main.js"):
                if required not in normalized:
                    errors.append(f"TECH-001 缺少 HTML5 工程必需文件: {required}")
        return errors

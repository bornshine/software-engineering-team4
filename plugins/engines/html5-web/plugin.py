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
    normalize_system_skeleton_paths,
)
from se_contracts.schemas import HandoffBundle, SessionState, TaskKind, TechProfile
from se_contracts.state_owner import atomic_write_text
from se_contracts.integ_runtime_contract import RUNTIME_MEDIA_GUIDANCE
from se_contracts.tech_scaffold import (
    derive_scaffold_initial_state,
    render_engine_theme_tokens,
    refresh_managed_scaffold_files,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REPLAY_TEMPLATE_PATH = REPO_ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"
RULE_RUNTIME_TEMPLATE_PATH = REPO_ROOT / "se_contracts" / "templates" / "rule_runtime.mjs"
HTML5_MEDIA_RUNTIME_TEMPLATE_PATH = REPO_ROOT / "se_contracts" / "templates" / "html5_media_runtime.mjs"

SMOKE_TESTS_TEMPLATE_PATH = REPO_ROOT / "se_contracts" / "templates" / "run_smoke_tests.mjs"


def _template_text(path: Path) -> str:
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except Exception:
        pass
    return ""


# 权威回放模板直接读取 se_contracts/templates/ 单一事实源，不再维护漂移的旧副本。
FALLBACK_REPLAY_TEMPLATE = _template_text(REPLAY_TEMPLATE_PATH)


INDEX_HTML_TEMPLATE = r'''<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>__TITLE__ · HTML5 Game</title>
  <link rel="stylesheet" href="./styles/theme_tokens.css" />
  <link rel="stylesheet" href="./styles.css" />
</head>
<body>
  <main id="game-root">
    <header id="hud">
      <h1>__TITLE__</h1>
      <p class="sr-only" aria-hidden="true">HTML5 · Canvas 2D · Vanilla JS (Zero-build)</p>
    </header>
    <section id="hud-controls">
      <button data-testid="game-start" type="button">开始</button>
      <output data-testid="game-state" data-game-state="playing" class="hud-state-minimal">playing</output>
    </section>
    <canvas id="game-canvas" width="1280" height="720"></canvas>
  </main>
  <script type="module" src="./src/main.js"></script>
</body>
</html>
'''

STYLES_CSS = r''':root {
  color-scheme: light dark;
  font-family: var(--se-font-ui, "Segoe UI", "Microsoft YaHei", system-ui, sans-serif);
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  min-height: 100vh;
  overflow-y: auto;
  background: var(--se-page-bg, #F4F3EF);
  color: var(--se-ink-primary, #1F2628);
}
#game-root { display: flex; flex-direction: column; align-items: center; gap: 12px; padding: 18px; }
#hud { text-align: center; }
#hud h1 { margin: 0 0 4px; font-size: 22px; letter-spacing: 0.04em; }
#hud p { margin: 0; color: var(--se-ink-muted, #4E5C60); font-size: 13px; }
#hud-controls { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 10px; }
#hud-controls button {
  padding: 8px 16px;
  font-size: 14px;
  border: 1px solid var(--se-accent-primary, #2E6F7E);
  border-radius: 8px;
  background: var(--se-accent-primary, #2E6F7E);
  color: var(--se-page-bg, #F4F3EF);
  cursor: pointer;
}
#hud-controls button:hover { background: var(--se-accent-secondary, #4A7D6B); }
#hud-controls output {
  font-size: 13px;
  color: var(--se-ink-muted, #4E5C60);
}
.hud-state-minimal { padding: 2px 6px; opacity: 0.78; }
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
#game-canvas {
  width: auto;
  max-width: min(100%, 1280px);
  max-height: calc(100vh - 220px);
  height: auto;
  border-radius: 10px;
  border: 1px solid var(--se-surface-border, #B9B6AC);
  background: var(--se-stage-bg, #ECEBE5);
}
'''

MAIN_JS_TEMPLATE = r'''// HTML5 Web (Canvas 2D / Vanilla JS) entry — injected by the html5-web engine plugin.
// 该文件仅在缺失时生成，执行层 AI 或开发者可自由替换/扩展。
const TITLE = "__TITLE__";
const hasDom = typeof window !== "undefined" && typeof document !== "undefined";
const canvas = hasDom ? document.getElementById("game-canvas") : null;
const ctx = canvas && typeof canvas.getContext === "function" ? canvas.getContext("2d") : null;
const stateNode = hasDom ? document.querySelector('[data-testid="game-state"]') : null;
const startBtn = hasDom ? document.querySelector('[data-testid="game-start"]') : null;
let modules = [];
let lastState = { phase: "boot" };
let clicks = 0;

export function getRuntimeTelemetry() {
  if (typeof window === "undefined") return null;
  if (!window.__SE_RUNTIME_TELEMETRY__) {
    window.__SE_RUNTIME_TELEMETRY__ = {
      loadedSvgCount: 0,
      renderedSvgCount: 0,
      audioLoadedCount: 0,
      audioDecodedCount: 0,
      audioPlayedCount: 0,
    };
  }
  return window.__SE_RUNTIME_TELEMETRY__;
}

export function bumpRuntimeTelemetry(key, delta = 1) {
  const telemetry = getRuntimeTelemetry();
  if (!telemetry || typeof key !== "string" || !key) return telemetry;
  telemetry[key] = Number(telemetry[key] || 0) + Number(delta || 0);
  return telemetry;
}

async function loadGeneratedData() {
  const candidates = ["./generated/modules_registry.json", "./src/generated/modules_registry.json"];
  if (typeof fetch !== "function") {
    lastState = { phase: "idle", modules: 0 };
    return;
  }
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
      // file:// 直接打开或缺少生成物时忽略
    }
  }
  lastState = { phase: "idle", modules: 0 };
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
  ctx.fillText("HTML5 Canvas 2D 运行入口", 48, h - 40);
}

export const gameState = () => lastState;
export const gameModules = () => modules;

function syncState() {
  const next = clicks >= 3 ? "won" : (clicks > 0 ? "playing" : "ready");
  lastState = { ...lastState, phase: next };
  if (stateNode) {
    stateNode.dataset.gameState = next;
    stateNode.textContent = next;
  }
}

if (startBtn && typeof startBtn.addEventListener === "function") {
  startBtn.addEventListener("click", () => {
    clicks += 1;
    syncState();
    getRuntimeTelemetry();
    drawFrame(0);
  });
}

if (hasDom) {
  getRuntimeTelemetry();
}
if (ctx && typeof requestAnimationFrame === "function") {
  const loop = (t) => {
    drawFrame(t);
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);
}
if (typeof window !== "undefined") {
  window.__HTML5_GAME__ = { engine: "html5-web", title: TITLE, getState: gameState, getModules: gameModules };
  loadGeneratedData().catch(() => {
    lastState = { phase: "idle", modules: 0 };
  });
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
    if (entry.name === "node_modules" || entry.name.startsWith(".")) continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walk(full, out);
    else out.push(full);
  }
  return out;
}

function rel(file) {
  return path.relative(root, file).replaceAll("\\", "/");
}

function emit(payload) {
  process.stdout.write(
    JSON.stringify(payload).replace(/[\u007f-\uffff]/g, (ch) => "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0")) + "\n"
  );
}

const checkedScripts = new Set();
function checkSyntax(file) {
  const key = path.resolve(file);
  if (checkedScripts.has(key)) return true;
  checkedScripts.add(key);
  const res = spawnSync(process.execPath, ["--check", file], { encoding: "utf8" });
  if (res.status !== 0) {
    errors.push(`${rel(file)}: JS 语法检查失败: ${(res.stderr || res.stdout || "").trim().slice(0, 400)}`);
    return false;
  }
  return true;
}

// 1. index.html 必须存在且引用的本地脚本/样式真实存在；脚本语法通过 node --check
const indexHtml = path.join(root, "index.html");
if (!fs.existsSync(indexHtml)) {
  errors.push("缺少 game/index.html 入口页面");
} else {
  const html = fs.readFileSync(indexHtml, "utf-8");
  if (!html.trim()) errors.push("game/index.html 为空");
  const refRe = /<(?:script|link)\b[^>]*\b(?:src|href)\s*=\s*["']([^"']+)["'][^>]*>/gi;
  let match;
  let scriptRefs = 0;
  while ((match = refRe.exec(html))) {
    const raw = match[1].trim();
    if (!raw || /^(?:https?:)?\/\//i.test(raw) || /^(?:data|blob|mailto):/i.test(raw) || raw.startsWith("#")) continue;
    const clean = raw.split(/[?#]/)[0];
    const resolved = path.resolve(root, clean.replace(/^\.\//, "").replace(/^\//, ""));
    if (resolved !== root && !resolved.startsWith(root + path.sep)) {
      errors.push(`game/index.html 引用越界: ${raw}`);
      continue;
    }
    if (!fs.existsSync(resolved) || fs.statSync(resolved).isDirectory()) {
      errors.push(`game/index.html 引用的资源不存在: ${raw}`);
      continue;
    }
    if (/\.(m?js)$/i.test(clean)) {
      scriptRefs += 1;
      checkSyntax(resolved);
    }
  }
  if (!scriptRefs) errors.push("game/index.html 未引用任何本地 JavaScript 脚本");
}

// 2. src/、tools/ 与 tests/ 下全部 JS/MJS 语法检查（walk 已跳过 node_modules）
for (const file of [
  ...walk(path.join(root, "src")),
  ...walk(path.join(root, "tools")),
  ...walk(path.join(root, "tests")),
]) {
  if (/\.(m?js)$/i.test(file)) checkSyntax(file);
}

// 3. src/、data/、tests/ 下全部 JSON 可解析
const parsedJsonFiles = [];
for (const file of [
  ...walk(path.join(root, "src")),
  ...walk(path.join(root, "data")),
  ...walk(path.join(root, "tests")),
]) {
  if (!/\.json$/i.test(file)) continue;
  try {
    JSON.parse(fs.readFileSync(file, "utf-8"));
    parsedJsonFiles.push(rel(file));
  } catch (err) {
    errors.push(`${rel(file)}: JSON 无效 (${err.message})`);
  }
}

// 4. package.json scripts 中引用的本地 node 脚本必须真实存在（禁止悬空目标）
const pkgPath = path.join(root, "package.json");
if (fs.existsSync(pkgPath)) {
  try {
    const pkg = JSON.parse(fs.readFileSync(pkgPath, "utf-8"));
    const scripts = pkg && typeof pkg.scripts === "object" ? pkg.scripts : {};
    for (const [name, cmd] of Object.entries(scripts)) {
      if (typeof cmd !== "string") continue;
      const nodeRe = /\bnode\s+(?:\.\/)?([^\s"'|&;]+)/g;
      let m;
      while ((m = nodeRe.exec(cmd))) {
        const target = m[1];
        if (!target || target.startsWith("-") || /^[a-z]+:/i.test(target)) continue;
        if (!/\.(?:m?js|cjs)$/i.test(target) && !target.startsWith("tools/") && !target.startsWith("src/")) continue;
        if (!fs.existsSync(path.resolve(root, target))) {
          errors.push(`package.json scripts.${name} 指向不存在的脚本: ${target}`);
        }
      }
    }
  } catch (err) {
    errors.push(`game/package.json: JSON 无效 (${err.message})`);
  }
}

// 5. 资源索引完整性：src/generated 存在时，四类索引齐全、引用文件真实落盘
const genDir = path.join(root, "src", "generated");
let checkedIndexes = 0;
if (fs.existsSync(genDir)) {
  const indexFiles = ["narrative_index.json", "art_index.json", "audio_index.json", "modules_registry.json"];
  for (const fname of indexFiles) {
    const fpath = path.join(genDir, fname);
    if (!fs.existsSync(fpath)) {
      errors.push(`资源索引不完整，缺少 src/generated/${fname}`);
      continue;
    }
    let data;
    try {
      data = JSON.parse(fs.readFileSync(fpath, "utf-8"));
    } catch (err) {
      errors.push(`src/generated/${fname}: JSON 无效 (${err.message})`);
      continue;
    }
    checkedIndexes += 1;
    if (fname === "modules_registry.json") {
      const mods = data && Array.isArray(data.modules) ? data.modules : null;
      if (!mods) {
        errors.push("src/generated/modules_registry.json 缺少 modules 数组");
        continue;
      }
      for (const mod of mods) {
        const moduleDir = String((mod && mod.module_dir) || "").replace(/^game\//, "").replaceAll("\\", "/");
        if (!moduleDir) {
          errors.push("src/generated/modules_registry.json 存在缺少 module_dir 的模块条目");
          continue;
        }
        if (!fs.existsSync(path.join(root, moduleDir, "module_binding.json"))) {
          errors.push(`资源索引 modules_registry.json 引用的模块绑定不存在: ${moduleDir}module_binding.json`);
        }
      }
    } else {
      const items = data && Array.isArray(data.items) ? data.items : null;
      if (!items) {
        errors.push(`src/generated/${fname} 缺少 items 数组`);
        continue;
      }
      for (const item of items) {
        const rawFile = String((item && item.file) || "").trim();
        if (!rawFile) continue;
        const assetRel = rawFile.replace(/^game\//, "").replaceAll("\\", "/");
        const assetPath = path.resolve(root, assetRel);
        if (assetPath !== root && !assetPath.startsWith(root + path.sep)) {
          errors.push(`src/generated/${fname} 引用越界: ${rawFile}`);
          continue;
        }
        if (!fs.existsSync(assetPath)) {
          errors.push(`资源索引 ${fname} 引用的资源文件不存在: ${rawFile}`);
        }
      }
    }
  }
}

if (errors.length) {
  emit({ passed: false, engine: "html5-web", checked_scripts: checkedScripts.size, checked_json: parsedJsonFiles.length, checked_indexes: checkedIndexes, errors });
  process.exit(1);
}
emit({ passed: true, engine: "html5-web", checked_scripts: checkedScripts.size, checked_json: parsedJsonFiles.length, checked_indexes: checkedIndexes });
'''

RUN_SMOKE_TESTS_MJS = _template_text(SMOKE_TESTS_TEMPLATE_PATH)

PERF_PROBE_MJS = r'''import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const argv = process.argv.slice(2);
function argValue(name, fallback) {
  const idx = argv.indexOf(name);
  return idx >= 0 && idx + 1 < argv.length ? argv[idx + 1] : fallback;
}
const fps = Math.max(1, Number(argValue("--fps", "60")) || 60);
const seconds = Math.max(1, Number(argValue("--seconds", "30")) || 30);

function emit(payload) {
  process.stdout.write(
    JSON.stringify(payload).replace(/[\u007f-\uffff]/g, (ch) => "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0")) + "\n"
  );
}

const hookCandidates = ["src/perf_probe.mjs", "src/perf_probe.js"];
const hook = hookCandidates.map((rel) => path.join(root, rel)).find((p) => fs.existsSync(p));

if (!hook) {
  // 未提供真实性能采样实现时绝不伪造帧耗时数值，显式标记 NOT_RUN/unsupported。
  // NOT_RUN 绝不报告 passed=true，避免调用方误判为真实通过。
  emit({
    passed: false,
    result: "NOT_RUN",
    run_mode: "NONE",
    unsupported: true,
    engine: "html5-web",
    fps_target: fps,
    seconds,
    reason: "未提供真实性能采样实现（需在 src/perf_probe.mjs 导出 runPerfProbe）；不伪造 worst_frame_ms 等数值。",
  });
  process.exit(0);
}

try {
  const mod = await import(pathToFileURL(hook).href);
  const fn = typeof mod.runPerfProbe === "function" ? mod.runPerfProbe : typeof mod.default === "function" ? mod.default : null;
  if (!fn) {
    throw new Error("性能采样模块必须导出 runPerfProbe() 或 default 函数");
  }
  const result = await fn({ fps, seconds });
  if (!result || typeof result !== "object" || typeof result.passed !== "boolean" || typeof result.worst_frame_ms !== "number" || !Number.isFinite(result.worst_frame_ms)) {
    throw new Error("runPerfProbe 必须返回 { passed: boolean, worst_frame_ms: number, ... }");
  }
  emit({
    ...result,
    result: result.passed ? "PASS" : "FAIL",
    run_mode: "REAL",
    engine: "html5-web",
    fps_target: fps,
    seconds,
  });
  process.exit(result.passed ? 0 : 1);
} catch (err) {
  emit({
    passed: false,
    result: "FAIL",
    run_mode: "REAL",
    engine: "html5-web",
    errors: [String(err && err.message ? err.message : err)],
  });
  process.exit(1);
}
'''

SAVE_LOAD_CHECK_MJS = r'''import fs from "node:fs";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
function emit(payload) {
  process.stdout.write(
    JSON.stringify(payload).replace(/[\u007f-\uffff]/g, (ch) => "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0")) + "\n"
  );
}
const hookCandidates = ["src/save_load.mjs", "src/save_load.js"];
const hook = hookCandidates.map((rel) => path.join(root, rel)).find((p) => fs.existsSync(p));

if (!hook) {
  // 未提供真实存读档实现时绝不伪造序列化通过结果，显式标记 NOT_RUN/unsupported。
  // NOT_RUN 绝不报告 passed=true，避免调用方误判为真实通过。
  emit({
    passed: false,
    result: "NOT_RUN",
    run_mode: "NONE",
    unsupported: true,
    engine: "html5-web",
    reason: "未提供真实存读档实现（需在 src/save_load.mjs 导出 saveState/loadState）；不伪造存档往返校验。",
  });
  process.exit(0);
}

try {
  const mod = await import(pathToFileURL(hook).href);
  if (typeof mod.saveState !== "function" || typeof mod.loadState !== "function") {
    throw new Error("存读档模块必须导出 saveState() 与 loadState()");
  }
  const original = { slot: 1, engine: "html5-web", state: { stage: 2, flags: { talked: true, clues: ["a", "b"] } } };
  const saved = await mod.saveState(original);
  if (saved === undefined || saved === null) {
    throw new Error("saveState() 未返回可序列化存档数据");
  }
  if (typeof saved === "string") JSON.parse(saved);
  const loaded = await mod.loadState(typeof saved === "string" ? saved : JSON.parse(JSON.stringify(saved)));
  const equal = JSON.stringify(loaded) === JSON.stringify(original) || JSON.stringify(loaded && loaded.state) === JSON.stringify(original.state);
  emit({
    passed: equal,
    result: equal ? "PASS" : "FAIL",
    run_mode: "REAL",
    engine: "html5-web",
    ...(equal ? {} : { errors: ["saveState/loadState 往返后的状态与原始状态不一致"] }),
  });
  process.exit(equal ? 0 : 1);
} catch (err) {
  emit({
    passed: false,
    result: "FAIL",
    run_mode: "REAL",
    engine: "html5-web",
    errors: [String(err && err.message ? err.message : err)],
  });
  process.exit(1);
}
'''

RENDER_PREVIEW_MJS = r'''import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const target = process.argv[2];
if (!target) {
  console.log(JSON.stringify({ passed: false, skipped: true, result: "NOT_RUN", reason: "未提供 asset_file", engine: "html5-web" }));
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


def _rule_runtime_template() -> str:
    if RULE_RUNTIME_TEMPLATE_PATH.is_file():
        try:
            return RULE_RUNTIME_TEMPLATE_PATH.read_text(encoding="utf-8")
        except Exception:
            pass
    return ""


def _html5_media_runtime_template() -> str:
    if HTML5_MEDIA_RUNTIME_TEMPLATE_PATH.is_file():
        try:
            return HTML5_MEDIA_RUNTIME_TEMPLATE_PATH.read_text(encoding="utf-8")
        except Exception:
            pass
    return ""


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

    def inject_harness(
        self,
        session: SessionState,
        workspace: Path,
        *,
        visual_style_contract: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        workspace = Path(workspace)
        game_dir = workspace / "game"
        game_dir.mkdir(parents=True, exist_ok=True)
        modified: List[str] = []
        theme_rel, theme_content = render_engine_theme_tokens(
            "html5-web", visual_style_contract
        )
        theme_target = workspace / theme_rel
        if isinstance(visual_style_contract, dict) or not theme_target.is_file():
            atomic_write_text(theme_target, theme_content)
            modified.append(theme_rel)
        # TECH 骨架可能写出大写系统路径；与内置 web-canvas-ts 共用同一小写归一化。
        modified.extend(normalize_system_skeleton_paths(workspace))

        # 1. 注入权威 Node 场景回放器与平台共享规则运行时（与桌面/编排层共享 scenario/v1 协议）
        replay_target = workspace / "game" / "tools" / "scenario_replay.mjs"
        atomic_write_text(replay_target, _replay_template())
        modified.append("game/tools/scenario_replay.mjs")
        runtime_text = _rule_runtime_template()
        if runtime_text:
            for rel in ("game/tools/rule_runtime.mjs", "game/src/platform/rule_runtime.mjs"):
                atomic_write_text(workspace / rel, runtime_text)
                modified.append(rel)
            media_runtime_text = _html5_media_runtime_template()
            if media_runtime_text:
                media_rel = "game/src/platform/html5_media_runtime.mjs"
                atomic_write_text(workspace / media_rel, media_runtime_text)
                modified.append(media_rel)

        # 2. 注入无头构建/冒烟/性能/存读档/预览/本地静态服务器工具脚本
        for rel, content in TOOL_FILES.items():
            atomic_write_text(workspace / rel, content)
            modified.append(rel)
        # 受管框架文件保护刷新（与 web-canvas-ts 共用同一白名单口径）：
        # 旧版 tests/replay.test.mjs 命中已知历史模板哈希才刷新；AI/用户改写
        # 过的文件绝不覆盖。html5-web 的构建/冒烟入口 tools/build_check.mjs 与
        # tools/run_smoke_tests.mjs 已在上方 TOOL_FILES 受管刷新。
        modified.extend(
            refresh_managed_scaffold_files(
                workspace,
                initial_state=derive_scaffold_initial_state(session),
            )
        )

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

    def get_runtime_media_guidance(self) -> str:
        return RUNTIME_MEDIA_GUIDANCE

    def capture_visual_frames(
        self,
        workspace: Path,
        contract: Any = None,
        output_dir: Optional[Path] = None,
        timeout_sec: float = 30.0,
    ):
        from execution_plane.html_release_entry import capture_html_visual_bundle

        visual_contract = None
        release_contract = None
        if isinstance(contract, dict) and (
            contract.get("schema_version") == "visual_style_contract/v1"
            or "palette_tokens" in contract
            or "render_mode" in contract
        ):
            visual_contract = contract
        else:
            release_contract = contract
        return capture_html_visual_bundle(
            Path(workspace),
            output_dir,
            contract=release_contract,
            visual_style_contract=visual_contract,
            timeout_sec=timeout_sec,
            engine="html5-web",
        )

    def verify_playable_entry(
        self,
        workspace: Path,
        *,
        timeout_sec: float = 25.0,
        visual_style_contract: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        # 延迟导入，避免 engine_plugins 在模块加载期耦合 execution_plane。
        from execution_plane.html_release_entry import probe_html_playability

        try:
            report = probe_html_playability(
                workspace,
                timeout_sec=timeout_sec,
                visual_style_contract=visual_style_contract,
            )
        except RuntimeError as exc:
            msg = str(exc)
            if "Chromium" in msg or "浏览器" in msg:
                return {
                    "ok": True,
                    "skipped": True,
                    "engine_plugin_id": "html5-web",
                    "checks": {},
                    "failures": [],
                    "details": {"reason": msg},
                }
            return {
                "ok": False,
                "skipped": False,
                "engine_plugin_id": "html5-web",
                "checks": {"entry_loaded": False},
                "failures": [msg],
                "details": {"error": msg},
            }
        return {
            "ok": bool(report.get("ok")),
            "skipped": False,
            "engine_plugin_id": "html5-web",
            "checks": dict(report.get("checks") or {}),
            "failures": list(report.get("failures") or []),
            "details": dict(report.get("details") or {}),
        }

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

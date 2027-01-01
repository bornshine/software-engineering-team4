// Zero-dependency Node test runner for web-canvas-ts projects.
// Discovers and executes tests/replay.test.mjs plus every *.test.mjs / *.test.js
// under tests/scenarios/, tests/systems/ and tests/integration/ with
// SE_SMOKE_REQ_IDS scope isolation.
import fs from "node:fs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const errors = [];

function rel(file) {
  return path.relative(root, file).replaceAll("\\", "/");
}

function emit(payload) {
  process.stdout.write(
    JSON.stringify(payload).replace(/[\u007f-\uffff]/g, (ch) => "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0")) + "\n"
  );
}

function clipTestOutput(text, limit = 2000) {
  const raw = String(text || "").trim();
  if (raw.length <= limit) return raw;
  const marker = "\n...\n";
  const budget = Math.max(0, limit - marker.length);
  const head = Math.floor(budget / 3);
  const tail = budget - head;
  return raw.slice(0, head) + marker + raw.slice(raw.length - tail);
}

function walkTests(dir, out = []) {
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))) {
    if (entry.name === "node_modules" || entry.name.startsWith(".")) continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) walkTests(full, out);
    else if (/\.test\.(?:m?js)$/i.test(entry.name)) out.push(full);
  }
  return out;
}

// ---- 作用域：SE_SMOKE_REQ_IDS（逗号分隔的 req 白名单，大小写不敏感）----
const smokeScopeRaw = String(process.env.SE_SMOKE_REQ_IDS || "").trim();
const scopedReqIds = [];
const scopedReqSet = new Set();
if (smokeScopeRaw) {
  for (const part of smokeScopeRaw.split(",")) {
    const clean = part.trim();
    if (!clean) continue;
    const key = clean.toUpperCase();
    if (scopedReqSet.has(key)) continue;
    scopedReqSet.add(key);
    scopedReqIds.push(clean);
  }
}

function pathContainsReqId(relPath, reqId) {
  const token = String(reqId || "").trim().toLowerCase();
  if (!token) return false;
  const escaped = token.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`(?:^|[/._-])${escaped}(?:$|[/._-])`).test(String(relPath || "").toLowerCase());
}

function inScope(category, filePath) {
  if (!scopedReqSet.size) return true;
  const relPath = rel(filePath);
  if (category === "systems") {
    return scopedReqIds.some((reqId) => pathContainsReqId(relPath, reqId));
  }
  if (category === "scenarios") {
    return scopedReqIds.some((reqId) => pathContainsReqId(relPath, reqId));
  }
  if (category === "integration") {
    // 单组合流阶段默认跳过未显式指向 INTEG-RUNTIME 的集成测试。
    if (scopedReqSet.has("INTEG-RUNTIME")) return true;
    return relPath.toLowerCase().includes("integ-runtime");
  }
  return true;
}

const candidates = [];
const replayTest = path.join(root, "tests", "replay.test.mjs");
if (fs.existsSync(replayTest)) {
  candidates.push({ category: "replay", file: replayTest });
}
for (const file of walkTests(path.join(root, "tests", "systems"))) {
  candidates.push({ category: "systems", file });
}
for (const file of walkTests(path.join(root, "tests", "scenarios"))) {
  candidates.push({ category: "scenarios", file });
}
for (const file of walkTests(path.join(root, "tests", "integration"))) {
  candidates.push({ category: "integration", file });
}

const testResults = [];
let testsFound = 0;
let testsRun = 0;
let testsSkippedOutOfScope = 0;
for (const item of candidates) {
  testsFound += 1;
  if (!inScope(item.category, item.file)) {
    testsSkippedOutOfScope += 1;
    continue;
  }
  const proc = spawnSync(process.execPath, [item.file], {
    cwd: root,
    encoding: "utf-8",
    timeout: 60000,
  });
  testsRun += 1;
  const exitCode = proc.status === null ? null : proc.status;
  const ok = exitCode === 0 && !proc.error;
  if (!ok) {
    const detail = clipTestOutput(proc.error ? proc.error.message : (proc.stderr || proc.stdout || ""), 2000);
    errors.push(`${rel(item.file)}: 测试执行失败 (exit=${exitCode === null ? "null" : exitCode})${detail ? " " + detail : ""}`);
  }
  testResults.push({
    file: rel(item.file),
    category: item.category,
    passed: ok,
    exit_code: exitCode,
  });
}
const testsFailed = testResults.filter((item) => !item.passed).length;

const payload = {
  passed: errors.length === 0,
  engine: "web-canvas-ts",
  tests_found: testsFound,
  tests_run: testsRun,
  tests_skipped_out_of_scope: testsSkippedOutOfScope,
  tests_passed: testsRun - testsFailed,
  tests_failed: testsFailed,
  test_results: testResults,
  errors,
};
if (scopedReqIds.length) payload.scoped_req_ids = scopedReqIds;
emit(payload);
if (errors.length) process.exit(1);

import fs from "node:fs";
import os from "node:os";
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

function mustExist(relPath) {
  if (!fs.existsSync(path.join(root, relPath))) errors.push(`缺少 ${relPath}`);
}

mustExist("index.html");
mustExist("src/main.js");

if (fs.existsSync(path.join(root, "index.html"))) {
  const indexHtml = fs.readFileSync(path.join(root, "index.html"), "utf-8");
  if (!/<script[^>]+src=["']\.\/src\/main\.js["']/i.test(indexHtml) && !/src=["']\.\/src\/main\.js["']/i.test(indexHtml)) {
    errors.push("game/index.html 未引用 ./src/main.js");
  }
}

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

let parsedJson = 0;
for (const file of [...walk(path.join(root, "src")), ...walk(path.join(root, "data")), ...walk(path.join(root, "tests"))]) {
  if (!/\.json$/i.test(file)) continue;
  try {
    JSON.parse(fs.readFileSync(file, "utf-8"));
    parsedJson += 1;
  } catch (err) {
    errors.push(`${rel(file)}: JSON 无效 (${err.message})`);
  }
}

// ---- 最小 YAML 子集解析器（PyYAML safe_dump 产出的场景索引足够覆盖）----
function stripYamlComment(line) {
  let quote = null;
  let out = "";
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (quote) {
      out += ch;
      if (ch === "\\" && quote === '"' && i + 1 < line.length) {
        out += line[i + 1];
        i += 1;
        continue;
      }
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      out += ch;
      continue;
    }
    if (ch === "#" && (i === 0 || /\s/.test(line[i - 1]))) break;
    out += ch;
  }
  return out.replace(/\s+$/, "");
}

function splitInline(text) {
  const parts = [];
  let cur = "";
  let quote = null;
  let depth = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      cur += ch;
      if (ch === "\\" && quote === '"' && i + 1 < text.length) {
        cur += text[i + 1];
        i += 1;
        continue;
      }
      if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      cur += ch;
      continue;
    }
    if (ch === "[" || ch === "{") depth += 1;
    if (ch === "]" || ch === "}") depth -= 1;
    if (ch === "," && depth === 0) {
      parts.push(cur.trim());
      cur = "";
      continue;
    }
    cur += ch;
  }
  if (cur.trim()) parts.push(cur.trim());
  return parts;
}

function findTopColon(text) {
  let quote = null;
  let depth = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote) {
      if (ch === "\\" && quote === '"') i += 1;
      else if (ch === quote) quote = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
      continue;
    }
    if (ch === "[" || ch === "{") depth += 1;
    if (ch === "]" || ch === "}") depth -= 1;
    if (ch === ":" && depth === 0) return i;
  }
  return -1;
}

function decodeQuoted(text) {
  const quote = text[0];
  const inner = text.slice(1, -1);
  if (quote === "'") return inner.replace(/''/g, "'");
  try {
    return JSON.parse(text);
  } catch (_err) {
    return inner.replace(/\\n/g, "\n").replace(/\\t/g, "\t").replace(/\\"/g, '"').replace(/\\\\/g, "\\");
  }
}

function parseYamlScalar(raw) {
  const s = String(raw || "").trim();
  if (!s) return null;
  if (s.length >= 2 && ((s.startsWith('"') && s.endsWith('"')) || (s.startsWith("'") && s.endsWith("'")))) {
    return decodeQuoted(s);
  }
  if (s === "[]") return [];
  if (s === "{}") return {};
  if (s.startsWith("[") && s.endsWith("]")) return splitInline(s.slice(1, -1)).map(parseYamlScalar);
  if (s.startsWith("{") && s.endsWith("}")) {
    const obj = {};
    for (const part of splitInline(s.slice(1, -1))) {
      const idx = findTopColon(part);
      if (idx < 0) continue;
      obj[String(parseYamlScalar(part.slice(0, idx)))] = parseYamlScalar(part.slice(idx + 1));
    }
    return obj;
  }
  if (/^(?:null|~)$/i.test(s)) return null;
  if (/^(?:true|yes|on)$/i.test(s)) return true;
  if (/^(?:false|no|off)$/i.test(s)) return false;
  if (/^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$/i.test(s)) return Number(s);
  return s;
}

function parseYaml(text) {
  const rawLines = String(text || "").replace(/^\uFEFF/, "").split(/\r?\n/);
  const lines = [];
  for (const raw of rawLines) {
    const clean = stripYamlComment(raw);
    if (!clean.trim()) continue;
    if (/^\s*(?:---|\.\.\.)\s*$/.test(clean)) continue;
    const indent = clean.match(/^\s*/)[0].replace(/\t/g, "  ").length;
    lines.push({ indent, text: clean.trim() });
  }
  let idx = 0;
  const isSeqItem = (t) => t === "-" || t.startsWith("- ");
  function parseBlock(indent) {
    if (idx >= lines.length || lines[idx].indent < indent) return null;
    if (isSeqItem(lines[idx].text)) return parseSeq(lines[idx].indent);
    return parseMap(lines[idx].indent);
  }
  function parseMap(indent) {
    const obj = {};
    while (idx < lines.length && lines[idx].indent === indent && !isSeqItem(lines[idx].text)) {
      const line = lines[idx];
      const colon = findTopColon(line.text);
      if (colon < 0) throw new Error(`YAML 行缺少冒号: ${line.text}`);
      const key = String(parseYamlScalar(line.text.slice(0, colon)));
      const valRaw = line.text.slice(colon + 1).trim();
      idx += 1;
      if (valRaw === "") {
        if (idx < lines.length && (lines[idx].indent > indent || (lines[idx].indent === indent && isSeqItem(lines[idx].text)))) {
          obj[key] = parseBlock(lines[idx].indent);
        } else {
          obj[key] = null;
        }
      } else {
        obj[key] = parseYamlScalar(valRaw);
      }
    }
    return obj;
  }
  function parseSeq(indent) {
    const arr = [];
    while (idx < lines.length && lines[idx].indent === indent && isSeqItem(lines[idx].text)) {
      const rest = lines[idx].text === "-" ? "" : lines[idx].text.slice(2).trim();
      idx += 1;
      if (!rest) {
        if (idx < lines.length && lines[idx].indent > indent) arr.push(parseBlock(lines[idx].indent));
        else arr.push(null);
        continue;
      }
      const colon = findTopColon(rest);
      if (colon > 0 && !rest.startsWith("[") && !rest.startsWith("{")) {
        const obj = {};
        const key = String(parseYamlScalar(rest.slice(0, colon)));
        const valRaw = rest.slice(colon + 1).trim();
        if (valRaw === "") {
          if (idx < lines.length && (lines[idx].indent > indent || (lines[idx].indent === indent && isSeqItem(lines[idx].text)))) {
            obj[key] = parseBlock(lines[idx].indent);
          } else {
            obj[key] = null;
          }
        } else {
          obj[key] = parseYamlScalar(valRaw);
        }
        if (idx < lines.length && lines[idx].indent > indent && !isSeqItem(lines[idx].text)) {
          Object.assign(obj, parseMap(lines[idx].indent));
        }
        arr.push(obj);
      } else {
        arr.push(parseYamlScalar(rest));
      }
    }
    return arr;
  }
  if (!lines.length) return null;
  const result = parseBlock(lines[0].indent);
  if (idx < lines.length) throw new Error(`YAML 存在无法解析的行: ${lines[idx].text}`);
  return result;
}

// ---- 发现并真实执行 game/tests/scenarios/<req>/index.yaml|json ----
const scenarioRoot = path.join(root, "tests", "scenarios");
const scenarioSources = [];
if (fs.existsSync(scenarioRoot)) {
  for (const entry of fs.readdirSync(scenarioRoot, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))) {
    const full = path.join(scenarioRoot, entry.name);
    if (entry.isDirectory()) {
      for (const fname of ["index.yaml", "index.json"]) {
        const fpath = path.join(full, fname);
        if (fs.existsSync(fpath)) {
          scenarioSources.push({ file: fpath, kind: fname.endsWith(".json") ? "json" : "yaml" });
          break;
        }
      }
    } else if (/\.(?:json|ya?ml)$/i.test(entry.name)) {
      scenarioSources.push({ file: full, kind: /\.json$/i.test(entry.name) ? "json" : "yaml" });
    }
  }
}

const replayPath = path.join(root, "tools", "scenario_replay.mjs");
const scenarioResults = [];
let scenariosFound = 0;
let scenariosRun = 0;

// ---- 冒烟作用域：SE_SMOKE_REQ_IDS（逗号分隔的 req 白名单，大小写不敏感）----
// 未设置时保持原行为（跑全部场景）；设置时只跑本执行组负责的 req，
// 避免把尚未生产的模块场景误判为冒烟失败。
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
let skippedOutOfScope = 0;

function scenarioReqId(scenario, source) {
  const declared = String((scenario && scenario.req_id) || "").trim();
  if (declared) return declared;
  // 回退：场景条目缺少 req_id 时，用场景文件所在目录名（game/tests/scenarios/<req>/）匹配
  const relPath = rel(source.file);
  const match = relPath.match(/(?:^|\/)tests\/scenarios\/([^/]+)\//i);
  return match ? match[1] : "";
}

function inSmokeScope(reqId) {
  if (!scopedReqSet.size) return true;
  const key = String(reqId || "").trim().toUpperCase();
  return Boolean(key) && scopedReqSet.has(key);
}

function pathContainsReqId(relPath, reqId) {
  const token = String(reqId || "").trim().toLowerCase();
  if (!token) return false;
  const escaped = token.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`(?:^|[/._-])${escaped}(?:$|[/._-])`).test(String(relPath || "").toLowerCase());
}

function testInSmokeScope(category, filePath) {
  if (!scopedReqSet.size) return true;
  if (category === "replay") return true;
  const relPath = rel(filePath);
  if (category === "systems") {
    for (const reqId of scopedReqIds) {
      if (pathContainsReqId(relPath, reqId)) return true;
    }
    return false;
  }
  // tests/integration/：单组合流阶段默认跳过未显式指向 INTEG-RUNTIME 的集成测试，
  // 避免把尚未合流的联调测试误判为单组冒烟失败。
  if (scopedReqSet.has("INTEG-RUNTIME")) return true;
  return relPath.toLowerCase().includes("integ-runtime");
}

function collectScenarios(source) {
  let data;
  if (source.kind === "json") {
    data = JSON.parse(fs.readFileSync(source.file, "utf-8"));
  } else {
    data = parseYaml(fs.readFileSync(source.file, "utf-8"));
  }
  if (data && typeof data === "object" && !Array.isArray(data) && Array.isArray(data.scenarios)) {
    return data.scenarios;
  }
  if (data && typeof data === "object" && !Array.isArray(data) && typeof data.scenario_id === "string") {
    return [data];
  }
  throw new Error(`${rel(source.file)} 缺少 scenarios 数组（或单个 scenario/v1 对象）`);
}

if (scenarioSources.length && !fs.existsSync(replayPath)) {
  errors.push("缺少 game/tools/scenario_replay.mjs，无法执行真实验收场景");
}

let tmpDir = null;
try {
  for (const source of scenarioSources) {
    let scenarios = [];
    try {
      scenarios = collectScenarios(source);
    } catch (err) {
      errors.push(`${rel(source.file)}: 场景索引解析失败: ${err.message}`);
      continue;
    }
    for (const scenario of scenarios) {
      scenariosFound += 1;
      const sid = String((scenario && scenario.scenario_id) || "");
      const rid = scenarioReqId(scenario, source);
      if (!inSmokeScope(rid)) {
        skippedOutOfScope += 1;
        continue;
      }
      if (!scenario || typeof scenario !== "object" || !sid || !rid || !Array.isArray(scenario.steps) || typeof scenario.expect !== "object") {
        errors.push(`${rel(source.file)}: 场景条目缺少 scenario_id/req_id/steps/expect`);
        continue;
      }
      if (!fs.existsSync(replayPath)) continue;
      if (!tmpDir) tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "html5-smoke-"));
      const scenFile = path.join(tmpDir, `${sid.replace(/[^A-Za-z0-9._-]/g, "_")}.json`);
      // 条目未声明 req_id 时用目录名补全，保证回放器仍能按 req 定位系统实现。
      const replayScenario = scenario.req_id ? scenario : { ...scenario, req_id: rid };
      fs.writeFileSync(scenFile, JSON.stringify(replayScenario), "utf-8");
      const proc = spawnSync(process.execPath, [replayPath, scenFile], {
        cwd: root,
        encoding: "utf-8",
        timeout: 30000,
      });
      scenariosRun += 1;
      const rawOut = String(proc.stdout || "").trim();
      const lastLine = rawOut.split(/\r?\n/).filter((x) => x.trim()).pop() || "";
      let parsed = null;
      try {
        parsed = JSON.parse(lastLine);
      } catch (_err) {
        parsed = null;
      }
      if (proc.status !== 0) {
        const detail = String(proc.stderr || rawOut || "").trim().slice(0, 300);
        errors.push(`${sid}: scenario_replay.mjs 退出码=${proc.status} ${detail}`);
        scenarioResults.push({ scenario_id: sid, passed: false, exit_code: proc.status });
        continue;
      }
      if (!parsed || typeof parsed !== "object") {
        errors.push(`${sid}: scenario_replay.mjs 未输出合法 JSON 结果`);
        scenarioResults.push({ scenario_id: sid, passed: false, exit_code: proc.status });
        continue;
      }
      const ok = parsed.passed === true && String(parsed.scenario_id || "") === sid;
      const scErrors = Array.isArray(parsed.errors) ? parsed.errors.map(String) : [];
      if (!ok) {
        errors.push(`${sid}: 场景回放未通过: ${scErrors.join("; ") || "passed!=true"}`);
      }
      scenarioResults.push({ scenario_id: sid, passed: ok, errors: scErrors });
    }
  }
} finally {
  if (tmpDir) {
    try {
      fs.rmSync(tmpDir, { recursive: true, force: true });
    } catch (_err) {
      // 忽略临时目录清理失败
    }
  }
}

// ---- 发现并真实执行 game/tests/systems/ 与 game/tests/integration/ 下的 *.test.mjs / *.test.js ----
function collectTestFiles(dir, out = []) {
  if (!fs.existsSync(dir)) return out;
  for (const entry of fs.readdirSync(dir, { withFileTypes: true }).sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))) {
    if (entry.name === "node_modules" || entry.name.startsWith(".")) continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) collectTestFiles(full, out);
    else if (/\.test\.(?:m?js)$/i.test(entry.name)) out.push(full);
  }
  return out;
}

const testSources = [];
const replayTest = path.join(root, "tests", "replay.test.mjs");
if (fs.existsSync(replayTest)) {
  testSources.push({ category: "replay", file: replayTest });
}
for (const category of ["systems", "integration"]) {
  for (const file of collectTestFiles(path.join(root, "tests", category))) {
    testSources.push({ category, file });
  }
}
const testResults = [];
let testsFound = 0;
let testsRun = 0;
let testsSkippedOutOfScope = 0;
for (const item of testSources) {
  testsFound += 1;
  if (!testInSmokeScope(item.category, item.file)) {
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
  engine: "html5-web",
  parsed_json: parsedJson,
  scenarios_found: scenariosFound,
  scenarios_run: scenariosRun,
  skipped_out_of_scope: skippedOutOfScope,
  scenario_results: scenarioResults,
  tests_found: testsFound,
  tests_run: testsRun,
  tests_skipped_out_of_scope: testsSkippedOutOfScope,
  tests_passed: testsRun - testsFailed,
  tests_failed: testsFailed,
  test_results: testResults,
  errors,
};
if (scopedReqIds.length) payload.scoped_req_ids = scopedReqIds;
if (errors.length) {
  emit(payload);
  process.exit(1);
}
emit(payload);

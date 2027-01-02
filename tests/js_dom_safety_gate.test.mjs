import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..");

const JS_TO_HTML = [
  ["deliberation_frontend/app.js", "deliberation_frontend/index.html"],
  ["frontend/app.js", "frontend/index.html"],
  ["frontend/execution.js", "frontend/index.html"],
  ["frontend/execution-checks.js", "frontend/index.html"],
  ["frontend/workflow_dag.js", "frontend/index.html"],
  ["frontend/architecture.js", "frontend/architecture.html"],
  ["frontend/screen.js", "frontend/screen.html"],
  ["studio_frontend/app.js", "studio_frontend/index.html"],
  ["studio_frontend/agent_chat.js", "studio_frontend/index.html"],
];

function extractStaticHtmlIds(htmlRelPath) {
  const txt = fs.readFileSync(path.join(REPO_ROOT, htmlRelPath), "utf8");
  const ids = new Set();
  for (const m of txt.matchAll(/\bid\s*=\s*["']([^"']+)["']/g)) {
    ids.add(m[1]);
  }
  return ids;
}

function extractBlockAfter(src, marker) {
  const start = src.indexOf(marker);
  assert.notEqual(start, -1, `Expected marker not found: ${marker}`);
  const braceStart = src.indexOf("{", start);
  assert.notEqual(braceStart, -1, `Opening brace not found for: ${marker}`);
  let depth = 0;
  let inSingle = false;
  let inDouble = false;
  let inTemplate = false;
  let escaped = false;
  for (let i = braceStart; i < src.length; i++) {
    const ch = src[i];
    if (escaped) {
      escaped = false;
      continue;
    }
    if (ch === "\\") {
      escaped = true;
      continue;
    }
    if (!inDouble && !inTemplate && ch === "'") {
      inSingle = !inSingle;
      continue;
    }
    if (!inSingle && !inTemplate && ch === '"') {
      inDouble = !inDouble;
      continue;
    }
    if (!inSingle && !inDouble && ch === "`") {
      inTemplate = !inTemplate;
      continue;
    }
    if (inSingle || inDouble || inTemplate) continue;
    if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(`Unclosed block for marker: ${marker}`);
}

// ---------------------------------------------------------------------------
// Gate 1: No unguarded bare dynamic DOM chains for .value / .checked / .focus / .click
// ---------------------------------------------------------------------------
{
  const htmlCache = new Map();
  const bareChainRe =
    /(?:\$|document\.getElementById)\(\s*["']([^"']+)["']\s*\)\.(value|checked|focus|click)\b/g;
  const violations = [];

  for (const [jsRel, htmlRel] of JS_TO_HTML) {
    if (!htmlCache.has(htmlRel)) {
      htmlCache.set(htmlRel, extractStaticHtmlIds(htmlRel));
    }
    const staticIds = htmlCache.get(htmlRel);
    const lines = fs.readFileSync(path.join(REPO_ROOT, jsRel), "utf8").split(/\r?\n/);

    lines.forEach((line, idx) => {
      const trimmed = line.trim();
      if (trimmed.startsWith("//") || trimmed.startsWith("*")) return;
      for (const m of line.matchAll(bareChainRe)) {
        const id = m[1];
        const prop = m[2];
        if (staticIds.has(id)) continue;
        // Allow inline explicit guard on the same line: if ($("id")) $("id").value = ...
        const inlineGuardRe = new RegExp(`if\\s*\\([^)]*(?:\\$|document\\.getElementById)\\(\\s*["']${id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}["']\\s*\\)`);
        if (inlineGuardRe.test(line)) continue;
        violations.push(`${jsRel}:${idx + 1}: unguarded dynamic DOM access ("${id}").${prop} -> ${trimmed.slice(0, 120)}`);
      }
    });
  }

  assert.deepEqual(
    violations,
    [],
    `Found unguarded dynamic DOM .value/.checked/.focus/.click accesses:\n${violations.join("\n")}`
  );
}

// ---------------------------------------------------------------------------
// Gate 2 (#01 Regression): deliberation_frontend Step 0 submit must never read
// DOM .value after await api("POST", "/api/projects") or applySessionPayload
// ---------------------------------------------------------------------------
{
  const src = fs.readFileSync(path.join(REPO_ROOT, "deliberation_frontend/app.js"), "utf8");
  const submitBlock = extractBlockAfter(src, "submitS0Btn.onclick = async () =>");
  const postIdx = submitBlock.indexOf('api("POST", "/api/projects"');
  assert.notEqual(postIdx, -1, "s0-submit block must call POST /api/projects");
  const afterPost = submitBlock.slice(postIdx);
  const postReads = [...afterPost.matchAll(/\$\(\s*["']s0-[^"']+["']\s*\)\??\.value/g)];
  assert.equal(
    postReads.length,
    0,
    `deliberation_frontend/app.js s0-submit must not read #s0-*.value after POST/applySessionPayload: ${postReads.map((m) => m[0]).join(", ")}`
  );
}

// ---------------------------------------------------------------------------
// Gate 3 (#01 Twin Regression): studio_frontend plugin scaffold submit must
// snapshot all #sc-* inputs BEFORE renderPluginsPanel()
// ---------------------------------------------------------------------------
{
  const src = fs.readFileSync(path.join(REPO_ROOT, "studio_frontend/app.js"), "utf8");
  const scaffoldBlock = extractBlockAfter(src, "submitSc.onclick = async () =>");
  const codeOnly = scaffoldBlock.replace(/\/\/[^\n]*/g, "");
  const renderIdx = codeOnly.indexOf("renderPluginsPanel()");
  assert.notEqual(renderIdx, -1, "ep-scaffold-submit should re-render panel while busy");
  const afterRender = codeOnly.slice(renderIdx);
  const postReads = [...afterRender.matchAll(/\$\(\s*["']sc-[^"']+["']\s*\)\??\.value/g)];
  assert.equal(
    postReads.length,
    0,
    `studio_frontend/app.js ep-scaffold-submit must not read #sc-*.value after renderPluginsPanel(): ${postReads.map((m) => m[0]).join(", ")}`
  );
}

// ---------------------------------------------------------------------------
// Gate 4: Modal form controls must not be read via bare document.getElementById(...).value
// ---------------------------------------------------------------------------
{
  const modalTargets = [
    ["frontend/app.js", ["cr-reqs", "cr-prob", "cr-delta", "m-qa-mode", "m-qa-model", "m-qa-fallback", "m-ar-mode", "m-ar-model"]],
    ["frontend/execution.js", ["l3r-mode", "l3-load-dir", "l3-load-engine"]],
    ["deliberation_frontend/app.js", ["s0-ideation", "s0-scope", "s0-name", "s0-nl", "rfc-id", "rfc-tier", "rfc-prob", "rfc-delta"]],
  ];
  const violations = [];
  for (const [rel, ids] of modalTargets) {
    const src = fs.readFileSync(path.join(REPO_ROOT, rel), "utf8");
    for (const id of ids) {
      const re = new RegExp(`(?:\\$|document\\.getElementById)\\(\\s*["']${id}["']\\s*\\)\\.value\\b`, "g");
      const lines = src.split(/\r?\n/);
      lines.forEach((line, idx) => {
        if (re.test(line)) {
          const inlineGuardRe = new RegExp(`if\\s*\\([^)]*(?:\\$|document\\.getElementById)\\(\\s*["']${id}["']\\s*\\)`);
          if (!inlineGuardRe.test(line)) {
            violations.push(`${rel}:${idx + 1}: bare ("${id}").value`);
          }
        }
      });
    }
  }
  assert.deepEqual(violations, [], `Modal/dynamic form bare .value violations:\n${violations.join("\n")}`);
}

console.log("PASS js_dom_safety_gate.test.mjs (4 gates verified)");

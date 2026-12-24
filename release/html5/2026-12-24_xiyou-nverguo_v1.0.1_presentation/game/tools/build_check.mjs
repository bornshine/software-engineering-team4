import fs from "node:fs";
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

// 2. src/ 与 tools/ 下全部 JS/MJS 语法检查
for (const file of [...walk(path.join(root, "src")), ...walk(path.join(root, "tools"))]) {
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

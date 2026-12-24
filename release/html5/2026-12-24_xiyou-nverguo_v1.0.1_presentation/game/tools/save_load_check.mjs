import fs from "node:fs";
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

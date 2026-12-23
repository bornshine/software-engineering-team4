import fs from "node:fs";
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

#!/usr/bin/env node
/**
 * Authoritative scenario/v1 deterministic replay harness (injected by L2 Orchestrator).
 *
 * 回放求值核心统一来自平台共享规则运行时 `./rule_runtime.mjs`（同一目录随
 * 回放器落盘；游戏运行时使用同一份 `game/src/platform/rule_runtime.mjs`），
 * 本文件只负责场景加载、恒真/空 transitions 拦截、CLI 输出与断言比对。
 *
 * Exports evaluateScenario / runScenario / replayScenario, and supports direct CLI invocation.
 * Always exits 0 on structured evaluation (reporting assertion mismatches in errors[]).
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  applyTransitions,
  canonInput,
  whenStateConditionMatches,
} from "./rule_runtime.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
// When injected at game/tools/scenario_replay.mjs, gameRoot is game/
const gameRoot = path.resolve(__dirname, "..");

export { applyTransitions, canonInput, whenStateConditionMatches };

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
    if (fs.existsSync(preferred)) {
      return JSON.parse(fs.readFileSync(preferred, "utf-8"));
    }
    if (fs.existsSync(sysDir)) {
      const jsonFiles = fs.readdirSync(sysDir).filter((f) => f.endsWith(".json")).sort();
      for (const jf of jsonFiles) {
        const candidate = JSON.parse(fs.readFileSync(path.join(sysDir, jf), "utf-8"));
        if (candidate && typeof candidate === "object") {
          return candidate;
        }
      }
    }
  }
  return null;
}

function collectInjectedEvents(scenario) {
  const injected = new Set();
  for (const step of (scenario && scenario.steps) || []) {
    for (const act of step.actions || []) {
      if (act && act.inject_event != null) {
        const ev = String(act.inject_event).trim();
        if (ev) injected.add(ev);
      }
    }
  }
  return injected;
}

function hasInputAction(scenario) {
  for (const step of (scenario && scenario.steps) || []) {
    for (const act of step.actions || []) {
      if (act && act.input != null && String(act.input).trim() !== "") return true;
    }
  }
  return false;
}

function hasAnyAction(scenario) {
  for (const step of (scenario && scenario.steps) || []) {
    if (Array.isArray(step && step.actions) && step.actions.length > 0) return true;
  }
  return false;
}

export function scenarioTautologyReason(scenario) {
  if (!hasAnyAction(scenario)) {
    return "场景 steps 不包含任何可执行动作（空步），回放器不会触发任何状态转移（空步场景，禁止作为验收依据）";
  }
  const initial = (scenario && scenario.initial_state) || {};
  const expect = (scenario && scenario.expect) || {};
  const injected = collectInjectedEvents(scenario);
  const expectedEvents = Array.isArray(expect.events_include)
    ? expect.events_include
        .filter((ev) => ev != null && String(ev).trim() !== "")
        .map((ev) => String(ev).trim())
    : [];
  const excludedEvents = Array.isArray(expect.events_exclude)
    ? expect.events_exclude
        .filter((ev) => ev != null && String(ev).trim() !== "")
        .map((ev) => String(ev).trim())
    : [];
  const stateChanges = Object.keys(expect.final_state || {}).filter(
    (k) => initial[k] !== expect.final_state[k]
  );
  const legacyAssertion =
    (expect.states && typeof expect.states === "object" && Object.keys(expect.states).length > 0) ||
    (Array.isArray(expect.emitted_events) && expect.emitted_events.length > 0);
  if (expectedEvents.length > 0 && expectedEvents.every((ev) => injected.has(ev))) {
    return `期望事件 ${JSON.stringify(expectedEvents)} 全部由 inject_event 注入提供（回显），不能证明实现产生了该事件（恒真场景，禁止作为通过依据）`;
  }
  const isInputNegative = excludedEvents.length > 0 && hasInputAction(scenario);
  if (expectedEvents.length === 0 && stateChanges.length === 0 && !legacyAssertion && !isInputNegative) {
    return "场景未断言任何状态变化、非注入事件或带 input 驱动的 events_exclude 负向抑制（空跑/同义反复场景，禁止作为通过依据）";
  }
  if (stateChanges.length > 0 && injected.size > 0 && !hasInputAction(scenario)) {
    return `期望状态变化 ${JSON.stringify(stateChanges)} 完全由 inject_event 注入造成，缺少 input 动作驱动实现逻辑（恒真场景，禁止作为通过依据）`;
  }
  return "";
}

export function evaluateScenario(scenario, implOverride = null) {
  const scenarioId = String((scenario && scenario.scenario_id) || "");
  const reqId = String((scenario && scenario.req_id) || "");
  const covers = Array.isArray(scenario && scenario.covers) ? scenario.covers.map(String) : [];

  let impl = implOverride;
  if (!impl) {
    try {
      impl = loadSystemSpec(reqId);
    } catch (err) {
      return {
        passed: false,
        scenario_id: scenarioId,
        req_id: reqId,
        covers,
        final_state: { ...((scenario && scenario.initial_state) || {}) },
        emitted_events: [],
        errors: [`系统规格 JSON 损坏 (${reqId}): ${err.message}`],
      };
    }
  }

  if (!impl) {
    return {
      passed: false,
      scenario_id: scenarioId,
      req_id: reqId,
      covers,
      final_state: { ...((scenario && scenario.initial_state) || {}) },
      emitted_events: [],
      errors: [`缺少系统实现文件 game/src/systems/${reqId.toLowerCase()}/${reqId.toLowerCase()}_system.json`],
    };
  }

  const errors = [];
  const declaredInputs = new Set(
    Array.isArray(impl.inputs) ? impl.inputs.map((x) => canonInput(String(x))) : []
  );
  const declaredStates = new Set(Array.isArray(impl.states) ? impl.states.map(String) : Object.keys((scenario && scenario.initial_state) || {}));
  const declaredEvents = new Set(Array.isArray(impl.events) ? impl.events.map(String) : []);
  for (const step of (scenario && scenario.steps) || []) {
    for (const act of step.actions || []) {
      if (act.input && declaredInputs.size > 0 && !declaredInputs.has(canonInput(act.input))) {
        errors.push(`系统实现未声明输入 ${act.input}`);
      }
    }
  }

  const expect = (scenario && scenario.expect) || {};
  const transitions = Array.isArray(impl.transitions) ? impl.transitions : [];
  if (transitions.length === 0) {
    const hasPositiveExpectation =
      Object.keys(expect.final_state || {}).length > 0 ||
      (Array.isArray(expect.events_include) && expect.events_include.length > 0) ||
      Object.keys(expect.states || {}).length > 0 ||
      (Array.isArray(expect.events_exclude) &&
        expect.events_exclude.some((ev) => ev != null && String(ev).trim() !== "")) ||
      (Array.isArray(expect.emitted_events) && expect.emitted_events.length > 0);
    if (hasPositiveExpectation) {
      return {
        passed: false,
        scenario_id: scenarioId,
        req_id: reqId,
        covers,
        final_state: { ...((scenario && scenario.initial_state) || {}) },
        emitted_events: [],
        errors: [
          `系统实现 ${reqId} 缺少可执行 transitions，无法证明场景断言（禁止空实现回放假绿）`,
        ],
      };
    }
  }
  const tautologyReason = scenarioTautologyReason(scenario || {});
  if (tautologyReason) {
    return {
      passed: false,
      scenario_id: scenarioId,
      req_id: reqId,
      covers,
      final_state: { ...((scenario && scenario.initial_state) || {}) },
      emitted_events: [],
      injected_events: [...collectInjectedEvents(scenario)],
      errors: [tautologyReason],
    };
  }
  const implInitialState =
    impl && typeof impl.initial_state === "object" && !Array.isArray(impl.initial_state)
      ? impl.initial_state
      : {};
  const implFramePolicy =
    impl && typeof impl.frame_policy === "object" && !Array.isArray(impl.frame_policy)
      ? impl.frame_policy
      : {};
  const { state, emitted, diagnostics } = applyTransitions(
    scenario || {},
    transitions,
    implInitialState,
    implFramePolicy,
    impl.eval_mode || ""
  );

  const toFiniteNumber = (v) => {
    if (typeof v === "number") return Number.isFinite(v) ? v : null;
    if (typeof v === "string") {
      const s = v.trim();
      if (/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/.test(s)) {
        const n = Number(s);
        return Number.isFinite(n) ? n : null;
      }
    }
    return null;
  };
  const equal = (a, b) => {
    if (typeof a === "number" && typeof b === "number") {
      return Number.isFinite(a) && Number.isFinite(b) ? Math.abs(a - b) < 1e-9 : a === b;
    }
    if (typeof b === "string") {
      const s = b.trim();
      const cmp = s.match(/^(>=|<=|!=|==|>|<)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)$/);
      if (cmp) {
        const num = toFiniteNumber(a);
        const rhs = Number(cmp[2]);
        if (num === null || !Number.isFinite(rhs)) return false;
        switch (cmp[1]) {
          case ">": return num > rhs;
          case ">=": return num >= rhs - 1e-9;
          case "<": return num < rhs;
          case "<=": return num <= rhs + 1e-9;
          case "==": return Math.abs(num - rhs) < 1e-9;
          case "!=": return Math.abs(num - rhs) >= 1e-9;
        }
      }
      const rng = s.match(/^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(?:~|\.\.)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)$/);
      if (rng) {
        const num = toFiniteNumber(a);
        const lo = Number(rng[1]);
        const hi = Number(rng[2]);
        if (num === null || !Number.isFinite(lo) || !Number.isFinite(hi)) return false;
        return num >= lo - 1e-9 && num <= hi + 1e-9;
      }
    }
    return a === b;
  };
  const display = v => typeof v === "number" ? v.toPrecision(17) : JSON.stringify(v);
  for (const [k, expectedVal] of Object.entries(expect.final_state || {})) {
    if (!equal(state[k], expectedVal)) {
      errors.push(`期望 ${k}=${JSON.stringify(expectedVal)}，实际=${display(state[k])}`);
    }
  }
  for (const ev of expect.events_include || []) {
    if (!emitted.includes(ev)) {
      errors.push(`期望触发事件 ${ev} 未触发（实际=${JSON.stringify(emitted)}）`);
    }
  }
  for (const ev of expect.events_exclude || []) {
    if (emitted.includes(ev)) {
      errors.push(`禁用事件 ${ev} 被错误触发`);
    }
  }
  if (expect.states && typeof expect.states === "object") {
    for (const [k, expectedVal] of Object.entries(expect.states)) {
      if (declaredStates.size > 0 && !declaredStates.has(k)) {
        errors.push(`Expected state ${k} not declared in system implementation.`);
      } else if (transitions.length > 0 && k in state && !equal(state[k], expectedVal)) {
        errors.push(`State mismatch for ${k}: expected=${JSON.stringify(expectedVal)}, actual=${display(state[k])}`);
      }
    }
  }
  if (Array.isArray(expect.emitted_events)) {
    for (const ev of expect.emitted_events) {
      if (declaredEvents.size > 0 && !declaredEvents.has(ev) && !emitted.includes(ev)) {
        errors.push(`Expected event ${ev} not declared or emitted by system implementation.`);
      }
    }
  }

  return {
    passed: errors.length === 0,
    scenario_id: scenarioId,
    req_id: reqId,
    covers,
    final_state: state,
    emitted_events: emitted,
    injected_events: [...collectInjectedEvents(scenario)],
    ...(diagnostics.length ? { rule_diagnostics: diagnostics } : {}),
    errors,
  };
}

export const runScenario = evaluateScenario;
export const replayScenario = evaluateScenario;

function main() {
  const scenPath = process.argv[2];
  if (!scenPath) {
    outputResult({
      passed: false,
      scenario_id: "",
      req_id: "",
      covers: [],
      errors: ["缺少 scenario/v1 文件路径参数"],
    });
  }

  let scenario;
  try {
    scenario = JSON.parse(fs.readFileSync(scenPath, "utf-8"));
  } catch (err) {
    outputResult({
      passed: false,
      scenario_id: "",
      req_id: "",
      covers: [],
      errors: [`无法解析场景 JSON: ${err.message}`],
    });
  }

  outputResult(evaluateScenario(scenario));
}

const isDirectRun = Boolean(process.argv[1]) && path.resolve(process.argv[1]) === __filename;
if (isDirectRun) {
  main();
}

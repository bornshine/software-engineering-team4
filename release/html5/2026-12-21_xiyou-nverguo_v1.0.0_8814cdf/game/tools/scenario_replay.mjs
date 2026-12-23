#!/usr/bin/env node
/**
 * Authoritative scenario/v1 deterministic replay harness (injected by L2 Orchestrator).
 *
 * Exports evaluateScenario / runScenario / replayScenario, and supports direct CLI invocation.
 * Always exits 0 on structured evaluation (reporting assertion mismatches in errors[]).
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
// When injected at game/tools/scenario_replay.mjs, gameRoot is game/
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

function toComparableNumber(value) {
  if (typeof value === "number") return Number.isFinite(value) ? value : NaN;
  if (typeof value === "string" && value.trim() !== "") {
    const num = Number(value);
    return Number.isFinite(num) ? num : NaN;
  }
  return NaN;
}

// 与 Python 解释器 (_canonical_input_id) 保持一致：去空白、双前缀折叠、
// IN_SE_DRIVE/SE_DRIVE 映射到契约驱动输入 se_drive。
export function canonInput(value) {
  let text = String(value ?? "").trim();
  const upper = text.toUpperCase();
  if (upper === "IN_SE_DRIVE" || upper === "SE_DRIVE") return "se_drive";
  while (text.startsWith("IN_IN_")) {
    text = text.slice(3);
  }
  return text;
}

function whenStateConditionMatches(actual, condition, key, ruleIndex, diagnostics) {
  if (condition === null || typeof condition !== "object" || Array.isArray(condition)) {
    return actual === condition;
  }
  let matched = true;
  for (const [op, expected] of Object.entries(condition)) {
    let ok = false;
    if (op === "eq") {
      ok = actual === expected;
    } else if (op === "ne") {
      ok = actual !== expected;
    } else if (op === "lt" || op === "lte" || op === "gt" || op === "gte") {
      const a = toComparableNumber(actual);
      const b = toComparableNumber(expected);
      if (Number.isFinite(a) && Number.isFinite(b)) {
        if (op === "lt") ok = a < b;
        else if (op === "lte") ok = a <= b;
        else if (op === "gt") ok = a > b;
        else ok = a >= b;
      }
    } else if (op === "in") {
      if (Array.isArray(expected)) {
        ok = expected.includes(actual);
      } else {
        diagnostics.push(
          `rule[${ruleIndex}] when_state.${key}.in 需要数组条件，已按不匹配处理`
        );
      }
    } else {
      diagnostics.push(
        `rule[${ruleIndex}] when_state.${key} 含未知操作符 ${op}，已按不匹配处理`
      );
    }
    if (!ok) matched = false;
  }
  return matched;
}

export function applyTransitions(scenario, transitions, initialStateDefaults = {}, framePolicy = {}) {
  // 系统 initial_state 给出状态默认值（含实现内部锁标记等），场景 initial_state
  // 提供的字段优先；此前只取场景字段会让 when_state 引用内部状态时永不匹配。
  let state = { ...(initialStateDefaults || {}), ...(scenario.initial_state || {}) };
  const emitted = [];
  const savedStates = new Map();
  const diagnostics = [];
  const policy = framePolicy && typeof framePolicy === "object" && !Array.isArray(framePolicy)
    ? framePolicy
    : {};
  const breakEvent = String(policy.break_priority_event || "");
  const suppressedOnBreak = new Set(
    Array.isArray(policy.suppressed_on_break) ? policy.suppressed_on_break.map(String) : []
  );
  let ruleIndex = 0;
  for (const step of scenario.steps || []) {
    const frameEmitted = [];
    for (const act of step.actions || []) {
      // L2-3: save/load ops snapshot/restore exposed state only; they never emit.
      const actOp = String(act.op || "").trim().toLowerCase();
      const actSlot = String(act.slot || "").trim();
      if (actOp === "save" && actSlot) {
        savedStates.set(actSlot, { ...state });
        continue;
      }
      if (actOp === "load" && actSlot) {
        if (savedStates.has(actSlot)) {
          state = { ...savedStates.get(actSlot) };
        } else {
          diagnostics.push(`load 引用了尚未保存的 slot: ${actSlot}`);
        }
        continue;
      }
      const actInput = act.input;
      const actEvent = act.inject_event;
      // 证据语义：inject_event 只是输入刺激（用于匹配规则的 on_event），绝不进入 emitted；
      // emitted 只包含实现规则 emit_events/emit_event 真正产生的事件。
      for (const rule of transitions) {
        ruleIndex += 1;
        if (!rule || typeof rule !== "object") continue;
        if (rule.on_input && canonInput(rule.on_input) !== canonInput(actInput)) continue;
        if (rule.on_event && rule.on_event !== actEvent) continue;
        // action 未声明 mode 时不约束规则；双方都声明时才要求一致（与 Python/Godot 对齐）。
        if (rule.mode && act.mode && rule.mode !== act.mode) continue;
        const whenSt = rule.when_state || {};
        let matched = true;
        for (const [k, v] of Object.entries(whenSt)) {
          if (!whenStateConditionMatches(state[k], v, k, ruleIndex, diagnostics)) {
            matched = false;
            break;
          }
        }
        if (!matched) continue;
        const setSt = rule.set_state || {};
        for (const [k, expr] of Object.entries(setSt)) {
          if (typeof expr === "string" && (expr.startsWith("+") || expr.startsWith("-"))) {
            const cur = Number(state[k] ?? 0);
            const delta = Number(expr);
            let nxt = Number.isFinite(cur) && Number.isFinite(delta) ? cur + delta : cur;
            const bounds = rule.clamp && rule.clamp[k];
            if (Array.isArray(bounds) && bounds.length === 2) {
              nxt = Math.max(Number(bounds[0]), Math.min(Number(bounds[1]), nxt));
            }
            state[k] = nxt;
          } else {
            state[k] = expr;
          }
        }
        const evList = Array.isArray(rule.emit_events)
          ? rule.emit_events
          : rule.emit_event
            ? [rule.emit_event]
            : [];
        for (const ev of evList) {
          frameEmitted.push(String(ev));
        }
      }
    }
    // 同一结算帧内若产生 break_priority_event，压制 suppressed_on_break 事件。
    const suppressFrame = Boolean(breakEvent) && frameEmitted.includes(breakEvent);
    for (const ev of frameEmitted) {
      if (suppressFrame && suppressedOnBreak.has(ev)) continue;
      emitted.push(ev);
    }
  }
  return { state, emitted, diagnostics };
}

function collectInjectedEvents(scenario) {
  const injected = new Set();
  for (const step of (scenario && scenario.steps) || []) {
    for (const act of step.actions || []) {
      if (act && act.inject_event) injected.add(String(act.inject_event));
    }
  }
  return injected;
}

function hasInputAction(scenario) {
  for (const step of (scenario && scenario.steps) || []) {
    for (const act of step.actions || []) {
      if (act && act.input) return true;
    }
  }
  return false;
}

export function scenarioTautologyReason(scenario) {
  const initial = (scenario && scenario.initial_state) || {};
  const expect = (scenario && scenario.expect) || {};
  const injected = collectInjectedEvents(scenario);
  const expectedEvents = Array.isArray(expect.events_include) ? expect.events_include.map(String) : [];
  const stateChanges = Object.keys(expect.final_state || {}).filter(
    (k) => initial[k] !== expect.final_state[k]
  );
  const legacyAssertion =
    (expect.states && typeof expect.states === "object" && Object.keys(expect.states).length > 0) ||
    (Array.isArray(expect.emitted_events) && expect.emitted_events.length > 0);
  if (expectedEvents.length > 0 && expectedEvents.every((ev) => injected.has(ev))) {
    return `期望事件 ${JSON.stringify(expectedEvents)} 全部由 inject_event 注入提供（回显），不能证明实现产生了该事件（恒真场景，禁止作为通过依据）`;
  }
  if (expectedEvents.length === 0 && stateChanges.length === 0 && !legacyAssertion) {
    return "场景未断言任何状态变化或事件（空跑/同义反复场景，禁止作为通过依据）";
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
      Object.keys(expect.states || {}).length > 0;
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
    implFramePolicy
  );

  for (const [k, expectedVal] of Object.entries(expect.final_state || {})) {
    if (state[k] !== expectedVal) {
      errors.push(`期望 ${k}=${JSON.stringify(expectedVal)}，实际=${JSON.stringify(state[k])}`);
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
      } else if (transitions.length > 0 && k in state && state[k] !== expectedVal) {
        errors.push(`State mismatch for ${k}: expected=${JSON.stringify(expectedVal)}, actual=${JSON.stringify(state[k])}`);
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

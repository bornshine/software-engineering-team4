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

export function applyTransitions(scenario, transitions) {
  const state = { ...(scenario.initial_state || {}) };
  const emitted = [];
  for (const step of scenario.steps || []) {
    for (const act of step.actions || []) {
      const actInput = act.input;
      const actEvent = act.inject_event;
      if (actEvent) {
        emitted.push(actEvent);
      }
      for (const rule of transitions) {
        if (!rule || typeof rule !== "object") continue;
        if (rule.on_input && rule.on_input !== actInput) continue;
        if (rule.on_event && rule.on_event !== actEvent) continue;
        if (rule.mode && rule.mode !== act.mode) continue;
        const whenSt = rule.when_state || {};
        let matched = true;
        for (const [k, v] of Object.entries(whenSt)) {
          if (state[k] !== v) {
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
          emitted.push(String(ev));
        }
      }
    }
  }
  return { state, emitted };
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
  const declaredInputs = new Set(Array.isArray(impl.inputs) ? impl.inputs.map(String) : []);
  const declaredStates = new Set(Array.isArray(impl.states) ? impl.states.map(String) : Object.keys((scenario && scenario.initial_state) || {}));
  const declaredEvents = new Set(Array.isArray(impl.events) ? impl.events.map(String) : []);
  for (const step of (scenario && scenario.steps) || []) {
    for (const act of step.actions || []) {
      if (act.input && declaredInputs.size > 0 && !declaredInputs.has(act.input)) {
        errors.push(`系统实现未声明输入 ${act.input}`);
      }
    }
  }

  const transitions = Array.isArray(impl.transitions) ? impl.transitions : [];
  const { state, emitted } = applyTransitions(scenario || {}, transitions);

  const expect = (scenario && scenario.expect) || {};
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

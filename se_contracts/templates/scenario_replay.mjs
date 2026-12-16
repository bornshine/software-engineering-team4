#!/usr/bin/env node
/**
 * Authoritative scenario/v1 deterministic replay harness (injected by L2 Orchestrator).
 *
 * Protocol:
 * - Receives a single scenario/v1 JSON file path via CLI arg (process.argv[2]).
 * - Reads game/src/systems/<req_slug>/<req_slug>_system.json (if present) and evaluates
 *   steps[].actions[{input|inject_event}] against declared transitions / state_events.
 * - Outputs a single JSON object to stdout:
 *     { passed: boolean, scenario_id: string, req_id: string, covers: string[], errors: string[] }
 * - Always exits with code 0 on evaluation (errors are returned in `errors[]` for structured diagnostics).
 */

import fs from "node:fs";
import path from "node:path";

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + "\n");
  process.exit(0);
}

const args = process.argv.slice(2).filter((a) => a !== "--");
const scenarioFile = args[0];
if (!scenarioFile) {
  emit({
    passed: false,
    scenario_id: "UNKNOWN",
    req_id: "",
    covers: [],
    errors: ["Missing scenario JSON file argument."],
  });
}

let scenario;
try {
  scenario = JSON.parse(fs.readFileSync(scenarioFile, "utf-8"));
} catch (err) {
  emit({
    passed: false,
    scenario_id: path.basename(scenarioFile),
    req_id: "",
    covers: [],
    errors: [`Failed to parse scenario JSON: ${err.message}`],
  });
}

const scenarioId = String(scenario.scenario_id || path.basename(scenarioFile, ".json"));
const reqId = String(scenario.req_id || "");
const covers = Array.isArray(scenario.covers) ? scenario.covers.map(String) : [];
const errors = [];

const cwd = process.cwd();
const slug = reqId.toLowerCase();
const candidates = [
  path.join(cwd, "src", "systems", slug, `${slug}_system.json`),
  path.join(cwd, "game", "src", "systems", slug, `${slug}_system.json`),
];
const implPath = candidates.find((p) => fs.existsSync(p));
if (!implPath) {
  emit({
    passed: false,
    scenario_id: scenarioId,
    req_id: reqId,
    covers,
    errors: [`System implementation artifact not found for ${reqId}`],
  });
}

let impl;
try {
  impl = JSON.parse(fs.readFileSync(implPath, "utf-8"));
} catch (err) {
  emit({
    passed: false,
    scenario_id: scenarioId,
    req_id: reqId,
    covers,
    errors: [`Invalid system JSON (${implPath}): ${err.message}`],
  });
}

const state = { ...(scenario.initial_state || {}) };
const emittedEvents = new Set();
const transitions = Array.isArray(impl.transitions) ? impl.transitions : [];
const declaredStates = new Set(Array.isArray(impl.states) ? impl.states : Object.keys(state));
const declaredEvents = new Set(Array.isArray(impl.events) ? impl.events : []);
const declaredInputs = new Set(Array.isArray(impl.inputs) ? impl.inputs : []);

for (const step of Array.isArray(scenario.steps) ? scenario.steps : []) {
  for (const act of Array.isArray(step.actions) ? step.actions : []) {
    if (act.input) {
      const inp = String(act.input);
      if (declaredInputs.size > 0 && !declaredInputs.has(inp)) {
        errors.push(`Undeclared input action in system impl: ${inp}`);
      }
      for (const tr of transitions) {
        if (tr && tr.on_input === inp) {
          if (tr.set_state && typeof tr.set_state === "object") {
            Object.assign(state, tr.set_state);
          }
          if (tr.emit_event) {
            emittedEvents.add(String(tr.emit_event));
          }
        }
      }
    }
    if (act.inject_event) {
      const ev = String(act.inject_event);
      emittedEvents.add(ev);
      for (const tr of transitions) {
        if (tr && tr.on_event === ev) {
          if (tr.set_state && typeof tr.set_state === "object") {
            Object.assign(state, tr.set_state);
          }
          if (tr.emit_event) {
            emittedEvents.add(String(tr.emit_event));
          }
        }
      }
    }
  }
}

const expect = scenario.expect || {};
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
    if (declaredEvents.size > 0 && !declaredEvents.has(ev) && !emittedEvents.has(ev)) {
      errors.push(`Expected event ${ev} not declared or emitted by system implementation.`);
    }
  }
}

emit({
  passed: errors.length === 0,
  scenario_id: scenarioId,
  req_id: reqId,
  covers,
  errors,
});

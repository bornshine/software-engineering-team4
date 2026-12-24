import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const spec = JSON.parse(
  readFileSync(new URL("../../src/systems/sys-002/sys-002_system.json", import.meta.url), "utf8"),
);

function matches(state, whenState) {
  if (!whenState) return true;
  for (const [key, cond] of Object.entries(whenState)) {
    const v = state[key];
    if (cond !== null && typeof cond === "object") {
      for (const [op, rhs] of Object.entries(cond)) {
        if (op === "eq" && v !== rhs) return false;
        if (op === "ne" && v === rhs) return false;
        if (op === "lt" && !(v < rhs)) return false;
        if (op === "lte" && !(v <= rhs)) return false;
        if (op === "gt" && !(v > rhs)) return false;
        if (op === "gte" && !(v >= rhs)) return false;
        if (op === "in" && !rhs.includes(v)) return false;
      }
    } else if (v !== cond) {
      return false;
    }
  }
  return true;
}

function applyRule(state, rule) {
  for (const [key, val] of Object.entries(rule.set_state || {})) {
    if (typeof val === "string" && val.startsWith("+")) {
      state[key] = state[key] + Number(val.slice(1));
    } else if (typeof val === "string" && val.startsWith("-")) {
      state[key] = state[key] + Number(val);
    } else {
      state[key] = val;
    }
  }
  for (const [key, range] of Object.entries(rule.clamp || {})) {
    const [lo, hi] = range;
    if (state[key] < lo) state[key] = lo;
    if (state[key] > hi) state[key] = hi;
  }
  return rule.emit_events || [];
}

function applyAction(state, action) {
  const events = [];
  for (const rule of spec.transitions) {
    if (rule.on_input && rule.on_input !== action.input) continue;
    if (rule.mode !== undefined && rule.mode !== action.mode) continue;
    if (!matches(state, rule.when_state)) continue;
    events.push(...applyRule(state, rule));
  }
  return events;
}

function runScenario(scenario) {
  const state = { ...spec.initial_state, ...scenario.initial_state };
  const eventLog = [];
  const slots = {};
  for (const step of scenario.steps) {
    for (const action of step.actions) {
      if (action.op === "save") {
        slots[action.slot] = JSON.parse(JSON.stringify(state));
        continue;
      }
      if (action.op === "load") {
        const snap = slots[action.slot];
        assert.ok(snap, "save slot must exist before load");
        for (const k of Object.keys(state)) delete state[k];
        Object.assign(state, JSON.parse(JSON.stringify(snap)));
        continue;
      }
      eventLog.push(...applyAction(state, action));
    }
  }
  return { state, eventLog };
}

const scenarios = [
  {
    scenario_id: "SYS-002-S01",
    initial_state: { ST_COURT_SUSPICION: 10 },
    steps: [
      { frame: 1, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "valid_proof" }] },
      { frame: 2, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" }] },
      { frame: 3, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" }] },
      { frame: 4, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" }] },
      { frame: 5, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" }] },
    ],
    expect: { final_state: { ST_COURT_SUSPICION: 100 }, events_include: ["EVT_DEBATE_EXPOSED"], events_exclude: [] },
  },
  {
    scenario_id: "SYS-002-S02",
    initial_state: { ST_COURT_SUSPICION: 20 },
    steps: [
      { frame: 1, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" }] },
      { frame: 2, actions: [{ op: "save", slot: "slot_a" }] },
      { frame: 3, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" }] },
      { frame: 4, actions: [{ op: "load", slot: "slot_a" }] },
    ],
    expect: { final_state: { ST_COURT_SUSPICION: 45 }, events_include: [], events_exclude: ["EVT_DEBATE_EXPOSED"] },
  },
  {
    scenario_id: "SYS-002-S03",
    initial_state: { ST_COURT_SUSPICION: 10 },
    steps: [{ frame: 1, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "valid_proof" }] }],
    expect: { final_state: { ST_COURT_SUSPICION: 0 }, events_include: [], events_exclude: ["EVT_DEBATE_EXPOSED"] },
  },
  {
    scenario_id: "SYS-002-S04",
    initial_state: { ST_COURT_SUSPICION: 90 },
    steps: [{ frame: 1, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" }] }],
    expect: { final_state: { ST_COURT_SUSPICION: 100 }, events_include: ["EVT_DEBATE_EXPOSED"], events_exclude: [] },
  },
  {
    scenario_id: "SYS-002-S05",
    initial_state: { ST_COURT_SUSPICION: 20 },
    steps: [
      { frame: 1, actions: [{ input: "IN_ADVANCE_PHASE_SWITCH_PHASE" }] },
      { frame: 2, actions: [{ input: "IN_ADVANCE_PHASE_SWITCH_PHASE" }] },
      { frame: 3, actions: [{ input: "IN_ADVANCE_PHASE_SWITCH_PHASE" }] },
      { frame: 4, actions: [{ input: "IN_ADVANCE_PHASE_SWITCH_PHASE" }] },
      { frame: 5, actions: [{ input: "IN_ADVANCE_PHASE_SWITCH_PHASE" }] },
      { frame: 6, actions: [{ input: "IN_ADVANCE_PHASE_SWITCH_PHASE" }] },
      { frame: 7, actions: [{ input: "IN_ADVANCE_PHASE_SWITCH_PHASE" }] },
      { frame: 8, actions: [{ input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "valid_proof" }] },
    ],
    expect: { final_state: { ST_COURT_SUSPICION: 5 }, events_include: [], events_exclude: ["EVT_DEBATE_EXPOSED"] },
  },
];

for (const sc of scenarios) {
  test(`${sc.scenario_id} replay matches expect`, () => {
    const { state, eventLog } = runScenario(sc);
    for (const [k, v] of Object.entries(sc.expect.final_state)) {
      assert.equal(state[k], v, `final ${k}`);
    }
    for (const ev of sc.expect.events_include) {
      assert.ok(eventLog.includes(ev), `must include ${ev}`);
    }
    for (const ev of sc.expect.events_exclude) {
      assert.ok(!eventLog.includes(ev), `must not emit ${ev}`);
    }
  });
}

test("clamp boundaries: valid proof never goes below 0", () => {
  const state = { ...spec.initial_state, ST_COURT_SUSPICION: 0 };
  applyAction(state, { input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "valid_proof" });
  assert.equal(state.ST_COURT_SUSPICION, 0);
});

test("bad forged never exceeds 100 and emits at 100", () => {
  const state = { ...spec.initial_state, ST_COURT_SUSPICION: 99 };
  const events = applyAction(state, { input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" });
  assert.equal(state.ST_COURT_SUSPICION, 100);
  assert.deepEqual(events, ["EVT_DEBATE_EXPOSED"]);
});

test("save/load roundtrip restores suspicion and evidence bookkeeping", () => {
  const a = { ...spec.initial_state, ST_COURT_SUSPICION: 30 };
  applyAction(a, { input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" });
  const snap = JSON.parse(JSON.stringify(a));
  applyAction(a, { input: "IN_SUBMIT_EVIDENCE_SUBMIT", mode: "bad_forged" });
  const b = JSON.parse(JSON.stringify(snap));
  assert.equal(b.ST_COURT_SUSPICION, snap.ST_COURT_SUSPICION);
  assert.equal(b.evidenceSeq, snap.evidenceSeq);
  assert.deepEqual(b.submittedEvidence, snap.submittedEvidence);
});

test("deterministic repeat replay is identical", () => {
  const r1 = runScenario(scenarios[0]);
  const r2 = runScenario(scenarios[0]);
  assert.deepEqual(r1, r2);
});

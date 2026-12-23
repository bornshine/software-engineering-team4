// SYS-001 自测：直接 import 真实实现与真实系统声明，逐条覆盖验收场景与边界。
// 运行：node game/tests/systems/sys-001/sys-001_replay.test.mjs
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';
import {
  createInitialState,
  advanceFrame,
  replayScenario,
  serializeState,
  deserializeState,
  publicState,
  eventIds,
  STATE_IDS,
  EVENT_IDS,
  INPUT_IDS
} from '../../../src/systems/sys-001/sys-001_engine.js';

const here = dirname(fileURLToPath(import.meta.url));
const declaration = JSON.parse(
  readFileSync(resolve(here, '../../../src/systems/sys-001/sys-001_system.json'), 'utf8')
);

const SCENARIOS = [
  {
    scenario_id: 'SYS-001-SC1',
    covers: ['SYS-001-AC1'],
    initial_state: { ST_WATER_CURSE_STAGE: 0 },
    steps: [
      { frame: 1, actions: [{ inject_event: 'EVT_DRINK_RIVER_WATER' }] },
      { frame: 2, actions: [{ input: 'IN_CONCEAL_DISGUISE' }] },
      { frame: 3, actions: [{ input: 'IN_CONCEAL_DISGUISE' }] }
    ],
    expect: {
      final_state: { ST_WATER_CURSE_STAGE: 3 },
      events_include: [],
      events_exclude: ['EVT_BREAK_CURSE', 'EVT_DEBATE_EXPOSED']
    }
  },
  {
    scenario_id: 'SYS-001-SC2',
    covers: ['SYS-001-AC2'],
    initial_state: { ST_WATER_CURSE_STAGE: 3 },
    steps: [
      {
        frame: 1,
        actions: [{ input: 'IN_SPRING_SAMPLE_SAMPLE' }, { inject_event: 'EVT_DEBATE_EXPOSED' }]
      }
    ],
    expect: {
      final_state: { ST_WATER_CURSE_STAGE: 0 },
      events_include: ['EVT_BREAK_CURSE'],
      events_exclude: []
    }
  },
  {
    scenario_id: 'SYS-001-SC3',
    covers: ['SYS-001-AC1'],
    initial_state: { ST_WATER_CURSE_STAGE: 0 },
    steps: [
      { frame: 1, actions: [{ inject_event: 'EVT_DRINK_RIVER_WATER' }] },
      { frame: 2, actions: [{ input: 'IN_CONCEAL_DISGUISE' }] },
      { frame: 3, actions: [{ input: 'IN_CONCEAL_DISGUISE' }] },
      { frame: 4, actions: [{ input: 'IN_CONCEAL_DISGUISE' }] }
    ],
    expect: {
      final_state: { ST_WATER_CURSE_STAGE: 3 },
      events_include: ['EVT_DEBATE_EXPOSED'],
      events_exclude: ['EVT_BREAK_CURSE']
    }
  },
  {
    scenario_id: 'SYS-001-SC4',
    covers: ['SYS-001-AC2'],
    initial_state: { ST_WATER_CURSE_STAGE: 2 },
    steps: [
      { frame: 1, actions: [{ input: 'IN_SPRING_SAMPLE_SAMPLE' }] },
      { frame: 2, actions: [{ input: 'IN_CONCEAL_DISGUISE' }] }
    ],
    expect: {
      final_state: { ST_WATER_CURSE_STAGE: 0 },
      events_include: ['EVT_BREAK_CURSE'],
      events_exclude: ['EVT_DEBATE_EXPOSED']
    }
  }
];

const results = [];

function check(name, fn) {
  fn();
  results.push(name);
}

function runShared(scenario) {
  const shared = createInitialState(declaration, scenario.initial_state);
  for (const step of scenario.steps) {
    advanceFrame(declaration, shared, step.frame, step.actions);
  }
  return shared;
}

function assertExpect(shared, expect) {
  for (const key of Object.keys(expect.final_state)) {
    assert.equal(shared[key], expect.final_state[key], 'final_state.' + key);
  }
  const ids = eventIds(shared);
  for (const id of expect.events_include) assert.ok(ids.includes(id), 'include ' + id);
  for (const id of expect.events_exclude) assert.ok(!ids.includes(id), 'exclude ' + id);
}

check('contract_declaration_shape', () => {
  assert.deepEqual(declaration.states, STATE_IDS.slice());
  assert.deepEqual(declaration.inputs, INPUT_IDS.slice());
  assert.deepEqual(declaration.events, EVENT_IDS.slice());
  assert.equal(declaration.frame_policy.break_priority_event, 'EVT_BREAK_CURSE');
  assert.deepEqual(declaration.frame_policy.suppressed_on_break, ['EVT_DEBATE_EXPOSED']);
  const emitted = new Set();
  const consumedInputs = new Set();
  const touchedStates = new Set();
  for (const rule of declaration.transitions) {
    for (const id of rule.emit_events || []) emitted.add(id);
    if (rule.on_input) consumedInputs.add(rule.on_input);
    for (const map of [rule.when_state, rule.set_state, rule.clamp]) {
      for (const key of Object.keys(map || {})) touchedStates.add(key);
    }
  }
  for (const id of EVENT_IDS) assert.ok(emitted.has(id), 'emitted ' + id);
  for (const id of INPUT_IDS) assert.ok(consumedInputs.has(id), 'input covered ' + id);
  for (const id of STATE_IDS) assert.ok(touchedStates.has(id), 'state covered ' + id);
});

for (const scenario of SCENARIOS) {
  check('scenario_' + scenario.scenario_id, () => {
    const shared = runShared(scenario);
    assertExpect(shared, scenario.expect);
    const viaReplay = replayScenario(declaration, scenario);
    assert.deepEqual(publicState(viaReplay), publicState(shared));
    assert.deepEqual(eventIds(viaReplay), eventIds(shared));
  });
}

check('ac1_exact_three_after_drink_and_two_conceals', () => {
  const shared = createInitialState(declaration, { ST_WATER_CURSE_STAGE: 0 });
  advanceFrame(declaration, shared, 1, [{ inject_event: 'EVT_DRINK_RIVER_WATER' }]);
  assert.equal(shared.ST_WATER_CURSE_STAGE, 1);
  advanceFrame(declaration, shared, 2, [{ input: 'IN_CONCEAL_DISGUISE' }]);
  assert.equal(shared.ST_WATER_CURSE_STAGE, 2);
  advanceFrame(declaration, shared, 3, [{ input: 'IN_CONCEAL_DISGUISE' }]);
  assert.equal(shared.ST_WATER_CURSE_STAGE, 3);
  assert.ok(!eventIds(shared).includes('EVT_DEBATE_EXPOSED'));
});

check('ac2_same_frame_break_beats_exposed_both_orders', () => {
  const orders = [
    [{ input: 'IN_SPRING_SAMPLE_SAMPLE' }, { inject_event: 'EVT_DEBATE_EXPOSED' }],
    [{ inject_event: 'EVT_DEBATE_EXPOSED' }, { input: 'IN_SPRING_SAMPLE_SAMPLE' }]
  ];
  for (const actions of orders) {
    const shared = createInitialState(declaration, { ST_WATER_CURSE_STAGE: 3 });
    advanceFrame(declaration, shared, 1, actions);
    assert.equal(shared.ST_WATER_CURSE_STAGE, 0);
    assert.ok(eventIds(shared).includes('EVT_BREAK_CURSE'));
    assert.ok(!eventIds(shared).includes('EVT_DEBATE_EXPOSED'));
  }
});

check('boundary_overflow_keeps_three_and_exposes', () => {
  const shared = createInitialState(declaration, { ST_WATER_CURSE_STAGE: 3 });
  advanceFrame(declaration, shared, 1, [{ input: 'IN_CONCEAL_DISGUISE' }]);
  advanceFrame(declaration, shared, 2, [{ input: 'IN_CONCEAL_DISGUISE' }]);
  assert.equal(shared.ST_WATER_CURSE_STAGE, 3);
  assert.equal(eventIds(shared).filter((id) => id === 'EVT_DEBATE_EXPOSED').length, 2);
});

check('lock_prevents_restain_and_increment', () => {
  const shared = createInitialState(declaration, { ST_WATER_CURSE_STAGE: 2 });
  advanceFrame(declaration, shared, 1, [{ input: 'IN_SPRING_SAMPLE_SAMPLE' }]);
  advanceFrame(declaration, shared, 2, [{ inject_event: 'EVT_DRINK_RIVER_WATER' }]);
  advanceFrame(declaration, shared, 3, [{ input: 'IN_CONCEAL_DISGUISE' }]);
  advanceFrame(declaration, shared, 4, [{ input: 'IN_SPRING_SAMPLE_SAMPLE' }]);
  assert.equal(shared.ST_WATER_CURSE_STAGE, 0);
  assert.equal(shared.curseLocked, true);
  assert.equal(eventIds(shared).filter((id) => id === 'EVT_BREAK_CURSE').length, 1);
  assert.ok(!eventIds(shared).includes('EVT_DEBATE_EXPOSED'));
});

check('drink_only_stains_from_zero', () => {
  const shared = createInitialState(declaration, { ST_WATER_CURSE_STAGE: 2 });
  advanceFrame(declaration, shared, 1, [{ inject_event: 'EVT_DRINK_RIVER_WATER' }]);
  assert.equal(shared.ST_WATER_CURSE_STAGE, 2);
  assert.ok(!eventIds(shared).includes('EVT_DRINK_RIVER_WATER'));
});

check('save_load_roundtrip_preserves_shared_state', () => {
  const shared = runShared(SCENARIOS[2]);
  const restored = deserializeState(serializeState(shared));
  assert.deepEqual(restored, shared);
  advanceFrame(declaration, restored, 5, [{ input: 'IN_SPRING_SAMPLE_SAMPLE' }]);
  assert.equal(restored.ST_WATER_CURSE_STAGE, 0);
  assert.ok(eventIds(restored).includes('EVT_BREAK_CURSE'));
});

check('deterministic_repeat_replay', () => {
  const first = serializeState(replayScenario(declaration, SCENARIOS[1]));
  for (let i = 0; i < 32; i += 1) {
    assert.equal(serializeState(replayScenario(declaration, SCENARIOS[1])), first);
  }
});

check('fixed_iteration_perf_summary', () => {
  let checksum = 0;
  for (let i = 0; i < 2000; i += 1) {
    const shared = replayScenario(declaration, SCENARIOS[2]);
    checksum += shared.ST_WATER_CURSE_STAGE + shared.eventSeq + shared.actionSeq;
  }
  assert.equal(checksum, 2000 * (3 + 4 + 4));
});

console.log(JSON.stringify({ total: results.length, passed: results.length, failed: 0, checks: results }, null, 2));

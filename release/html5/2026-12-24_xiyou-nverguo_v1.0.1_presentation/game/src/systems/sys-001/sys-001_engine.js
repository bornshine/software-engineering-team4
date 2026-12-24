// SYS-001 子母河因果印记状态机：纯数据驱动解释器。
// 规则表来自同目录 sys-001_system.json，本文件不内置任何业务常量。
// 全部序号由共享状态的 actionSeq / eventSeq 推导，无模块级可变变量、无时间与随机来源。

export const STATE_IDS = Object.freeze(['ST_WATER_CURSE_STAGE']);
export const EVENT_IDS = Object.freeze([
  'EVT_DRINK_RIVER_WATER',
  'EVT_BREAK_CURSE',
  'EVT_DEBATE_EXPOSED'
]);
export const INPUT_IDS = Object.freeze(['IN_CONCEAL_DISGUISE', 'IN_SPRING_SAMPLE_SAMPLE']);

function isPlainObject(value) {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function cloneValue(value) {
  if (Array.isArray(value)) return value.map(cloneValue);
  if (isPlainObject(value)) {
    const out = {};
    for (const key of Object.keys(value).sort()) out[key] = cloneValue(value[key]);
    return out;
  }
  return value;
}

export function createInitialState(declaration, overrides) {
  const base = cloneValue(declaration.initial_state || {});
  if (isPlainObject(overrides)) {
    for (const key of Object.keys(overrides)) base[key] = cloneValue(overrides[key]);
  }
  if (!Number.isInteger(base.actionSeq)) base.actionSeq = 0;
  if (!Number.isInteger(base.eventSeq)) base.eventSeq = 0;
  if (!Array.isArray(base.eventLog)) base.eventLog = [];
  return base;
}

function matchCondition(actual, condition) {
  if (!isPlainObject(condition)) return actual === condition;
  const ops = ['eq', 'ne', 'lt', 'lte', 'gt', 'gte', 'in'];
  let matched = true;
  for (const op of ops) {
    if (!(op in condition)) continue;
    const expected = condition[op];
    if (op === 'eq') matched = matched && actual === expected;
    else if (op === 'ne') matched = matched && actual !== expected;
    else if (op === 'lt') matched = matched && actual < expected;
    else if (op === 'lte') matched = matched && actual <= expected;
    else if (op === 'gt') matched = matched && actual > expected;
    else if (op === 'gte') matched = matched && actual >= expected;
    else if (op === 'in') matched = matched && Array.isArray(expected) && expected.indexOf(actual) >= 0;
  }
  return matched;
}

function ruleMatches(rule, trigger, state) {
  if (trigger.kind === 'input' && rule.on_input !== trigger.id) return false;
  if (trigger.kind === 'event' && rule.on_event !== trigger.id) return false;
  if (typeof rule.mode === 'string' && rule.mode !== trigger.mode) return false;
  const guard = rule.when_state;
  if (isPlainObject(guard)) {
    for (const key of Object.keys(guard)) {
      if (!matchCondition(state[key], guard[key])) return false;
    }
  }
  return true;
}

function applyAssignments(rule, state) {
  const assignments = rule.set_state;
  if (!isPlainObject(assignments)) return;
  for (const key of Object.keys(assignments)) {
    const raw = assignments[key];
    let next;
    if (typeof raw === 'string' && (raw.charAt(0) === '+' || raw.charAt(0) === '-')) {
      const delta = Number(raw);
      const current = typeof state[key] === 'number' ? state[key] : 0;
      next = current + delta;
    } else {
      next = raw;
    }
    const bounds = isPlainObject(rule.clamp) ? rule.clamp[key] : undefined;
    if (Array.isArray(bounds) && bounds.length === 2 && typeof next === 'number') {
      if (next < bounds[0]) next = bounds[0];
      if (next > bounds[1]) next = bounds[1];
    }
    state[key] = next;
  }
}

function recordEvent(state, eventId, frame) {
  state.eventSeq = state.eventSeq + 1;
  state.eventLog.push({ seq: state.eventSeq, frame: frame, id: eventId });
}

function settleTrigger(declaration, state, trigger, frame) {
  const rules = declaration.transitions || [];
  const emitted = [];
  for (let i = 0; i < rules.length; i += 1) {
    const rule = rules[i];
    if (!ruleMatches(rule, trigger, state)) continue;
    applyAssignments(rule, state);
    const list = Array.isArray(rule.emit_events) ? rule.emit_events : [];
    for (let j = 0; j < list.length; j += 1) {
      recordEvent(state, list[j], frame);
      emitted.push(list[j]);
    }
  }
  return emitted;
}

// 同一结算帧：先按动作声明顺序收集全部刺激，再统一结算；
// 若本帧产生 break_priority_event，则压制 suppressed_on_break 中列出的事件（含注入刺激）。
export function advanceFrame(declaration, sharedState, frame, actions) {
  const policy = declaration.frame_policy || {};
  const priorityEvent = policy.break_priority_event;
  const suppressed = Array.isArray(policy.suppressed_on_break) ? policy.suppressed_on_break : [];
  const queue = [];
  const list = Array.isArray(actions) ? actions : [];
  for (let i = 0; i < list.length; i += 1) {
    const action = list[i];
    if (!isPlainObject(action)) continue;
    if (typeof action.input === 'string') {
      queue.push({ kind: 'input', id: action.input, mode: action.mode });
    } else if (typeof action.inject_event === 'string') {
      queue.push({ kind: 'event', id: action.inject_event, mode: action.mode });
    }
  }
  const produced = [];
  for (let i = 0; i < queue.length; i += 1) {
    const trigger = queue[i];
    sharedState.actionSeq = sharedState.actionSeq + 1;
    const emitted = settleTrigger(declaration, sharedState, trigger, frame);
    for (let j = 0; j < emitted.length; j += 1) produced.push(emitted[j]);
  }
  if (typeof priorityEvent === 'string' && produced.indexOf(priorityEvent) >= 0) {
    sharedState.eventLog = sharedState.eventLog.filter(function (entry) {
      return !(entry.frame === frame && suppressed.indexOf(entry.id) >= 0);
    });
  }
  return sharedState;
}

export function replayScenario(declaration, scenario) {
  const state = createInitialState(declaration, scenario.initial_state);
  const steps = Array.isArray(scenario.steps) ? scenario.steps.slice() : [];
  // 显式确定性排序：按数值 frame 升序，并列时保持声明顺序（稳定排序）。
  steps.sort(function (a, b) {
    const fa = Number(a.frame);
    const fb = Number(b.frame);
    if (fa < fb) return -1;
    if (fa > fb) return 1;
    return 0;
  });
  for (let i = 0; i < steps.length; i += 1) {
    advanceFrame(declaration, state, Number(steps[i].frame), steps[i].actions);
  }
  return state;
}

export function serializeState(state) {
  return JSON.stringify(cloneValue(state));
}

export function deserializeState(text) {
  return cloneValue(JSON.parse(text));
}

export function publicState(state) {
  const out = {};
  for (let i = 0; i < STATE_IDS.length; i += 1) out[STATE_IDS[i]] = state[STATE_IDS[i]];
  return out;
}

export function eventIds(state) {
  const ordered = state.eventLog.slice().sort(function (a, b) {
    if (a.seq < b.seq) return -1;
    if (a.seq > b.seq) return 1;
    return 0;
  });
  return ordered.map(function (entry) {
    return entry.id;
  });
}

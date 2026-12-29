#!/usr/bin/env node
/**
 * 平台共享规则运行时（单一事实源）。
 *
 * 目的：回放器（game/tools/scenario_replay.mjs）、集成交付运行时
 * （game/src/main.js 与 game/src/modules/**）与浏览器内运行共用同一套
 * transitions 求值语义，禁止任何一方再手写 when_state 算子匹配器。
 *
 * 对外契约（以后接入强实时物理/多轮迭代时签名零重构）：
 *   const rt = createRuntime(spec, params = {});
 *   let state = rt.init(overrideState);
 *   const out = rt.step(state, action, dtMs = 0);
 *   // out = { state, emitted, diagnostics, dt_ms }
 *   const tickOut = rt.tick(state, dtMs);
 *   const frameOut = rt.stepFrame(state, actions, dtMs = 0);
 *
 * 说明：
 * - dtMs === 0（回放器离线路径）严格保持既有纯声明式语义，100% 向后兼容；
 * - dtMs > 0 时执行 spec.tick_rules 与 transitions 中带 on_tick: true 的实时推进规则，
 *   支持 delta_per_sec、clamp、wrap（含 emit_on_wrap 周期跨越事件）、set_state 与 emit_events，
 *   并在 tick 结束后运行 phase === "post" / 无触发器阈值规则（如 ST_RUN_TIME <= 0 触发终局）。
 * - params.live_single_mode === true（缺省 false）时，若实时动作未声明 action.mode 且命中
 *   多个带不同 rule.mode 的 on_input 规则，仅执行首个匹配的 mode 分组，避免单次点击同时触发互斥分支。
 *
 * 求值模式（顶层可选字段 ``eval_mode``）：
 * - 缺省 / "sequential"：按数组顺序逐条判定，when_state 读当前（可能已被
 *   前序规则改写）的状态，100% 向后兼容历史项目与旧夹具；
 * - "staged"：两阶段求值。阶段 1 只评估带 on_input/on_event 且 phase != "post"
 *   的规则，全部 when_state 基于本动作开始前的快照，消除分档赋值级联穿透；
 *   阶段 2 基于更新后的状态评估 phase == "post" 或（on_input 与 on_event 均为空）
 *   的阈值/终局规则，从根上避免“增量 +1”与“达阈值溢出”写反顺序。
 */

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export const EVAL_MODE_SEQUENTIAL = "sequential";
export const EVAL_MODE_STAGED = "staged";

export function normalizeEvalMode(value, diagnostics) {
  const text = String(value ?? "").trim().toLowerCase();
  if (!text || text === EVAL_MODE_SEQUENTIAL) return EVAL_MODE_SEQUENTIAL;
  if (text === EVAL_MODE_STAGED) return EVAL_MODE_STAGED;
  if (Array.isArray(diagnostics)) {
    diagnostics.push(`未知 eval_mode ${text}，已按 sequential 求值`);
  }
  return EVAL_MODE_SEQUENTIAL;
}

export function toComparableNumber(value) {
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

export function whenStateConditionMatches(actual, condition, key, ruleIndex, diagnostics) {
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

function ruleEvents(rule) {
  if (Array.isArray(rule.emit_events)) return rule.emit_events.map(String);
  if (rule.emit_event) return [String(rule.emit_event)];
  return [];
}

const NUMERIC_DELTA_RE = /^[+-]\d+(?:\.\d+)?$/;

function applyOneSetState(state, rule, key, expr) {
  if (typeof expr === "string" && NUMERIC_DELTA_RE.test(expr)) {
    const cur = Number(state[key] ?? 0);
    const delta = Number(expr);
    let nxt = Number.isFinite(cur) && Number.isFinite(delta) ? cur + delta : cur;
    const bounds = rule.clamp && rule.clamp[key];
    if (Array.isArray(bounds) && bounds.length === 2) {
      nxt = Math.max(Number(bounds[0]), Math.min(Number(bounds[1]), nxt));
    }
    state[key] = nxt;
  } else {
    state[key] = expr;
  }
}

function applySetState(state, rule) {
  const setSt = isPlainObject(rule.set_state) ? rule.set_state : {};
  for (const [k, expr] of Object.entries(setSt)) {
    applyOneSetState(state, rule, k, expr);
  }
}

function buildInputModeProfiles(transitions) {
  const profiles = new Map();
  for (const rule of Array.isArray(transitions) ? transitions : []) {
    if (!isPlainObject(rule) || isTickOnlyRule(rule)) continue;
    const rawInput = rule.on_input;
    if (rawInput == null || String(rawInput).trim() === "") continue;
    const inp = canonInput(rawInput);
    let entry = profiles.get(inp);
    if (!entry) {
      entry = { hasUnmoded: false, modes: new Set() };
      profiles.set(inp, entry);
    }
    const rmode = rule.mode != null ? String(rule.mode).trim() : "";
    if (rmode) entry.modes.add(rmode);
    else entry.hasUnmoded = true;
  }
  return profiles;
}

function ruleMatches(rule, matchState, action, ruleIndex, diagnostics, ctx = null) {
  const rawRuleInput = rule.on_input;
  const ruleInput = rawRuleInput != null && String(rawRuleInput).trim() !== "" ? canonInput(rawRuleInput) : "";
  if (ruleInput && ruleInput !== canonInput(action.input)) return false;
  if (rule.on_event && rule.on_event !== action.inject_event) return false;
  const ruleMode = rule.mode != null ? String(rule.mode).trim() : "";
  const actMode = action.mode != null ? String(action.mode).trim() : "";
  if (ruleMode) {
    if (actMode) {
      if (ruleMode !== actMode) return false;
    } else if (!(ctx && ctx.liveSingleMode) && ruleInput && ctx && ctx.inputModeProfiles) {
      const profile = ctx.inputModeProfiles.get(ruleInput);
      if (profile && (profile.hasUnmoded || profile.modes.size >= 2)) {
        return false;
      }
    }
  }
  const whenSt = isPlainObject(rule.when_state) ? rule.when_state : {};
  for (const [k, v] of Object.entries(whenSt)) {
    if (!whenStateConditionMatches(matchState[k], v, k, ruleIndex, diagnostics)) {
      return false;
    }
  }
  return true;
}

function isPostRule(rule) {
  return String(rule.phase ?? "").trim().toLowerCase() === "post";
}

function hasTrigger(rule) {
  return Boolean(rule.on_input) || Boolean(rule.on_event);
}

function isTickRule(rule) {
  return Boolean(rule.on_tick);
}

function isTickOnlyRule(rule) {
  return isTickRule(rule) && !hasTrigger(rule);
}

function clampValue(val, clampMap, key) {
  const bounds = isPlainObject(clampMap) ? clampMap[key] : null;
  if (Array.isArray(bounds) && bounds.length === 2) {
    const lo = Number(bounds[0]);
    const hi = Number(bounds[1]);
    if (Number.isFinite(lo) && Number.isFinite(hi)) {
      return Math.max(lo, Math.min(hi, val));
    }
  }
  return val;
}

function wrapEvents(rule) {
  if (Array.isArray(rule.emit_on_wrap)) return rule.emit_on_wrap.map(String);
  if (rule.emit_on_wrap) return [String(rule.emit_on_wrap)];
  return [];
}

function applyOneTickRule(state, rule, dtSec, ruleIndex, diagnostics) {
  const whenSt = isPlainObject(rule.when_state) ? rule.when_state : {};
  for (const [k, v] of Object.entries(whenSt)) {
    if (!whenStateConditionMatches(state[k], v, k, ruleIndex, diagnostics)) {
      return [];
    }
  }
  const emitted = [];
  const deltas = isPlainObject(rule.delta_per_sec) ? rule.delta_per_sec : {};
  for (const [k, rawRate] of Object.entries(deltas)) {
    const rate = Number(rawRate);
    const cur = Number(state[k] ?? 0);
    if (!Number.isFinite(cur) || !Number.isFinite(rate)) continue;
    let nxt = cur + rate * dtSec;
    nxt = clampValue(nxt, rule.clamp, k);
    state[k] = nxt;
  }
  const wraps = isPlainObject(rule.wrap) ? rule.wrap : {};
  const onWrapEvents = wrapEvents(rule);
  let totalWrapCount = 0;
  for (const [k, bounds] of Object.entries(wraps)) {
    if (!Array.isArray(bounds) || bounds.length !== 2) continue;
    const lo = Number(bounds[0]);
    const hi = Number(bounds[1]);
    const span = hi - lo;
    const cur = Number(state[k]);
    if (!Number.isFinite(lo) || !Number.isFinite(hi) || !Number.isFinite(span) || span <= 0 || !Number.isFinite(cur)) {
      continue;
    }
    if (cur >= hi) {
      const count = Math.floor((cur - lo) / span);
      const wrapped = lo + ((cur - lo) % span);
      state[k] = wrapped >= hi ? lo : wrapped;
      totalWrapCount += count;
    } else if (cur < lo) {
      const count = Math.ceil((lo - cur) / span);
      const wrapped = lo + ((((cur - lo) % span) + span) % span);
      state[k] = wrapped >= hi ? lo : wrapped;
      totalWrapCount += count;
    }
  }
  if (totalWrapCount > 0 && onWrapEvents.length > 0) {
    for (let i = 0; i < totalWrapCount; i += 1) {
      emitted.push(...onWrapEvents);
    }
  }
  applySetState(state, rule);
  emitted.push(...ruleEvents(rule));
  return emitted;
}

function applyPostThresholdRules(state, transitions, ctx) {
  const emitted = [];
  const postSnapshot = { ...state };
  const dummyAction = {};
  for (const rule of transitions) {
    ctx.ruleIndex += 1;
    if (!isPlainObject(rule) || isTickRule(rule)) continue;
    if (!isPostRule(rule) && hasTrigger(rule)) continue;
    if (!ruleMatches(rule, postSnapshot, dummyAction, ctx.ruleIndex, ctx.diagnostics, ctx)) continue;
    applySetState(state, rule);
    emitted.push(...ruleEvents(rule));
  }
  return emitted;
}

function applyRulesSequential(state, transitions, action, ctx) {
  const emitted = [];
  const enforceSingleMode = Boolean(ctx.liveSingleMode) && Boolean(action.input) && !action.mode;
  let chosenMode = null;
  for (const rule of transitions) {
    ctx.ruleIndex += 1;
    if (!isPlainObject(rule) || isTickOnlyRule(rule)) continue;
    if (!ruleMatches(rule, state, action, ctx.ruleIndex, ctx.diagnostics, ctx)) continue;
    if (enforceSingleMode && rule.on_input && rule.mode) {
      const ruleMode = String(rule.mode);
      if (chosenMode === null) {
        chosenMode = ruleMode;
      } else if (ruleMode !== chosenMode) {
        continue;
      }
    }
    applySetState(state, rule);
    emitted.push(...ruleEvents(rule));
  }
  return emitted;
}

function applyRulesStaged(state, transitions, action, ctx) {
  const emitted = [];
  const enforceSingleMode = Boolean(ctx.liveSingleMode) && Boolean(action.input) && !action.mode;
  let chosenMode = null;
  // 阶段 1：输入/事件匹配，全部 when_state 基于本动作开始前的快照求值。
  const inputSnapshot = { ...state };
  for (const rule of transitions) {
    ctx.ruleIndex += 1;
    if (!isPlainObject(rule) || isTickOnlyRule(rule) || isPostRule(rule) || !hasTrigger(rule)) continue;
    if (!ruleMatches(rule, inputSnapshot, action, ctx.ruleIndex, ctx.diagnostics, ctx)) continue;
    if (enforceSingleMode && rule.on_input && rule.mode) {
      const ruleMode = String(rule.mode);
      if (chosenMode === null) {
        chosenMode = ruleMode;
      } else if (ruleMode !== chosenMode) {
        continue;
      }
    }
    applySetState(state, rule);
    emitted.push(...ruleEvents(rule));
  }
  // 阶段 2：后置/阈值/终局结算，基于更新后的状态统一评估。
  const postSnapshot = { ...state };
  for (const rule of transitions) {
    ctx.ruleIndex += 1;
    if (!isPlainObject(rule) || isTickOnlyRule(rule)) continue;
    if (!isPostRule(rule) && hasTrigger(rule)) continue;
    if (!ruleMatches(rule, postSnapshot, action, ctx.ruleIndex, ctx.diagnostics, ctx)) continue;
    applySetState(state, rule);
    emitted.push(...ruleEvents(rule));
  }
  return emitted;
}

/**
 * 创建共享规则运行时。
 *
 * @param {object} spec 系统声明（*_system.json）或其等价对象，读取
 *   transitions / tick_rules / initial_state / frame_policy / eval_mode。
 * @param {object} params 可选覆盖（initial_state、frame_policy、eval_mode、tick_rules、live_single_mode）。
 */
export function createRuntime(spec = {}, params = {}) {
  const safeSpec = isPlainObject(spec) ? spec : {};
  const overrides = isPlainObject(params) ? params : {};
  const diagnostics = [];
  const transitions = Array.isArray(safeSpec.transitions) ? safeSpec.transitions : [];
  const explicitTickRules = Array.isArray(overrides.tick_rules)
    ? overrides.tick_rules
    : (Array.isArray(safeSpec.tick_rules) ? safeSpec.tick_rules : []);
  const transitionTickRules = transitions.filter((r) => isPlainObject(r) && isTickRule(r));
  const tickRules = [...explicitTickRules.filter(isPlainObject), ...transitionTickRules];
  const liveSingleMode = Boolean(overrides.live_single_mode);
  const initialDefaults = isPlainObject(overrides.initial_state)
    ? overrides.initial_state
    : (isPlainObject(safeSpec.initial_state) ? safeSpec.initial_state : {});
  const framePolicy = isPlainObject(overrides.frame_policy)
    ? overrides.frame_policy
    : (isPlainObject(safeSpec.frame_policy) ? safeSpec.frame_policy : {});
  const evalMode = normalizeEvalMode(
    overrides.eval_mode !== undefined ? overrides.eval_mode : safeSpec.eval_mode,
    diagnostics
  );
  const breakEvent = String(framePolicy.break_priority_event || "");
  const suppressedOnBreak = new Set(
    Array.isArray(framePolicy.suppressed_on_break)
      ? framePolicy.suppressed_on_break.map(String)
      : []
  );
  const savedStates = new Map();
  const inputModeProfiles = buildInputModeProfiles(transitions);
  const ctx = { ruleIndex: 0, diagnostics, liveSingleMode, inputModeProfiles };
  const applyRules = evalMode === EVAL_MODE_STAGED ? applyRulesStaged : applyRulesSequential;

  // 系统 initial_state 给出状态默认值（含实现内部锁标记等），调用方覆盖优先。
  function init(overrideState = {}) {
    return { ...initialDefaults, ...(isPlainObject(overrideState) ? overrideState : {}) };
  }

  // 单动作步进：save/load 只快照/恢复状态，不产生事件。
  function step(state, action = {}, dtMs = 0) {
    let current = { ...(isPlainObject(state) ? state : {}) };
    const act = isPlainObject(action) ? action : {};
    const actOp = String(act.op || "").trim().toLowerCase();
    const actSlot = String(act.slot || "").trim();
    if (actOp === "save" && actSlot) {
      savedStates.set(actSlot, { ...current });
      return { state: current, emitted: [], diagnostics, dt_ms: dtMs };
    }
    if (actOp === "load" && actSlot) {
      if (savedStates.has(actSlot)) {
        current = { ...savedStates.get(actSlot) };
      } else {
        diagnostics.push(`load 引用了尚未保存的 slot: ${actSlot}`);
      }
      return { state: current, emitted: [], diagnostics, dt_ms: dtMs };
    }
    const emitted = applyRules(current, transitions, act, ctx);
    return { state: current, emitted, diagnostics, dt_ms: dtMs };
  }

  // 实时 tick 步进：dtMs <= 0 或无 tick 规则时为空操作，不改变状态。
  function tick(state, dtMs = 0) {
    const current = { ...(isPlainObject(state) ? state : {}) };
    const safeDt = Number(dtMs);
    if (!Number.isFinite(safeDt) || safeDt <= 0 || tickRules.length === 0) {
      return { state: current, emitted: [], diagnostics, dt_ms: safeDt };
    }
    const dtSec = safeDt / 1000;
    const emitted = [];
    for (const rule of tickRules) {
      ctx.ruleIndex += 1;
      emitted.push(...applyOneTickRule(current, rule, dtSec, ctx.ruleIndex, ctx.diagnostics));
    }
    emitted.push(...applyPostThresholdRules(current, transitions, ctx));
    const suppressTick = Boolean(breakEvent) && emitted.includes(breakEvent);
    const finalEmitted = suppressTick
      ? emitted.filter((ev) => !suppressedOnBreak.has(ev))
      : emitted;
    return { state: current, emitted: finalEmitted, diagnostics, dt_ms: safeDt };
  }

  // 帧步进：同一结算帧内若产生 break_priority_event，压制 suppressed_on_break 事件。
  function stepFrame(state, actions = [], dtMs = 0) {
    let current = { ...(isPlainObject(state) ? state : {}) };
    const frameEmitted = [];
    for (const act of Array.isArray(actions) ? actions : []) {
      const out = step(current, act, dtMs);
      current = out.state;
      frameEmitted.push(...out.emitted);
    }
    const safeDt = Number(dtMs);
    if (Number.isFinite(safeDt) && safeDt > 0 && tickRules.length > 0) {
      const tickOut = tick(current, safeDt);
      current = tickOut.state;
      frameEmitted.push(...tickOut.emitted);
    }
    const suppressFrame = Boolean(breakEvent) && frameEmitted.includes(breakEvent);
    const emitted = suppressFrame
      ? frameEmitted.filter((ev) => !suppressedOnBreak.has(ev))
      : frameEmitted;
    return { state: current, emitted, diagnostics, dt_ms: dtMs };
  }

  return {
    init,
    step,
    tick,
    stepFrame,
    diagnostics,
    transitions,
    tick_rules: tickRules,
    frame_policy: framePolicy,
    eval_mode: evalMode,
    live_single_mode: liveSingleMode,
  };
}

/**
 * 回放兼容入口：与历史 scenario_replay.mjs 的 applyTransitions 语义一致
 * （sequential 缺省），staged 系统按两阶段求值。
 */
export function applyTransitions(scenario, transitions, initialStateDefaults = {}, framePolicy = {}, evalMode = "") {
  const runtime = createRuntime({
    transitions,
    initial_state: initialStateDefaults,
    frame_policy: framePolicy,
    eval_mode: evalMode || (scenario && scenario.eval_mode),
  });
  let state = runtime.init((scenario && scenario.initial_state) || {});
  const emitted = [];
  for (const frame of (scenario && scenario.steps) || []) {
    const out = runtime.stepFrame(state, frame.actions || [], 0);
    state = out.state;
    emitted.push(...out.emitted);
  }
  return { state, emitted, diagnostics: runtime.diagnostics };
}

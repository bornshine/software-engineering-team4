// 纯运行时核心：以依赖注入接收真实系统声明与 generated 索引，
// 在同一共享状态上按确定性顺序推进输入与事件，并按 binds/when 通用解析反馈。
// 浏览器入口与集成测试共用本核心；不访问 DOM、不使用随机或系统时间。
import { EVENT_IDS, INPUT_IDS, createEventChannel } from '../contract_registry.js';
import { buildInitialState, nextSeq, snapshotState, restoreState } from '../game_state.js';
import { createInputHandler, adaptInputs } from '../input_handler.js';

function toNumber(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value === 'string' && value.trim() !== '') {
    const n = Number(value);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

function compareValues(a, b) {
  const na = toNumber(a);
  const nb = toNumber(b);
  if (na !== null && nb !== null) return na - nb;
  const sa = String(a);
  const sb = String(b);
  if (sa < sb) return -1;
  if (sa > sb) return 1;
  return 0;
}

function valuesEqual(actual, expected) {
  if (actual === expected) return true;
  const na = toNumber(actual);
  const nb = toNumber(expected);
  if (na !== null && nb !== null) return na === nb;
  return String(actual) === String(expected);
}

function matchConditionObject(cond, state) {
  if (!cond || typeof cond !== 'object') return false;
  if (cond.state_condition) {
    const sc = cond.state_condition;
    if (!sc.state_id) return false;
    const v = state[sc.state_id];
    if (v === undefined || v === null) return false;
    if (Array.isArray(sc.values)) {
      // values 兼容两种索引形状：恰好两个数值时视为闭区间端点 [min,max]
      // （如疑心档位 [0,39]），其余情况按等值列表匹配。
      if (sc.values.length === 2) {
        const lo = toNumber(sc.values[0]);
        const hi = toNumber(sc.values[1]);
        const nv = toNumber(v);
        if (lo !== null && hi !== null && nv !== null && lo <= hi) {
          return nv >= lo && nv <= hi;
        }
      }
      return sc.values.some((expected) => valuesEqual(v, expected));
    }
    if (sc.value !== undefined) return valuesEqual(v, sc.value);
    return false;
  }
  if (cond.event_trigger) {
    const et = cond.event_trigger;
    if (!et.event_id) return false;
    return (state.__activeEvents || []).some((id) => id === et.event_id);
  }
  if (cond.state_id) {
    const v = state[cond.state_id];
    if (v === undefined || v === null) return false;
    if (Array.isArray(cond.values)) {
      if (cond.values.length === 2) {
        const lo = toNumber(cond.values[0]);
        const hi = toNumber(cond.values[1]);
        const nv = toNumber(v);
        if (lo !== null && hi !== null && nv !== null && lo <= hi) {
          return nv >= lo && nv <= hi;
        }
      }
      return cond.values.some((expected) => valuesEqual(v, expected));
    }
    if (cond.value !== undefined) return valuesEqual(v, cond.value);
    return false;
  }
  return false;
}

export function matchWhen(when, state) {
  if (!when || typeof when !== 'object') return false;
  return matchConditionObject(when, state);
}

export function matchBinds(binds, state) {
  if (!binds || typeof binds !== 'object') return false;
  if (binds.state_range) {
    const sr = binds.state_range;
    if (!sr.state_id) return false;
    const v = toNumber(state[sr.state_id]);
    const min = toNumber(sr.min);
    const max = toNumber(sr.max);
    if (v === null || min === null || max === null) return false;
    return v >= min && v <= max;
  }
  if (binds.event_trigger) {
    const et = binds.event_trigger;
    if (!et.event_id) return false;
    return (state.__activeEvents || []).some((id) => id === et.event_id);
  }
  if (binds.state_id) {
    const v = state[binds.state_id];
    if (v === undefined || v === null) return false;
    if (binds.value !== undefined) return valuesEqual(v, binds.value);
    return false;
  }
  return false;
}

function applySetState(state, setState) {
  if (!setState || typeof setState !== 'object') return;
  for (const key of Object.keys(setState)) {
    const raw = setState[key];
    if (typeof raw === 'string' && (raw.startsWith('+') || raw.startsWith('-'))) {
      const delta = Number(raw);
      if (Number.isFinite(delta)) {
        const base = toNumber(state[key]);
        state[key] = (base === null ? 0 : base) + delta;
        continue;
      }
    }
    if (Array.isArray(raw)) {
      state[key] = raw.slice();
    } else if (raw && typeof raw === 'object') {
      state[key] = Object.assign({}, raw);
    } else {
      state[key] = raw;
    }
  }
}

function applyClamp(state, clamp) {
  if (!clamp || typeof clamp !== 'object') return;
  for (const key of Object.keys(clamp)) {
    const range = clamp[key];
    if (!Array.isArray(range) || range.length !== 2) continue;
    const min = toNumber(range[0]);
    const max = toNumber(range[1]);
    const v = toNumber(state[key]);
    if (min === null || max === null || v === null) continue;
    state[key] = Math.min(max, Math.max(min, v));
  }
}

// when_state 单键匹配：支持算子对象（eq/ne/lt/lte/gt/gte/in）与字面量比较。
// 例如 SYS-001 conceal_increment_stage 的 {"ST_WATER_CURSE_STAGE": {"lt": 3}}。
function matchOperatorCondition(actual, op) {
  if ('in' in op) {
    const list = Array.isArray(op.in) ? op.in : [op.in];
    return list.some((expected) => valuesEqual(actual, expected));
  }
  if ('eq' in op && !valuesEqual(actual, op.eq)) return false;
  if ('ne' in op && valuesEqual(actual, op.ne)) return false;
  const numericOps = ['lt', 'lte', 'gt', 'gte'];
  for (const name of numericOps) {
    if (!(name in op)) continue;
    const na = toNumber(actual);
    const nb = toNumber(op[name]);
    if (na === null || nb === null) return false;
    if (name === 'lt' && !(na < nb)) return false;
    if (name === 'lte' && !(na <= nb)) return false;
    if (name === 'gt' && !(na > nb)) return false;
    if (name === 'gte' && !(na >= nb)) return false;
  }
  return true;
}

function transitionMatchesState(tr, state) {
  const when = tr.when_state;
  if (!when || typeof when !== 'object') return true;
  for (const key of Object.keys(when)) {
    const expected = when[key];
    const actual = state[key];
    if (expected && typeof expected === 'object' && !Array.isArray(expected)) {
      if (!matchOperatorCondition(actual, expected)) return false;
      continue;
    }
    if (!valuesEqual(actual, expected)) return false;
  }
  return true;
}

function transitionMatchesMode(tr, mode) {
  if (tr.mode === undefined || tr.mode === null) return true;
  if (mode === undefined || mode === null) return false;
  return tr.mode === mode;
}

function collectEmitted(tr, sink) {
  if (!Array.isArray(tr.emit_events)) return;
  for (const ev of tr.emit_events) {
    const id = typeof ev === 'string' ? ev : ev && ev.id;
    if (id && EVENT_IDS.includes(id)) sink.push(id);
  }
}

function indexItems(index) {
  if (!index || typeof index !== 'object') return [];
  if (Array.isArray(index.items)) return index.items;
  if (Array.isArray(index.lines)) return index.lines;
  if (Array.isArray(index.entries)) return index.entries;
  return [];
}

function stableSortEntries(entries, idKey) {
  return entries
    .map((entry, i) => ({ entry, i }))
    .sort((a, b) => {
      const oa = toNumber(a.entry.order);
      const ob = toNumber(b.entry.order);
      if (oa !== null && ob !== null && oa !== ob) return oa - ob;
      if (oa !== null && ob === null) return -1;
      if (oa === null && ob !== null) return 1;
      const c = compareValues(a.entry[idKey], b.entry[idKey]);
      if (c !== 0) return c;
      return a.i - b.i;
    })
    .map((x) => x.entry);
}

export function resolveFeedback(generated, state) {
  const gen = generated || {};
  const narrative = stableSortEntries(
    indexItems(gen.narrative).filter((item) => matchWhen(item.when, state)),
    'line_id'
  );
  const art = stableSortEntries(
    indexItems(gen.art).filter((item) => matchBinds(item.binds, state)),
    'asset_id'
  );
  const audio = stableSortEntries(
    indexItems(gen.audio).filter((item) => matchBinds(item.binds, state)),
    'asset_id'
  );
  return { narrative, art, audio };
}

// 索引 file 路径剥掉 game/ 前缀后相对 index.html 解析，禁止绝对路径与 .. 逃逸。
export function resolveIndexPath(file) {
  if (typeof file !== 'string' || file === '') return '';
  let p = file.replace(/\\/g, '/');
  if (p.startsWith('game/')) p = p.slice('game/'.length);
  if (p.startsWith('./')) p = p.slice(2);
  if (p.startsWith('/') || /^[A-Za-z]:/.test(p) || p.split('/').includes('..')) return '';
  return './' + p;
}

export function createRuntimeCore(deps) {
  const systems = (deps && Array.isArray(deps.systems) ? deps.systems : []).filter(
    (s) => s && Array.isArray(s.transitions)
  );
  const generated = (deps && deps.generated) || {};
  const state = buildInitialState(systems);
  const channel = createEventChannel();
  const inputHandler = createInputHandler(state);
  const firedTransitions = [];
  let lastFeedback = { narrative: [], art: [], audio: [] };
  let openingInjected = false;

  function runTransition(tr, sink) {
    applySetState(state, tr.set_state);
    applyClamp(state, tr.clamp);
    collectEmitted(tr, sink);
    if (tr.id) firedTransitions.push(tr.id);
  }

  function processEvent(eventId) {
    if (!EVENT_IDS.includes(eventId)) throw new Error('unknown event id: ' + eventId);
    state.__activeEvents = [eventId];
    const emitted = [];
    for (const sys of systems) {
      for (const tr of sys.transitions) {
        if (tr.on_event !== eventId) continue;
        if (!transitionMatchesState(tr, state)) continue;
        runTransition(tr, emitted);
      }
    }
    return emitted;
  }

  function settleEvents(initialEvents) {
    const pending = initialEvents.slice();
    const seen = [];
    while (pending.length > 0) {
      const eventId = pending.shift();
      if (seen.includes(eventId)) continue;
      seen.push(eventId);
      const emitted = processEvent(eventId);
      for (const ev of emitted) {
        if (!seen.includes(ev) && !pending.includes(ev)) pending.push(ev);
      }
    }
    // frame_policy：同帧内破咒优先事件压制被列出的并发事件。
    const suppressed = new Set();
    for (const sys of systems) {
      const fp = sys.frame_policy;
      if (!fp || !fp.break_priority_event) continue;
      if (!seen.includes(fp.break_priority_event)) continue;
      const list = Array.isArray(fp.suppressed_on_break) ? fp.suppressed_on_break : [];
      for (const ev of list) suppressed.add(ev);
    }
    state.__activeEvents = seen.filter((ev) => !suppressed.has(ev));
    state.__lastEvents = seen.slice();
    return seen;
  }

  function refreshFeedback() {
    lastFeedback = resolveFeedback(generated, state);
    return lastFeedback;
  }

  function processInput(action) {
    const id = action.input;
    if (!INPUT_IDS.includes(id)) throw new Error('unknown input id: ' + id);
    if (typeof action.seq === 'number' && action.seq > state.seq) state.seq = action.seq;
    state.frame += 1;
    state.__activeEvents = [];
    const emitted = [];
    for (const sys of systems) {
      for (const tr of sys.transitions) {
        if (tr.on_input !== id) continue;
        if (!transitionMatchesMode(tr, action.mode)) continue;
        if (!transitionMatchesState(tr, state)) continue;
        runTransition(tr, emitted);
      }
    }
    const events = settleEvents(emitted);
    refreshFeedback();
    return { input: id, seq: action.seq, events, feedback: lastFeedback };
  }

  function injectEvent(eventId) {
    state.frame += 1;
    nextSeq(state);
    const events = settleEvents([eventId]);
    channel.emit(eventId, state.frame, null);
    refreshFeedback();
    return { event: eventId, events, feedback: lastFeedback };
  }

  return {
    state,
    systems,
    generated,
    inputHandler,
    channel,
    firedTransitions,
    getFeedback() {
      return lastFeedback;
    },
    refreshFeedback,
    processInput,
    injectEvent,
    injectOpeningEvents(eventIds) {
      if (openingInjected) return lastFeedback;
      openingInjected = true;
      const list = Array.isArray(eventIds) ? eventIds : [];
      for (const ev of list) {
        if (EVENT_IDS.includes(ev)) injectEvent(ev);
      }
      return lastFeedback;
    },
    feedRawInputs(rawInputs) {
      for (const raw of rawInputs) inputHandler.enqueue(raw.id, raw.mode);
      const adapted = adaptInputs(inputHandler.poll());
      const results = [];
      for (const action of adapted) results.push(processInput(action));
      return results;
    },
    save() {
      return snapshotState(state);
    },
    load(serialized) {
      restoreState(state, serialized);
      openingInjected = true;
      refreshFeedback();
      return state;
    },
  };
}

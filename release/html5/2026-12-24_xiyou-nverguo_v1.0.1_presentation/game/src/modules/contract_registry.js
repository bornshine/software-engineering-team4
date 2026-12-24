// 契约注册表：声明全部共享状态 / 事件 / 输入标识符及其归属。
// 本模块只做契约声明与通道形状，不包含任何 SYS 业务规则实现。

export const CONTRACT_SCHEMA_VERSION = 'state_event_contract/v1';

export const STATES = Object.freeze([
  { id: 'ST_WATER_CURSE_STAGE', value_type: 'enum_int(0..3)', owner_req: 'SYS-001', initial: 0 },
  { id: 'ST_COURT_SUSPICION', value_type: 'int(0..100)', owner_req: 'SYS-002', initial: 20 },
]);

export const EVENTS = Object.freeze([
  { id: 'EVT_DRINK_RIVER_WATER', owner_req: 'SYS-001' },
  { id: 'EVT_BREAK_CURSE', owner_req: 'SYS-001' },
  { id: 'EVT_DEBATE_EXPOSED', owner_req: 'SYS-002' },
]);

export const INPUTS = Object.freeze([
  { id: 'IN_CONCEAL_DISGUISE', req_id: 'SYS-001' },
  { id: 'IN_SPRING_SAMPLE_SAMPLE', req_id: 'SYS-001' },
  { id: 'IN_SUBMIT_EVIDENCE_SUBMIT', req_id: 'SYS-002' },
  { id: 'IN_ADVANCE_PHASE_SWITCH_PHASE', req_id: 'SYS-002' },
]);

export const STATE_IDS = Object.freeze(STATES.map((s) => s.id));
export const EVENT_IDS = Object.freeze(EVENTS.map((e) => e.id));
export const INPUT_IDS = Object.freeze(INPUTS.map((i) => i.id));

export function createInitialState() {
  const state = { frame: 0, seq: 0 };
  for (const s of STATES) state[s.id] = s.initial;
  return state;
}

// 事件通道：仅提供登记与按 seq 稳定排序的形状，不做业务语义处理。
export function createEventChannel() {
  const queue = [];
  return {
    emit(eventId, frame, payload) {
      if (!EVENT_IDS.includes(eventId)) {
        throw new Error('unknown event id: ' + eventId);
      }
      queue.push({ id: eventId, frame, seq: queue.length, payload: payload || null });
    },
    drain() {
      const out = queue.slice();
      out.sort((a, b) => a.seq - b.seq);
      queue.length = 0;
      return out;
    },
    snapshot() {
      return queue.slice().sort((a, b) => a.seq - b.seq);
    },
  };
}

// systemHooks：req_id -> hook 函数映射，供回放核心（replay_core.js）导入消费。
// hook 只返回该系统声明的状态/事件/输入元数据，不含任何业务分支；
// 业务迁移仍完全由 *_system.json 的 transitions 数据驱动。
function makeSystemHook(reqId) {
  return function systemHook() {
    return {
      req_id: reqId,
      states: STATES.filter((s) => s.owner_req === reqId).map((s) => s.id),
      events: EVENTS.filter((e) => e.owner_req === reqId).map((e) => e.id),
      inputs: INPUTS.filter((i) => i.req_id === reqId).map((i) => i.id),
    };
  };
}

export const systemHooks = Object.freeze({
  'SYS-001': makeSystemHook('SYS-001'),
  'SYS-002': makeSystemHook('SYS-002'),
});

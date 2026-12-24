// 共享状态容器：初始值取契约默认值与各系统声明的 initial_state，
// 提供确定性存读档快照；不含任何业务分支。
import { STATES, createInitialState } from './contract_registry.js';

function cloneValue(value) {
  if (Array.isArray(value)) return value.map(cloneValue);
  if (value && typeof value === 'object') {
    const out = {};
    for (const key of Object.keys(value).sort()) out[key] = cloneValue(value[key]);
    return out;
  }
  return value;
}

export function buildInitialState(systemDeclarations) {
  const state = createInitialState();
  const decls = Array.isArray(systemDeclarations) ? systemDeclarations : [];
  for (const decl of decls) {
    const init = decl && decl.initial_state;
    if (!init || typeof init !== 'object') continue;
    for (const key of Object.keys(init)) {
      if (key === 'frame' || key === 'seq') continue;
      state[key] = cloneValue(init[key]);
    }
  }
  for (const s of STATES) {
    if (typeof state[s.id] !== 'number') state[s.id] = s.initial;
  }
  if (typeof state.frame !== 'number') state.frame = 0;
  if (typeof state.seq !== 'number') state.seq = 0;
  return state;
}

export function nextSeq(state) {
  const current = typeof state.seq === 'number' ? state.seq : 0;
  const next = current + 1;
  state.seq = next;
  return next;
}

export function snapshotState(state) {
  return JSON.stringify(cloneValue(state));
}

export function restoreState(state, serialized) {
  const parsed = typeof serialized === 'string' ? JSON.parse(serialized) : serialized;
  for (const key of Object.keys(state)) delete state[key];
  for (const key of Object.keys(parsed)) state[key] = cloneValue(parsed[key]);
  return state;
}

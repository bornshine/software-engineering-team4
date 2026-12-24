// 回放核心：驱动占位接线的确定性帧推进，只保证通道与形状正确。
import {
  createInitialState,
  createEventChannel,
  systemHooks,
  INPUT_IDS,
  EVENT_IDS,
} from './contract_registry.js';

export function createRuntime() {
  const state = createInitialState();
  const channel = createEventChannel();
  const trace = [];

  function applyAction(action) {
    if (!action || typeof action !== 'object') return;
    if (action.input) {
      if (!INPUT_IDS.includes(action.input)) {
        throw new Error('unknown input id: ' + action.input);
      }
      for (const reqId of Object.keys(systemHooks)) {
        const hook = systemHooks[reqId];
        if (typeof hook === 'function') hook(state, action, channel);
      }
    }
    if (action.inject_event) {
      if (!EVENT_IDS.includes(action.inject_event)) {
        throw new Error('unknown event id: ' + action.inject_event);
      }
      channel.emit(action.inject_event, state.frame, action.context || null);
    }
  }

  return {
    state,
    channel,
    step(actions) {
      const list = Array.isArray(actions) ? actions : [];
      for (const action of list) applyAction(action);
      const events = channel.drain();
      trace.push({ frame: state.frame, state: { ...state }, events });
      state.frame += 1;
      return trace[trace.length - 1];
    },
    getTrace() {
      return trace.slice();
    },
  };
}

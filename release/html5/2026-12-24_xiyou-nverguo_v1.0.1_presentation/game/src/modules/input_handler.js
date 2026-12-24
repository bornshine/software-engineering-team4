// 输入适配层：把玩家原始输入 [{id, seq}] 归一为 {input: id, seq}，
// seq 由共享状态推导（nextSeq），全局单调递增，无模块级可变计数器。
import { INPUT_IDS } from './contract_registry.js';
import { nextSeq } from './game_state.js';

export function createInputHandler(state) {
  const pending = [];
  return {
    enqueue(id, mode) {
      if (!INPUT_IDS.includes(id)) throw new Error('unknown input id: ' + id);
      const entry = { id };
      if (mode !== undefined && mode !== null) entry.mode = mode;
      pending.push(entry);
      return entry;
    },
    poll() {
      const out = pending.map((entry) => {
        const item = { id: entry.id, seq: nextSeq(state) };
        if (entry.mode !== undefined) item.mode = entry.mode;
        return item;
      });
      pending.length = 0;
      return out;
    },
    pendingCount() {
      return pending.length;
    },
  };
}

// 适配：[{id, seq}] -> [{input: id, seq}]，保留 mode 供声明的 mode 语义使用。
export function adaptInputs(polled) {
  return polled.map((item) => {
    const adapted = { input: item.id, seq: item.seq };
    if (item.mode !== undefined) adapted.mode = item.mode;
    return adapted;
  });
}

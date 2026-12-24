// 链接完整性测试：验证 contract_registry.js 导出 systemHooks，
// 且 replay_core.js / contract_registry.js 可被正常 import（无 ES module linking error）。
// Node 直跑，无第三方依赖；失败以非零退出码结束。
import assert from 'node:assert/strict';

const registry = await import('../../src/modules/contract_registry.js');
assert.ok(registry.systemHooks && typeof registry.systemHooks === 'object', 'systemHooks exported as object');
assert.equal(typeof registry.systemHooks['SYS-001'], 'function', 'SYS-001 hook is callable');
assert.equal(typeof registry.systemHooks['SYS-002'], 'function', 'SYS-002 hook is callable');

const hook001 = registry.systemHooks['SYS-001']();
assert.equal(hook001.req_id, 'SYS-001');
assert.ok(hook001.states.includes('ST_WATER_CURSE_STAGE'), 'SYS-001 hook exposes owned state');
assert.ok(hook001.inputs.includes('IN_CONCEAL_DISGUISE'), 'SYS-001 hook exposes owned input');
assert.ok(hook001.events.includes('EVT_BREAK_CURSE'), 'SYS-001 hook exposes owned event');

const hook002 = registry.systemHooks['SYS-002']();
assert.equal(hook002.req_id, 'SYS-002');
assert.ok(hook002.states.includes('ST_COURT_SUSPICION'), 'SYS-002 hook exposes owned state');
assert.ok(hook002.inputs.includes('IN_SUBMIT_EVIDENCE_SUBMIT'), 'SYS-002 hook exposes owned input');
assert.ok(hook002.events.includes('EVT_DEBATE_EXPOSED'), 'SYS-002 hook exposes owned event');

// replay_core.js 从 ./contract_registry.js 导入 systemHooks：import 不得抛 LinkError。
const replay = await import('../../src/modules/replay_core.js');
assert.ok(replay && typeof replay === 'object', 'replay_core module namespace loads without linking error');

console.log('replay_linkage: all assertions passed');

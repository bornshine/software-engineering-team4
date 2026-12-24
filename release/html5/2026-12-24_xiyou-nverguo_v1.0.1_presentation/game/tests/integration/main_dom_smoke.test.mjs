// DOM 桩冒烟测试：以 document/window/canvas/fetch 桩导入 main.js 并初始化，
// 断言 bootstrap 不抛错且核心真实推进。Node 直跑，无第三方依赖。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const here = dirname(fileURLToPath(import.meta.url));
const gameRoot = resolve(here, '..', '..');

function makeCtxStub() {
  const noop = () => {};
  return {
    clearRect: noop,
    fillRect: noop,
    fillText: noop,
    createLinearGradient: () => ({ addColorStop: noop }),
    fillStyle: '',
    font: '',
  };
}

const canvasStub = {
  width: 1280,
  height: 720,
  getContext: () => makeCtxStub(),
};
const stateNodeStub = { dataset: {}, textContent: '' };
const listeners = {};
const buttonStub = {
  addEventListener: (type, fn) => {
    listeners['button:' + type] = fn;
  },
};
const documentStub = {
  getElementById: (id) => (id === 'game-canvas' ? canvasStub : null),
  querySelector: (sel) => {
    if (sel === '[data-testid="game-state"]') return stateNodeStub;
    if (sel === '[data-testid="game-start"]') return buttonStub;
    return null;
  },
};
const windowStub = {
  addEventListener: (type, fn) => {
    listeners['window:keydown'] = fn;
  },
  requestAnimationFrame: () => 0,
};

function fetchStub(path) {
  const rel = String(path).replace(/^\.\//, '');
  const full = resolve(gameRoot, rel);
  const body = readFileSync(full, 'utf8');
  return Promise.resolve({ ok: true, json: () => Promise.resolve(JSON.parse(body)) });
}

// Node 直接 import 不崩（顶层 DOM 访问有 typeof 守卫）。
const main = await import('../../src/main.js');
assert.equal(typeof main.bootstrap, 'function');

const app = await main.bootstrap({ document: documentStub, window: windowStub, fetch: fetchStub });
assert.ok(app && app.core, 'bootstrap returns core');
// 开局饮水事件已注入：印记从 0 升到 1。
assert.equal(app.core.state.ST_WATER_CURSE_STAGE, 1);
assert.ok(app.core.getFeedback().narrative.length > 0, 'narrative feedback rendered');
assert.ok(stateNodeStub.textContent.includes('curse=1'), 'HUD reflects shared state');
// 首次绘制后 data-game-state 精确等于 playing（发布门精确匹配，不得带后缀）。
assert.equal(stateNodeStub.dataset.gameState, 'playing', 'initial draw writes exact playing status');

// 可玩性层：点开始只开局不自动跑完，玩家逐回合选择。
assert.equal(typeof listeners['button:click'], 'function');
listeners['button:click']();
assert.equal(app.play.started, true);
assert.notEqual(stateNodeStub.dataset.gameState, 'won', 'start no longer auto-plays to won');
const key = (k) => listeners['window:keydown']({ key: k });
// 赢路径：第1日伪装(疑心20->10,诅咒1->2) -> 入夜取样锁咒(疑心->20) -> 第2日(+5)呈递(->10)
// -> 第3日(+5)呈递(->0) 锁咒且疑心清零 won。
key('c');
assert.equal(app.core.state.ST_COURT_SUSPICION, 10);
assert.equal(app.core.state.ST_WATER_CURSE_STAGE, 2);
key('Enter'); // 入夜
key('s');
assert.equal(app.core.state.curseLocked, true);
assert.equal(app.core.state.ST_COURT_SUSPICION, 20);
key('Enter'); // 第2日 +5
assert.equal(app.core.state.ST_COURT_SUSPICION, 25);
key('e');
assert.equal(app.core.state.ST_COURT_SUSPICION, 10);
assert.equal(app.play.evidenceLeft, 1);
key('Enter'); key('Enter'); // 第3日 +5
assert.equal(app.core.state.ST_COURT_SUSPICION, 15);
key('e');
assert.equal(app.core.state.ST_COURT_SUSPICION, 0);
assert.equal(app.core.state.ST_WATER_CURSE_STAGE, 0);
assert.equal(stateNodeStub.dataset.gameState, 'won', 'player choices settle to exact won');
assert.ok(stateNodeStub.textContent.includes('won'), 'HUD text reflects terminal state');
assert.ok(app.core.getFeedback().narrative.length > 0, 'terminal feedback still from index');

console.log('main_dom_smoke: all assertions passed');

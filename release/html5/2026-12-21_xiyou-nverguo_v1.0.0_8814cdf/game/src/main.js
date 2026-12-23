// 逻辑入口：薄装配层。取 DOM、fetch 真实系统声明与 generated 索引，
// 注入纯运行时核心（gdd-m01/runtime_core.js），绑定输入并驱动渲染。
// 顶层 DOM 访问带 typeof 环境守卫，Node 直接 import 不崩。
// 开始按钮驱动一局真实核心流程：逐日呈递证物、取样破咒，结算到终局 won/lost。
import { createRuntimeCore } from './modules/gdd-m01/runtime_core.js';
import { createRenderer, deriveGameStatus } from './modules/renderer.js';

const SYSTEM_FILES = [
  './src/systems/sys-001/sys-001_system.json',
  './src/systems/sys-002/sys-002_system.json',
];
const GENERATED_FILES = {
  narrative: './src/generated/narrative_index.json',
  art: './src/generated/art_index.json',
  audio: './src/generated/audio_index.json',
  modules: './src/generated/modules_registry.json',
};

async function fetchJson(fetchImpl, path) {
  const res = await fetchImpl(path);
  if (!res || !res.ok) throw new Error('failed to load ' + path);
  return res.json();
}

export async function bootstrap(env) {
  const scope = env || {};
  const doc = scope.document;
  const win = scope.window;
  const fetchImpl = scope.fetch;
  if (typeof fetchImpl !== 'function') throw new Error('fetch is required');

  const systems = [];
  for (const file of SYSTEM_FILES) systems.push(await fetchJson(fetchImpl, file));
  const generated = {};
  for (const key of Object.keys(GENERATED_FILES)) {
    generated[key] = await fetchJson(fetchImpl, GENERATED_FILES[key]);
  }

  const core = createRuntimeCore({ systems, generated });
  core.injectOpeningEvents(['EVT_DRINK_RIVER_WATER']);

  const canvas = doc && typeof doc.getElementById === 'function' ? doc.getElementById('game-canvas') : null;
  const stateNode = doc && typeof doc.querySelector === 'function' ? doc.querySelector('[data-testid="game-state"]') : null;
  const startButton = doc && typeof doc.querySelector === 'function' ? doc.querySelector('[data-testid="game-start"]') : null;
  const renderer = createRenderer({ canvas, stateNode });

  function step(inputId, mode) {
    core.feedRawInputs([{ id: inputId, mode }]);
    renderer.draw(core);
  }

  // 一次点击跑完一局：每轮先呈递有效证物压低疑心，再推进昼夜阶段；
  // 中途取样泉水尝试破咒；到达终局（won/lost）即停止推进。
  function playSession() {
    const MAX_ROUNDS = 12;
    for (let round = 0; round < MAX_ROUNDS; round += 1) {
      if (deriveGameStatus(core.state) === 'won' || deriveGameStatus(core.state) === 'lost') break;
      step('IN_SUBMIT_EVIDENCE_SUBMIT', 'valid_proof');
      if (core.state.curseLocked !== true) step('IN_SPRING_SAMPLE_SAMPLE');
      if (deriveGameStatus(core.state) === 'won' || deriveGameStatus(core.state) === 'lost') break;
      step('IN_ADVANCE_PHASE_SWITCH_PHASE');
    }
    renderer.draw(core);
  }

  if (startButton && typeof startButton.addEventListener === 'function') {
    startButton.addEventListener('click', () => playSession());
  }
  if (win && typeof win.addEventListener === 'function') {
    win.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') step('IN_ADVANCE_PHASE_SWITCH_PHASE');
      if (e.key === 'c' || e.key === 'C') step('IN_CONCEAL_DISGUISE');
      if (e.key === 's' || e.key === 'S') step('IN_SPRING_SAMPLE_SAMPLE');
      if (e.key === 'e' || e.key === 'E') step('IN_SUBMIT_EVIDENCE_SUBMIT', 'valid_proof');
    });
  }

  renderer.draw(core);
  if (win && typeof win.requestAnimationFrame === 'function') {
    const loop = () => {
      renderer.draw(core);
      win.requestAnimationFrame(loop);
    };
    win.requestAnimationFrame(loop);
  }
  return { core, renderer, playSession };
}

if (typeof document !== 'undefined' && typeof window !== 'undefined' && typeof fetch === 'function') {
  bootstrap({ document, window, fetch }).catch((err) => {
    if (typeof console !== 'undefined') console.error(err);
  });
}

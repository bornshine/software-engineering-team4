// 逻辑入口：薄装配层。取 DOM、fetch 真实系统声明与 generated 索引，
// 注入纯运行时核心（gdd-m01/runtime_core.js），绑定输入并驱动渲染。
// 顶层 DOM 访问带 typeof 环境守卫，Node 直接 import 不崩。
// 可玩性层（2026-12-24 bornshine）：取消点开始自动跑完，玩家逐回合选择且每步有代价。
// 规则：真证物共 2 件（呈递疑心-15，用完再呈递即伪造+25）；伪装隐瞒疑心-10 但诅咒+1（锁咒后不可用）；
// 落胎泉取样仅夜间、锁咒但疑心+10；推进昼夜，入夜免费、次日朝议疑心+5；每日仅一次朝议行动（呈递/伪装）。
// 胜：锁咒且疑心清零；败：疑心>=100、诅咒>=3 或第 7 日夜结束未达成。系统声明不变，代价在装配层结算。
import { createRuntimeCore } from './modules/gdd-m01/runtime_core.js';
import { createRenderer, deriveGameStatus } from './modules/renderer.js';
import { createAudioPlayer } from './modules/audio_player.js';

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
  const renderer = createRenderer({
    canvas,
    stateNode,
    artIndex: generated.art && generated.art.items,
  });
  // 音频默认静音，玩家点声音开关后才播；路径永不画给玩家。
  const audioPlayer = createAudioPlayer({
    audioIndex: generated.audio && generated.audio.items,
    Audio: win && win.Audio,
  });

  const play = {
    started: false,
    evidenceLeft: 2,
    courtUsedToday: false,
    phase: 'day', // 核心一次推进连跳昼夜两段，昼夜由可玩层自记
    deadlineLost: false,
    message: '点击「开始」：7 日内锁住诅咒并把疑心清零。',
  };

  function status() {
    if (play.deadlineLost) return 'lost';
    return deriveGameStatus(core.state);
  }
  function draw() {
    audioPlayer.syncSuspicion(core.state.ST_COURT_SUSPICION);
    renderer.draw(core, play);
    syncButtons();
  }
  function step(inputId, mode) {
    core.feedRawInputs([{ id: inputId, mode }]);
  }
  function adjustSuspicion(delta) {
    const cur = typeof core.state.ST_COURT_SUSPICION === 'number' ? core.state.ST_COURT_SUSPICION : 0;
    core.state.ST_COURT_SUSPICION = Math.max(0, Math.min(100, cur + delta));
  }
  function guard() {
    if (!play.started) { play.message = '先点击「开始」。'; draw(); return false; }
    if (status() === 'won' || status() === 'lost') return false;
    return true;
  }
  function actEvidence() {
    if (!guard()) return;
    if (play.phase !== 'day') { play.message = '呈递证物只能在白天朝议时。'; draw(); return; }
    if (play.courtUsedToday) { play.message = '今日朝议已用过，推进昼夜吧。'; draw(); return; }
    play.courtUsedToday = true;
    if (play.evidenceLeft > 0) {
      play.evidenceLeft -= 1;
      step('IN_SUBMIT_EVIDENCE_SUBMIT', 'valid_proof');
      play.message = '呈递真证物，疑心-15。剩余真证物 ' + play.evidenceLeft + ' 件。';
      audioPlayer.sfx('drip');
    } else {
      step('IN_SUBMIT_EVIDENCE_SUBMIT', 'bad_forged');
      play.message = '真证物已用完，伪造被识破，疑心+25！';
      audioPlayer.sfx('exposed');
    }
    draw();
  }
  function actConceal() {
    if (!guard()) return;
    if (play.phase !== 'day') { play.message = '伪装隐瞒只能在白天朝议时。'; draw(); return; }
    if (play.courtUsedToday) { play.message = '今日朝议已用过，推进昼夜吧。'; draw(); return; }
    if (core.state.curseLocked === true) { play.message = '诅咒已锁，无需再伪装。'; draw(); return; }
    play.courtUsedToday = true;
    adjustSuspicion(-10);
    step('IN_CONCEAL_DISGUISE');
    play.message = '伪装隐瞒，疑心-10，但诅咒加深一层。';
    audioPlayer.sfx('drip');
    draw();
  }
  function actSample() {
    if (!guard()) return;
    if (play.phase !== 'night') { play.message = '落胎泉取样只能夜间潜行。先推进到夜晚。'; draw(); return; }
    if (core.state.curseLocked === true) { play.message = '诅咒已锁住。'; draw(); return; }
    adjustSuspicion(10);
    step('IN_SPRING_SAMPLE_SAMPLE');
    play.message = '夜访落胎泉锁住诅咒，但行迹被疑，疑心+10。';
    audioPlayer.sfx('breakCurse');
    draw();
  }
  function actAdvance() {
    if (!guard()) return;
    if (play.phase === 'day') {
      play.phase = 'night';
      play.message = '入夜了，可以潜行落胎泉取样。';
    } else {
      const day = typeof core.state.currentDay === 'number' ? core.state.currentDay : 1;
      if (day >= 7) {
        if (status() !== 'won') {
          play.deadlineLost = true;
          play.message = '第七日已尽，因果未解。';
        }
      } else {
        step('IN_ADVANCE_PHASE_SWITCH_PHASE'); // 核心推进到次日
        play.phase = 'day';
        play.courtUsedToday = false;
        adjustSuspicion(5);
        play.message = '新的一日，朝议压力使疑心+5。';
      }
    }
    draw();
  }
  function startGame() {
    if (!play.started) {
      play.started = true;
      play.message = '第 1 日朝议：呈递证物、伪装隐瞒，或推进到夜晚取样。想清楚再选，每步都有代价。';
      draw();
    } else if (win && win.location && typeof win.location.reload === 'function') {
      win.location.reload();
    }
  }
  // 兼容旧导出名：不再自动跑完，只开始一局。
  function playSession() { startGame(); }

  const actionButtons = {};
  function syncButtons() {
    const over = status() === 'won' || status() === 'lost';
    const set = (id, disabled, label) => {
      const b = actionButtons[id];
      if (!b) return;
      b.disabled = disabled;
      if (label) b.textContent = label;
    };
    set('evidence', !play.started || over || play.phase !== 'day' || play.courtUsedToday,
      '呈递证物 E（疑心-15，剩 ' + play.evidenceLeft + ' 件）');
    set('conceal', !play.started || over || play.phase !== 'day' || play.courtUsedToday || core.state.curseLocked === true,
      '伪装隐瞒 C（疑心-10，诅咒+1）');
    set('sample', !play.started || over || play.phase !== 'night' || core.state.curseLocked === true,
      '落胎泉取样 S（夜间，锁咒，疑心+10）');
    set('advance', !play.started || over, '推进昼夜 Enter（次日疑心+5）');
    if (startButton) startButton.textContent = play.started ? '重新开始' : '开始';
  }
  if (doc && typeof doc.querySelector === 'function') {
    const bind = (id, fn) => {
      const b = doc.querySelector('[data-action="' + id + '"]');
      if (b && typeof b.addEventListener === 'function') {
        actionButtons[id] = b;
        b.addEventListener('click', fn);
      }
    };
    bind('evidence', actEvidence);
    bind('conceal', actConceal);
    bind('sample', actSample);
    bind('advance', actAdvance);
  }
  if (startButton && typeof startButton.addEventListener === 'function') {
    startButton.addEventListener('click', () => startGame());
  }
  const soundButton = doc && typeof doc.querySelector === 'function'
    ? doc.querySelector('[data-action="sound"]') : null;
  if (soundButton && typeof soundButton.addEventListener === 'function') {
    soundButton.addEventListener('click', () => {
      const on = audioPlayer.setEnabled(!audioPlayer.enabled, core.state.ST_COURT_SUSPICION);
      soundButton.textContent = on ? '声音：开' : '声音：关';
      if (on) audioPlayer.sfx('drink');
    });
  }
  if (win && typeof win.addEventListener === 'function') {
    win.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') actAdvance();
      if (e.key === 'c' || e.key === 'C') actConceal();
      if (e.key === 's' || e.key === 'S') actSample();
      if (e.key === 'e' || e.key === 'E') actEvidence();
    });
  }

  draw();
  if (win && typeof win.requestAnimationFrame === 'function') {
    const loop = () => {
      renderer.draw(core, play);
      win.requestAnimationFrame(loop);
    };
    win.requestAnimationFrame(loop);
  }
  return { core, renderer, audioPlayer, playSession, play, actEvidence, actConceal, actSample, actAdvance, startGame };
}

if (typeof document !== 'undefined' && typeof window !== 'undefined' && typeof fetch === 'function') {
  bootstrap({ document, window, fetch }).catch((err) => {
    if (typeof console !== 'undefined') console.error(err);
  });
}

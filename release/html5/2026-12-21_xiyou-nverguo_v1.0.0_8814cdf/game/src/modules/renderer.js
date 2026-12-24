// 渲染层：只消费核心选出的反馈条目与共享状态，绘制 Canvas 2D 画面并同步 HUD。
// 不硬编码任何 line_id / asset_id / 台词文本，全部来自 generated 索引选中条目。
// data-game-state 只写合法状态词本身（ready/playing/paused/won/lost），精确匹配发布门契约；
// 天数与 phase 仅放在 textContent 展示，绝不拼进属性。
// 终局由共享状态的印记与疑心结算推导，绝不把 phase 的 day/night 直接写入。
import { resolveIndexPath } from './gdd-m01/runtime_core.js';

const SUSPICION_LIMIT = 100;

export function deriveGameStatus(state, play) {
  if (play && play.deadlineLost) return 'lost';
  if (!state || typeof state !== 'object') return 'ready';
  const curse = typeof state.ST_WATER_CURSE_STAGE === 'number' ? state.ST_WATER_CURSE_STAGE : 0;
  const suspicion = typeof state.ST_COURT_SUSPICION === 'number' ? state.ST_COURT_SUSPICION : 0;
  if (curse >= 3 || suspicion >= SUSPICION_LIMIT) return 'lost';
  if (state.curseLocked === true && suspicion <= 0) return 'won';
  if ((state.frame || 0) > 0 || (state.seq || 0) > 0) return 'playing';
  return 'ready';
}

export function createRenderer(options) {
  const canvas = options && options.canvas;
  const stateNode = options && options.stateNode;
  const ctx = canvas && typeof canvas.getContext === 'function' ? canvas.getContext('2d') : null;

  function draw(core, play) {
    const state = core.state;
    const feedback = core.getFeedback();
    const status = deriveGameStatus(state, play);
    if (ctx) {
      const w = canvas.width || 1280;
      const h = canvas.height || 720;
      ctx.clearRect(0, 0, w, h);
      const bg = ctx.createLinearGradient(0, 0, 0, h);
      bg.addColorStop(0, '#2b2118');
      bg.addColorStop(1, '#171008');
      ctx.fillStyle = bg;
      ctx.fillRect(0, 0, w, h);

      ctx.fillStyle = '#c8a060';
      ctx.font = '32px serif';
      const day = typeof state.currentDay === 'number' ? state.currentDay : 1;
      ctx.fillText('西行因果录 · 第 ' + day + ' 日', 64, 96);

      ctx.font = '20px serif';
      ctx.fillStyle = '#e8dcc0';
      let y = 160;
      for (const key of Object.keys(state).sort()) {
        if (!key.startsWith('ST_')) continue;
        ctx.fillText(key + ' = ' + state[key], 64, y);
        y += 36;
      }
      y += 24;
      ctx.fillStyle = '#9a8a68';
      ctx.fillText('帧序号: ' + state.frame + ' · 输入序号: ' + state.seq, 64, y);
      y += 40;

      ctx.fillStyle = '#e8dcc0';
      for (const line of feedback.narrative.slice(0, 4)) {
        const speaker = line.speaker ? line.speaker + '：' : '';
        ctx.fillText(speaker + (line.text || ''), 64, y);
        y += 32;
      }
      y += 16;
      ctx.fillStyle = '#8fb0a0';
      for (const item of feedback.art.slice(0, 3)) {
        ctx.fillText('美术: ' + resolveIndexPath(item.file), 64, y);
        y += 28;
      }
      ctx.fillStyle = '#a08fb0';
      for (const item of feedback.audio.slice(0, 3)) {
        ctx.fillText('音频: ' + resolveIndexPath(item.file), 64, y);
        y += 28;
      }
      if (play) {
        ctx.font = '20px serif';
        ctx.fillStyle = '#d8c8a0';
        const phaseText = (play.phase || state.phase) === 'night' ? '夜晚' : '白天';
        ctx.fillText('第 ' + day + '/7 日 · ' + phaseText + ' · 真证物剩 ' + play.evidenceLeft +
          ' 件 · 诅咒' + (state.curseLocked ? '已锁' : '未锁'), 64, h - 120);
        ctx.fillStyle = '#f0d8a8';
        ctx.fillText(play.message || '', 64, h - 88);
        ctx.fillStyle = '#9a8a68';
        ctx.font = '17px serif';
        ctx.fillText('选择：呈递证物 E / 伪装隐瞒 C / 落胎泉取样 S（夜间）/ 推进昼夜 Enter', 64, h - 56);
      }
      if (status === 'won' || status === 'lost') {
        ctx.fillStyle = status === 'won' ? '#c8e0a0' : '#e0a0a0';
        ctx.font = '28px serif';
        ctx.fillText(status === 'won' ? '因果已解 · 通关' : '因果缠身 · 败局', 64, h - 160);
      }
    }
    if (stateNode) {
      const phase = (play && play.phase) || state.phase || 'day';
      const day = typeof state.currentDay === 'number' ? state.currentDay : 1;
      stateNode.dataset.gameState = status;
      stateNode.textContent =
        status + ':' + phase + ':' + day +
        ' curse=' + state.ST_WATER_CURSE_STAGE +
        ' suspicion=' + state.ST_COURT_SUSPICION;
    }
  }

  return { draw };
}

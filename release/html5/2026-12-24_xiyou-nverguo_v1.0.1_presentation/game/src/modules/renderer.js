// 渲染层（表现层）：把核心选出的叙事/美术反馈真实画到 Canvas，状态以人话呈现。
// 美术语义（来自 generated/art_index.json 的 variant/binds，不硬编码资产路径）：
//   stage0..3      诅咒印记（binds 诅咒档位，核心按状态选出）→ 中央印记徽
//   edge_ink_filter 边缘染墨（诅咒满溢）→ 全屏四边叠加，不遮中央
//   suspicion_crack_frame 朱砂裂纹框（疑心>=80）→ 双人像框警示叠加
//   taishi_* / sovereign_* 太师/国主差分人像（索引无 binds）→ 按疑心档位选平静/试探/峻厉
// 玩家画面禁止出现资产路径与内部状态名；数值一律人话（疑心条/印记档名/天数昼夜）。
// data-game-state 只写合法状态词（ready/playing/paused/won/lost），精确匹配发布门契约；
// 机器可读的 stateNode 文本由 CSS 视觉隐藏，玩家只看画面内的人话 HUD。
import { resolveIndexPath } from './gdd-m01/runtime_core.js';

const SUSPICION_LIMIT = 100;
const CURSE_NAMES = ['未染', '微澜', '显相', '满溢'];
const MOOD_NAMES = ['平静', '试探', '峻厉'];
// 与 SVG 资产同源的配色：宣纸 / 焦墨 / 石青 / 朱砂 / 鎏金。
const INK = '#1F2428';
const PAPER = '#F3EDE0';
const TEAL = '#2E6F7E';
const VERMILION = '#B83227';
const GOLD = '#C8A060';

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

function suspicionTier(suspicion) {
  if (suspicion >= 80) return 2;
  if (suspicion >= 40) return 1;
  return 0;
}

export function createRenderer(options) {
  const canvas = options && options.canvas;
  const stateNode = options && options.stateNode;
  const artItems = (options && Array.isArray(options.artIndex) ? options.artIndex : []);
  const ctx = canvas && typeof canvas.getContext === 'function' ? canvas.getContext('2d') : null;
  const ImageCtor = (options && options.Image) ||
    (typeof globalThis !== 'undefined' ? globalThis.Image : undefined);
  const imageCache = new Map();

  function loadImage(item) {
    if (!item || typeof ImageCtor !== 'function') return null;
    const url = resolveIndexPath(item.file);
    if (!url) return null;
    let img = imageCache.get(url);
    if (!img) {
      img = new ImageCtor();
      img.src = url;
      imageCache.set(url, img);
    }
    return img && img.complete && img.naturalWidth > 0 ? img : null;
  }
  // 预载全部美术，避免状态切换时闪空。
  for (const item of artItems) loadImage(item);

  function artByVariant(variant) {
    return artItems.find((item) => item && item.variant === variant) || null;
  }

  function draw(core, play) {
    const state = core.state;
    const feedback = core.getFeedback();
    const status = deriveGameStatus(state, play);
    const curse = typeof state.ST_WATER_CURSE_STAGE === 'number' ? state.ST_WATER_CURSE_STAGE : 0;
    const suspicion = typeof state.ST_COURT_SUSPICION === 'number' ? state.ST_COURT_SUSPICION : 0;
    const day = typeof state.currentDay === 'number' ? state.currentDay : 1;
    const night = ((play && play.phase) || state.phase) === 'night';
    const tier = suspicionTier(suspicion);

    if (ctx) {
      const w = canvas.width || 1280;
      const h = canvas.height || 720;
      const has = (name) => typeof ctx[name] === 'function';
      const rect = (x, y, rw, rh, fill) => {
        ctx.fillStyle = fill;
        ctx.fillRect(x, y, rw, rh);
      };
      const roundRectPath = (x, y, rw, rh, r) => {
        if (!has('beginPath')) return false;
        ctx.beginPath();
        if (has('roundRect')) ctx.roundRect(x, y, rw, rh, r);
        else if (has('rect')) ctx.rect(x, y, rw, rh);
        else return false;
        return true;
      };
      const panel = (x, y, rw, rh, r, fill, stroke) => {
        if (roundRectPath(x, y, rw, rh, r)) {
          if (fill) { ctx.fillStyle = fill; if (has('fill')) ctx.fill(); }
          if (stroke && has('stroke')) {
            ctx.strokeStyle = stroke; ctx.lineWidth = 1.5; ctx.stroke();
          }
        } else if (fill) rect(x, y, rw, rh, fill);
      };
      const circle = (x, y, r, fill, stroke, lineWidth) => {
        if (!has('beginPath') || !has('arc')) return;
        ctx.beginPath();
        ctx.arc(x, y, r, 0, Math.PI * 2);
        if (fill && has('fill')) { ctx.fillStyle = fill; ctx.fill(); }
        if (stroke && has('stroke')) {
          ctx.strokeStyle = stroke; ctx.lineWidth = lineWidth || 2; ctx.stroke();
        }
      };
      const text = (str, x, y, font, fill, align) => {
        ctx.font = font;
        ctx.fillStyle = fill;
        if ('textAlign' in ctx) ctx.textAlign = align || 'left';
        if ('textBaseline' in ctx) ctx.textBaseline = 'alphabetic';
        ctx.fillText(str, x, y);
      };
      const drawArt = (item, x, y, rw, rh, alpha) => {
        const img = loadImage(item);
        if (!img || !has('drawImage')) return false;
        const prev = ctx.globalAlpha;
        if (typeof alpha === 'number') ctx.globalAlpha = alpha;
        ctx.drawImage(img, x, y, rw, rh);
        ctx.globalAlpha = prev;
        return true;
      };
      const wrap = (str, maxWidth) => {
        const lines = [];
        let line = '';
        for (const ch of String(str || '')) {
          const trial = line + ch;
          const measured = has('measureText') ? ctx.measureText(trial) : null;
          const width = measured && typeof measured.width === 'number' ? measured.width : trial.length * 20;
          if (width > maxWidth && line) { lines.push(line); line = ch; }
          else line = trial;
        }
        if (line) lines.push(line);
        return lines;
      };

      ctx.clearRect(0, 0, w, h);

      // ---- 背景：昼夜氛围 ----
      if (has('createLinearGradient')) {
        const bg = ctx.createLinearGradient(0, 0, 0, h);
        if (night) {
          bg.addColorStop(0, '#101826');
          bg.addColorStop(0.55, '#16262e');
          bg.addColorStop(1, '#0c1418');
        } else {
          bg.addColorStop(0, '#e9dcc0');
          bg.addColorStop(0.55, '#dcc9a4');
          bg.addColorStop(1, '#c4a878');
        }
        ctx.fillStyle = bg;
        ctx.fillRect(0, 0, w, h);
      } else {
        rect(0, 0, w, h, night ? '#14202a' : '#e2d2ae');
      }

      if (night) {
        for (let i = 0; i < 90; i += 1) {
          const sx = (i * 173 + 41) % w;
          const sy = (i * 97 + 23) % 330;
          circle(sx, sy, i % 5 === 0 ? 2 : 1.2, 'rgba(243,237,224,0.75)');
        }
        circle(1130, 92, 34, '#f3ede0');
        circle(1114, 82, 30, '#101826');
      } else {
        circle(1130, 92, 40, 'rgba(200,160,96,0.35)');
        circle(1130, 92, 27, '#e8c88a');
      }

      // ---- 朝堂布景：屋檐、匾额、立柱、地面 ----
      rect(0, 0, w, 26, night ? '#0a1016' : '#4a3826');
      rect(0, 26, w, 8, GOLD);
      for (const px of [36, w - 76]) {
        rect(px, 34, 40, 470, night ? '#1c2b33' : '#6e4f30');
        rect(px, 34, 40, 14, VERMILION);
        rect(px + 4, 48, 6, 456, night ? 'rgba(243,237,224,0.10)' : 'rgba(243,237,224,0.22)');
      }
      rect(0, 492, w, 4, night ? 'rgba(46,111,126,0.7)' : 'rgba(74,56,38,0.55)');
      panel(490, 44, 300, 46, 6, night ? 'rgba(16,24,38,0.85)' : 'rgba(31,36,40,0.92)', GOLD);
      text(night ? '落 胎 泉 · 夜' : '女 儿 国 朝 堂', w / 2, 76,
        '26px "Noto Serif SC", serif', PAPER, 'center');

      // ---- 顶栏 HUD：标题 / 天数昼夜 / 疑心条 ----
      text('西行因果录', 96, 74, '30px "Noto Serif SC", serif',
        night ? PAPER : INK, 'left');
      const phaseText = night ? '夜晚' : '白天';
      panel(96, 88, 196, 34, 17, night ? 'rgba(46,111,126,0.35)' : 'rgba(243,237,224,0.75)',
        night ? TEAL : GOLD);
      text('第 ' + day + ' / 7 日 · ' + phaseText, 194, 112,
        '18px "Noto Serif SC", serif', night ? PAPER : INK, 'center');

      const barX = 880; const barY = 118; const barW = 300; const barH = 16;
      const tierColor = tier === 2 ? VERMILION : tier === 1 ? '#c07a2a' : TEAL;
      text('朝堂疑心 ' + suspicion + ' · ' + MOOD_NAMES[tier], barX, barY - 10,
        '18px "Noto Serif SC", serif', night ? PAPER : INK, 'left');
      panel(barX, barY, barW, barH, 8, night ? 'rgba(243,237,224,0.18)' : 'rgba(31,36,40,0.22)');
      if (suspicion > 0) {
        panel(barX, barY, Math.max(16, barW * Math.min(100, suspicion) / 100), barH, 8, tierColor);
      }
      for (const mark of [40, 80]) {
        rect(barX + barW * mark / 100 - 1, barY - 3, 2, barH + 6,
          night ? 'rgba(243,237,224,0.6)' : 'rgba(31,36,40,0.55)');
      }

      // ---- 双人像：太师（左）/ 国主（右），神态随疑心档 ----
      const crackItem = feedback.art.find((a) => a && a.variant === 'suspicion_crack_frame');
      const drawPortrait = (cx, name, variant, accent) => {
        const fw = 272; const fh = 318; const fx = cx - fw / 2; const fy = 140;
        panel(fx, fy, fw, fh, 18,
          night ? 'rgba(22,38,46,0.88)' : 'rgba(243,237,224,0.92)', accent);
        panel(fx + 10, fy + 10, fw - 20, fh - 20, 12, null,
          night ? 'rgba(200,160,96,0.5)' : 'rgba(200,160,96,0.8)');
        circle(cx, fy + 138, 104, night ? '#24343c' : '#e6d9bc', accent, 2.5);
        const item = artByVariant(variant);
        const drew = drawArt(item, cx - 96, fy + 42, 192, 192, night ? 0.82 : 1);
        if (!drew) text(name, cx, fy + 150, '44px "Noto Serif SC", serif', accent, 'center');
        if (crackItem) drawArt(crackItem, fx, fy, fw, fh, 0.85);
        panel(cx - 92, fy + fh - 56, 184, 40, 8, accent);
        text(name + ' · ' + MOOD_NAMES[tier], cx, fy + fh - 29,
          '20px "Noto Serif SC", serif', PAPER, 'center');
      };
      const moodSuffix = ['calm', 'probe', 'stern'][tier];
      drawPortrait(262, '太师', 'taishi_' + moodSuffix, night ? TEAL : INK);
      drawPortrait(1018, '女儿国主', 'sovereign_' + moodSuffix, VERMILION);

      // ---- 中央：诅咒印记徽 + 证物 ----
      const sealItem = feedback.art.find(
        (a) => a && /^stage[0-3]$/.test(a.variant || '')) ||
        artByVariant('stage' + Math.min(3, Math.max(0, curse)));
      circle(w / 2, 252, 108, 'rgba(243,237,224,0.96)',
        curse >= 3 ? VERMILION : TEAL, 3);
      const sealDrew = drawArt(sealItem, w / 2 - 100, 152, 200, 200);
      if (!sealDrew) {
        text(CURSE_NAMES[Math.min(3, Math.max(0, curse))], w / 2, 266,
          '40px "Noto Serif SC", serif', TEAL, 'center');
      }
      const curseLabel = '诅咒印记 · ' + CURSE_NAMES[Math.min(3, Math.max(0, curse))] +
        (state.curseLocked ? '（已锁）' : '');
      panel(w / 2 - 118, 372, 236, 38, 19,
        state.curseLocked ? TEAL : (curse >= 3 ? VERMILION : INK));
      text(curseLabel, w / 2, 398, '19px "Noto Serif SC", serif', PAPER, 'center');

      if (night && has('beginPath') && has('ellipse') && has('fill')) {
        ctx.beginPath();
        ctx.ellipse(w / 2, 486, 190, 26, 0, 0, Math.PI * 2);
        ctx.fillStyle = 'rgba(46,111,126,0.55)';
        ctx.fill();
        ctx.beginPath();
        ctx.ellipse(w / 2, 486, 120, 15, 0, 0, Math.PI * 2);
        ctx.strokeStyle = 'rgba(243,237,224,0.5)';
        ctx.lineWidth = 2;
        if (has('stroke')) ctx.stroke();
      }

      const evidenceLeft = play && typeof play.evidenceLeft === 'number' ? play.evidenceLeft : 2;
      for (let i = 0; i < 2; i += 1) {
        const ex = w / 2 - 62 + i * 72;
        const have = i < evidenceLeft;
        panel(ex, 428, 52, 40, 6,
          have ? PAPER : 'rgba(243,237,224,0.25)', have ? GOLD : 'rgba(200,160,96,0.4)');
        text(have ? '证' : '空', ex + 26, 456, '22px "Noto Serif SC", serif',
          have ? VERMILION : (night ? 'rgba(243,237,224,0.5)' : 'rgba(31,36,40,0.45)'), 'center');
      }
      text('真证物剩 ' + evidenceLeft + ' 件', w / 2, 490,
        '16px "Noto Serif SC", serif', night ? 'rgba(243,237,224,0.85)' : INK, 'center');


      // ---- 对话框：叙事台词 + 当前提示 ----
      panel(96, 508, w - 192, 188, 14,
        night ? 'rgba(10,16,22,0.88)' : 'rgba(31,36,40,0.92)', GOLD);
      let y = 546;
      ctx.font = '20px "Noto Serif SC", serif';
      const lines = feedback.narrative.slice(-3);
      for (const line of lines) {
        const speaker = line.speaker || '';
        const body = wrap(line.text || '', w - 192 - 210);
        if (speaker) {
          const chipColor = speaker.includes('太师') ? '#aeb8c2'
            : speaker.includes('国主') ? '#e08a7a' : '#9fc4bd';
          text(speaker, 128, y, 'bold 19px "Noto Serif SC", serif', chipColor, 'left');
        }
        for (const part of body.slice(0, 2)) {
          text(part, 292, y, '20px "Noto Serif SC", serif', PAPER, 'left');
          y += 30;
        }
        if (body.length === 0) y += 30;
        if (y > 620) break;
      }
      if (play && play.message) {
        rect(128, 632, w - 256, 1, 'rgba(200,160,96,0.45)');
        text(play.message, 128, 662, '19px "Noto Serif SC", serif', '#f0d8a8', 'left');
      }

      // ---- 边缘染墨（诅咒满溢时核心选出）----
      const edgeItem = feedback.art.find((a) => a && a.variant === 'edge_ink_filter');
      if (edgeItem) drawArt(edgeItem, 0, 0, w, h);

      // ---- 终局横幅 ----
      if (status === 'won' || status === 'lost') {
        rect(0, 0, w, h, status === 'won' ? 'rgba(46,111,126,0.28)' : 'rgba(184,50,39,0.30)');
        panel(w / 2 - 300, 268, 600, 150, 16, 'rgba(16,20,24,0.92)',
          status === 'won' ? TEAL : VERMILION);
        text(status === 'won' ? '因果已解 · 通关' : '因果缠身 · 败局', w / 2, 336,
          '44px "Noto Serif SC", serif', status === 'won' ? '#bfe0d8' : '#f0b8ae', 'center');
        text(status === 'won'
          ? '诅咒已锁，疑心清零。点「重新开始」再走一遍因果。'
          : '点「重新开始」，换一条路再试。',
        w / 2, 382, '19px "Noto Serif SC", serif', PAPER, 'center');
      }
    }
    if (stateNode) {
      const phase = (play && play.phase) || state.phase || 'day';
      stateNode.dataset.gameState = status;
      stateNode.textContent =
        status + ':' + phase + ':' + day +
        ' curse=' + state.ST_WATER_CURSE_STAGE +
        ' suspicion=' + state.ST_COURT_SUSPICION;
    }
  }

  return { draw };
}

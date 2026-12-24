// 音频表现层：默认静音，玩家点「声音」开关后才播放（浏览器自动播放策略亦要求手势）。
// 曲目按 generated/audio_index.json 的 asset_id 语义选取，不把资产路径画给玩家：
//   calm_guqin_loop 常态古琴底轨；tense_strings_loop 疑心>=60 紧绷叠层；
//   drink_water / curse_drip / break_curse / exposed_gavel_hit 为事件音效。
import { resolveIndexPath } from './gdd-m01/runtime_core.js';

export function createAudioPlayer(options) {
  const items = (options && Array.isArray(options.audioIndex) ? options.audioIndex : []);
  const AudioCtor = (options && options.Audio) ||
    (typeof globalThis !== 'undefined' ? globalThis.Audio : undefined);
  let enabled = false;
  const tracks = new Map();

  function track(suffix, loop, volume) {
    if (tracks.has(suffix)) return tracks.get(suffix);
    const item = items.find((a) => a && String(a.asset_id || '').endsWith(suffix));
    if (!item || typeof AudioCtor !== 'function') return null;
    const url = resolveIndexPath(item.file);
    if (!url) return null;
    const audio = new AudioCtor(url);
    audio.loop = Boolean(loop);
    audio.volume = volume;
    tracks.set(suffix, audio);
    return audio;
  }

  function play(audio) {
    if (!audio || !enabled) return;
    try {
      const p = audio.play();
      if (p && typeof p.catch === 'function') p.catch(() => {});
    } catch (err) { /* 音频不可用不阻断玩法 */ }
  }

  return {
    get enabled() { return enabled; },
    setEnabled(on, suspicion) {
      enabled = Boolean(on);
      const calm = track('calm_guqin_loop', true, 0.35);
      const tense = track('tense_strings_loop', true, 0);
      if (enabled) {
        play(calm);
        this.syncSuspicion(suspicion);
      } else {
        for (const audio of tracks.values()) {
          try { audio.pause(); } catch (err) { /* ignore */ }
        }
      }
      return enabled;
    },
    // 疑心>=60 紧绷弦音叠入，音量随疑心升；跌破 60 退出。
    syncSuspicion(suspicion) {
      if (!enabled) return;
      const tense = track('tense_strings_loop', true, 0);
      if (!tense) return;
      const value = typeof suspicion === 'number' ? suspicion : 0;
      if (value >= 60) {
        tense.volume = Math.min(0.5, 0.15 + (value - 60) / 40 * 0.35);
        play(tense);
      } else {
        try { tense.pause(); } catch (err) { /* ignore */ }
      }
    },
    sfx(kind) {
      if (!enabled) return;
      const map = {
        drink: ['drink_water', 0.8],
        drip: ['curse_drip', 0.7],
        breakCurse: ['break_curse', 0.9],
        exposed: ['exposed_gavel_hit', 0.9],
      };
      const spec = map[kind];
      if (!spec) return;
      const audio = track(spec[0], false, spec[1]);
      if (audio) {
        try { audio.currentTime = 0; } catch (err) { /* ignore */ }
        play(audio);
      }
    },
  };
}

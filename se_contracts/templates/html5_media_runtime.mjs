/**
 * 平台托管 HTML5 实时媒体与可玩宿主运行时（game/src/platform/html5_media_runtime.mjs）。
 *
 * 零外部依赖 ES Module：在 Node.js（无 window/document/Image/AudioContext）与
 * 真实 Chromium/Edge 浏览器下均可安全导入与运行。
 *
 * 三大职责：
 * 1. resolveGameAssetPath：安全归一化游戏内相对资源路径，拒绝越界/盘符/绝对 URL。
 * 2. createMediaAssetBank：加载 art_index / audio_index，预加载真实 SVG/PNG Image 对象，
 *    解码并播放真实 WebAudio WAV（支持 playbackRate/gain/loop/静音，降级 <audio>）。
 * 3. createPlayableGameHost：单一事实源状态宿主 + canonInput 规范化路由 +
 *    requestAnimationFrame(dt) 实时主循环 + 真实 Canvas2D SVG 绘制 + DOM 同步 +
 *    window.__SE_RUNTIME_TELEMETRY__ 遥测发布。
 */

import { canonInput, createRuntime } from "./rule_runtime.mjs";

// 与 se_contracts/limits.py HTML5_DRAWN_ASSETS_TELEMETRY_MAX 保持一致。
const DRAWN_ASSETS_MAX_ENTRIES = 128;

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/**
 * 安全归一化相对 index.html 的资源路径。
 * 剥离前导 "./" 与 "game/"，拒绝 "..", 盘符与绝对 URL。
 */
export function resolveGameAssetPath(rawPath) {
  if (typeof rawPath !== "string") return "";
  let text = rawPath.trim().replace(/\\/g, "/");
  if (!text) return "";
  // 拒绝协议 URL（http:, data:, blob:, file: 等）与盘符（C:...）
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(text)) return "";
  // 拒绝绝对路径与协议相对路径（/... 或 //...）
  if (text.startsWith("/")) return "";
  while (text.startsWith("./")) {
    text = text.slice(2);
  }
  while (text.startsWith("game/")) {
    text = text.slice(5);
  }
  while (text.startsWith("./")) {
    text = text.slice(2);
  }
  const parts = [];
  for (const seg of text.split("/")) {
    if (!seg || seg === ".") continue;
    if (seg === "..") return "";
    parts.push(seg);
  }
  if (!parts.length) return "";
  return `./${parts.join("/")}`;
}

function fileBasename(assetPath) {
  const clean = String(assetPath || "").replace(/\\/g, "/");
  const idx = clean.lastIndexOf("/");
  return idx >= 0 ? clean.slice(idx + 1) : clean;
}

function fileStem(assetPath) {
  const base = fileBasename(assetPath);
  const idx = base.lastIndexOf(".");
  return idx > 0 ? base.slice(0, idx) : base;
}

function extractEntryFile(entry) {
  if (!isPlainObject(entry)) return "";
  return String(entry.file ?? entry.path ?? entry.src ?? entry.url ?? entry.output ?? "").trim();
}

function extractIndexEntries(indexData, preferredKeys = []) {
  if (!indexData) return [];
  if (Array.isArray(indexData)) return indexData.filter(isPlainObject);
  if (!isPlainObject(indexData)) return [];
  for (const key of [...preferredKeys, "assets", "entries", "items", "files"]) {
    if (Array.isArray(indexData[key])) {
      return indexData[key].filter(isPlainObject);
    }
  }
  const out = [];
  for (const [k, v] of Object.entries(indexData)) {
    if (isPlainObject(v) && extractEntryFile(v)) {
      out.push({ id: v.id ?? v.asset_id ?? k, ...v });
    }
  }
  return out;
}

function isSvgEntry(entry, resolvedUrl) {
  const fmt = String(entry?.format ?? entry?.mime ?? "").toLowerCase();
  const target = String(resolvedUrl || "").toLowerCase();
  return fmt.includes("svg") || target.endsWith(".svg");
}

function isImageDrawable(img) {
  if (!img) return false;
  if (typeof img.complete === "boolean" && !img.complete) return false;
  if (typeof img.naturalWidth === "number" && img.naturalWidth <= 0) return false;
  return true;
}

function normalizeLookupKey(raw) {
  return String(raw ?? "").trim().toLowerCase();
}

function registerEntryKeys(map, entry, resolvedUrl, value) {
  const candidates = [
    entry.asset_id,
    entry.id,
    entry.req_id,
    entry.name,
    entry.key,
    entry.role,
    entry.category,
    entry.tag,
    resolvedUrl,
    fileBasename(resolvedUrl),
    fileStem(resolvedUrl),
  ];
  if (Array.isArray(entry.tags)) {
    for (const tag of entry.tags) candidates.push(tag);
  }
  for (const raw of candidates) {
    const k = normalizeLookupKey(raw);
    if (k && !map.has(k)) {
      map.set(k, value);
    }
  }
}

/**
 * 真实 SVG Image 与 WebAudio WAV 资产银行。
 */
export function createMediaAssetBank(options = {}) {
  const fetchFn = typeof options.fetchFn === "function"
    ? options.fetchFn
    : (typeof globalThis.fetch === "function" ? (...args) => globalThis.fetch(...args) : null);

  const imageFactory = typeof options.imageFactory === "function"
    ? options.imageFactory
    : (typeof globalThis.Image === "function" ? () => new globalThis.Image() : null);

  const audioContextFactory = typeof options.audioContextFactory === "function"
    ? options.audioContextFactory
    : () => {
        const Ctor = globalThis.AudioContext || globalThis.webkitAudioContext;
        return typeof Ctor === "function" ? new Ctor() : null;
      };

  const audioElementFactory = typeof options.audioElementFactory === "function"
    ? options.audioElementFactory
    : (typeof globalThis.Audio === "function" ? (url) => new globalThis.Audio(url) : null);

  const artState = {
    loaded: 0,
    failed: 0,
    total: 0,
    images: new Map(),
  };
  const artRecords = [];
  const artByKey = new Map();
  const artUrlSet = new Set();

  const audioState = {
    registeredCount: 0,
    loadedCount: 0,
    decodedCount: 0,
    playedCount: 0,
    lastPlayed: null,
    unlocked: false,
    muted: Boolean(options.muted),
  };
  const audioRecords = [];
  const audioByKey = new Map();
  const audioUrlSet = new Set();
  const audioRawBuffers = new Map();
  const audioBuffers = new Map();
  const pendingFetches = new Map();
  const pendingDecodes = new Map();
  let audioCtx = null;

  function ensureAudioContext() {
    if (audioCtx) return audioCtx;
    try {
      const ctx = audioContextFactory();
      if (ctx) audioCtx = ctx;
    } catch {
      audioCtx = null;
    }
    return audioCtx;
  }

  function unlockAudio() {
    const ctx = ensureAudioContext();
    if (!ctx) return false;
    try {
      if (ctx.state === "suspended" && typeof ctx.resume === "function") {
        const res = ctx.resume();
        if (res && typeof res.catch === "function") res.catch(() => {});
      }
      audioState.unlocked = true;
      if (audioRecords.length) {
        const p = preloadAllAudio();
        if (p && typeof p.catch === "function") p.catch(() => {});
      }
      return true;
    } catch {
      return false;
    }
  }

  function registerArtEntry(entry) {
    const rawFile = extractEntryFile(entry);
    const resolvedUrl = resolveGameAssetPath(rawFile);
    if (!resolvedUrl) return null;
    if (!/\.(svg|png|webp|jpe?g|gif)$/i.test(resolvedUrl) && !isSvgEntry(entry, resolvedUrl)) {
      return null;
    }
    const existing = artByKey.get(normalizeLookupKey(resolvedUrl));
    if (existing) {
      registerEntryKeys(artByKey, entry, resolvedUrl, existing);
      return existing;
    }

    const record = {
      entry,
      url: resolvedUrl,
      isSvg: isSvgEntry(entry, resolvedUrl),
      image: null,
      status: "pending",
    };
    artRecords.push(record);
    registerEntryKeys(artByKey, entry, resolvedUrl, record);
    if (entry.asset_id) artState.images.set(String(entry.asset_id), null);
    artUrlSet.add(resolvedUrl);
    artState.total = artUrlSet.size;

    if (!imageFactory) {
      record.status = "no-image-factory";
      return record;
    }

    let settled = false;
    const markLoaded = () => {
      if (settled) return;
      settled = true;
      record.status = "loaded";
      artState.loaded += 1;
    };
    const markFailed = () => {
      if (settled) return;
      settled = true;
      record.status = "failed";
      artState.failed += 1;
    };

    try {
      const img = imageFactory();
      if (!img) {
        markFailed();
        return record;
      }
      record.image = img;
      artState.images.set(resolvedUrl, img);
      if (entry.asset_id) artState.images.set(String(entry.asset_id), img);
      if (entry.id) artState.images.set(String(entry.id), img);
      if (entry.req_id && !artState.images.has(String(entry.req_id))) {
        artState.images.set(String(entry.req_id), img);
      }
      try {
        img.decoding = "async";
      } catch {
        // 只读或轻量桩对象可忽略
      }
      img.onload = markLoaded;
      img.onerror = markFailed;
      img.src = resolvedUrl;
      if (img.complete === true && !settled) {
        if (typeof img.naturalWidth === "number" && img.naturalWidth <= 0) {
          markFailed();
        } else {
          markLoaded();
        }
      }
    } catch {
      markFailed();
    }
    return record;
  }

  function registerAudioEntry(entry) {
    const rawFile = extractEntryFile(entry);
    const resolvedUrl = resolveGameAssetPath(rawFile);
    if (!resolvedUrl) return null;
    const existing = audioByKey.get(normalizeLookupKey(resolvedUrl));
    if (existing) {
      registerEntryKeys(audioByKey, entry, resolvedUrl, existing);
      return existing;
    }
    const record = { entry, url: resolvedUrl };
    audioRecords.push(record);
    audioUrlSet.add(resolvedUrl);
    audioState.registeredCount = audioUrlSet.size;
    registerEntryKeys(audioByKey, entry, resolvedUrl, record);
    return record;
  }

  async function resolveIndexInput(indexOrUrl) {
    if (!indexOrUrl) return null;
    if (typeof indexOrUrl === "string") {
      const url = resolveGameAssetPath(indexOrUrl);
      if (!url || !fetchFn) return null;
      const resp = await fetchFn(url);
      if (!resp || (typeof resp.ok === "boolean" && !resp.ok)) return null;
      return resp.json();
    }
    return indexOrUrl;
  }

  async function loadArtIndex(indexOrUrl) {
    const data = await resolveIndexInput(indexOrUrl);
    const entries = extractIndexEntries(data, ["art", "sprites", "images"]);
    for (const entry of entries) registerArtEntry(entry);
    return artState;
  }

  async function loadAudioIndex(indexOrUrl) {
    const data = await resolveIndexInput(indexOrUrl);
    const entries = extractIndexEntries(data, ["audio", "sounds", "sfx", "bgm"]);
    for (const entry of entries) registerAudioEntry(entry);
    return audioRecords;
  }

  function lookupRecord(map, records, query) {
    if (!query) return null;
    if (typeof query === "string") {
      const direct = map.get(normalizeLookupKey(query));
      if (direct) return direct;
      const resolved = resolveGameAssetPath(query);
      if (resolved) {
        return map.get(normalizeLookupKey(resolved))
          || map.get(normalizeLookupKey(fileBasename(resolved)))
          || map.get(normalizeLookupKey(fileStem(resolved)))
          || null;
      }
      return null;
    }
    if (isPlainObject(query)) {
      const candidates = [
        query.asset_id,
        query.id,
        query.file,
        query.path,
        query.src,
        query.url,
        query.req_id,
        query.role,
        query.category,
        query.tag,
        ...(Array.isArray(query.tags) ? query.tags : []),
      ];
      for (const c of candidates) {
        const hit = lookupRecord(map, records, c);
        if (hit) return hit;
      }
      return null;
    }
    return null;
  }

  function getImage(query) {
    const rec = lookupRecord(artByKey, artRecords, query);
    return rec ? rec.image : null;
  }

  function findArt(query) {
    return lookupRecord(artByKey, artRecords, query);
  }

  function listArt() {
    return artRecords.slice();
  }

  function findAudio(query) {
    return lookupRecord(audioByKey, audioRecords, query);
  }

  function listAudio() {
    return audioRecords.slice();
  }

  async function fetchAudioBuffer(url) {
    if (audioRawBuffers.has(url)) return audioRawBuffers.get(url);
    if (pendingFetches.has(url)) return pendingFetches.get(url);
    if (!fetchFn) return null;
    const promise = (async () => {
      try {
        const resp = await fetchFn(url);
        if (!resp || (typeof resp.ok === "boolean" && !resp.ok)) return null;
        const arrayBuf = await resp.arrayBuffer();
        if (arrayBuf) {
          audioRawBuffers.set(url, arrayBuf);
          audioState.loadedCount = Math.max(audioBuffers.size, audioRawBuffers.size);
        }
        return arrayBuf || null;
      } catch {
        return null;
      } finally {
        pendingFetches.delete(url);
      }
    })();
    pendingFetches.set(url, promise);
    return promise;
  }

  async function decodeAudio(query) {
    const rec = findAudio(query);
    if (!rec) return null;
    if (audioBuffers.has(rec.url)) return audioBuffers.get(rec.url);
    if (pendingDecodes.has(rec.url)) return pendingDecodes.get(rec.url);

    const promise = (async () => {
      try {
        const arrayBuf = await fetchAudioBuffer(rec.url);
        if (!arrayBuf) return null;
        const ctx = ensureAudioContext();
        if (!ctx || typeof ctx.decodeAudioData !== "function") return null;
        const inputBuf = typeof arrayBuf.slice === "function" ? arrayBuf.slice(0) : arrayBuf;
        const decoded = await ctx.decodeAudioData(inputBuf);
        if (decoded) {
          audioBuffers.set(rec.url, decoded);
          audioState.decodedCount = audioBuffers.size;
          audioState.loadedCount = Math.max(audioBuffers.size, audioRawBuffers.size);
        }
        return decoded || null;
      } catch {
        return null;
      } finally {
        pendingDecodes.delete(rec.url);
      }
    })();
    pendingDecodes.set(rec.url, promise);
    return promise;
  }

  async function preloadAllAudio() {
    const results = [];
    for (const rec of audioRecords) {
      results.push(await decodeAudio(rec.url));
    }
    return results;
  }

  function playDecodedBuffer(ctx, buffer, rec, keyLabel, opts) {
    const playbackRate = Number.isFinite(Number(opts.playbackRate)) ? Number(opts.playbackRate) : 1;
    const gainVal = Number.isFinite(Number(opts.gain)) ? Math.max(0, Number(opts.gain)) : 1;
    const loop = Boolean(opts.loop);

    const source = ctx.createBufferSource();
    source.buffer = buffer;
    if (source.playbackRate && typeof source.playbackRate === "object" && "value" in source.playbackRate) {
      source.playbackRate.value = playbackRate;
    }
    source.loop = loop;

    let gainNode = null;
    if (typeof ctx.createGain === "function") {
      gainNode = ctx.createGain();
      if (gainNode.gain && typeof gainNode.gain === "object" && "value" in gainNode.gain) {
        gainNode.gain.value = gainVal;
      }
      source.connect(gainNode);
      if (ctx.destination) gainNode.connect(ctx.destination);
    } else if (ctx.destination) {
      source.connect(ctx.destination);
    }
    source.start(0);
    audioState.playedCount += 1;
    audioState.lastPlayed = {
      key: keyLabel,
      url: rec.url,
      playbackRate,
      gain: gainVal,
      loop,
      via: "webaudio",
    };
    return {
      via: "webaudio",
      source,
      gainNode,
      stop() {
        try {
          if (typeof source.stop === "function") source.stop();
        } catch {
          // 已停止可忽略
        }
      },
    };
  }

  function playHtmlAudioFallback(rec, keyLabel, opts) {
    if (!audioElementFactory) return null;
    try {
      const el = audioElementFactory(rec.url);
      if (!el) return null;
      const playbackRate = Number.isFinite(Number(opts.playbackRate)) ? Number(opts.playbackRate) : 1;
      const gainVal = Number.isFinite(Number(opts.gain)) ? Math.max(0, Math.min(1, Number(opts.gain))) : 1;
      el.loop = Boolean(opts.loop);
      el.volume = gainVal;
      el.playbackRate = playbackRate;
      if (typeof el.play === "function") {
        const res = el.play();
        if (res && typeof res.catch === "function") res.catch(() => {});
      }
      audioState.playedCount += 1;
      audioState.lastPlayed = {
        key: keyLabel,
        url: rec.url,
        playbackRate,
        gain: gainVal,
        loop: Boolean(opts.loop),
        via: "html-audio",
      };
      return {
        via: "html-audio",
        element: el,
        stop() {
          try {
            if (typeof el.pause === "function") el.pause();
          } catch {
            // 忽略
          }
        },
      };
    } catch {
      return null;
    }
  }

  async function playSound(query, opts = {}) {
    if (audioState.muted) return null;
    const rec = findAudio(query);
    if (!rec) return null;
    const keyLabel = typeof query === "string"
      ? query
      : String(rec.entry.asset_id ?? rec.entry.id ?? rec.url);

    const ctx = ensureAudioContext();
    if (ctx && typeof ctx.createBufferSource === "function") {
      if (ctx.state === "suspended" && typeof ctx.resume === "function") {
        try {
          const r = ctx.resume();
          if (r && typeof r.catch === "function") r.catch(() => {});
        } catch {
          // 忽略自动播放限制
        }
      }
      let buffer = audioBuffers.get(rec.url) || null;
      if (!buffer) {
        buffer = await decodeAudio(rec.url);
      }
      if (buffer) {
        try {
          return playDecodedBuffer(ctx, buffer, rec, keyLabel, opts);
        } catch {
          // 降级到 HTMLAudioElement
        }
      }
    }
    return playHtmlAudioFallback(rec, keyLabel, opts);
  }

  function setMuted(flag) {
    audioState.muted = Boolean(flag);
    return audioState.muted;
  }

  function isMuted() {
    return audioState.muted;
  }

  async function loadAll(cfg = {}) {
    if (cfg.artIndex || cfg.artUrl) await loadArtIndex(cfg.artIndex || cfg.artUrl);
    if (cfg.audioIndex || cfg.audioUrl) await loadAudioIndex(cfg.audioIndex || cfg.audioUrl);
    if (cfg.preloadAudio !== false && audioRecords.length) {
      await preloadAllAudio();
    }
    return getStats();
  }

  function getStats() {
    const loadedSvgCount = artRecords.filter((r) => r.isSvg && r.image && isImageDrawable(r.image)).length;
    return {
      art: {
        loaded: artState.loaded,
        failed: artState.failed,
        total: artState.total,
        loadedSvgCount,
      },
      audio: {
        registeredCount: audioState.registeredCount,
        loadedCount: audioState.loadedCount,
        decodedCount: audioState.decodedCount,
        playedCount: audioState.playedCount,
        lastPlayed: audioState.lastPlayed,
        unlocked: audioState.unlocked,
        muted: audioState.muted,
      },
    };
  }

  // 若初始化参数已直接提供索引，同步注册（图片预加载即刻启动）
  if (options.artIndex) {
    const entries = extractIndexEntries(options.artIndex, ["art", "sprites", "images"]);
    for (const entry of entries) registerArtEntry(entry);
  }
  if (options.audioIndex) {
    const entries = extractIndexEntries(options.audioIndex, ["audio", "sounds", "sfx", "bgm"]);
    for (const entry of entries) registerAudioEntry(entry);
  }

  return {
    artState,
    audioState,
    images: artState.images,
    resolveAssetPath: resolveGameAssetPath,
    unlockAudio,
    loadArtIndex,
    loadAudioIndex,
    loadAll,
    getImage,
    findArt,
    listArt,
    findAudio,
    listAudio,
    decodeAudio,
    preloadAllAudio,
    playSound,
    setMuted,
    isMuted,
    getStats,
  };
}

function normalizeSystemEntry(entry, idx, baseParams) {
  const isWrapper = isPlainObject(entry) && isPlainObject(entry.spec);
  const spec = isWrapper ? entry.spec : (isPlainObject(entry) ? entry : {});
  const id = String((isWrapper ? entry.id : null) ?? spec.req_id ?? spec.id ?? `sys-${idx}`);
  const mergedParams = {
    live_single_mode: true,
    ...(isPlainObject(baseParams) ? baseParams : {}),
    ...(isWrapper && isPlainObject(entry.params) ? entry.params : {}),
  };
  if (isWrapper && isPlainObject(entry.initial_state)) mergedParams.initial_state = entry.initial_state;
  if (isWrapper && isPlainObject(entry.frame_policy)) mergedParams.frame_policy = entry.frame_policy;
  if (isWrapper && Array.isArray(entry.tick_rules)) mergedParams.tick_rules = entry.tick_rules;
  const runtime = createRuntime(spec, mergedParams);

  const inputSet = new Set();
  const rawInputs = (isWrapper && Array.isArray(entry.inputs) ? entry.inputs : null)
    || (Array.isArray(spec.inputs) ? spec.inputs : []);
  for (const inp of rawInputs) {
    const normalized = canonInput(typeof inp === "string" ? inp : inp?.id);
    if (normalized) inputSet.add(normalized);
  }
  const transitions = Array.isArray(spec.transitions) ? spec.transitions : [];
  for (const rule of transitions) {
    if (isPlainObject(rule) && rule.on_input) {
      inputSet.add(canonInput(rule.on_input));
    }
  }
  const eventSet = new Set();
  if (Array.isArray(spec.events)) {
    for (const ev of spec.events) {
      const evId = String(typeof ev === "string" ? ev : ev?.id ?? "").trim();
      if (evId) eventSet.add(evId);
    }
  }
  for (const rule of transitions) {
    if (isPlainObject(rule) && rule.on_event) eventSet.add(String(rule.on_event));
  }
  return { id, spec, runtime, inputSet, eventSet };
}

function entryMatchesFeedback(entry, state, emittedSet) {
  if (!isPlainObject(entry)) return false;
  let hasCondition = false;

  const when = isPlainObject(entry.when) ? entry.when : null;
  if (when) {
    const sc = when.state_condition;
    if (isPlainObject(sc) && sc.state_id) {
      hasCondition = true;
      const actual = state[sc.state_id];
      const vals = Array.isArray(sc.values) ? sc.values : (sc.value !== undefined ? [sc.value] : []);
      if (!vals.includes(actual)) return false;
    }
    const et = when.event_trigger;
    if (isPlainObject(et) && et.event_id) {
      hasCondition = true;
      if (!emittedSet.has(String(et.event_id))) return false;
    }
  }

  const binds = isPlainObject(entry.binds) ? entry.binds : null;
  if (binds) {
    if (binds.state_id !== undefined && binds.value !== undefined) {
      hasCondition = true;
      if (state[binds.state_id] !== binds.value) return false;
    }
    const et = binds.event_trigger;
    if (isPlainObject(et) && et.event_id) {
      hasCondition = true;
      if (!emittedSet.has(String(et.event_id))) return false;
    }
    const sr = binds.state_range;
    if (isPlainObject(sr) && sr.state_id) {
      hasCondition = true;
      const val = Number(state[sr.state_id]);
      const lo = Number(sr.min);
      const hi = Number(sr.max);
      if (!Number.isFinite(val) || !Number.isFinite(lo) || !Number.isFinite(hi)) return false;
      if (val < lo || val > hi) return false;
    }
  }

  return hasCondition;
}

function resolveFeedbackFromGenerated(generated, state, emitted) {
  const result = { narrative: [], art: [], audio: [] };
  if (!isPlainObject(generated)) return result;
  const emittedSet = new Set((emitted || []).map(String));
  for (const kind of ["narrative", "art", "audio"]) {
    const source = generated[kind] ?? generated[`${kind}_index`];
    const entries = extractIndexEntries(source, [kind, "lines", "assets"]);
    for (const entry of entries) {
      if (entryMatchesFeedback(entry, state, emittedSet)) {
        result[kind].push(entry);
      }
    }
  }
  return result;
}

const ALLOWED_GAME_STATES = new Set(["ready", "playing", "paused", "won", "lost"]);
const GAME_STATE_ALIASES = new Map([
  ["victory", "won"],
  ["win", "won"],
  ["won", "won"],
  ["cleared", "won"],
  ["game_over", "lost"],
  ["defeat", "lost"],
  ["lose", "lost"],
  ["lost", "lost"],
  ["dead", "lost"],
  ["failed", "lost"],
  ["playing", "playing"],
  ["active", "playing"],
  ["running", "playing"],
  ["in_game", "playing"],
  ["paused", "paused"],
  ["pause", "paused"],
  ["ready", "ready"],
  ["title", "ready"],
  ["menu", "ready"],
  ["idle", "ready"],
]);

function normalizeGameStateToken(raw) {
  const token = String(raw ?? "").trim().toLowerCase();
  if (!token) return null;
  if (ALLOWED_GAME_STATES.has(token)) return token;
  return GAME_STATE_ALIASES.get(token) || null;
}

function deriveActiveGameState(state, customMapper = null) {
  if (typeof customMapper === "function") {
    const mapped = normalizeGameStateToken(customMapper(state));
    if (mapped) return mapped;
  }
  for (const key of ["se_state", "ST_GAME_STATE", "gameState"]) {
    const normalized = normalizeGameStateToken(state[key]);
    if (normalized) return normalized;
  }
  if (state.runEnded === true) return state.runWon === false ? "lost" : "won";
  if (state.runPaused === true || state.ST_PAUSED === true) return "paused";
  if (state.runActive === true || state.ST_RUN_ACTIVE === true) return "playing";
  for (const key of ["ST_PHASE", "ST_STATUS", "phase", "status"]) {
    const normalized = normalizeGameStateToken(state[key]);
    if (normalized) return normalized;
  }
  return "ready";
}

function positiveNumber(value) {
  const num = Number(value);
  return Number.isFinite(num) && num > 0 ? num : 0;
}

function parseManagedRect(rect) {
  if (Array.isArray(rect)) {
    return {
      x: Number(rect[0]) || 0,
      y: Number(rect[1]) || 0,
      w: Number(rect[2]) || 0,
      h: Number(rect[3]) || 0,
    };
  }
  if (isPlainObject(rect)) {
    return {
      x: Number(rect.x) || 0,
      y: Number(rect.y) || 0,
      w: Number(rect.w ?? rect.width) || 0,
      h: Number(rect.h ?? rect.height) || 0,
    };
  }
  return { x: 0, y: 0, w: 0, h: 0 };
}

function resolveManagedItem(item, options) {
  let record = null;
  let entry = null;
  let image = null;
  if (item && typeof item === "object" && item.image) {
    record = item;
    entry = isPlainObject(item.entry) ? item.entry : item;
    image = item.image;
  } else if (
    options &&
    options.mediaBank &&
    typeof options.mediaBank.findArt === "function"
  ) {
    record = options.mediaBank.findArt(item) || null;
    if (record) {
      entry = isPlainObject(record.entry) ? record.entry : record;
      image = record.image || null;
    }
  }
  if (!entry && isPlainObject(item)) entry = item;
  if (!entry) entry = {};
  if (!image && item && typeof item === "object" && item.image) image = item.image;
  return { record, entry, image };
}

function managedAssetLayer(entry, options) {
  const explicit = options.layer ?? entry.layer ?? "";
  if (explicit) return String(explicit);
  const role = String(options.role ?? entry.role ?? entry.kind ?? entry.category ?? "").toLowerCase();
  if (/background|backdrop|(?:^|[^a-z])bg(?:[^a-z]|$)/.test(role)) return "background";
  if (/hud|ui|badge|button|icon/.test(role)) return "hud";
  if (/modal|settlement|result|dialog/.test(role)) return "modal_settlement";
  if (/fx|vfx|effect|overlay|transient|flash|stamp|burst/.test(role)) return "motion_vfx";
  if (/underlay|grid|track|rail/.test(role)) return "playfield_underlay";
  return "core_entities";
}

function managedAssetLifecycle(entry, options, layer) {
  const explicit = options.lifecycle ?? entry.lifecycle ?? entry.life_cycle ?? "";
  if (explicit) return String(explicit);
  const role = String(options.role ?? entry.role ?? entry.kind ?? entry.category ?? "").toLowerCase();
  if (layer === "background" || /background|backdrop|(?:^|[^a-z])bg(?:[^a-z]|$)/.test(role)) {
    return "permanent";
  }
  if (/fx|vfx|effect|overlay|transient|flash|stamp|burst/.test(role)) return "event_transient";
  if (entry.binds || entry.when || entry.variant || entry.state) return "state_bound";
  return "permanent";
}

function resolveDrawnTelemetry(options) {
  if (options && options.telemetry && typeof options.telemetry === "object") {
    return options.telemetry;
  }
  const win = options && options.win !== undefined
    ? options.win
    : (typeof globalThis.window !== "undefined" ? globalThis.window : null);
  if (win && typeof win === "object") {
    if (!isPlainObject(win.__SE_RUNTIME_TELEMETRY__)) {
      win.__SE_RUNTIME_TELEMETRY__ = {};
    }
    return win.__SE_RUNTIME_TELEMETRY__;
  }
  return null;
}

function recordDrawnAsset(telemetry, payload) {
  if (!telemetry || typeof telemetry !== "object") return null;
  if (!Array.isArray(telemetry.drawnAssets)) telemetry.drawnAssets = [];
  const list = telemetry.drawnAssets;
  const key = `${payload.id}|${payload.file}|${payload.layer}`;
  const existingIdx = list.findIndex(
    (item) => item && `${item.id}|${item.file}|${item.layer}` === key,
  );
  if (existingIdx >= 0) {
    list[existingIdx] = payload;
  } else {
    list.push(payload);
    while (list.length > DRAWN_ASSETS_MAX_ENTRIES) list.shift();
  }
  return payload;
}

/**
 * 受管资产绘制：默认 contain 保持原始宽高比（防 96x96 拉成 960x540 畸变），
 * cover 仅用于显式 background 层；每次真实绘制写入
 * window.__SE_RUNTIME_TELEMETRY__.drawnAssets（有界去重）。
 */
export function drawManagedAsset(ctx, item, rect, options = {}) {
  if (!ctx || typeof ctx.drawImage !== "function") return null;
  const resolved = resolveManagedItem(item, options);
  const image = resolved.image;
  if (!image || !isImageDrawable(image)) return null;
  const entry = resolved.entry || {};
  const box = parseManagedRect(rect);
  const rw = Number(box.w);
  const rh = Number(box.h);
  if (!(rw > 0) || !(rh > 0)) return null;

  const layer = managedAssetLayer(entry, options);
  const lifecycle = managedAssetLifecycle(entry, options, layer);
  let nw = positiveNumber(image.naturalWidth);
  let nh = positiveNumber(image.naturalHeight);
  const entrySize = entry.size_px || entry.size;
  if (Array.isArray(entrySize) && entrySize.length === 2) {
    if (!nw) nw = positiveNumber(entrySize[0]);
    if (!nh) nh = positiveNumber(entrySize[1]);
  }
  if (nw && !nh) nh = nw;
  if (!nw && nh) nw = nh;
  if (!nw || !nh) {
    nw = rw;
    nh = rh;
  }

  let fit = String(options.fit ?? entry.fit ?? "contain").toLowerCase();
  if (fit !== "cover") fit = "contain";
  const role = String(options.role ?? entry.role ?? entry.kind ?? "").toLowerCase();
  if (fit === "cover" && layer !== "background" && options.allowCover !== true && !/background/.test(role)) {
    fit = "contain";
  }

  let dx = box.x;
  let dy = box.y;
  let dw = rw;
  let dh = rh;
  if (fit === "cover") {
    const rectRatio = rw / rh;
    const natRatio = nw / nh;
    let sx = 0;
    let sy = 0;
    let sw = nw;
    let sh = nh;
    if (natRatio > rectRatio) {
      sw = nh * rectRatio;
      sx = (nw - sw) / 2;
    } else {
      sh = nw / rectRatio;
      sy = (nh - sh) / 2;
    }
    ctx.drawImage(image, sx, sy, sw, sh, box.x, box.y, rw, rh);
  } else {
    const scale = Math.min(rw / nw, rh / nh);
    dw = nw * scale;
    dh = nh * scale;
    dx = box.x + (rw - dw) / 2;
    dy = box.y + (rh - dh) / 2;
    ctx.drawImage(image, dx, dy, dw, dh);
  }

  const naturalRatio = nw / nh;
  const drawnRatio = dh > 0 ? dw / dh : naturalRatio;
  const aspectDistortion = naturalRatio > 0 && drawnRatio > 0
    ? Math.round(Math.max(drawnRatio / naturalRatio, naturalRatio / drawnRatio) * 1000) / 1000
    : 1;
  const file = String(
    entry.file ?? entry.path ?? resolved.record?.url ?? entry.src ?? "",
  ).trim();
  const id = String(
    entry.asset_id ?? entry.id ?? entry.name ?? (file ? fileBasename(file) : ""),
  ).trim();
  const payload = {
    id,
    file,
    naturalW: Math.round(nw * 1000) / 1000,
    naturalH: Math.round(nh * 1000) / 1000,
    drawnW: Math.round(dw * 1000) / 1000,
    drawnH: Math.round(dh * 1000) / 1000,
    layer,
    lifecycle,
    aspectDistortion,
  };
  const telemetry = resolveDrawnTelemetry(options);
  recordDrawnAsset(telemetry, payload);
  return {
    ...payload,
    fit,
    rect: {
      x: fit === "cover" ? box.x : dx,
      y: fit === "cover" ? box.y : dy,
      w: dw,
      h: dh,
    },
  };
}

function firstDefinedValue(state, keys) {
  for (const k of keys) {
    if (state[k] !== undefined && state[k] !== null) return state[k];
  }
  return undefined;
}

function safeSetText(el, text) {
  if (!el) return;
  const val = String(text);
  if (el.textContent !== val) el.textContent = val;
}

function safeQuerySelector(doc, selector) {
  if (!doc || typeof doc.querySelector !== "function") return null;
  try {
    return doc.querySelector(selector);
  } catch {
    return null;
  }
}

function safeQuerySelectorAll(doc, selector) {
  if (!doc || typeof doc.querySelectorAll !== "function") return [];
  try {
    return Array.from(doc.querySelectorAll(selector) || []);
  } catch {
    return [];
  }
}

/**
 * 创建单一事实源可玩游戏宿主。
 */
export function createPlayableGameHost(options = {}) {
  const doc = options.doc !== undefined
    ? options.doc
    : (typeof globalThis.document !== "undefined" ? globalThis.document : null);
  const win = options.win !== undefined
    ? options.win
    : (typeof globalThis.window !== "undefined" ? globalThis.window : null);
  const canvas = options.canvas !== undefined
    ? options.canvas
    : safeQuerySelector(doc, "canvas");
  const mediaBank = options.mediaBank || null;
  const generated = isPlainObject(options.generated) ? options.generated : {};
  const inputMap = isPlainObject(options.inputMap) ? options.inputMap : {};
  const tickHooks = typeof options.tickHooks === "function" ? options.tickHooks : null;
  const renderHooks = typeof options.renderHooks === "function" ? options.renderHooks : null;
  const onStateChange = typeof options.onStateChange === "function" ? options.onStateChange : null;
  const onEvent = typeof options.onEvent === "function" ? options.onEvent : null;
  const customDeriveGameState = typeof options.deriveGameState === "function" ? options.deriveGameState : null;

  const systemEntries = (Array.isArray(options.systems) ? options.systems : [])
    .map((entry, idx) => normalizeSystemEntry(entry, idx, options.params));

  // 单一权威状态对象
  let state = {};
  for (const sys of systemEntries) {
    state = { ...state, ...sys.runtime.init() };
  }
  if (isPlainObject(options.initialState)) {
    state = { ...state, ...options.initialState };
  }
  if (state.nextSeq === undefined) state.nextSeq = 0;

  let animTime = 0;
  let hitFlash = 0;
  let shakeIntensity = 0;
  let lastToast = "";
  let lastFeedback = { narrative: [], art: [], audio: [] };
  const popups = [];
  let rafHandle = null;
  let running = false;
  let lastRafTimestamp = null;

  const telemetry = {
    frameCount: 0,
    inputCount: 0,
    stateUpdates: 0,
    loadedSvgCount: 0,
    renderedSvgCount: 0,
    audioRegisteredCount: 0,
    audioLoadedCount: 0,
    audioDecodedCount: 0,
    audioPlayedCount: 0,
    drawnAssets: [],
    activeGameState: deriveActiveGameState(state, customDeriveGameState),
  };

  function syncTelemetry() {
    if (mediaBank && typeof mediaBank.getStats === "function") {
      const stats = mediaBank.getStats();
      telemetry.loadedSvgCount = stats.art.loadedSvgCount;
      telemetry.audioRegisteredCount = Number(stats.audio.registeredCount || 0);
      telemetry.audioLoadedCount = Number(stats.audio.loadedCount || 0);
      telemetry.audioDecodedCount = stats.audio.decodedCount;
      telemetry.audioPlayedCount = stats.audio.playedCount;
    }
    telemetry.activeGameState = deriveActiveGameState(state, customDeriveGameState);
    if (win && typeof win === "object") {
      win.__SE_RUNTIME_TELEMETRY__ = { ...telemetry };
    }
    return telemetry;
  }

  function syncDom() {
    if (!doc) return;
    const gameState = deriveActiveGameState(state, customDeriveGameState);
    const stateEl = safeQuerySelector(doc, '[data-testid="game-state"]');
    if (stateEl) {
      if (typeof stateEl.setAttribute === "function") {
        stateEl.setAttribute("data-game-state", gameState);
      }
      if (stateEl.dataset && typeof stateEl.dataset === "object") {
        stateEl.dataset.gameState = gameState;
      }
      safeSetText(stateEl, gameState);
    }

    const phaseVal = firstDefinedValue(state, ["se_phase", "ST_PHASE", "phase"]);
    const phaseEl = safeQuerySelector(doc, '[data-testid="game-phase"]');
    if (phaseEl && phaseVal !== undefined) {
      if (typeof phaseEl.setAttribute === "function") {
        phaseEl.setAttribute("data-game-phase", String(phaseVal));
      }
      if (phaseEl.dataset && typeof phaseEl.dataset === "object") {
        phaseEl.dataset.gamePhase = String(phaseVal);
      }
      safeSetText(phaseEl, phaseVal);
    }

    const timeVal = firstDefinedValue(state, ["ST_RUN_TIME", "runTime", "timeLeft", "time"]);
    const timeEl = safeQuerySelector(doc, "#hud-time");
    if (timeEl && timeVal !== undefined) {
      const num = Number(timeVal);
      safeSetText(timeEl, Number.isFinite(num) ? (Number.isInteger(num) ? num : num.toFixed(1)) : timeVal);
    }

    const coinVal = firstDefinedValue(state, ["ST_COINS", "ST_COIN", "coins", "coin", "score"]);
    const coinEl = safeQuerySelector(doc, "#hud-coin");
    if (coinEl && coinVal !== undefined) safeSetText(coinEl, coinVal);

    const multVal = firstDefinedValue(state, ["ST_COMBO_MULT", "ST_COMBO", "comboMult", "combo"]);
    const multEl = safeQuerySelector(doc, "#hud-combo-mult");
    if (multEl && multVal !== undefined) safeSetText(multEl, multVal);

    for (const el of safeQuerySelectorAll(doc, "[data-state-id]")) {
      const stateId = typeof el.getAttribute === "function"
        ? el.getAttribute("data-state-id")
        : el.dataset?.stateId;
      if (stateId && state[stateId] !== undefined) {
        safeSetText(el, state[stateId]);
      }
    }
  }

  function addPopup(text, x, y, color = "#ffd166") {
    popups.push({
      text: String(text),
      x: Number.isFinite(Number(x)) ? Number(x) : 0.5,
      y: Number.isFinite(Number(y)) ? Number(y) : 0.42,
      color,
      life: 0.9,
      maxLife: 0.9,
    });
  }

  function handleFeedbackSideEffects(feedback) {
    lastFeedback = feedback;
    if (feedback.narrative.length) {
      const first = feedback.narrative[0];
      lastToast = String(first.text ?? first.line ?? first.summary ?? first.line_id ?? "");
    }
    if (mediaBank && feedback.audio.length) {
      const entry = feedback.audio[0];
      const combo = Number(firstDefinedValue(state, ["ST_COMBO", "combo"]) ?? 0);
      const playbackRate = Math.min(1.5, 1 + Math.max(0, combo) * 0.03);
      mediaBank.playSound(entry, { playbackRate });
    }
  }

  function notifyEvents(emitted) {
    if (!emitted.length) return;
    if (onEvent) {
      for (const ev of emitted) onEvent(ev, state);
    }
    const feedback = resolveFeedbackFromGenerated(generated, state, emitted);
    handleFeedbackSideEffects(feedback);
    return feedback;
  }

  function applyStateUpdate(nextState) {
    state = nextState;
    telemetry.stateUpdates += 1;
    if (onStateChange) onStateChange(state);
  }

  function dispatchInput(rawInput, extra = {}) {
    if (mediaBank && typeof mediaBank.unlockAudio === "function") {
      mediaBank.unlockAudio();
    }
    const mapped = inputMap[rawInput] !== undefined ? inputMap[rawInput] : rawInput;
    const canonical = canonInput(mapped);
    if (!canonical) {
      return { state, emitted: [], feedback: lastFeedback, seq: state.nextSeq };
    }

    const seq = (Number(state.nextSeq) || 0) + 1;
    let current = { ...state, nextSeq: seq };
    const emitted = [];
    const action = { ...(isPlainObject(extra) ? extra : {}), input: canonical, seq };

    for (const sys of systemEntries) {
      // 双向 canonicalize 后再过滤，避免 IN_HAMMER 与 IN_IN_HAMMER 失配
      if (sys.inputSet.size > 0 && !sys.inputSet.has(canonical)) continue;
      const out = sys.runtime.stepFrame(current, [action], 0);
      current = out.state;
      emitted.push(...out.emitted);
    }

    applyStateUpdate(current);
    telemetry.inputCount += 1;
    hitFlash = 1.0;
    shakeIntensity = Math.min(8, shakeIntensity + 3);

    const feedback = resolveFeedbackFromGenerated(generated, state, emitted);
    if (emitted.length && onEvent) {
      for (const ev of emitted) onEvent(ev, state);
    }
    handleFeedbackSideEffects(feedback);
    syncDom();
    syncTelemetry();
    if (canvas) render();
    return { state, emitted, feedback, seq };
  }

  function injectEvent(eventId, extra = {}) {
    const evName = String(eventId ?? "").trim();
    if (!evName) return { state, emitted: [], feedback: lastFeedback };
    let current = { ...state };
    const emitted = [];
    const action = { ...(isPlainObject(extra) ? extra : {}), inject_event: evName };
    for (const sys of systemEntries) {
      if (sys.eventSet.size > 0 && !sys.eventSet.has(evName)) continue;
      const out = sys.runtime.stepFrame(current, [action], 0);
      current = out.state;
      emitted.push(...out.emitted);
    }
    applyStateUpdate(current);
    const feedback = resolveFeedbackFromGenerated(generated, state, emitted.concat(evName));
    if (onEvent) onEvent(evName, state);
    handleFeedbackSideEffects(feedback);
    syncDom();
    syncTelemetry();
    if (canvas) render();
    return { state, emitted, feedback };
  }

  function tick(dtMs = 16.67) {
    const rawDt = Number(dtMs);
    const safeDtMs = Number.isFinite(rawDt) && rawDt > 0 ? rawDt : 0;
    const dtSec = safeDtMs / 1000;
    animTime += dtSec;
    hitFlash = Math.max(0, hitFlash - dtSec * 4.5);
    shakeIntensity = Math.max(0, shakeIntensity - dtSec * 18);

    for (let i = popups.length - 1; i >= 0; i -= 1) {
      const p = popups[i];
      p.life -= dtSec;
      p.y -= dtSec * 0.08;
      if (p.life <= 0) popups.splice(i, 1);
    }

    let current = { ...state };
    const emitted = [];
    let stateDirty = false;
    if (safeDtMs > 0) {
      for (const sys of systemEntries) {
        const out = sys.runtime.stepFrame(current, [], safeDtMs);
        current = out.state;
        if (out.emitted.length) {
          emitted.push(...out.emitted);
          stateDirty = true;
        }
      }
      if (tickHooks) {
        const hookEmitted = [];
        const emitHook = (ev) => {
          if (ev) hookEmitted.push(String(ev));
        };
        tickHooks(current, dtSec, emitHook);
        stateDirty = true;
        emitted.push(...hookEmitted);
      }
      if (stateDirty || systemEntries.length > 0) {
        applyStateUpdate(current);
      }
    }

    telemetry.frameCount += 1;
    if (emitted.length) {
      notifyEvents(emitted);
    }
    syncDom();
    if (canvas) render();
    syncTelemetry();
    return { state, emitted, dt_ms: safeDtMs };
  }

  function drawMediaSprite(ctx, record, x, y, w, h, drawOptions = {}) {
    if (record && record.image && isImageDrawable(record.image)) {
      const drawn = drawManagedAsset(ctx, record, { x, y, w, h }, {
        fit: drawOptions.fit || "contain",
        layer: drawOptions.layer,
        lifecycle: drawOptions.lifecycle,
        telemetry,
        win,
      });
      if (drawn) {
        telemetry.renderedSvgCount += 1;
        return true;
      }
    }
    return false;
  }

  function render() {
    if (!canvas || typeof canvas.getContext !== "function") return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const width = Number(canvas.width) || 960;
    const height = Number(canvas.height) || 540;

    // 6-8fps boiling-line 微抖动（<= 2px，纯确定性正弦相位）
    const boilStep = Math.floor(animTime * 7);
    const boilX = Math.sin(boilStep * 1.7) * 1.5;
    const boilY = Math.cos(boilStep * 2.3) * 1.2;
    const shakeX = shakeIntensity > 0.1 ? Math.sin(animTime * 60) * shakeIntensity : 0;
    const shakeY = shakeIntensity > 0.1 ? Math.cos(animTime * 53) * shakeIntensity * 0.6 : 0;

    if (typeof ctx.clearRect === "function") ctx.clearRect(0, 0, width, height);
    if (typeof ctx.save === "function") ctx.save();
    if (typeof ctx.translate === "function") ctx.translate(shakeX, shakeY);

    // 1. 背景层：优先绘制真实 SVG 背景资产，否则干净渐变兜底
    let drewBg = false;
    if (mediaBank && typeof ctx.drawImage === "function") {
      const bgRec = mediaBank.findArt({ role: "background" })
        || mediaBank.findArt({ category: "background" })
        || mediaBank.findArt({ tag: "background" });
      if (bgRec) {
        drewBg = drawMediaSprite(ctx, bgRec, 0, 0, width, height, {
          fit: "cover",
          layer: "background",
          lifecycle: "permanent",
        });
      }
    }
    if (!drewBg) {
      ctx.fillStyle = "#181d2a";
      ctx.fillRect(0, 0, width, height);
    }

    // 2. 前景角色/道具：绘制 active feedback art 或全部已加载 SVG 资产
    let drewForeground = false;
    if (mediaBank && typeof ctx.drawImage === "function") {
      const candidates = [];
      for (const artItem of lastFeedback.art || []) {
        const rec = mediaBank.findArt(artItem);
        if (rec) candidates.push(rec);
      }
      if (!candidates.length) {
        for (const rec of mediaBank.listArt()) {
          const role = String(rec.entry?.role ?? rec.entry?.category ?? "").toLowerCase();
          if (role !== "background") candidates.push(rec);
        }
      }
      const count = Math.min(candidates.length, 4);
      for (let i = 0; i < count; i += 1) {
        const rec = candidates[i];
        const slotW = Math.min(220, width * 0.24);
        const slotH = slotW;
        const gap = count > 1 ? Math.min(40, width * 0.04) : 0;
        const totalW = count * slotW + (count - 1) * gap;
        const px = (width - totalW) * 0.5 + i * (slotW + gap) + boilX;
        const py = height * 0.5 - slotH * 0.52 + boilY;
        if (drawMediaSprite(ctx, rec, px, py, slotW, slotH)) {
          drewForeground = true;
        }
      }
    }
    // 仅在资产尚未解码完成时绘制简洁矢量轮廓兜底
    if (!drewForeground && !drewBg) {
      ctx.fillStyle = hitFlash > 0.2 ? "#ffd166" : "#4cc9f0";
      ctx.fillRect(width * 0.42 + boilX, height * 0.36 + boilY, width * 0.16, height * 0.28);
    }

    // 3. 命中闪白
    if (hitFlash > 0.05) {
      ctx.fillStyle = `rgba(255, 240, 200, ${(hitFlash * 0.16).toFixed(3)})`;
      ctx.fillRect(0, 0, width, height);
    }

    // 4. 节拍轨道游标（若状态含 beatPhase / ST_BEAT_PHASE）
    const beatPhase = firstDefinedValue(state, ["ST_BEAT_PHASE", "beatPhase"]);
    if (beatPhase !== undefined && Number.isFinite(Number(beatPhase))) {
      const railW = width * 0.6;
      const railX = (width - railW) * 0.5;
      const railY = height - 42;
      ctx.fillStyle = "rgba(255,255,255,0.2)";
      ctx.fillRect(railX, railY, railW, 8);
      const frac = ((Number(beatPhase) % 1) + 1) % 1;
      ctx.fillStyle = "#ffd166";
      ctx.fillRect(railX + frac * railW - 6, railY - 6, 12, 20);
    }

    // 5. 飘字 popup
    if (typeof ctx.fillText === "function") {
      ctx.font = "bold 20px sans-serif";
      for (const p of popups) {
        ctx.fillStyle = p.color;
        ctx.fillText(p.text, p.x * width, p.y * height);
      }
      if (lastToast) {
        ctx.fillStyle = "rgba(15, 19, 30, 0.72)";
        ctx.fillRect(24, height - 92, width - 48, 38);
        ctx.fillStyle = "#f4f6fb";
        ctx.font = "15px sans-serif";
        ctx.fillText(lastToast.slice(0, 64), 38, height - 68);
      }
    }

    if (renderHooks) {
      renderHooks({
        ctx,
        state,
        canvas,
        width,
        height,
        mediaBank,
        telemetry,
        feedback: lastFeedback,
      });
    }
    if (typeof ctx.restore === "function") ctx.restore();
    syncTelemetry();
  }

  function start() {
    if (running) return;
    running = true;
    lastRafTimestamp = null;
    if (!win || typeof win.requestAnimationFrame !== "function") return;
    const loop = (timestamp) => {
      if (!running) return;
      let dtMs = 16.67;
      if (typeof timestamp === "number" && Number.isFinite(timestamp)) {
        if (lastRafTimestamp !== null) {
          dtMs = Math.max(0, Math.min(50, timestamp - lastRafTimestamp));
        }
        lastRafTimestamp = timestamp;
      }
      tick(dtMs);
      rafHandle = win.requestAnimationFrame(loop);
    };
    rafHandle = win.requestAnimationFrame(loop);
  }

  function stop() {
    running = false;
    if (rafHandle !== null && win && typeof win.cancelAnimationFrame === "function") {
      win.cancelAnimationFrame(rafHandle);
    }
    rafHandle = null;
  }

  // 初始化同步一次 DOM 与遥测
  syncDom();
  syncTelemetry();

  return {
    getState: () => state,
    getTelemetry: () => ({ ...syncTelemetry() }),
    getFeedback: () => lastFeedback,
    mediaBank,
    systems: systemEntries,
    dispatchInput,
    injectEvent,
    tick,
    render,
    addPopup,
    start,
    stop,
  };
}

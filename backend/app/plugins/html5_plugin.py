from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import websockets

from app.models.engine import (
    BuildVerifyCheck,
    BuildVerifyResult,
    EngineManifest,
    EnvDetectionResult,
    PreviewInfo,
)
from app.plugins.base import GameEnginePlugin
from app.plugins.svg_asset import SvgAssetProvider, WavSynthAssetProvider

_IGNORED_DIRS = frozenset({"node_modules", ".godot", "__pycache__", ".git"})
_BROWSER_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_MANAGED_PATHS = [
    "index.html",
    "styles.css",
    "asset_manifest.json",
    "runtime/asset_loader.js",
    "runtime/engine_loop.js",
]

_INDEX_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title}</title>
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <div id="app">
    <header id="hud-bar">
      <div class="hud-title">{title}</div>
      <div class="hud-stats">
        <span>得分 <strong id="hud-score">0</strong></span>
        <span>状态 <strong id="hud-status">准备就绪</strong></span>
        <span>帧数 <strong id="hud-frames">0</strong></span>
      </div>
    </header>
    <main class="stage">
      <canvas id="game-canvas" width="{width}" height="{height}"></canvas>
    </main>
    <footer id="hud-hint">使用方向键 / WASD 或鼠标点击画布交互</footer>
  </div>
  <script src="runtime/asset_loader.js"></script>
  <script src="runtime/engine_loop.js"></script>
</body>
</html>
"""

_STYLES_CSS_TEMPLATE = """* {
  box-sizing: border-box;
  margin: 0;
  padding: 0;
}

body {
  background: radial-gradient(circle at top, #1f242c 0%, #111419 100%);
  color: #f3ead8;
  font-family: "Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC", system-ui, sans-serif;
  min-height: 100vh;
  padding: 12px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
}

#app {
  width: min(100%, 980px);
  display: flex;
  flex-direction: column;
  gap: 10px;
}

#hud-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(28, 32, 40, 0.92);
  border: 1px solid rgba(208, 178, 120, 0.35);
}

.hud-title {
  font-size: 16px;
  font-weight: 700;
  color: #e4c98e;
}

.hud-stats {
  display: flex;
  gap: 16px;
  font-size: 13px;
  color: #d6cfc0;
}

.stage {
  border-radius: 12px;
  overflow: hidden;
  border: 1px solid rgba(208, 178, 120, 0.25);
  background: #141820;
}

#game-canvas {
  display: block;
  width: 100%;
  height: auto;
}

#hud-hint {
  font-size: 12px;
  color: #a9a292;
  text-align: center;
}
"""

_ASSET_LOADER_JS = """(function () {
  "use strict";

  const state = {
    manifest: { version: "1.0", assets: {} },
    images: new Map(),
    audioUrls: new Map(),
    jsonData: new Map(),
    loaded: false,
  };
  const imageUsage = {
    requested: [],
    loaded: [],
    failed: [],
  };

  function rememberImage(bucket, assetId) {
    try {
      if (bucket.indexOf(assetId) === -1) bucket.push(assetId);
    } catch (e) {}
  }

  function syncImageUsage() {
    try {
      const t = window.__GAMECRAFT_TEST__;
      if (!t) return;
      t.asset_images_loaded = imageUsage.loaded.slice();
      t.asset_images_failed = imageUsage.failed.slice();
    } catch (e) {}
  }

  function getEntry(assetId) {
    const assets = (state.manifest && state.manifest.assets) || {};
    return assets[assetId] || null;
  }

  function resolvePath(assetId) {
    const entry = getEntry(assetId);
    if (!entry) return null;
    if (typeof entry === "string") return entry;
    return entry.path || entry.file || null;
  }

  async function loadManifest(url) {
    const res = await fetch(url || "asset_manifest.json", { cache: "no-store" });
    if (!res.ok) {
      throw new Error("asset_manifest.json 加载失败: HTTP " + res.status);
    }
    state.manifest = await res.json();
    state.loaded = true;
    return state.manifest;
  }

  async function getImage(assetId) {
    if (state.images.has(assetId)) return state.images.get(assetId);
    const relPath = resolvePath(assetId);
    if (!relPath) throw new Error("未注册的图片 asset_id: " + assetId);
    rememberImage(imageUsage.requested, assetId);
    const img = new Image();
    img.src = relPath;
    await new Promise((resolve, reject) => {
      img.onload = () => {
        img.__gamecraftAssetId = assetId;
        rememberImage(imageUsage.loaded, assetId);
        syncImageUsage();
        resolve();
      };
      img.onerror = () => {
        rememberImage(imageUsage.failed, assetId);
        syncImageUsage();
        reject(new Error("图片加载失败: " + relPath));
      };
    });
    state.images.set(assetId, img);
    return img;
  }

  function playSound(assetId, volume) {
    const relPath = resolvePath(assetId);
    if (!relPath) return null;
    const audio = new Audio(relPath);
    if (typeof volume === "number") audio.volume = Math.max(0, Math.min(1, volume));
    audio.play().catch(() => {});
    return audio;
  }

  async function getJson(assetId) {
    if (state.jsonData.has(assetId)) return state.jsonData.get(assetId);
    const relPath = resolvePath(assetId);
    if (!relPath) throw new Error("未注册的数据 asset_id: " + assetId);
    const res = await fetch(relPath, { cache: "no-store" });
    if (!res.ok) throw new Error("数据加载失败: " + relPath);
    const data = await res.json();
    state.jsonData.set(assetId, data);
    return data;
  }

  function listIds() {
    const assets = (state.manifest && state.manifest.assets) || {};
    return Object.keys(assets);
  }

  function getImageUsage() {
    return {
      requested: imageUsage.requested.slice(),
      loaded: imageUsage.loaded.slice(),
      failed: imageUsage.failed.slice(),
    };
  }

  window.AssetLoader = {
    loadManifest,
    getEntry,
    resolvePath,
    getImage,
    playSound,
    getJson,
    listIds,
    getImageUsage,
  };
})();
"""

_ENGINE_LOOP_JS = """(function () {
  "use strict";

  const keys = new Set();
  const pointer = { x: 0, y: 0, down: false, clicks: 0 };
  const telemetry = (window.__GAMECRAFT_TEST__ = window.__GAMECRAFT_TEST__ || {
    frames: 0,
    last_dt: 0,
    total_dt: 0,
    input_events: 0,
    score: 0,
    state: "running",
    player_x: 0,
    player_y: 0,
  });
  if (!telemetry.runtime_mode) telemetry.runtime_mode = "booting";
  if (typeof telemetry.module_count !== "number") telemetry.module_count = 0;
  if (!Array.isArray(telemetry.module_ids)) telemetry.module_ids = [];
  if (typeof telemetry.module_updates !== "number") telemetry.module_updates = 0;
  if (typeof telemetry.module_renders !== "number") telemetry.module_renders = 0;
  if (typeof telemetry.input_bridge_events !== "number") telemetry.input_bridge_events = 0;
  if (typeof telemetry.input_bridge_effects !== "number") telemetry.input_bridge_effects = 0;
  if (!telemetry.bridged_actions || typeof telemetry.bridged_actions !== "object" || Array.isArray(telemetry.bridged_actions)) {
    telemetry.bridged_actions = {};
  }
  if (!Array.isArray(telemetry.input_bridge_errors)) telemetry.input_bridge_errors = [];
  if (!Array.isArray(telemetry.input_bindings)) telemetry.input_bindings = [];
  if (typeof telemetry.input_binding_count !== "number") telemetry.input_binding_count = 0;
  if (typeof telemetry.copy_lookups !== "number") telemetry.copy_lookups = 0;
  if (typeof telemetry.copy_missing_lookups !== "number") telemetry.copy_missing_lookups = 0;
  if (!Array.isArray(telemetry.copy_missing_keys)) telemetry.copy_missing_keys = [];
  if (!Array.isArray(telemetry.copy_conflicts)) telemetry.copy_conflicts = [];
  if (typeof telemetry.copy_ready !== "boolean") telemetry.copy_ready = false;
  if (typeof telemetry.copy_keys_loaded !== "number") telemetry.copy_keys_loaded = 0;
  if (typeof telemetry.copy_assets_expected !== "number") telemetry.copy_assets_expected = 0;
  if (typeof telemetry.copy_assets_loaded !== "number") telemetry.copy_assets_loaded = 0;
  if (!Array.isArray(telemetry.copy_errors)) telemetry.copy_errors = [];
  if (!Array.isArray(telemetry.rendered_texts)) telemetry.rendered_texts = [];
  if (!Array.isArray(telemetry.asset_images_loaded)) telemetry.asset_images_loaded = [];
  if (!Array.isArray(telemetry.asset_images_failed)) telemetry.asset_images_failed = [];
  if (!Array.isArray(telemetry.asset_images_drawn)) telemetry.asset_images_drawn = [];
  if (typeof telemetry.asset_image_draw_calls !== "number") telemetry.asset_image_draw_calls = 0;

  // Capture the text actually painted to canvas so the hard gate can verify
  // that internal copy keys never reach the player-visible interface.
  if (
    typeof CanvasRenderingContext2D !== "undefined" &&
    CanvasRenderingContext2D.prototype &&
    !CanvasRenderingContext2D.prototype.__gamecraftTextProbe
  ) {
    ["fillText", "strokeText"].forEach(function (method) {
      const original = CanvasRenderingContext2D.prototype[method];
      if (typeof original !== "function") return;
      CanvasRenderingContext2D.prototype[method] = function () {
        try {
          const text = arguments.length ? String(arguments[0]) : "";
          const bucket = window.__GAMECRAFT_TEST__ && window.__GAMECRAFT_TEST__.rendered_texts;
          if (text.trim() && Array.isArray(bucket) && bucket.indexOf(text) === -1 && bucket.length < 1000) {
            bucket.push(text);
          }
        } catch (e) { /* telemetry must never break rendering */ }
        return original.apply(this, arguments);
      };
    });
    try {
      Object.defineProperty(CanvasRenderingContext2D.prototype, "__gamecraftTextProbe", {
        value: true,
        enumerable: false,
      });
    } catch (e) {}
  }

  // Record only images that came from the registered AssetLoader and were
  // actually painted onto the game's primary canvas. This is runtime proof
  // that gallery assets are connected to the playable rendering pipeline.
  if (
    typeof CanvasRenderingContext2D !== "undefined" &&
    CanvasRenderingContext2D.prototype &&
    !CanvasRenderingContext2D.prototype.__gamecraftImageProbe
  ) {
    const originalDrawImage = CanvasRenderingContext2D.prototype.drawImage;
    if (typeof originalDrawImage === "function") {
      CanvasRenderingContext2D.prototype.drawImage = function () {
        try {
          const image = arguments.length ? arguments[0] : null;
          const assetId = image && image.__gamecraftAssetId;
          const gameCanvas = document.getElementById("game-canvas") || document.querySelector("canvas");
          const t = window.__GAMECRAFT_TEST__;
          if (assetId && t && gameCanvas && this.canvas === gameCanvas) {
            if (!Array.isArray(t.asset_images_drawn)) t.asset_images_drawn = [];
            if (t.asset_images_drawn.indexOf(assetId) === -1 && t.asset_images_drawn.length < 500) {
              t.asset_images_drawn.push(assetId);
            }
            t.asset_image_draw_calls = (Number(t.asset_image_draw_calls) || 0) + 1;
          }
        } catch (e) { /* telemetry must never break rendering */ }
        return originalDrawImage.apply(this, arguments);
      };
      try {
        Object.defineProperty(CanvasRenderingContext2D.prototype, "__gamecraftImageProbe", {
          value: true,
          enumerable: false,
        });
      } catch (e) {}
    }
  }

  // Thin runtime module contract: generated game modules register themselves
  // here; the runtime boots them, owns the RAF loop and forwards input.
  const gameModules = (window.GAMECRAFT_MODULES = window.GAMECRAFT_MODULES || []);
  let gameContext = null;
  window.GAMECRAFT_REGISTER_MODULE = function (mod) {
    if (!mod || typeof mod !== "object") return false;
    if (gameModules.indexOf(mod) !== -1) return true;
    gameModules.push(mod);
    telemetry.module_count = gameModules.length;
    telemetry.module_ids = gameModules.map(function (m, i) {
      return String((m && (m.module_id || m.id || m.name)) || ("module_" + (i + 1)));
    });
    return true;
  };

  function hasOwn(obj, key) {
    return !!obj && Object.prototype.hasOwnProperty.call(obj, key);
  }

  function safeModuleId(mod) {
    if (!mod) return "global";
    return String(mod.module_id || mod.id || mod.name || "module");
  }

  // ---------------------------------------------------------------------
  // Copy context: assemble every manifest narrative asset before modules boot.
  // A module resolves its own namespace first (matched by path directory or
  // module_id prefix, or an optional copyNamespace), then the merged fallback.
  // ---------------------------------------------------------------------
  const copyContext = {
    ready: false,
    expected_assets: 0,
    loaded_assets: [],
    namespaces: {},
    narrativeByNamespace: {},
    global: {},
    conflicts: [],
    errors: [],
  };
  let activeModule = null;
  const moduleContexts = new WeakMap();

  function deriveCopyNamespace(assetId, entry, relPath, data) {
    const explicit = String(
      (data && (data.copy_namespace || data.namespace || data.module_id || data.slice_id)) ||
      (entry && (entry.copy_namespace || entry.namespace || entry.module_id)) || ""
    ).trim();
    if (explicit) return explicit;
    const clean = String(relPath || "").replace(/\\\\/g, "/").replace(/^\\.\\//, "").split(/[?#]/)[0];
    const match = clean.match(/(?:^|\\/)assets\\/data\\/([^/]+)\\//);
    if (match) return match[1];
    const id = String(assetId || "").replace(/^copy_/, "").replace(/_narrative$/, "");
    return id || "default";
  }

  function mergeInteractionCopy(target, source, scope) {
    if (!source || typeof source !== "object" || Array.isArray(source)) return;
    Object.keys(source).forEach(function (key) {
      const value = source[key];
      if (typeof value !== "string" || !value.length) return;
      if (!hasOwn(target, key)) {
        target[key] = value;
      } else if (target[key] !== value && copyContext.conflicts.length < 200) {
        copyContext.conflicts.push({ namespace: scope, key: key });
      }
    });
  }

  async function assembleCopyContext() {
    copyContext.ready = false;
    copyContext.expected_assets = 0;
    copyContext.loaded_assets = [];
    copyContext.namespaces = {};
    copyContext.narrativeByNamespace = {};
    copyContext.global = {};
    copyContext.conflicts = [];
    copyContext.errors = [];
    const loader = window.AssetLoader || null;
    if (
      !loader ||
      typeof loader.loadManifest !== "function" ||
      typeof loader.getJson !== "function" ||
      typeof loader.listIds !== "function"
    ) {
      copyContext.errors.push("资源加载器不可用，无法装配叙事文案上下文。");
    } else {
      try {
        await loader.loadManifest();
      } catch (e) {
        copyContext.errors.push("asset_manifest.json 加载失败：" + String(e && e.message || e));
      }
      if (!copyContext.errors.length) {
        const candidates = [];
        loader.listIds().forEach(function (assetId) {
          let entry = typeof loader.getEntry === "function" ? loader.getEntry(assetId) : null;
          if (typeof entry === "string") entry = { path: entry };
          entry = entry && typeof entry === "object" ? entry : {};
          const kind = String(entry.kind || "").toLowerCase();
          const rel = String(entry.path || entry.file || "").replace(/\\\\/g, "/");
          const looksNarrative =
            kind === "narrative" ||
            kind === "copy" ||
            /^copy_/i.test(String(assetId || "")) ||
            (kind === "json" && /(^|\\/)assets\\/data\\//i.test(rel));
          if (looksNarrative) candidates.push({ assetId: assetId, entry: entry, rel: rel });
        });
        copyContext.expected_assets = candidates.length;
        for (const candidate of candidates) {
          try {
            const data = await loader.getJson(candidate.assetId);
            if (!data || typeof data !== "object" || Array.isArray(data)) {
              copyContext.errors.push("叙事资产不是有效对象：" + candidate.assetId);
              continue;
            }
            copyContext.loaded_assets.push(candidate.assetId);
            if (!data.interaction_copy || typeof data.interaction_copy !== "object" || Array.isArray(data.interaction_copy)) {
              copyContext.errors.push("叙事资产缺少 interaction_copy 对象：" + candidate.assetId);
              continue;
            }
            const namespace = deriveCopyNamespace(candidate.assetId, candidate.entry, candidate.rel, data);
            if (!hasOwn(copyContext.namespaces, namespace)) copyContext.namespaces[namespace] = {};
            if (!hasOwn(copyContext.narrativeByNamespace, namespace)) {
              copyContext.narrativeByNamespace[namespace] = Object.assign({}, data);
            }
            mergeInteractionCopy(copyContext.namespaces[namespace], data.interaction_copy, namespace);
          } catch (e) {
            copyContext.errors.push("读取叙事资产失败：" + candidate.assetId + "：" + String(e && e.message || e));
          }
        }
        Object.keys(copyContext.namespaces).forEach(function (namespace) {
          mergeInteractionCopy(copyContext.global, copyContext.namespaces[namespace], "global(" + namespace + ")");
        });
      }
    }
    copyContext.ready = true;
    telemetry.copy_ready = true;
    telemetry.copy_assets_expected = copyContext.expected_assets;
    telemetry.copy_assets_loaded = copyContext.loaded_assets.length;
    telemetry.copy_keys_loaded = Object.keys(copyContext.global).length;
    telemetry.copy_conflicts = copyContext.conflicts.slice(0, 200);
    telemetry.copy_errors = copyContext.errors.slice(0, 50);
    return copyContext;
  }

  function copyNamespaceForModule(mod) {
    if (!mod) return "";
    const explicit = String(mod.copyNamespace || mod.narrativeNamespace || mod.copy_namespace || "").trim();
    if (explicit && hasOwn(copyContext.namespaces, explicit)) return explicit;
    const namespaces = Object.keys(copyContext.namespaces).sort(function (a, b) {
      return b.length - a.length;
    });
    const moduleId = String(mod.module_id || mod.id || mod.name || "").toLowerCase();
    if (!moduleId) return "";
    for (const namespace of namespaces) {
      const ns = namespace.toLowerCase();
      if (moduleId === ns || moduleId.indexOf(ns + "_") === 0 || ns.indexOf(moduleId + "_") === 0) {
        return namespace;
      }
    }
    return "";
  }

  function copyMapForModule(mod) {
    const namespace = copyNamespaceForModule(mod);
    return namespace && hasOwn(copyContext.namespaces, namespace)
      ? copyContext.namespaces[namespace]
      : copyContext.global;
  }

  function formatCopy(template, params) {
    if (!params || typeof params !== "object") return template;
    return String(template).replace(/\\{([A-Za-z0-9_.-]+)\\}/g, function (match, name) {
      return hasOwn(params, name) ? String(params[name]) : match;
    });
  }

  function resolveInteractionCopyFor(mod, key, params) {
    const textKey = key === undefined || key === null ? "" : String(key);
    const namespace = copyNamespaceForModule(mod);
    const namespaced = namespace ? copyContext.namespaces[namespace] : null;
    let text = null;
    if (namespaced && hasOwn(namespaced, textKey)) text = namespaced[textKey];
    else if (hasOwn(copyContext.global, textKey)) text = copyContext.global[textKey];
    if (typeof text === "string" && text.length) {
      telemetry.copy_lookups += 1;
      return formatCopy(text, params);
    }
    telemetry.copy_missing_lookups += 1;
    const label = (mod ? safeModuleId(mod) + ":" : "") + textKey;
    if (telemetry.copy_missing_keys.indexOf(label) === -1) telemetry.copy_missing_keys.push(label);
    return textKey;
  }

  window.readInteractionCopy = function (key, params) {
    return resolveInteractionCopyFor(activeModule, key, params);
  };
  window.read_interaction_copy = window.readInteractionCopy;

  function withModuleContext(mod, fn) {
    const previous = activeModule;
    activeModule = mod;
    try {
      const result = fn();
      if (result && typeof result.then === "function") {
        return result.then(
          function (value) {
            activeModule = previous;
            return value;
          },
          function (error) {
            activeModule = previous;
            throw error;
          }
        );
      }
      activeModule = previous;
      return result;
    } catch (error) {
      activeModule = previous;
      throw error;
    }
  }

  function createSharedView(baseShared, mod) {
    if (typeof Proxy === "undefined") return baseShared;
    const namespace = copyNamespaceForModule(mod);
    const copy = copyMapForModule(mod);
    const baseNarrative =
      (namespace && hasOwn(copyContext.narrativeByNamespace, namespace)
        ? copyContext.narrativeByNamespace[namespace]
        : {}) || {};
    const narrative = Object.assign({}, baseNarrative, { interaction_copy: copy });
    return new Proxy(baseShared, {
      get: function (target, prop) {
        if (prop === "interaction_copy") {
          return hasOwn(target, prop) ? Reflect.get(target, prop, target) : copy;
        }
        if (prop === "narrative") {
          const current = Reflect.get(target, prop, target);
          if (current && typeof current === "object") {
            const merged = Object.assign({}, current);
            if (!merged.interaction_copy || typeof merged.interaction_copy !== "object") {
              merged.interaction_copy = copy;
            }
            return merged;
          }
          return narrative;
        }
        return Reflect.get(target, prop, target);
      },
      set: function (target, prop, value) {
        target[prop] = value;
        return true;
      },
      has: function (target, prop) {
        return prop === "interaction_copy" || prop === "narrative" || Reflect.has(target, prop);
      },
      ownKeys: function (target) {
        const keys = Reflect.ownKeys(target);
        ["narrative", "interaction_copy"].forEach(function (key) {
          if (keys.indexOf(key) === -1) keys.push(key);
        });
        return keys;
      },
      getOwnPropertyDescriptor: function (target, prop) {
        if ((prop === "interaction_copy" || prop === "narrative") && !hasOwn(target, prop)) {
          return {
            enumerable: true,
            configurable: true,
            writable: true,
            value: prop === "interaction_copy" ? copy : narrative,
          };
        }
        return Reflect.getOwnPropertyDescriptor(target, prop);
      },
    });
  }

  function getModuleContext(mod) {
    if (!gameContext) return gameContext;
    if (moduleContexts.has(mod)) return moduleContexts.get(mod);
    const view = Object.create(gameContext);
    view.shared = createSharedView(gameContext.shared, mod);
    view.readInteractionCopy = function (key, params) {
      return resolveInteractionCopyFor(mod, key, params);
    };
    view.read_interaction_copy = view.readInteractionCopy;
    moduleContexts.set(mod, view);
    return view;
  }

  // ---------------------------------------------------------------------
  // Input bridge: modules declare physical bindings; the runtime converts
  // real keyboard/pointer events into the SAME semantic actions consumed by
  // gameplay handleInput (and by frozen runtime acceptance scenarios).
  // ---------------------------------------------------------------------
  const inputBindings = [];
  let inputBindingErrors = [];

  function bindingDevice(value) {
    const raw = String(value || "").toLowerCase();
    if (raw === "keyboard" || raw === "key" || raw === "keys") return "keyboard";
    if (raw === "pointer" || raw === "mouse") return "pointer";
    return "";
  }

  function recordBindingError(message) {
    if (inputBindingErrors.length < 50) inputBindingErrors.push(String(message));
  }

  function keyDefaults(name) {
    if (/^Key[A-Z]$/.test(name)) return { code: name, key: name.slice(3).toLowerCase() };
    if (/^Digit[0-9]$/.test(name)) return { code: name, key: name.slice(5) };
    const special = {
      Space: " ",
      Enter: "Enter",
      Escape: "Escape",
      Tab: "Tab",
      Backspace: "Backspace",
      ArrowLeft: "ArrowLeft",
      ArrowRight: "ArrowRight",
      ArrowUp: "ArrowUp",
      ArrowDown: "ArrowDown",
    };
    if (hasOwn(special, name)) return { code: name, key: special[name] };
    if (name.length === 1) {
      const upper = name.toUpperCase();
      return { code: /[A-Z]/.test(upper) ? "Key" + upper : "Digit" + upper, key: name };
    }
    return { code: name, key: null };
  }

  function addBinding(mod, spec, defaultDevice, defaultEvent, defaultCode, defaultKey) {
    if (spec === undefined || spec === null) return;
    if (Array.isArray(spec)) {
      spec.forEach(function (item) {
        addBinding(mod, item, defaultDevice, defaultEvent, defaultCode, defaultKey);
      });
      return;
    }
    if (typeof spec === "string") spec = { action: spec };
    if (typeof spec !== "object") {
      recordBindingError(safeModuleId(mod) + ": 输入绑定必须是动作名或描述对象。");
      return;
    }
    const device = bindingDevice(spec.device || spec.kind || spec.type || defaultDevice);
    if (!device) {
      recordBindingError(safeModuleId(mod) + ": 输入绑定缺少 keyboard/pointer 设备类型。");
      return;
    }
    const action = typeof (spec.action || spec.handler) === "string" ? String(spec.action || spec.handler).trim() : "";
    if (!action) {
      recordBindingError(safeModuleId(mod) + ": 输入绑定缺少语义动作 action。");
      return;
    }
    const eventName = String(
      spec.event || spec.on || defaultEvent || (device === "keyboard" ? "keydown" : "pointerdown")
    ).toLowerCase();
    if (device === "keyboard" && eventName !== "keydown" && eventName !== "keyup") {
      recordBindingError(safeModuleId(mod) + ": keyboard 仅支持 keydown/keyup，收到 " + eventName);
      return;
    }
    if (
      device === "pointer" &&
      ["pointerdown", "pointermove", "pointerup", "click", "dblclick", "wheel"].indexOf(eventName) === -1
    ) {
      recordBindingError(safeModuleId(mod) + ": 不支持的 pointer 事件 " + eventName);
      return;
    }
    let codes = [];
    let keys = [];
    if (device === "keyboard") {
      if (Array.isArray(spec.codes)) codes = spec.codes.slice();
      if (spec.code !== undefined && spec.code !== null) codes.push(spec.code);
      if (defaultCode !== undefined && defaultCode !== null) codes.push(defaultCode);
      if (Array.isArray(spec.keys)) keys = spec.keys.slice();
      if (spec.key !== undefined && spec.key !== null) keys.push(spec.key);
      if (defaultKey !== undefined && defaultKey !== null) keys.push(defaultKey);
      codes = codes.filter(function (item, index) { return item !== null && item !== undefined && codes.indexOf(item) === index; });
      keys = keys.filter(function (item, index) { return item !== null && item !== undefined && keys.indexOf(item) === index; });
      if (!codes.length && !keys.length) {
        recordBindingError(safeModuleId(mod) + ": keyboard 绑定 " + action + " 缺少 code/key。");
        return;
      }
    }
    const payload =
      spec.payload && typeof spec.payload === "object" && !Array.isArray(spec.payload)
        ? Object.assign({}, spec.payload)
        : {};
    const base = {
      mod: mod,
      device: device,
      event: eventName,
      action: action,
      repeat: spec.repeat !== false,
      payload: payload,
    };
    if (typeof spec.button === "number") base.button = spec.button;
    if (device === "keyboard") {
      // `code` is the canonical physical key selector. Key-only aliases are
      // accepted for convenience when a module author writes { key: "a" }.
      if (codes.length) {
        codes.forEach(function (code) {
          inputBindings.push(Object.assign({}, base, { code: String(code), key: null }));
        });
      } else {
        keys.forEach(function (key) {
          inputBindings.push(Object.assign({}, base, { code: null, key: String(key) }));
        });
      }
    } else {
      inputBindings.push(base);
    }
  }

  function addBindingGroup(mod, group, device) {
    if (group === undefined || group === null) return;
    if (Array.isArray(group)) {
      group.forEach(function (item) { addBinding(mod, item, device, null, null, null); });
      return;
    }
    if (typeof group !== "object") {
      recordBindingError(safeModuleId(mod) + ": inputBindings." + device + " 必须是数组或映射对象。");
      return;
    }
    Object.keys(group).forEach(function (name) {
      if (device === "keyboard") {
        const defaults = keyDefaults(name);
        addBinding(mod, group[name], "keyboard", "keydown", defaults.code, defaults.key);
      } else {
        addBinding(mod, group[name], "pointer", name, null, null);
      }
    });
  }

  function normalizeAllBindings(modules) {
    inputBindings.length = 0;
    inputBindingErrors = [];
    (modules || []).forEach(function (mod) {
      const raw = mod && mod.inputBindings;
      if (raw === undefined || raw === null) return;
      if (Array.isArray(raw)) {
        raw.forEach(function (item) { addBinding(mod, item, null, null, null, null); });
        return;
      }
      if (typeof raw !== "object") {
        recordBindingError(safeModuleId(mod) + ": inputBindings 必须是数组或对象。");
        return;
      }
      if (typeof raw.action === "string" || raw.code !== undefined || raw.key !== undefined) {
        addBinding(mod, raw, null, null, null, null);
        return;
      }
      let grouped = false;
      if (raw.keyboard !== undefined) { grouped = true; addBindingGroup(mod, raw.keyboard, "keyboard"); }
      if (raw.keys !== undefined) { grouped = true; addBindingGroup(mod, raw.keys, "keyboard"); }
      if (raw.pointer !== undefined) { grouped = true; addBindingGroup(mod, raw.pointer, "pointer"); }
      if (raw.mouse !== undefined) { grouped = true; addBindingGroup(mod, raw.mouse, "pointer"); }
      if (!grouped) {
        Object.keys(raw).forEach(function (name) {
          const defaults = keyDefaults(name);
          addBinding(mod, raw[name], "keyboard", "keydown", defaults.code, defaults.key);
        });
      }
    });
    telemetry.input_binding_count = inputBindings.length;
    telemetry.input_bindings = listInputBindings();
    telemetry.input_binding_errors = inputBindingErrors.slice(0, 50);
  }

  function serializeInputBinding(binding) {
    const out = {
      module_id: safeModuleId(binding.mod),
      device: binding.device,
      event: binding.event,
      action: binding.action,
    };
    if (binding.code !== null && binding.code !== undefined) out.code = String(binding.code);
    if (binding.key !== null && binding.key !== undefined) out.key = String(binding.key);
    if (typeof binding.button === "number") out.button = binding.button;
    return out;
  }

  function listInputBindings() {
    return inputBindings.map(serializeInputBinding);
  }

  function readModuleSnapshot(mod, view) {
    const fn = mod.snapshot || mod.getSnapshot;
    if (typeof fn !== "function") return { ok: false, value: null };
    try {
      const value = withModuleContext(mod, function () { return fn.call(mod, view); });
      if (value && typeof value.then === "function") {
        value.catch(function () {});
        return { ok: false, value: null };
      }
      return { ok: true, value: value };
    } catch (e) {
      return { ok: false, value: null };
    }
  }

  function callBoundAction(binding, evPayload) {
    const mod = binding.mod;
    const fn = mod && (mod.handleInput || mod.onInput);
    if (typeof fn !== "function") {
      recordBindingError(safeModuleId(mod) + ": 声明了输入动作 " + binding.action + " 却没有 handleInput。");
      telemetry.input_bridge_errors = inputBindingErrors.slice(0, 50);
      return false;
    }
    const view = getModuleContext(mod);
    const payload = Object.assign({}, binding.payload || {}, evPayload || {});
    const before = readModuleSnapshot(mod, view);
    let result;
    try {
      result = withModuleContext(mod, function () {
        return fn.call(mod, binding.action, payload, view);
      });
    } catch (e) {
      if (telemetry.input_bridge_errors.length < 50) {
        telemetry.input_bridge_errors.push(safeModuleId(mod) + ": " + binding.action + " 执行失败：" + String(e && e.message || e));
      }
      return false;
    }
    if (result && typeof result.then === "function") {
      result.catch(function (e) {
        if (telemetry.input_bridge_errors.length < 50) {
          telemetry.input_bridge_errors.push(safeModuleId(mod) + ": " + binding.action + " 异步执行失败：" + String(e && e.message || e));
        }
      });
    }
    const after = readModuleSnapshot(mod, view);
    let changed = false;
    if (before.ok && after.ok) {
      try {
        changed = JSON.stringify(before.value) !== JSON.stringify(after.value);
      } catch (e) { changed = false; }
    }
    telemetry.input_bridge_events += 1;
    telemetry.bridged_actions[binding.action] = (telemetry.bridged_actions[binding.action] || 0) + 1;
    if (changed) telemetry.input_bridge_effects += 1;
    telemetry.last_bridged_input = {
      module_id: safeModuleId(mod),
      device: binding.device,
      event: binding.event,
      code: binding.code || "",
      key: binding.key || "",
      action: binding.action,
      handled: result === true || !!(result && typeof result === "object" && result.ok === true),
      changed: changed,
    };
    return true;
  }

  function dispatchBoundInput(device, eventName, ev) {
    if (!gameContext || !inputBindings.length) return 0;
    const payload = ev || {};
    let invoked = 0;
    inputBindings.forEach(function (binding) {
      if (binding.device !== device || binding.event !== eventName) return;
      if (device === "keyboard") {
        if (binding.code !== null && binding.code !== undefined && binding.code !== payload.code) return;
        if (binding.key !== null && binding.key !== undefined && binding.key !== payload.key) return;
        if (payload.repeat && binding.repeat === false) return;
      } else if (
        typeof binding.button === "number" &&
        typeof payload.button === "number" &&
        binding.button !== payload.button
      ) {
        return;
      }
      if (callBoundAction(binding, payload)) invoked += 1;
    });
    return invoked;
  }

  function dispatchInput(action, payload) {
    if (!gameContext) return;
    for (const mod of gameModules) {
      if (!mod || typeof mod !== "object") continue;
      const fn = mod.handleInput || mod.onInput;
      if (typeof fn === "function") {
        withModuleContext(mod, function () { fn(action, payload, getModuleContext(mod)); });
      }
    }
  }

  let rafId = 0;
  let lastTs = 0;
  let running = false;
  let customUpdate = null;
  let customRender = null;

  function onKeyDown(ev) {
    keys.add(ev.code || ev.key);
    telemetry.input_events += 1;
    const payload = {
      code: ev.code || ev.key || "",
      key: ev.key || "",
      repeat: !!ev.repeat,
      altKey: !!ev.altKey,
      ctrlKey: !!ev.ctrlKey,
      metaKey: !!ev.metaKey,
      shiftKey: !!ev.shiftKey,
    };
    dispatchInput("keydown", payload);
    dispatchBoundInput("keyboard", "keydown", payload);
  }

  function onKeyUp(ev) {
    keys.delete(ev.code || ev.key);
    const payload = { code: ev.code || ev.key || "", key: ev.key || "" };
    dispatchInput("keyup", payload);
    dispatchBoundInput("keyboard", "keyup", payload);
  }

  function attachCanvasPointer(canvas) {
    if (!canvas) return;
    canvas.addEventListener("pointerdown", (ev) => {
      const rect = canvas.getBoundingClientRect();
      pointer.x = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * canvas.width;
      pointer.y = ((ev.clientY - rect.top) / Math.max(1, rect.height)) * canvas.height;
      pointer.down = true;
      pointer.clicks += 1;
      telemetry.input_events += 1;
      const payload = {
        x: pointer.x,
        y: pointer.y,
        clicks: pointer.clicks,
        button: typeof ev.button === "number" ? ev.button : 0,
        buttons: typeof ev.buttons === "number" ? ev.buttons : 0,
        altKey: !!ev.altKey,
        ctrlKey: !!ev.ctrlKey,
        metaKey: !!ev.metaKey,
        shiftKey: !!ev.shiftKey,
      };
      dispatchInput("pointerdown", payload);
      dispatchBoundInput("pointer", "pointerdown", payload);
    });
    canvas.addEventListener("pointermove", (ev) => {
      const rect = canvas.getBoundingClientRect();
      pointer.x = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * canvas.width;
      pointer.y = ((ev.clientY - rect.top) / Math.max(1, rect.height)) * canvas.height;
      const payload = {
        x: pointer.x,
        y: pointer.y,
        clicks: pointer.clicks,
        button: typeof ev.button === "number" ? ev.button : 0,
        buttons: typeof ev.buttons === "number" ? ev.buttons : 0,
        altKey: !!ev.altKey,
        ctrlKey: !!ev.ctrlKey,
        metaKey: !!ev.metaKey,
        shiftKey: !!ev.shiftKey,
      };
      dispatchBoundInput("pointer", "pointermove", payload);
    });
    canvas.addEventListener("click", (ev) => {
      const rect = canvas.getBoundingClientRect();
      const payload = {
        x: ((ev.clientX - rect.left) / Math.max(1, rect.width)) * canvas.width,
        y: ((ev.clientY - rect.top) / Math.max(1, rect.height)) * canvas.height,
        clicks: pointer.clicks,
        button: typeof ev.button === "number" ? ev.button : 0,
      };
      dispatchBoundInput("pointer", "click", payload);
      if (ev.detail >= 2) dispatchBoundInput("pointer", "dblclick", payload);
    });
    window.addEventListener("pointerup", (ev) => {
      pointer.down = false;
      const payload = {
        x: pointer.x,
        y: pointer.y,
        clicks: pointer.clicks,
        button: typeof ev.button === "number" ? ev.button : 0,
      };
      dispatchInput("pointerup", payload);
      dispatchBoundInput("pointer", "pointerup", payload);
    });
    canvas.addEventListener("wheel", (ev) => {
      const payload = {
        x: pointer.x,
        y: pointer.y,
        deltaX: Number(ev.deltaX) || 0,
        deltaY: Number(ev.deltaY) || 0,
      };
      dispatchBoundInput("pointer", "wheel", payload);
    }, { passive: true });
  }

  function defaultBootstrap() {
    const canvas = document.getElementById("game-canvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const scoreEl = document.getElementById("hud-score");
    const statusEl = document.getElementById("hud-status");
    const framesEl = document.getElementById("hud-frames");

    const player = { x: canvas.width * 0.5, y: canvas.height * 0.5, r: 22, speed: 240 };
    telemetry.player_x = Math.round(player.x);
    telemetry.player_y = Math.round(player.y);
    attachCanvasPointer(canvas);

    function update(dt) {
      let moved = false;
      if (keys.has("ArrowLeft") || keys.has("KeyA")) {
        player.x -= player.speed * dt;
        moved = true;
      }
      if (keys.has("ArrowRight") || keys.has("KeyD")) {
        player.x += player.speed * dt;
        moved = true;
      }
      if (keys.has("ArrowUp") || keys.has("KeyW")) {
        player.y -= player.speed * dt;
        moved = true;
      }
      if (keys.has("ArrowDown") || keys.has("KeyS")) {
        player.y += player.speed * dt;
        moved = true;
      }
      if (keys.has("Space")) {
        telemetry.score += 1;
        moved = true;
      }
      if (pointer.down) {
        player.x += (pointer.x - player.x) * Math.min(1, dt * 10);
        player.y += (pointer.y - player.y) * Math.min(1, dt * 10);
        moved = true;
      }
      player.x = Math.max(player.r, Math.min(canvas.width - player.r, player.x));
      player.y = Math.max(player.r, Math.min(canvas.height - player.r, player.y));
      if (moved) {
        telemetry.score += 1;
      }
      telemetry.player_x = Math.round(player.x);
      telemetry.player_y = Math.round(player.y);
      if (scoreEl) scoreEl.textContent = String(telemetry.score);
      if (statusEl) statusEl.textContent = moved ? "运行互动中" : "等待操作";
      if (framesEl) framesEl.textContent = String(telemetry.frames);
    }

    function render() {
      ctx.fillStyle = "#161b24";
      ctx.fillRect(0, 0, canvas.width, canvas.height);

      ctx.strokeStyle = "rgba(212, 178, 114, 0.14)";
      ctx.lineWidth = 1;
      for (let x = 0; x < canvas.width; x += 48) {
        ctx.beginPath();
        ctx.moveTo(x, 0);
        ctx.lineTo(x, canvas.height);
        ctx.stroke();
      }
      for (let y = 0; y < canvas.height; y += 48) {
        ctx.beginPath();
        ctx.moveTo(0, y);
        ctx.lineTo(canvas.width, y);
        ctx.stroke();
      }

      ctx.fillStyle = "#d8b878";
      ctx.beginPath();
      ctx.arc(player.x, player.y, player.r, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = "#f7eedb";
      ctx.font = "15px sans-serif";
      ctx.fillText("游策工作台 · HTML5 Canvas 2D 运行底座", 24, 34);
    }

    start(update, render);
  }

  function tick(ts) {
    if (!running) return;
    if (!lastTs) lastTs = ts;
    const rawDt = (ts - lastTs) / 1000;
    lastTs = ts;
    const dt = Math.max(0.001, Math.min(0.05, rawDt > 0 ? rawDt : 0.016));

    telemetry.frames += 1;
    telemetry.last_dt = Number(dt.toFixed(4));
    telemetry.total_dt = Number((telemetry.total_dt + dt).toFixed(4));

    if (typeof customUpdate === "function") customUpdate(dt, { keys, pointer });
    if (typeof customRender === "function") customRender(dt, { keys, pointer });
    rafId = requestAnimationFrame(tick);
  }

  function start(updateFn, renderFn) {
    customUpdate = updateFn;
    customRender = renderFn;
    if (running) return;
    running = true;
    lastTs = 0;
    rafId = requestAnimationFrame(tick);
  }

  function stop() {
    running = false;
    if (rafId) cancelAnimationFrame(rafId);
    rafId = 0;
  }

  function acceptanceModuleId(mod, index) {
    return String(mod.module_id || mod.id || mod.name || ("module_" + (index + 1)));
  }

  // Deterministic facade over the REAL registered gameplay modules. Generated
  // game code should not hand-write a second state machine just to expose a
  // test adapter: reset/update/handleInput/snapshot below are the actual
  // gameplay functions already running in the page.
  function createAcceptanceFacade(modules) {
    const valid = modules.filter(function (mod) {
      return mod && typeof mod === "object";
    });
    const capabilities = { reset: [], tick: [], act: [], snapshot: [] };
    valid.forEach(function (mod, index) {
      const id = acceptanceModuleId(mod, index);
      if (typeof (mod.reset || mod.initialize || mod.init) === "function") capabilities.reset.push(id);
      if (typeof (mod.update || mod.tick) === "function") capabilities.tick.push(id);
      if (typeof (mod.acceptanceAct || mod.handleInput || mod.onInput) === "function") capabilities.act.push(id);
      if (typeof (mod.snapshot || mod.getSnapshot) === "function") capabilities.snapshot.push(id);
    });
    const facade = {
      reset: async function () {
        stop();
        if (gameContext) {
          if (gameContext.keys && typeof gameContext.keys.clear === "function") gameContext.keys.clear();
          if (gameContext.pointer) gameContext.pointer.down = false;
        }
        for (const mod of valid) {
          const fn = mod.reset || mod.initialize || mod.init;
          if (typeof fn === "function") {
            const view = getModuleContext(mod);
            await withModuleContext(mod, function () { return fn.call(mod, view); });
          }
        }
      },
      tick: async function (seconds) {
        const total = Number(seconds);
        if (!Number.isFinite(total) || total <= 0) return;
        // Use equal, binary-exact chunks. Repeatedly subtracting a drifting
        // remainder made tick(0.5) sum to 0.49999999999999994 and produced
        // spurious gte/eq failures in real gameplay snapshots.
        const steps = Math.max(1, Math.ceil((total - 1e-12) / 0.0625));
        const dt = total / steps;
        for (let index = 0; index < steps; index += 1) {
          for (const mod of valid) {
            const fn = mod.update || mod.tick;
            if (typeof fn === "function") {
              const view = getModuleContext(mod);
              await withModuleContext(mod, function () { return fn.call(mod, dt, view); });
            }
          }
        }
      },
      act: async function (action, payload) {
        let handled = false;
        for (const mod of valid) {
          const fn = mod.acceptanceAct || mod.handleInput || mod.onInput;
          if (typeof fn === "function") {
            const view = getModuleContext(mod);
            const result = await withModuleContext(mod, function () {
              return fn.call(mod, action, payload, view);
            });
            if (result === true) handled = true;
          }
        }
        return handled;
      },
      snapshot: async function () {
        const result = {};
        for (let index = 0; index < valid.length; index += 1) {
          const mod = valid[index];
          const fn = mod.snapshot || mod.getSnapshot;
          if (typeof fn !== "function") continue;
          const view = getModuleContext(mod);
          const raw = await withModuleContext(mod, function () { return fn.call(mod, view); });
          if (!raw || typeof raw !== "object" || Array.isArray(raw)) continue;
          for (const key of Object.keys(raw)) {
            if (!Object.prototype.hasOwnProperty.call(result, key)) result[key] = raw[key];
          }
          const id = acceptanceModuleId(mod, index);
          if (result[id] && typeof result[id] === "object" && !Array.isArray(result[id])) {
            result[id] = Object.assign({}, result[id], raw);
          } else {
            result[id] = raw;
          }
        }
        return result;
      },
    };
    Object.defineProperty(facade, "__gamecraftCapabilities", {
      value: capabilities,
      enumerable: false,
    });
    return facade;
  }

  window.addEventListener("keydown", onKeyDown);
  window.addEventListener("keyup", onKeyUp);

  window.EngineLoop = {
    start,
    stop,
    keys,
    pointer,
    telemetry,
    copy: copyContext,
    listInputBindings: listInputBindings,
    refreshInputBindings: function () {
      normalizeAllBindings(gameModules);
      return listInputBindings();
    },
  };

  async function bootRegisteredModules() {
    const canvas =
      document.getElementById("game-canvas") || document.querySelector("canvas");
    const ctx = canvas ? canvas.getContext("2d") : null;
    const scoreEl = document.getElementById("hud-score");
    const statusEl = document.getElementById("hud-status");
    const framesEl = document.getElementById("hud-frames");
    if (!canvas || !ctx) {
      telemetry.runtime_mode = "modules_no_canvas";
      console.error("GAMECRAFT_MODULES 已注册，但页面未找到可用画布。");
      return false;
    }
    attachCanvasPointer(canvas);
    gameContext = {
      canvas: canvas,
      ctx: ctx,
      width: canvas.width,
      height: canvas.height,
      keys: keys,
      pointer: pointer,
      telemetry: telemetry,
      shared: {},
      assets: window.AssetLoader || null,
      engine: window.EngineLoop || null,
      readInteractionCopy: function (key, params) {
        return resolveInteractionCopyFor(null, key, params);
      },
      read_interaction_copy: function (key, params) {
        return resolveInteractionCopyFor(null, key, params);
      },
      setScore: function (value) {
        const n = Number(value);
        telemetry.score = Number.isFinite(n) ? n : 0;
        if (scoreEl) scoreEl.textContent = String(telemetry.score);
      },
      setState: function (value) {
        telemetry.state = String(value);
      },
      setHud: function (scoreText, statusText) {
        if (scoreEl && scoreText !== undefined && scoreText !== null) {
          scoreEl.textContent = String(scoreText);
        }
        if (statusEl && statusText !== undefined && statusText !== null) {
          statusEl.textContent = String(statusText);
        }
      },
      emit: function (eventName, detail) {
        if (typeof window !== "undefined" && window.dispatchEvent) {
          window.dispatchEvent(new CustomEvent(eventName, { detail: detail }));
        }
      },
    };
    const valid = [];
    for (const mod of gameModules) {
      if (mod && typeof mod === "object" && valid.indexOf(mod) === -1) valid.push(mod);
    }
    if (!valid.length) {
      telemetry.runtime_mode = "modules_missing";
      telemetry.module_count = 0;
      telemetry.module_ids = [];
      console.error("游戏模块未按引擎契约注册到 window.GAMECRAFT_MODULES。");
      return false;
    }
    telemetry.runtime_mode = "modules";
    telemetry.module_count = valid.length;
    telemetry.module_ids = valid.map(function (m, i) {
      return String(m.module_id || m.id || m.name || ("module_" + (i + 1)));
    });
    await assembleCopyContext();
    normalizeAllBindings(valid);
    window.__GAMECRAFT_COPY_CONTEXT__ = copyContext;
    if (copyContext.errors.length) {
      console.warn("GAMECRAFT_COPY_CONTEXT 装配存在错误：" + copyContext.errors.join(" | "));
    }
    if (inputBindingErrors.length) {
      console.warn("GAMECRAFT_INPUT_BINDINGS 声明存在错误：" + inputBindingErrors.join(" | "));
    }
    for (const mod of valid) {
      const initFn = mod.init || mod.initialize;
      if (typeof initFn === "function") {
        const view = getModuleContext(mod);
        await withModuleContext(mod, function () { return initFn.call(mod, view); });
      }
    }
    if (window.__GAMECRAFT_ACCEPTANCE__ === undefined || window.__GAMECRAFT_ACCEPTANCE__ === null) {
      window.__GAMECRAFT_ACCEPTANCE__ = createAcceptanceFacade(valid);
    }
    start(
      function (dt) {
        telemetry.module_updates += 1;
        for (const mod of valid) {
          const fn = mod.update || mod.tick;
          if (typeof fn === "function") {
            withModuleContext(mod, function () { fn.call(mod, dt, getModuleContext(mod)); });
          }
        }
      },
      function (dt) {
        telemetry.module_renders += 1;
        for (const mod of valid) {
          const fn = mod.render || mod.draw;
          if (typeof fn === "function") {
            withModuleContext(mod, function () { fn.call(mod, getModuleContext(mod), dt); });
          }
        }
        if (framesEl) framesEl.textContent = String(telemetry.frames);
      }
    );
    return true;
  }

  window.addEventListener("DOMContentLoaded", async () => {
    if (window.AssetLoader && typeof window.AssetLoader.loadManifest === "function") {
      window.AssetLoader.loadManifest().catch(() => {});
    }
    const moduleScripts = Array.from(document.scripts || []).filter(function (s) {
      const src = s.getAttribute("src") || "";
      return src.indexOf("src/modules/") !== -1;
    });
    if (gameModules.length > 0) {
      if (!running && !window.__GAMECRAFT_CUSTOM_LOOP__) {
        await bootRegisteredModules();
      }
      return;
    }
    if (window.__GAMECRAFT_CUSTOM_LOOP__) {
      // Legacy/custom game modules that own the RAF loop themselves.
      telemetry.runtime_mode = "legacy_custom_loop";
      if (window.__GAMECRAFT_TEST__) {
        window.__GAMECRAFT_TEST__.runtime_mode = "legacy_custom_loop";
      }
      return;
    }
    if (window.__GAMECRAFT_WAVE_REPLAY__) {
      // Legacy wave-replay test harness (used by historical acceptance tests).
      telemetry.runtime_mode = "legacy_wave_replay";
      if (window.__GAMECRAFT_TEST__) {
        window.__GAMECRAFT_TEST__.runtime_mode = "legacy_wave_replay";
      }
      if (!running) {
        defaultBootstrap();
      }
      return;
    }
    if (moduleScripts.length > 0) {
      telemetry.runtime_mode = "modules_missing";
      telemetry.module_count = 0;
      telemetry.module_ids = [];
      console.error(
        "检测到游戏模块脚本，但没有任何模块注册到运行时（window.GAMECRAFT_REGISTER_MODULE）"
      );
      return;
    }
    telemetry.runtime_mode = "default_bootstrap";
    if (!running && !window.__GAMECRAFT_CUSTOM_LOOP__) {
      defaultBootstrap();
    }
  });
})();
"""


def _slug(value: str, fallback: str) -> str:
    cleaned = _SLUG_RE.sub("_", (value or "").strip()).strip("_").lower()
    return cleaned or fallback


def _find_headless_browser() -> str:
    for candidate in _BROWSER_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _safe_rmtree(path: Path, attempts: int = 8) -> None:
    if not path.exists():
        return
    for i in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except OSError:
            if i == attempts - 1:
                shutil.rmtree(path, ignore_errors=True)
                return
            time.sleep(0.2 * (i + 1))


def _terminate_process(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3)
        return
    except Exception:
        pass
    try:
        proc.kill()
        proc.wait(timeout=3)
    except Exception:
        pass
    if os.name == "nt" and proc.pid:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass


def _workspace_hash(workspace: Path) -> str:
    h = hashlib.sha256()
    if not workspace.exists():
        return ""
    for root, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS)
        for name in sorted(files):
            full = Path(root) / name
            try:
                st = full.stat()
            except OSError:
                continue
            rel = full.relative_to(workspace).as_posix()
            h.update(f"{rel}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def _make_static_server(
    workspace: Path,
) -> tuple[ThreadingHTTPServer, list[str], threading.Thread]:
    missing_paths: list[str] = []
    lock = threading.Lock()

    mimetypes.add_type("image/svg+xml", ".svg")
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("audio/wav", ".wav")
    mimetypes.add_type("application/json", ".json")

    class QuietHandler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            if code == 404:
                req_path = self.path.split("?", 1)[0]
                if req_path != "/favicon.ico":
                    with lock:
                        if req_path not in missing_paths:
                            missing_paths.append(req_path)
            super().send_error(code, message, explain)

    handler = partial(QuietHandler, directory=str(workspace))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, missing_paths, thread


def _wait_for_cdp_ws_url(port: int, timeout_sec: float = 12.0) -> str:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_sec
    last_error = ""
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/json", timeout=2.0) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            for target in targets:
                if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                    return str(target["webSocketDebuggerUrl"])
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.15)
    raise RuntimeError(f"等待无头浏览器 CDP 调试端口超时：{last_error}")


async def _run_cdp_gate(
    ws_url: str,
    page_url: str,
    server_404s: list[str],
    scenarios: list[dict[str, Any]],
) -> dict[str, Any]:
    console_errors: list[str] = []
    uncaught_exceptions: list[str] = []
    network_404s: list[str] = []
    wave_replay_results: list[dict[str, Any]] = []
    msg_id = 0
    pending: dict[int, asyncio.Future[dict[str, Any]]] = {}

    async with websockets.connect(
        ws_url,
        proxy=None,
        open_timeout=10,
        close_timeout=5,
        max_size=10_000_000,
    ) as ws:

        def _is_favicon(url: str) -> bool:
            clean = (url or "").split("?", 1)[0].rstrip("/").lower()
            return clean.endswith("/favicon.ico")

        async def _reader() -> None:
            try:
                async for raw in ws:
                    data = json.loads(raw)
                    if "id" in data:
                        fut = pending.pop(int(data["id"]), None)
                        if fut and not fut.done():
                            fut.set_result(data)
                        continue
                    method = data.get("method", "")
                    params = data.get("params") or {}
                    if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
                        parts = []
                        for arg in params.get("args") or []:
                            if "value" in arg:
                                parts.append(str(arg["value"]))
                            elif arg.get("description"):
                                parts.append(str(arg["description"]))
                        text = " ".join(parts).strip() or "console.error"
                        if "favicon.ico" not in text.lower():
                            console_errors.append(text)
                    elif method == "Log.entryAdded":
                        entry = params.get("entry") or {}
                        if entry.get("level") == "error":
                            url = str(entry.get("url") or "")
                            text = str(entry.get("text") or "log error")
                            if not _is_favicon(url) and "favicon.ico" not in text.lower():
                                console_errors.append(text)
                    elif method == "Runtime.exceptionThrown":
                        details = params.get("exceptionDetails") or {}
                        exc = details.get("exception") or {}
                        desc = str(exc.get("description") or details.get("text") or "Uncaught exception")
                        uncaught_exceptions.append(desc)
                    elif method == "Network.responseReceived":
                        resp = params.get("response") or {}
                        status = int(resp.get("status") or 0)
                        url = str(resp.get("url") or "")
                        if status >= 400 and not _is_favicon(url):
                            network_404s.append(f"{status} {url}")
            except asyncio.CancelledError:
                return
            except Exception:
                for fut in list(pending.values()):
                    if not fut.done():
                        fut.set_result({"error": {"message": "CDP connection closed"}})
                pending.clear()

        async def _send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            nonlocal msg_id
            msg_id += 1
            cid = msg_id
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[dict[str, Any]] = loop.create_future()
            pending[cid] = fut
            await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
            return await asyncio.wait_for(fut, timeout=12.0)

        async def _eval_js(expression: str) -> Any:
            resp = await _send(
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True, "awaitPromise": True},
            )
            result = (resp.get("result") or {}).get("result") or {}
            return result.get("value")

        reader_task = asyncio.create_task(_reader())
        try:
            await _send("Runtime.enable")
            await _send("Log.enable")
            await _send("Network.enable")
            await _send("Page.enable")

            await _send("Page.navigate", {"url": page_url})

            # Wait for document load
            for _ in range(40):
                state = await _eval_js("document.readyState")
                if state == "complete":
                    break
                await asyncio.sleep(0.1)

            # Install non-invasive rAF dt observer
            await _eval_js(
                """(() => {
                    if (!window.__GC_RAF_PROBE__) {
                        const p = { frames: 0, max_dt: 0, last_ts: 0 };
                        window.__GC_RAF_PROBE__ = p;
                        const step = (ts) => {
                            if (p.last_ts > 0) {
                                const dt = ts - p.last_ts;
                                if (dt > p.max_dt) p.max_dt = dt;
                                p.frames += 1;
                            }
                            p.last_ts = ts;
                            if (p.frames < 120) requestAnimationFrame(step);
                        };
                        requestAnimationFrame(step);
                    }
                    return true;
                })()"""
            )
            await asyncio.sleep(0.35)
            replay_plans = [scenario for scenario in scenarios
                            if isinstance(scenario, dict) and scenario.get("kind") == "wave_replay"]
            clock_expression = (
                "Promise.resolve(window.__GAMECRAFT_WAVE_REPLAY__?.snapshot?.()).then(s => s?.clock ?? null)"
            )
            initial_game_clock = await _eval_js(clock_expression) if replay_plans else None

            before = await _eval_js(
                """(() => {
                    const canvas = document.getElementById('game-canvas') || document.querySelector('canvas');
                    let canvasSig = '';
                    if (canvas && canvas.width > 0 && canvas.height > 0) {
                        try {
                            const ctx = canvas.getContext('2d');
                            if (ctx) {
                                const d = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
                                let hash = 2166136261;
                                const stride = Math.max(4, Math.floor(d.length / 4096) * 4);
                                for (let i = 0; i < d.length; i += stride) {
                                    hash ^= d[i];
                                    hash = Math.imul(hash, 16777619);
                                }
                                canvasSig = String(hash >>> 0);
                            }
                        } catch (e) {
                            canvasSig = 'ERR:' + String(e);
                        }
                    }
                    const rect = canvas ? canvas.getBoundingClientRect() : null;
                    return {
                        canvasRect: rect ? { x: rect.left, y: rect.top, w: rect.width, h: rect.height } : null,
                        canvasSig,
                        hudText: (document.body && document.body.innerText ? document.body.innerText : '').trim(),
                        telemetry: window.__GAMECRAFT_TEST__ ? JSON.parse(JSON.stringify(window.__GAMECRAFT_TEST__)) : null,
                    };
                })()"""
            )

            # Dispatch real CDP mouse and keyboard inputs. Prefer the physical
            # keys/buttons the page itself declared in inputBindings so the
            # bridge is exercised through the same path a player uses.
            rect = (before or {}).get("canvasRect") or {"x": 200, "y": 200, "w": 300, "h": 200}
            cx = float(rect["x"]) + float(rect["w"]) * 0.5
            cy = float(rect["y"]) + float(rect["h"]) * 0.5
            await _send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
            before_tel = before.get("telemetry") if isinstance(before, dict) else None
            declared_bindings = []
            if isinstance(before_tel, dict) and isinstance(before_tel.get("input_bindings"), list):
                declared_bindings = [b for b in before_tel["input_bindings"] if isinstance(b, dict)]
            pointer_bindings = [b for b in declared_bindings if b.get("device") == "pointer"]
            pointer_events = {str(b.get("event") or "") for b in pointer_bindings}
            pointer_buttons = {int(b.get("button", 0)) for b in pointer_bindings}
            if not pointer_buttons:
                pointer_buttons = {0}
            if pointer_events.intersection({"pointerdown", "pointerup", "click", "dblclick"}):
                pointer_buttons.add(0)
            if "dblclick" in pointer_events:
                pointer_buttons.add(0)
            button_names = {0: "left", 1: "middle", 2: "right"}
            for button in sorted(pointer_buttons):
                for click_count in ([1, 2] if "dblclick" in pointer_events and button == 0 else [1]):
                    await _send(
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mousePressed",
                            "x": cx,
                            "y": cy,
                            "button": button_names.get(button, "left"),
                            "clickCount": click_count,
                        },
                    )
                    await asyncio.sleep(0.08)
                    await _send(
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mouseReleased",
                            "x": cx,
                            "y": cy,
                            "button": button_names.get(button, "left"),
                            "clickCount": click_count,
                        },
                    )
                    await asyncio.sleep(0.06)
            if "wheel" in pointer_events:
                await _send(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseWheel", "x": cx, "y": cy, "deltaX": 0, "deltaY": 120},
                )
                await asyncio.sleep(0.08)

            def _cdp_key(code: str, raw_key: str = "") -> tuple[str, str, int]:
                if code.startswith("Key") and len(code) == 4:
                    return code, (raw_key if len(raw_key) == 1 else code[3].lower()), ord(code[3].upper())
                if code.startswith("Digit") and len(code) == 6 and code[5].isdigit():
                    return code, code[5], ord(code[5])
                table = {
                    "Space": (" ", " ", 32),
                    "Enter": ("Enter", "Enter", 13),
                    "Escape": ("Escape", "Escape", 27),
                    "Tab": ("Tab", "Tab", 9),
                    "Backspace": ("Backspace", "Backspace", 8),
                    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37),
                    "ArrowUp": ("ArrowUp", "ArrowUp", 38),
                    "ArrowRight": ("ArrowRight", "ArrowRight", 39),
                    "ArrowDown": ("ArrowDown", "ArrowDown", 40),
                }
                if code in table:
                    key, default_key, vk = table[code]
                    return code, raw_key if raw_key else default_key, vk
                return code, raw_key or code, 0

            key_list: list[tuple[str, str, int]] = []
            seen_codes: set[str] = set()

            def _add_key(code: str, raw_key: str = "") -> None:
                if not code or code in seen_codes:
                    return
                seen_codes.add(code)
                triplet = _cdp_key(code, raw_key)
                key_list.append((triplet[0], triplet[1], triplet[2]))

            for binding in declared_bindings:
                if binding.get("device") != "keyboard":
                    continue
                raw_code = str(binding.get("code") or binding.get("key") or "")
                if raw_code:
                    _add_key(raw_code, str(binding.get("key") or ""))
            for code, key_val, vk in [("ArrowRight", "ArrowRight", 39), ("KeyD", "d", 68), ("Space", " ", 32)]:
                if code not in seen_codes:
                    seen_codes.add(code)
                    key_list.append((code, key_val, vk))
            for scenario in scenarios:
                for raw_key in scenario.get("keys") or []:
                    if isinstance(raw_key, str) and raw_key.strip():
                        k = raw_key.strip()
                        _add_key(k, k)

            for code, key_val, vk in key_list[:24]:
                await _send(
                    "Input.dispatchKeyEvent",
                    {"type": "keyDown", "code": code, "key": key_val, "windowsVirtualKeyCode": vk},
                )
                await asyncio.sleep(0.06)
                await _send(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "code": code, "key": key_val, "windowsVirtualKeyCode": vk},
                )

            await asyncio.sleep(0.45)

            after = await _eval_js(
                """(() => {
                    const canvas = document.getElementById('game-canvas') || document.querySelector('canvas');
                    let canvasInfo = { found: false, width: 0, height: 0, distinctColors: 0, sig: '', err: '' };
                    if (canvas) {
                        canvasInfo.found = true;
                        canvasInfo.width = canvas.width || 0;
                        canvasInfo.height = canvas.height || 0;
                        if (canvas.width > 0 && canvas.height > 0) {
                            try {
                                const ctx = canvas.getContext('2d');
                                if (ctx) {
                                    const d = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
                                    const seen = new Set();
                                    // Scan full buffer until >= 2 distinct RGBA pixels found
                                    for (let i = 0; i < d.length; i += 4) {
                                        const key = (d[i] << 24) | (d[i+1] << 16) | (d[i+2] << 8) | d[i+3];
                                        seen.add(key >>> 0);
                                        if (seen.size >= 2) break;
                                    }
                                    canvasInfo.distinctColors = seen.size;
                                    let hash = 2166136261;
                                    const stride = Math.max(4, Math.floor(d.length / 4096) * 4);
                                    for (let i = 0; i < d.length; i += stride) {
                                        hash ^= d[i];
                                        hash = Math.imul(hash, 16777619);
                                    }
                                    canvasInfo.sig = String(hash >>> 0);
                                }
                            } catch (e) {
                                canvasInfo.err = String(e);
                            }
                        }
                    }

                    const visibleTexts = [];
                    const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
                    let node;
                    while ((node = walker.nextNode())) {
                        const txt = (node.nodeValue || '').trim();
                        if (!txt) continue;
                        const el = node.parentElement;
                        if (!el) continue;
                        const style = window.getComputedStyle(el);
                        if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') <= 0) {
                            continue;
                        }
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) {
                            visibleTexts.push(txt);
                        }
                    }

                    return {
                        canvas: canvasInfo,
                        hudText: (document.body && document.body.innerText ? document.body.innerText : '').trim(),
                        visibleTextCount: visibleTexts.length,
                        visibleTextJoined: visibleTexts.join(' ').trim(),
                        rafProbe: window.__GC_RAF_PROBE__ || { frames: 0, max_dt: 0 },
                        telemetry: window.__GAMECRAFT_TEST__ ? JSON.parse(JSON.stringify(window.__GAMECRAFT_TEST__)) : null,
                    };
                })()"""
            )
            if replay_plans:
                final_game_clock = await _eval_js(clock_expression)
                clock_advanced = (
                    type(initial_game_clock) in (int, float) and type(final_game_clock) in (int, float)
                    and final_game_clock > initial_game_clock
                )
                wave_replay_results.append({
                    "name": "runtime_gameplay_entry",
                    "passed": clock_advanced,
                    "detail": (
                        f"页面实测游戏时间推进：{initial_game_clock} → {final_game_clock} 秒。"
                        if clock_advanced else "页面加载后游戏未持续推进。请接通实际更新和渲染循环，验收 reset 时再停止自主时钟。"
                    ),
                })
            for scenario in replay_plans:
                replay_source = Path(__file__).with_name("wave_replay.js").read_text(encoding="utf-8")
                results = await _eval_js(
                    f"(async () => {{ {replay_source}\n"
                    f"return await runWaveReplay({json.dumps(scenario)}, window.__GAMECRAFT_WAVE_REPLAY__); }})()"
                )
                if not isinstance(results, list) or not results:
                    raise RuntimeError("浏览器没有返回玩法运行验收结果")
                wave_replay_results.extend(results)
            acceptance_plans = [
                scenario for scenario in scenarios
                if isinstance(scenario, dict) and scenario.get("kind") == "acceptance_replay"
            ]
            if acceptance_plans:
                source = Path(__file__).with_name("acceptance_replay.js").read_text(encoding="utf-8")
                preflight = await _eval_js(
                    f"(() => {{ {source}\n"
                    "const resolved = resolveAcceptanceAdapter(window);\n"
                    "window.__GAMECRAFT_ACCEPTANCE_RESOLVED__ = resolved.adapter || null;\n"
                    "const inspection = inspectAcceptanceAdapter(resolved.adapter);\n"
                    "return { ok: inspection.ok, code: inspection.code, detail: inspection.detail, origin: resolved.origin }; })()"
                )
                if not isinstance(preflight, dict):
                    raise RuntimeError("浏览器没有返回运行验收入口的预检结果")
                if not preflight.get("ok"):
                    wave_replay_results.append({
                        "name": "runtime_acceptance_entry",
                        "passed": False,
                        "detail": str(preflight.get("detail") or "运行验收入口不可用"),
                    })
                else:
                    wave_replay_results.append({
                        "name": "runtime_acceptance_entry",
                        "passed": True,
                        "detail": str(preflight.get("detail") or "运行验收入口就绪。"),
                    })
                    for scenario in acceptance_plans:
                        results = await _eval_js(
                            f"(async () => {{ {source}\n"
                            f"return await runAcceptanceReplay({json.dumps(scenario)}, "
                            "window.__GAMECRAFT_ACCEPTANCE_RESOLVED__); })()"
                        )
                        if not isinstance(results, list) or not results:
                            raise RuntimeError("浏览器没有返回冻结验收场景的实测结果")
                        wave_replay_results.extend(results)
        finally:
            reader_task.cancel()
            try:
                await reader_task
            except Exception:
                pass

    all_404s = list(dict.fromkeys(server_404s + network_404s))
    return {
        "console_errors": console_errors,
        "uncaught_exceptions": uncaught_exceptions,
        "static_404s": all_404s,
        "before": before or {},
        "after": after or {},
        "wave_replay_results": wave_replay_results,
    }


def _check_numeric_integrity(hud_text: str, telemetry: Any) -> tuple[bool, str]:
    issues: list[str] = []
    bad_tokens = (
        (r"\bNaN\b", "NaN"),
        (r"\bundefined\b", "undefined"),
        (r"\bInfinity\b", "Infinity"),
        (r"\[object Object\]", "[object Object]"),
    )
    for pattern, label in bad_tokens:
        if re.search(pattern, hud_text or ""):
            issues.append(f"HUD 可见文本出现异常值 {label}")

    numeric_key_re = re.compile(
        r"(score|hp|health|lives|level|coin|point|count|frame|dt|player_x|player_y|damage|ammo)",
        re.IGNORECASE,
    )

    def _walk(obj: Any, path: str) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                key = str(k)
                child = f"{path}.{key}" if path else key
                if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
                    issues.append(f"遥测字段 {child} 为非法浮点数 {v}")
                elif isinstance(v, str):
                    for pattern, label in bad_tokens:
                        if re.search(pattern, v):
                            issues.append(f"遥测字段 {child} 出现异常文本 {label}")
                    if numeric_key_re.search(key) and re.fullmatch(r"0\d+", v.strip()):
                        issues.append(f"遥测数值字段 {child} 疑似字符串拼接: '{v}'")
                elif isinstance(v, (dict, list)):
                    _walk(v, child)
        elif isinstance(obj, list):
            for idx, item in enumerate(obj):
                _walk(item, f"{path}[{idx}]")

    if telemetry is not None:
        _walk(telemetry, "telemetry")

    # Detect obvious HUD accidental concatenation like "得分 010" or "Score: 015"
    if re.search(r"(?:得分|分数|生命|Score|SCORE|HP)\s*[:：]?\s*0\d+", hud_text or ""):
        issues.append("HUD 数值疑似发生字符串拼接（出现前导 0 组合数字）")

    if issues:
        return False, "；".join(issues)
    return True, "HUD 与遥测数值完整，无 NaN/undefined/异常字符串拼接。"


class Html5CanvasPlugin(GameEnginePlugin):
    """Built-in default HTML5 Web (Canvas 2D) game engine plugin."""

    def __init__(self) -> None:
        self._svg = SvgAssetProvider()
        self._wav = WavSynthAssetProvider()

    def manifest(self) -> EngineManifest:
        return EngineManifest(
            plugin_id="html5_canvas",
            display_name="HTML5 Web (Canvas 2D)",
            platform="Web",
            language="JavaScript",
            renderer="Canvas 2D",
            supported_assets=["svg", "wav", "json"],
            requires_mcp=False,
            source="builtin",
            description="内置默认轻量级 Web 游戏载体，浏览器即开即玩，内置无头浏览器 7 项硬门验收。",
            module_format="classic_global",
            entry_script="runtime/engine_loop.js",
            asset_loader_script="runtime/asset_loader.js",
        )

    def platform_managed_paths(self) -> list[str]:
        return list(_MANAGED_PATHS)

    def detect_environment(self) -> EnvDetectionResult:
        node_path = shutil.which("node") or ""
        node_version = ""
        issues: list[str] = []
        if node_path:
            try:
                proc = subprocess.run(
                    [node_path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                node_version = (proc.stdout or proc.stderr).strip()
            except Exception as exc:
                issues.append(f"无法读取 Node.js 版本：{exc}")
        else:
            issues.append("未在 PATH 中检测到 node，无法执行 JS 语法校验。")

        browser_path = _find_headless_browser()
        if not browser_path:
            issues.append("未检测到 Edge 或 Chrome 浏览器，无法执行无头浏览器 7 项硬门。")

        return EnvDetectionResult(
            plugin_id="html5_canvas",
            ready=bool(node_path and browser_path),
            cli_found=bool(node_path),
            cli_path=node_path,
            cli_version=node_version,
            headless_browser_found=bool(browser_path),
            headless_browser_path=browser_path,
            mcp_required=False,
            mcp_connected=False,
            mcp_note="HTML5 Web 载体无需 MCP 连接。",
            issues=issues,
        )

    def scaffold_project(self, workspace: Path, profile: dict[str, Any]) -> list[str]:
        workspace.mkdir(parents=True, exist_ok=True)
        title = str(profile.get("title") or profile.get("project_name") or "游策工作台游戏")
        width = int(profile.get("width") or 960)
        height = int(profile.get("height") or 540)

        files: dict[str, str] = {
            "index.html": _INDEX_HTML_TEMPLATE.format(title=title, width=width, height=height),
            "styles.css": _STYLES_CSS_TEMPLATE,
            "runtime/asset_loader.js": _ASSET_LOADER_JS,
            "runtime/engine_loop.js": _ENGINE_LOOP_JS,
        }

        created: list[str] = []
        for rel, content in files.items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            created.append(rel)

        manifest_path = workspace / "asset_manifest.json"
        if not manifest_path.exists():
            manifest_path.write_text(
                json.dumps({"version": "1.0", "assets": {}}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        created.append("asset_manifest.json")
        return created

    def get_write_scopes(self, kind: str, req_id: str, module_id: str) -> list[str]:
        discipline = (kind or "").strip().lower()
        mod = _slug(module_id, "core")
        req = _slug(req_id, mod)

        if discipline == "foundation":
            return self.platform_managed_paths()
        if discipline == "system":
            return [f"src/modules/{mod}/{req}.js"]
        if discipline == "art":
            return [f"assets/svg/{mod}/{req}.svg"]
        if discipline == "audio":
            return [f"assets/audio/{mod}/{req}.wav"]
        if discipline == "narrative":
            return [f"assets/data/{mod}/{req}.json"]
        return [f"src/ext/{mod}/{req}.js"]

    def _registered_image_asset_ids(self, workspace: Path) -> list[str]:
        """Return image/SVG asset ids that represent visible gallery artwork."""
        manifest_path = workspace / "asset_manifest.json"
        if not manifest_path.exists():
            return []
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        assets = data.get("assets") if isinstance(data, dict) else None
        if not isinstance(assets, dict):
            return []
        image_suffixes = {".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif"}
        ids: list[str] = []
        for asset_id, entry in assets.items():
            rel = entry if isinstance(entry, str) else (entry or {}).get("path") or (entry or {}).get("file")
            if not isinstance(rel, str) or Path(rel).suffix.lower() not in image_suffixes:
                continue
            ids.append(str(asset_id))
        return sorted(set(ids))

    def _validate_manifest_assets(self, workspace: Path) -> tuple[bool, list[str], int]:
        manifest_path = workspace / "asset_manifest.json"
        if not manifest_path.exists():
            return False, ["缺少 asset_manifest.json。"], 0
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return False, [f"asset_manifest.json JSON 解析失败：{exc}"], 0

        assets = data.get("assets") if isinstance(data, dict) else None
        if not isinstance(assets, dict):
            return False, ["asset_manifest.json 缺少有效的 assets 对象。"], 0

        ws_resolved = workspace.resolve()
        errors: list[str] = []
        checked = 0
        for asset_id, entry in assets.items():
            rel = entry if isinstance(entry, str) else (entry or {}).get("path") or (entry or {}).get("file")
            if not rel or not isinstance(rel, str):
                errors.append(f"资产 {asset_id} 缺少有效 path。")
                continue
            target = (workspace / rel).resolve()
            try:
                target.relative_to(ws_resolved)
            except ValueError:
                errors.append(f"资产 {asset_id} 路径越界：{rel}")
                continue
            if not target.exists():
                errors.append(f"资产 {asset_id} 指向的文件不存在：{rel}")
                continue
            suffix = target.suffix.lower()
            if suffix == ".svg":
                ok, errs = self._svg.validate_asset(target)
                if not ok:
                    errors.extend(f"[{asset_id}] {e}" for e in errs)
            elif suffix == ".wav":
                ok, errs = self._wav.validate_asset(target)
                if not ok:
                    errors.extend(f"[{asset_id}] {e}" for e in errs)
            elif suffix == ".json":
                try:
                    json.loads(target.read_text(encoding="utf-8"))
                except Exception as exc:
                    errors.append(f"[{asset_id}] JSON 解析失败：{exc}")
            checked += 1

        return (len(errors) == 0), errors, checked

    def _check_js_syntax(self, workspace: Path) -> tuple[bool, list[str], int]:
        node_path = shutil.which("node")
        if not node_path:
            return False, ["未在 PATH 中找到 node，无法执行 JS 语法校验。"], 0

        js_files: list[Path] = []
        for root, dirs, files in os.walk(workspace):
            dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS)
            for name in sorted(files):
                if name.lower().endswith(".js"):
                    js_files.append(Path(root) / name)

        errors: list[str] = []
        for js_file in js_files:
            proc = subprocess.run(
                [node_path, "--check", str(js_file)],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode != 0:
                rel = js_file.relative_to(workspace).as_posix()
                detail = (proc.stderr or proc.stdout).strip().splitlines()[:3]
                errors.append(f"{rel}: {' | '.join(detail)}")
        return (len(errors) == 0), errors, len(js_files)

    def verify_build_and_replay(
        self, workspace: Path, scenarios: list[dict[str, Any]]
    ) -> BuildVerifyResult:
        checks: list[BuildVerifyCheck] = []
        errors: list[str] = []

        index_path = workspace / "index.html"
        entry_ok = index_path.exists() and index_path.is_file()
        checks.append(
            BuildVerifyCheck(
                name="static_entry_exists",
                passed=entry_ok,
                detail="index.html 已就绪。" if entry_ok else "缺少 index.html 入口文件。",
            )
        )
        if not entry_ok:
            msg = "缺少 index.html 入口文件。"
            errors.append(msg)
            return BuildVerifyResult(
                plugin_id="html5_canvas",
                passed=False,
                mode="fail_closed",
                checks=checks,
                errors=errors,
            )

        manifest_ok, manifest_errs, asset_count = self._validate_manifest_assets(workspace)
        checks.append(
            BuildVerifyCheck(
                name="asset_manifest_closure",
                passed=manifest_ok,
                detail=(
                    f"已校验 {asset_count} 项资产，全部闭合有效。"
                    if manifest_ok
                    else "；".join(manifest_errs[:5])
                ),
            )
        )
        if not manifest_ok:
            errors.extend(manifest_errs)

        js_ok, js_errs, js_count = self._check_js_syntax(workspace)
        checks.append(
            BuildVerifyCheck(
                name="js_syntax_check",
                passed=js_ok,
                detail=(
                    f"node --check 通过（共 {js_count} 个 JS 文件）。"
                    if js_ok
                    else "；".join(js_errs[:5])
                ),
            )
        )
        if not js_ok:
            errors.extend(js_errs)

        browser_path = _find_headless_browser()
        if not browser_path:
            checks.append(
                BuildVerifyCheck(
                    name="headless_browser_available",
                    passed=False,
                    detail="未检测到 Edge/Chrome，无法运行无头浏览器 7 项硬门。",
                )
            )
            errors.append("未检测到可用的无头浏览器。")
            return BuildVerifyResult(
                plugin_id="html5_canvas",
                passed=False,
                mode="static_only",
                checks=checks,
                errors=errors,
            )

        # Real Headless Browser 7-Point Hard Gate
        server, server_404s, _thread = _make_static_server(workspace)
        port = server.server_address[1]
        replay_mode = any(isinstance(scenario, dict) and scenario.get("kind") == "wave_replay"
                          for scenario in scenarios)
        page_url = f"http://127.0.0.1:{port}/index.html"
        if replay_mode:
            page_url += "?gamecraft_replay=1"
        debug_port = _free_port()
        user_data_dir = Path(tempfile.mkdtemp(prefix="gamecraft_edge_"))
        proc: subprocess.Popen[Any] | None = None
        gate_data: dict[str, Any] = {}
        try:
            proc = subprocess.Popen(
                [
                    browser_path,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-sync",
                    "--mute-audio",
                    "--window-size=1280,800",
                    f"--remote-debugging-port={debug_port}",
                    "--remote-allow-origins=*",
                    f"--user-data-dir={user_data_dir}",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            ws_url = _wait_for_cdp_ws_url(debug_port, timeout_sec=12.0)
            try:
                asyncio.get_running_loop()
                has_running_loop = True
            except RuntimeError:
                has_running_loop = False
            if has_running_loop:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    gate_data = pool.submit(
                        lambda: asyncio.run(_run_cdp_gate(ws_url, page_url, server_404s, scenarios))
                    ).result()
            else:
                gate_data = asyncio.run(_run_cdp_gate(ws_url, page_url, server_404s, scenarios))
        except Exception as exc:
            err_msg = f"无头浏览器执行失败：{exc}"
            errors.append(err_msg)
            checks.append(
                BuildVerifyCheck(name="headless_browser_run", passed=False, detail=err_msg)
            )
            return BuildVerifyResult(
                plugin_id="html5_canvas",
                passed=False,
                mode="real_headless",
                checks=checks,
                errors=errors,
                metadata={"browser_path": browser_path},
            )
        finally:
            if proc is not None:
                _terminate_process(proc)
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
            _safe_rmtree(user_data_dir)

        console_errors: list[str] = gate_data.get("console_errors") or []
        uncaught_exceptions: list[str] = gate_data.get("uncaught_exceptions") or []
        static_404s: list[str] = gate_data.get("static_404s") or []
        before = gate_data.get("before") or {}
        after = gate_data.get("after") or {}
        canvas = after.get("canvas") or {}
        raf_probe = after.get("rafProbe") or {}
        before_tel = before.get("telemetry")
        after_tel = after.get("telemetry")
        hud_text = str(after.get("hudText") or "")
        visible_text_count = int(after.get("visibleTextCount") or 0)

        # 1. zero_console_errors
        c1 = len(console_errors) == 0
        checks.append(
            BuildVerifyCheck(
                name="zero_console_errors",
                passed=c1,
                detail="零控制台错误。" if c1 else f"控制台报错：{'; '.join(console_errors[:3])}",
            )
        )
        if not c1:
            errors.append(f"控制台存在 {len(console_errors)} 条报错。")

        # 2. zero_uncaught_exceptions
        c2 = len(uncaught_exceptions) == 0
        checks.append(
            BuildVerifyCheck(
                name="zero_uncaught_exceptions",
                passed=c2,
                detail=(
                    "零未捕获异常。"
                    if c2
                    else f"未捕获异常：{'; '.join(uncaught_exceptions[:3])}"
                ),
            )
        )
        if not c2:
            errors.append(f"存在 {len(uncaught_exceptions)} 条未捕获异常。")

        # 3. canvas_non_blank
        c3 = (
            bool(canvas.get("found"))
            and int(canvas.get("width") or 0) > 0
            and int(canvas.get("height") or 0) > 0
            and int(canvas.get("distinctColors") or 0) >= 2
        )
        if not canvas.get("found"):
            c3_detail = "页面未找到 <canvas> 元素。"
        elif int(canvas.get("width") or 0) <= 0 or int(canvas.get("height") or 0) <= 0:
            c3_detail = "画布尺寸为 0。"
        elif canvas.get("err"):
            c3_detail = f"读取画布像素失败：{canvas['err']}"
        elif int(canvas.get("distinctColors") or 0) < 2:
            c3_detail = "画布为纯色空白（distinctColors < 2）。"
        else:
            c3_detail = f"画布有效（{canvas['width']}x{canvas['height']}，非纯色空白）。"
        checks.append(BuildVerifyCheck(name="canvas_non_blank", passed=c3, detail=c3_detail))
        if not c3:
            errors.append(c3_detail)

        # 4. dt_and_input_progress
        raf_frames = int(raf_probe.get("frames") or 0)
        raf_max_dt = float(raf_probe.get("max_dt") or 0.0)
        tel_frames = int((after_tel or {}).get("frames") or 0) if isinstance(after_tel, dict) else 0
        tel_dt = float((after_tel or {}).get("total_dt") or 0.0) if isinstance(after_tel, dict) else 0.0
        has_real_dt = (raf_frames >= 2 and raf_max_dt > 0.0) or (tel_frames >= 2 and tel_dt > 0.0)

        canvas_changed = bool(after.get("sig") or canvas.get("sig")) and (
            str(before.get("canvasSig") or "") != str(canvas.get("sig") or "")
        )
        hud_changed = str(before.get("hudText") or "") != hud_text
        tel_changed = json.dumps(before_tel, sort_keys=True) != json.dumps(after_tel, sort_keys=True)
        has_input_progress = canvas_changed or hud_changed or tel_changed

        c4 = has_real_dt and has_input_progress
        c4_detail = (
            f"真实帧驱动正常（raf={raf_frames}, max_dt={raf_max_dt:.1f}ms），输入后状态已推进。"
            if c4
            else (
                f"帧驱动或输入响应不足（has_real_dt={has_real_dt}, raf={raf_frames}, "
                f"has_input_progress={has_input_progress}）。"
            )
        )
        checks.append(BuildVerifyCheck(name="dt_and_input_progress", passed=c4, detail=c4_detail))
        if not c4:
            errors.append(c4_detail)

        # 5. zero_static_404
        c5 = len(static_404s) == 0
        checks.append(
            BuildVerifyCheck(
                name="zero_static_404",
                passed=c5,
                detail="零静态资源 404。" if c5 else f"静态资源 404：{'; '.join(static_404s[:4])}",
            )
        )
        if not c5:
            errors.append(f"存在 {len(static_404s)} 项静态资源缺失/404。")

        # 6. hud_text_visible
        c6 = visible_text_count > 0 and len(hud_text) > 0
        checks.append(
            BuildVerifyCheck(
                name="hud_text_visible",
                passed=c6,
                detail=(
                    f"界面可见文字正常（{visible_text_count} 段）。"
                    if c6
                    else "页面未检测到可见 HUD 文字。"
                ),
            )
        )
        if not c6:
            errors.append("页面未检测到可见 HUD 文字。")

        # 7. numeric_integrity
        c7, c7_detail = _check_numeric_integrity(hud_text, after_tel)
        checks.append(BuildVerifyCheck(name="numeric_integrity", passed=c7, detail=c7_detail))
        if not c7:
            errors.append(c7_detail)

        # 8. project_modules_active: when the workspace contains project game
        # modules, the runtime must be driven by their registered update/render
        # loop, never silently by the generic default bootstrap shell.
        module_js = (
            sorted((workspace / "src" / "modules").rglob("*.js"))
            if (workspace / "src" / "modules").is_dir()
            else []
        )
        index_file = workspace / "index.html"
        index_text = (
            index_file.read_text(encoding="utf-8", errors="replace")
            if index_file.is_file()
            else ""
        )
        has_project_modules = bool(module_js) or "src/modules/" in index_text
        if has_project_modules:
            after_tel_map = after_tel if isinstance(after_tel, dict) else {}
            runtime_mode = str(after_tel_map.get("runtime_mode") or "")
            module_count = int(after_tel_map.get("module_count") or 0)
            module_updates = int(after_tel_map.get("module_updates") or 0)
            module_renders = int(after_tel_map.get("module_renders") or 0)
            if runtime_mode == "modules":
                c8 = (
                    module_count >= 1
                    and module_updates >= 2
                    and module_renders >= 2
                )
            elif runtime_mode == "legacy_custom_loop":
                c8 = True
            elif runtime_mode == "legacy_wave_replay" and replay_mode:
                c8 = True
            else:
                c8 = False
            if c8:
                c8_detail = (
                    f"项目模块已驱动运行时（runtime_mode=modules，modules={module_count}，"
                    f"updates={module_updates}，renders={module_renders}）。"
                )
                if runtime_mode != "modules":
                    c8_detail = (
                        f"项目模块已接管运行时（runtime_mode={runtime_mode}）。"
                    )
            else:
                c8_detail = (
                    "项目模块未驱动运行时："
                    f"runtime_mode={runtime_mode or 'missing'}，module_count={module_count}，"
                    f"module_updates={module_updates}，module_renders={module_renders}；"
                    "禁止用通用默认底座冒充可玩游戏。"
                )
            checks.append(
                BuildVerifyCheck(
                    name="project_modules_active",
                    passed=c8,
                    detail=c8_detail,
                )
            )
            if not c8:
                errors.append(c8_detail)

            # The runtime runs a real, player-operable game only when (a) the
            # manifest's narrative copy is assembled before boot, (b) player-
            # visible text is localized/readable instead of raw key names,
            # and (c) real keyboard/pointer events are bridged into semantic
            # gameplay actions that actually change snapshotted state.
            if runtime_mode == "modules":
                copy_ready = bool(after_tel_map.get("copy_ready"))
                copy_expected = int(after_tel_map.get("copy_assets_expected") or 0)
                copy_loaded = int(after_tel_map.get("copy_assets_loaded") or 0)
                copy_keys = int(after_tel_map.get("copy_keys_loaded") or 0)
                copy_missing = int(after_tel_map.get("copy_missing_lookups") or 0)
                copy_errors = [str(item) for item in (after_tel_map.get("copy_errors") or [])]
                c9 = (
                    copy_ready
                    and not copy_errors
                    and copy_loaded >= copy_expected
                    and copy_missing == 0
                )
                if c9:
                    c9_detail = (
                        f"叙事文案上下文已装配：{copy_loaded}/{copy_expected} 份资产，"
                        f"{copy_keys} 个键，运行期缺键 {copy_missing} 次。"
                    )
                else:
                    c9_parts = [
                        f"ready={copy_ready}",
                        f"assets={copy_loaded}/{copy_expected}",
                        f"keys={copy_keys}",
                        f"missing_lookups={copy_missing}",
                    ]
                    if copy_errors:
                        c9_parts.append("errors=" + "; ".join(copy_errors[:3]))
                    c9_detail = "叙事文案上下文未正确装配（" + "，".join(c9_parts) + "）。"
                checks.append(BuildVerifyCheck(name="interaction_copy_context", passed=c9, detail=c9_detail))
                if not c9:
                    errors.append(c9_detail)

                rendered_texts = [str(item) for item in (after_tel_map.get("rendered_texts") or [])]
                visible_corpus = " ".join(
                    [
                        str(after.get("visibleTextJoined") or ""),
                        hud_text,
                        " ".join(rendered_texts),
                    ]
                )
                raw_identifier_re = re.compile(
                    r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![A-Za-z0-9_])"
                )
                raw_leaks = sorted(set(raw_identifier_re.findall(visible_corpus)))
                c10 = len(raw_leaks) == 0
                checks.append(
                    BuildVerifyCheck(
                        name="interaction_copy_no_raw_keys",
                        passed=c10,
                        detail=(
                            "玩家可见的 HUD/画布文本未出现内部键名或内部状态标识。"
                            if c10
                            else "玩家可见界面仍显示原始内部键名/状态标识：" + "、".join(raw_leaks[:8])
                        ),
                    )
                )
                if not c10:
                    errors.append("玩家可见界面仍显示原始内部键名/状态标识：" + "、".join(raw_leaks[:8]))

                bindings = [b for b in (after_tel_map.get("input_bindings") or []) if isinstance(b, dict)]
                binding_errors = [str(item) for item in (after_tel_map.get("input_binding_errors") or [])]
                declared_count = int(after_tel_map.get("input_binding_count") or len(bindings))
                c11 = declared_count >= 1 and bool(bindings) and not binding_errors
                if c11:
                    summaries = []
                    for b in bindings[:5]:
                        physical = b.get("code") or b.get("key") or b.get("event") or "?"
                        summaries.append(f"{b.get('module_id', '?')}:{physical}→{b.get('action', '?')}")
                    c11_detail = f"已声明 {declared_count} 条真实输入绑定：" + "，".join(summaries)
                else:
                    c11_detail = (
                        "玩家输入绑定缺失或无效："
                        f"bindings={declared_count}，errors={'；'.join(binding_errors[:3]) or '无'}。"
                    )
                checks.append(
                    BuildVerifyCheck(name="human_input_bridge_declared", passed=c11, detail=c11_detail)
                )
                if not c11:
                    errors.append(c11_detail)

                bridge_before = before_tel if isinstance(before_tel, dict) else {}
                bridge_events = int(after_tel_map.get("input_bridge_events") or 0) - int(
                    bridge_before.get("input_bridge_events") or 0
                )
                bridge_effects = int(after_tel_map.get("input_bridge_effects") or 0) - int(
                    bridge_before.get("input_bridge_effects") or 0
                )
                bridge_errors = [str(item) for item in (after_tel_map.get("input_bridge_errors") or [])]
                c12 = bridge_events > 0 and bridge_effects > 0 and not bridge_errors
                if c12:
                    actions = after_tel_map.get("bridged_actions") or {}
                    c12_detail = (
                        f"真实键鼠事件已桥接到语义玩法动作：{bridge_events} 次调用，"
                        f"{bridge_effects} 次改变玩法状态（"
                        + "，".join(f"{key}×{value}" for key, value in list(actions.items())[:6])
                        + "）。"
                    )
                else:
                    c12_detail = (
                        "真实键鼠操作未产生可验证的玩法状态变化："
                        f"bridged_events_delta={bridge_events}，effects_delta={bridge_effects}"
                        + ("，errors=" + "；".join(bridge_errors[:3]) if bridge_errors else "")
                        + "。"
                    )
                checks.append(
                    BuildVerifyCheck(name="human_input_bridge_verified", passed=c12, detail=c12_detail)
                )
                if not c12:
                    errors.append(c12_detail)

                expected_image_ids = self._registered_image_asset_ids(workspace)
                if expected_image_ids:
                    loaded_ids = {
                        str(item) for item in (after_tel_map.get("asset_images_loaded") or [])
                        if isinstance(item, (str, int))
                    }
                    drawn_ids = {
                        str(item) for item in (after_tel_map.get("asset_images_drawn") or [])
                        if isinstance(item, (str, int))
                    }
                    failed_ids = sorted(
                        str(item) for item in (after_tel_map.get("asset_images_failed") or [])
                        if isinstance(item, (str, int))
                    )
                    missing_loaded = sorted(set(expected_image_ids) - loaded_ids)
                    valid_drawn = sorted(set(expected_image_ids) & drawn_ids)
                    # State-specific artwork (animations, result panels) need
                    # not all appear in the short boot probe, but at least half
                    # of the registered visual library must have been actually
                    # painted onto the playable canvas.
                    required_drawn = max(1, (len(expected_image_ids) + 1) // 2)
                    draw_calls = int(after_tel_map.get("asset_image_draw_calls") or 0)
                    c13 = not missing_loaded and not failed_ids and len(valid_drawn) >= required_drawn and draw_calls >= required_drawn
                    if c13:
                        c13_detail = (
                            f"画廊实物已接入试玩画布：加载 {len(expected_image_ids)}/{len(expected_image_ids)} 个登记图像资产，"
                            f"在主 Canvas 实际绘制 {len(valid_drawn)} 个不同资产（要求至少 {required_drawn} 个），"
                            f"drawImage 调用 {draw_calls} 次。"
                        )
                    else:
                        parts = [
                            f"已加载 {len(set(expected_image_ids) & loaded_ids)}/{len(expected_image_ids)}",
                            f"实际绘制 {len(valid_drawn)} 个不同资产（要求至少 {required_drawn} 个）",
                            f"drawImage 调用 {draw_calls} 次",
                        ]
                        if missing_loaded:
                            parts.append("未加载=" + "、".join(missing_loaded[:8]))
                        if failed_ids:
                            parts.append("加载失败=" + "、".join(failed_ids[:8]))
                        if len(valid_drawn) < required_drawn:
                            not_drawn = sorted(set(expected_image_ids) - set(drawn_ids))
                            parts.append("未在主 Canvas 实际绘制=" + "、".join(not_drawn[:8]))
                        c13_detail = (
                            "画廊登记的图像/SVG 实物未真正接入试玩画布（禁止只画几何图元替代实物）；"
                            + "，".join(parts)
                            + "。"
                        )
                    checks.append(
                        BuildVerifyCheck(name="registered_assets_rendered", passed=c13, detail=c13_detail)
                    )
                    if not c13:
                        errors.append(c13_detail)

        for result in gate_data.get("wave_replay_results", []):
            check = BuildVerifyCheck.model_validate(result)
            checks.append(check)
            if not check.passed:
                errors.append(check.detail)

        all_passed = all(ch.passed for ch in checks)
        return BuildVerifyResult(
            plugin_id="html5_canvas",
            passed=all_passed,
            mode="real_headless",
            checks=checks,
            errors=errors,
            metadata={
                "browser_path": browser_path,
                "asset_count": asset_count,
                "js_file_count": js_count,
                "raf_frames": raf_frames,
            },
        )

    def prepare_preview(self, workspace: Path, project_id: str = "") -> PreviewInfo:
        entry = workspace / "index.html"
        if not entry.exists() or not entry.is_file():
            return PreviewInfo(ready=False, note="工作区尚未生成 index.html 试玩入口。")
        preview_key = _workspace_hash(workspace)
        preview_url = f"/api/v1/projects/{project_id}/l3/preview/index.html" if project_id else ""
        return PreviewInfo(
            ready=True,
            entry_rel_path="index.html",
            preview_url=preview_url,
            preview_key=preview_key,
            note="HTML5 试玩入口已就绪。",
        )

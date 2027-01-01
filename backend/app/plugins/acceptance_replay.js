// Deterministic acceptance facade for pages whose base runtime predates the
// facade in engine_loop.js. New projects get the same facade directly from the
// scaffolded runtime; this fallback keeps already-generated workspaces usable.
function createAcceptanceAdapter(modules, game, stop) {
  const valid = (modules || []).filter((mod) => mod && typeof mod === "object");
  const capabilities = { reset: [], tick: [], act: [], snapshot: [] };
  const idOf = (mod, index) => String(
    mod.module_id || mod.id || mod.name || `module_${index + 1}`,
  );
  for (const [index, mod] of valid.entries()) {
    const id = idOf(mod, index);
    if (typeof (mod.reset || mod.initialize || mod.init) === "function") capabilities.reset.push(id);
    if (typeof (mod.update || mod.tick) === "function") capabilities.tick.push(id);
    if (typeof (mod.acceptanceAct || mod.handleInput || mod.onInput) === "function") capabilities.act.push(id);
    if (typeof (mod.snapshot || mod.getSnapshot) === "function") capabilities.snapshot.push(id);
  }
  const adapter = {
    async reset() {
      if (typeof stop === "function") stop();
      if (game && typeof game === "object") {
        if (game.keys && typeof game.keys.clear === "function") game.keys.clear();
        if (game.pointer && typeof game.pointer === "object") game.pointer.down = false;
      }
      for (const mod of valid) {
        const fn = mod.reset || mod.initialize || mod.init;
        if (typeof fn === "function") await fn.call(mod, game);
      }
    },
    async tick(seconds) {
      const total = Number(seconds);
      if (!Number.isFinite(total) || total <= 0) return;
      // Equal, binary-exact chunks avoid a drifting final remainder, which
      // could otherwise turn tick(0.5) into 0.49999999999999994.
      const steps = Math.max(1, Math.ceil((total - 1e-12) / 0.0625));
      const dt = total / steps;
      for (let index = 0; index < steps; index += 1) {
        for (const mod of valid) {
          const fn = mod.update || mod.tick;
          if (typeof fn === "function") await fn.call(mod, dt, game);
        }
      }
    },
    async act(action, payload) {
      let handled = false;
      for (const mod of valid) {
        const fn = mod.acceptanceAct || mod.handleInput || mod.onInput;
        if (typeof fn === "function") {
          const result = await fn.call(mod, action, payload, game);
          if (result === true) handled = true;
        }
      }
      return handled;
    },
    async snapshot() {
      const result = {};
      for (const [index, mod] of valid.entries()) {
        const fn = mod.snapshot || mod.getSnapshot;
        if (typeof fn !== "function") continue;
        const raw = await fn.call(mod, game);
        if (!raw || typeof raw !== "object" || Array.isArray(raw)) continue;
        // Expose module snapshots both flat (existing contract) and under the
        // module id (namespace-style contract paths), without inventing data.
        for (const key of Object.keys(raw)) {
          if (!Object.prototype.hasOwnProperty.call(result, key)) result[key] = raw[key];
        }
        const id = idOf(mod, index);
        if (result[id] && typeof result[id] === "object" && !Array.isArray(result[id])) {
          result[id] = { ...result[id], ...raw };
        } else {
          result[id] = raw;
        }
      }
      return result;
    },
  };
  Object.defineProperty(adapter, "__gamecraftCapabilities", {
    value: capabilities,
    enumerable: false,
  });
  return adapter;
}

function createFallbackGameContext(host) {
  const doc = host.document || null;
  const canvas = doc ? (doc.getElementById("game-canvas") || doc.querySelector("canvas")) : null;
  const ctx = canvas && typeof canvas.getContext === "function" ? canvas.getContext("2d") : null;
  const scoreEl = doc ? doc.getElementById("hud-score") : null;
  const statusEl = doc ? doc.getElementById("hud-status") : null;
  const telemetry = host.__GAMECRAFT_TEST__ || {};
  const engine = host.EngineLoop || null;
  return {
    canvas,
    ctx,
    width: canvas ? canvas.width : 0,
    height: canvas ? canvas.height : 0,
    keys: (engine && engine.keys) || new Set(),
    pointer: (engine && engine.pointer) || { x: 0, y: 0, down: false, clicks: 0 },
    telemetry,
    shared: {},
    assets: host.AssetLoader || null,
    engine,
    setScore(value) {
      const n = Number(value);
      telemetry.score = Number.isFinite(n) ? n : 0;
      if (scoreEl) scoreEl.textContent = String(telemetry.score);
    },
    setState(value) {
      telemetry.state = String(value);
    },
    setHud(scoreText, statusText) {
      if (scoreEl && scoreText !== undefined && scoreText !== null) scoreEl.textContent = String(scoreText);
      if (statusEl && statusText !== undefined && statusText !== null) statusEl.textContent = String(statusText);
    },
    emit(name, detail) {
      if (typeof host.dispatchEvent === "function" && typeof host.CustomEvent === "function") {
        host.dispatchEvent(new host.CustomEvent(name, { detail }));
      }
    },
  };
}

function resolveAcceptanceAdapter(host) {
  if (host.__GAMECRAFT_ACCEPTANCE__ !== undefined && host.__GAMECRAFT_ACCEPTANCE__ !== null) {
    return { adapter: host.__GAMECRAFT_ACCEPTANCE__, origin: "explicit" };
  }
  const modules = Array.isArray(host.GAMECRAFT_MODULES) ? host.GAMECRAFT_MODULES : [];
  if (!modules.length) return { adapter: host.__GAMECRAFT_ACCEPTANCE__, origin: "missing" };
  const engine = host.EngineLoop || null;
  const stop = engine && typeof engine.stop === "function" ? engine.stop.bind(engine) : undefined;
  const context = host.__GAMECRAFT_CONTEXT__ || createFallbackGameContext(host);
  return { adapter: createAcceptanceAdapter(modules, context, stop), origin: "modules" };
}

function inspectAcceptanceAdapter(game) {
  const methods = ["reset", "tick", "act", "snapshot"];
  if (!game || typeof game !== "object") {
    return {
      ok: false,
      code: "acceptance_entry_missing",
      detail: (
        "验收入口未注册：window.__GAMECRAFT_ACCEPTANCE__ 不存在，也没有通过 window.GAMECRAFT_REGISTER_MODULE 注册的可用模块。" +
        "新项目的基础运行时会自动生成验收入口；请确认模块用 GAMECRAFT_REGISTER_MODULE({module_id, init, update, handleInput, snapshot}) 注册，" +
        "并复用实际玩法函数提供可重置状态、动作、推进和真实快照。"
      ),
    };
  }
  const missing = methods.filter((method) => typeof game[method] !== "function");
  if (missing.length) {
    return {
      ok: false,
      code: "acceptance_entry_incomplete",
      detail: (
        `验收入口不完整：window.__GAMECRAFT_ACCEPTANCE__ 缺少 ${missing.map((name) => `${name}()`).join("、")}。` +
        "请补齐这四个方法，或提供标准注册模块，由基础运行时自动生成门面。"
      ),
    };
  }
  const capabilities = game.__gamecraftCapabilities;
  if (capabilities) {
    const missingKinds = [];
    if (!capabilities.reset || !capabilities.reset.length) missingKinds.push("reset/init");
    if (!capabilities.tick || !capabilities.tick.length) missingKinds.push("update");
    if (!capabilities.act || !capabilities.act.length) missingKinds.push("handleInput");
    if (!capabilities.snapshot || !capabilities.snapshot.length) missingKinds.push("snapshot");
    if (missingKinds.length) {
      return {
        ok: false,
        code: "acceptance_module_methods_missing",
        detail: (
          `已注册模块未导出运行验收所需方法：${missingKinds.join("、")}。` +
          "基础运行时自动门面只转发 GAMECRAFT_REGISTER_MODULE 的标准导出；请为模块提供 " +
          "reset(game) 或可重复调用的 init(game)、update(dt, game)、handleInput(action, payload, game)、snapshot(game)，" +
          "并复用实际玩法函数。"
        ),
      };
    }
  }
  return {
    ok: true,
    code: "acceptance_adapter_ready",
    detail: capabilities
      ? "验收入口就绪：基础运行时已由注册模块自动生成确定性门面。"
      : "验收入口就绪：页面提供了完整的显式验收适配器。",
  };
}

// Evaluate frozen assertions against the same game instance used by the page.
async function runAcceptanceReplay(scenario, game) {
  const results = [];
  let failure = "";
  const inspection = inspectAcceptanceAdapter(game);
  if (!inspection.ok) {
    // A missing/broken entry is one root cause, not N failed assertions.
    return [{ name: "runtime_acceptance_entry", passed: false, detail: inspection.detail }];
  }
  try {
    await game.reset();
  } catch (error) {
    failure = `reset() 失败：${String(error.message || error)}`;
  }

  for (const [index, step] of scenario.runtime_steps.entries()) {
    const name = `runtime_scenario:${scenario.scenario_id}:${index + 1}`;
    if (step.op !== "assert") {
      if (!failure) {
        try {
          if (step.op === "tick") {
            for (let left = step.seconds; left > 0; left -= 0.05) {
              await game.tick(Math.min(left, 0.05));
            }
          } else if (step.op === "act") {
            await game.act(step.action, step.payload);
          } else {
            throw new Error(`未知动作 ${step.op}`);
          }
        } catch (error) {
          failure = `第 ${index + 1} 步 ${step.action || step.op} 失败：${error.message || error}`;
        }
      }
      continue;
    }
    try {
      if (failure) throw new Error(failure);
      let actual = await game.snapshot();
      const rootKeys = actual && typeof actual === "object" ? Object.keys(actual) : [];
      for (const part of step.path.split(".")) {
        if (!actual || !Object.hasOwn(actual, part)) {
          throw new Error(
            `未观察到状态 ${step.path}（缺少 ${part}；snapshot 顶层字段：${rootKeys.join("、") || "无"}）`,
          );
        }
        actual = actual[part];
      }
      if (actual !== null && !["boolean", "number", "string"].includes(typeof actual)) {
        throw new Error(`状态 ${step.path} 必须是标量`);
      }
      const target = step.expected;
      const numeric = Number.isFinite(actual) && Number.isFinite(target);
      const comparisons = {
        eq: actual === target,
        ne: actual !== target,
        gt: numeric && actual > target,
        gte: numeric && actual >= target,
        lt: numeric && actual < target,
        lte: numeric && actual <= target,
      };
      results.push({
        name,
        passed: comparisons[step.comparison] === true,
        detail: `${scenario.title} · ${step.path} 实测 ${JSON.stringify(actual)}，要求 ${step.comparison} ${JSON.stringify(target)}`,
      });
    } catch (error) {
      results.push({
        name,
        passed: false,
        detail: `${scenario.title} · ${step.path}：${String(error.message || error)}`.slice(0, 500),
      });
    }
  }
  return results;
}

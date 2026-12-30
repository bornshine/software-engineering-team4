// Runs against the candidate loaded by the HTML5 engine, using its gameplay adapter.
async function runWaveReplay(plan, game) {
  const results = [];
  const invoke = (type, payload) => game.act(type, payload);
  const state = () => game.snapshot();
  const require = (condition, detail) => {
    if (!condition) throw new Error(detail);
  };
  const until = async (phase, seconds) => {
    for (let elapsed = 0; elapsed <= seconds; elapsed += 0.25) {
      if ((await state()).phase === phase) return state();
      if (elapsed < seconds) await game.tick(0.25);
    }
    const actual = await state();
    throw new Error(`等待 ${phase} 超时，实际状态 ${actual.phase}，波次 ${actual.wave}`);
  };
  const startBattle = async (mode) => {
    if ((await state()).phase === "briefing" && mode === "skip") await invoke("skip_briefing");
    return until("battle", mode === "skip" ? 0.5 : 20);
  };
  const nextBattle = async (wave, mode) => {
    const shop = await state();
    require(shop.phase === "intermission", `结束第 ${wave} 波后未进入整备：${shop.phase}`);
    if (mode === "skip") await invoke("skip_intermission");
    if (mode === "timeout") {
      for (let elapsed = 0; elapsed < 30 && (await state()).phase === "intermission"; elapsed += 0.25) {
        await game.tick(0.25);
      }
    }
    const battle = await startBattle(mode);
    require(battle.wave === wave + 1, `整备前第 ${wave} 波，整备后实际进入第 ${battle.wave} 波`);
    return battle;
  };
  const record = async (name, check) => {
    try {
      for (const method of ["reset", "tick", "act", "snapshot"]) {
        require(typeof game?.[method] === "function", `验收适配器缺少 ${method}()`);
      }
      results.push({name, passed: true, detail: await check()});
    } catch (error) {
      results.push({name, passed: false, detail: String(error.message || error).slice(0, 400)});
    }
  };

  if (plan.check_progression) {
    await record("runtime_wave_progression", async () => {
      const transitions = [];
      for (const mode of ["skip", "timeout"]) {
        await game.reset();
        const before = await startBattle(mode);
        require(Number.isInteger(before.wave), "战斗状态未报告整数波次");
        await invoke("complete_wave");
        const after = await nextBattle(before.wave, mode);
        transitions.push(`${mode === "skip" ? "跳过" : "超时"} ${before.wave}→${after.wave}`);
      }
      return transitions.join("，");
    });
  }

  const measure = async (kind, purchased) => {
    await game.reset();
    let battle = await startBattle("skip");
    let shop;
    for (let attempt = 0; attempt < 4; attempt += 1) {
      if (kind === "repair") await invoke("take_damage", {amount: 20});
      await invoke("complete_wave");
      shop = await state();
      const price = shop.prices?.[kind];
      require(Number.isFinite(price) && price > 0, `整备未报告 ${kind} 的有效价格`);
      if (shop.coins >= price) break;
      if (attempt === 3) throw new Error(`前四个整备窗口内金币不足以购买 ${kind}`);
      battle = await nextBattle(battle.wave, "skip");
    }
    if (purchased) {
      await invoke("buy_upgrade", {kind});
      const updated = await state();
      require(Number.isFinite(updated.coins) && updated.coins === shop.coins - shop.prices[kind],
        `${kind} 购买未按标价扣款：${shop.coins} → ${updated.coins}`);
      if (kind === "repair") {
        require(updated.health > shop.health, `修复未立即提升血量：${shop.health} → ${updated.health}`);
      }
    }
    const next = await nextBattle(battle.wave, "skip");
    if (kind === "repair") return {wave: next.wave, value: next.health};
    const step = 0.02;
    const firedAt = [];
    let previousShots = next.shotsFired;
    for (let i = 0; i < 600; i += 1) {
      await invoke("fire");
      await game.tick(step);
      const observed = await state();
      require(observed.phase === "battle" && observed.wave === next.wave, "测试期间提前离开本波战斗");
      if (Number.isFinite(observed.shotsFired) && observed.shotsFired > previousShots) {
        firedAt.push(i * step);
        previousShots = observed.shotsFired;
      }
      if (kind === "damage" && observed.lastHitDamage > 0 && observed.lastHitDamage !== next.lastHitDamage) {
        return {wave: next.wave, value: observed.lastHitDamage};
      }
      if (kind === "fire_rate" && firedAt.length >= 4) break;
    }
    require(kind === "fire_rate" && firedAt.length >= 2, "下一波未观察到足够的实际开火或命中");
    const interval = (firedAt[firedAt.length - 1] - firedAt[0]) / (firedAt.length - 1);
    return {wave: next.wave, value: Number(interval.toFixed(4))};
  };
  for (const kind of plan.upgrade_effects) {
    await record(`runtime_upgrade_${kind}`, async () => {
      const control = await measure(kind, false);
      const upgraded = await measure(kind, true);
      require(control.wave === upgraded.wave, "购买组和对照组进入不同波次");
      const improved = kind === "fire_rate" ? upgraded.value < control.value : upgraded.value > control.value;
      require(Number.isFinite(control.value) && Number.isFinite(upgraded.value) && improved,
        `第 ${upgraded.wave} 波实测 ${kind} 未改善：${control.value} → ${upgraded.value}`);
      const label = {fire_rate: "开火间隔（秒）", damage: "实际命中伤害", repair: "血量"}[kind];
      return `第 ${upgraded.wave} 波 ${label}：未购买 ${control.value}，购买后 ${upgraded.value}`;
    });
  }
  return results;
}

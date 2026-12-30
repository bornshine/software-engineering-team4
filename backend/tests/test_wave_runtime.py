from pathlib import Path

import pytest

from app.models.l2 import TaskSpec, WaveTaskPackage
from app.plugins.html5_plugin import Html5CanvasPlugin
from app.services.l3_engine import wire_html5_module_scripts
from app.services.runtime_acceptance import plan_wave_replay


@pytest.mark.parametrize("fault", ["", "repeated_wave", "cosmetic_upgrade", "fake_repair", "detached_game"])
def test_html5_wave_acceptance_checks_actual_transitions_and_combat(tmp_path: Path, fault: str) -> None:
    task = TaskSpec(
        task_id="combat", group_id="arena", discipline="system", title="Arena",
        slot="system_code", requirement_summary="Purchase damage, fire rate and repair at the shop",
        acceptance_clauses=[
            "Skip intermission to enter the next wave",
            "Purchased upgrades affect combat",
        ],
    )
    package = WaveTaskPackage(
        project_id="test", spec_version="1", engine_id="html5_canvas", group_id="arena", title="Arena",
        kind="feature_slice", wave_index=1, is_pilot_slice=False, is_human_inspect_anchor=False,
        est_minutes=1, hard_constraints_summary="", tasks=[task],
    )
    plan = plan_wave_replay(package)
    assert plan.check_progression and plan.upgrade_effects == ("fire_rate", "damage", "repair")
    plugin = Html5CanvasPlugin()
    if not plugin.detect_environment().headless_browser_found:
        pytest.skip("Headless browser unavailable")
    plugin.scaffold_project(tmp_path, {"title": "Arena"})
    module = tmp_path / "src/modules/arena.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        f"const fault = {fault!r};\n" + """
let arena;
let liveTimer;
function reset() {
  clearInterval(liveTimer);
  arena = {wave: 1, phase: "battle", coins: 0, prices: {damage: 3, fire_rate: 2, repair: 1},
    damageLevel: 0, rateLevel: 0, cooldown: 0, health: 100, shotsFired: 0,
    lastHitDamage: 0, clock: 0, elapsed: 0, enemyHp: 10000};
}
reset();
if (fault !== "detached_game") {
  liveTimer = setInterval(() => { arena.clock += 0.02; }, 20);
}
function advance() {
  arena.wave += fault === "repeated_wave" ? 0 : 1;
  arena.phase = "battle";
}
function shoot() {
  if (arena.cooldown > 0) return;
  arena.cooldown = arena.rateLevel ? 0.25 : 0.5;
  const damage = 5 + (fault === "cosmetic_upgrade" ? 0 : arena.damageLevel * 2);
  const before = arena.enemyHp;
  arena.enemyHp -= damage;
  arena.shotsFired++;
  arena.lastHitDamage = before - arena.enemyHp;
}
window.__GAMECRAFT_WAVE_REPLAY__ = {
  reset,
  snapshot: () => ({...arena}),
  tick(seconds) {
    arena.clock += seconds;
    if (arena.phase === "intermission" && (arena.elapsed += seconds) >= 2) advance();
    arena.cooldown = Math.max(0, arena.cooldown - seconds);
  },
  act(type, payload) {
    if (type === "complete_wave") { arena.phase = "intermission"; arena.coins += 4; }
    if (type === "skip_intermission") advance();
    if (type === "take_damage") arena.health -= payload.amount;
    if (type === "buy_upgrade") {
      arena.coins -= arena.prices[payload.kind];
      if (payload.kind === "damage") arena.damageLevel++;
      if (payload.kind === "fire_rate") arena.rateLevel++;
      if (payload.kind === "repair" && fault !== "fake_repair") arena.health += 10;
    }
    if (type === "fire") shoot();
  }
};
""", encoding="utf-8",
    )
    wire_html5_module_scripts(tmp_path / "index.html", tmp_path)
    result = plugin.verify_build_and_replay(tmp_path, [plan.to_scenario()])
    checks = {check.name: check for check in result.checks}
    assert checks["runtime_gameplay_entry"].passed == (fault != "detached_game")
    assert checks["runtime_wave_progression"].passed == (fault != "repeated_wave")
    assert checks["runtime_upgrade_damage"].passed == (fault not in {"repeated_wave", "cosmetic_upgrade"})
    assert checks["runtime_upgrade_fire_rate"].passed == (fault != "repeated_wave")
    assert checks["runtime_upgrade_repair"].passed == (fault not in {"repeated_wave", "fake_repair"})
    assert result.passed == (fault == ""), result.errors

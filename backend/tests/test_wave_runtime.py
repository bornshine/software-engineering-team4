from pathlib import Path

import pytest

from app.models.l2 import TaskSpec, WaveTaskPackage
from app.plugins.html5_plugin import Html5CanvasPlugin
from app.services.l3_engine import wire_html5_module_scripts
from app.services.runtime_acceptance import plan_wave_replay


def test_runtime_acceptance_guidance_uses_base_facade_not_second_state_machine() -> None:
    from app.services.runtime_acceptance import runtime_scenario_prompt

    prompt = runtime_scenario_prompt([{
        "scenario_id": "SCN-1",
        "runtime_steps": [{
            "op": "assert", "path": "skill_wheel.icons_visible",
            "comparison": "eq", "expected": True,
        }],
    }])
    assert "自动生成" in prompt
    assert "window.__GAMECRAFT_ACCEPTANCE__" in prompt
    assert "不要另写一套" in prompt
    assert "不要自行覆盖" in prompt
    assert "reset(game)" in prompt
    assert "snapshot" in prompt
    assert "module_id" in prompt
    assert "skill_wheel.icons_visible" in prompt

    convention = Html5CanvasPlugin().manifest().program_code_convention_text()
    assert "reset: function(game)" in convention
    assert "snapshot: function(game)" in convention
    assert "自动生成运行验收门面" in convention


def test_frozen_acceptance_observes_action_and_clock_on_candidate_page(tmp_path: Path) -> None:
    from app.services.runtime_acceptance import frozen_runtime_scenarios, runtime_assertion_ids

    plugin = Html5CanvasPlugin()
    if not plugin.detect_environment().headless_browser_found:
        pytest.skip("Headless browser unavailable")
    plugin.scaffold_project(tmp_path, {"title": "Acceptance fixture"})
    module = tmp_path / "src/modules/fixture.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("""
let example;
window.__GAMECRAFT_ACCEPTANCE__ = {
  reset() { example = {charges: 2, elapsed: 0}; },
  act(action) { if (action === "use_charge") example.charges -= 1; },
  tick(seconds) { example.elapsed += seconds; },
  snapshot() { return {...example}; }
};
""", encoding="utf-8")
    wire_html5_module_scripts(tmp_path / "index.html", tmp_path)
    scenarios = frozen_runtime_scenarios({"runtime_scenarios": [{
        "scenario_id": "charge", "title": "Consume a charge", "target_req_ids": ["REQ_ACTION"],
        "runtime_steps": [
            {"op": "act", "action": "use_charge"},
            {"op": "assert", "requirement_id": "REQ_ACTION", "criterion": "One charge remains",
             "path": "charges", "comparison": "eq", "expected": 1},
            {"op": "tick", "seconds": 0.5},
            {"op": "assert", "requirement_id": "REQ_ACTION", "criterion": "Elapsed time reaches 1 second",
             "path": "elapsed", "comparison": "gte", "expected": 1},
        ],
    }]})
    report = plugin.verify_build_and_replay(tmp_path, scenarios)
    results = {check.name: check for check in report.checks if check.name in runtime_assertion_ids(scenarios)}
    assert results.keys() == runtime_assertion_ids(scenarios)
    assert results["runtime_scenario:charge:2"].passed
    assert not results["runtime_scenario:charge:4"].passed
    assert "elapsed" in results["runtime_scenario:charge:4"].detail


def test_base_runtime_builds_acceptance_facade_from_registered_module(tmp_path: Path) -> None:
    from app.services.runtime_acceptance import frozen_runtime_scenarios, runtime_assertion_ids

    plugin = Html5CanvasPlugin()
    if not plugin.detect_environment().headless_browser_found:
        pytest.skip("Headless browser unavailable")
    plugin.scaffold_project(tmp_path, {"title": "Registered module acceptance fixture"})
    module = tmp_path / "src/modules/fixture.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("""
(function () {
  let state = null;
  let bootCount = 0;
  let updateCount = 0;
  function applyToShared(game) {
    if (game && game.shared) {
      game.shared.fixture = state;
      game.shared.__bootCount = bootCount;
      game.shared.__updateCount = updateCount;
    }
  }
  function reset(game) {
    state = {charges: 2, elapsed: 0};
    applyToShared(game);
  }
  function init(game) {
    bootCount += 1;
    reset(game);
  }
  function update(dt, game) {
    state.elapsed += dt;
    updateCount += 1;
    applyToShared(game);
  }
  function handleInput(action, payload, game) {
    if (action === "use_charge") state.charges -= 1;
    applyToShared(game);
  }
  function snapshot() {
    return {charges: state.charges, elapsed: state.elapsed};
  }
  function render(game) {
    const ctx = game.ctx;
    ctx.fillStyle = "#0a1830";
    ctx.fillRect(0, 0, game.canvas.width, game.canvas.height);
    ctx.fillStyle = "#f5c96a";
    ctx.beginPath();
    ctx.arc(140 + (state.charges * 12), 120, 26, 0, Math.PI * 2);
    ctx.fill();
    game.setHud("charges=" + state.charges, "acceptance fixture");
  }
  window.GAMECRAFT_REGISTER_MODULE({
    module_id: "fixture",
    init: init,
    update: update,
    render: render,
    handleInput: handleInput,
    inputBindings: {keyboard: {Space: "use_charge"}},
    reset: reset,
    snapshot: snapshot
  });
})();
""", encoding="utf-8")
    wire_html5_module_scripts(tmp_path / "index.html", tmp_path)
    scenarios = frozen_runtime_scenarios({"runtime_scenarios": [{
        "scenario_id": "charge", "title": "Consume a charge", "target_req_ids": ["REQ_ACTION"],
        "runtime_steps": [
            {"op": "act", "action": "use_charge"},
            {"op": "assert", "requirement_id": "REQ_ACTION", "criterion": "One charge remains",
             "path": "fixture.charges", "comparison": "eq", "expected": 1},
            {"op": "tick", "seconds": 0.5},
            {"op": "assert", "requirement_id": "REQ_ACTION", "criterion": "Elapsed time reaches 0.5 second",
             "path": "elapsed", "comparison": "gte", "expected": 0.5},
        ],
    }]})
    report = plugin.verify_build_and_replay(tmp_path, scenarios)
    checks = {check.name: check for check in report.checks}
    assert checks["runtime_acceptance_entry"].passed, checks["runtime_acceptance_entry"].detail
    results = {check.name: check for check in report.checks if check.name in runtime_assertion_ids(scenarios)}
    assert results.keys() == runtime_assertion_ids(scenarios)
    assert all(check.passed for check in results.values()), results
    assert checks["project_modules_active"].passed, checks["project_modules_active"].detail
    assert report.passed, report.errors


def test_base_runtime_acceptance_reports_missing_module_capabilities_once(tmp_path: Path) -> None:
    from app.services.runtime_acceptance import RUNTIME_ACCEPTANCE_ENTRY_CHECK, frozen_runtime_scenarios

    plugin = Html5CanvasPlugin()
    if not plugin.detect_environment().headless_browser_found:
        pytest.skip("Headless browser unavailable")
    plugin.scaffold_project(tmp_path, {"title": "Incomplete module acceptance fixture"})
    module = tmp_path / "src/modules/incomplete.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("""
window.GAMECRAFT_REGISTER_MODULE({
  module_id: "incomplete",
  init: function () {},
  update: function () {},
  render: function (game) {
    game.ctx.fillStyle = "#0a1830";
    game.ctx.fillRect(0, 0, game.canvas.width, game.canvas.height);
    game.ctx.fillStyle = "#f5c96a";
    game.ctx.fillRect(120, 120, 80, 80);
    game.setHud("running", "incomplete fixture");
  }
});
""", encoding="utf-8")
    wire_html5_module_scripts(tmp_path / "index.html", tmp_path)
    scenarios = frozen_runtime_scenarios({"runtime_scenarios": [{
        "scenario_id": "charge", "title": "Consume a charge", "target_req_ids": ["REQ_ACTION"],
        "runtime_steps": [
            {"op": "act", "action": "use_charge"},
            {"op": "assert", "requirement_id": "REQ_ACTION", "criterion": "One charge remains",
             "path": "charges", "comparison": "eq", "expected": 1},
            {"op": "tick", "seconds": 1},
            {"op": "assert", "requirement_id": "REQ_ACTION", "criterion": "Time advanced",
             "path": "elapsed", "comparison": "gte", "expected": 1},
        ],
    }]})
    report = plugin.verify_build_and_replay(tmp_path, scenarios)
    entry_checks = [c for c in report.checks if c.name == RUNTIME_ACCEPTANCE_ENTRY_CHECK]
    scenario_checks = [c for c in report.checks if c.name.startswith("runtime_scenario:charge:")]
    assert len(entry_checks) == 1
    assert entry_checks[0].passed is False
    assert "handleInput" in entry_checks[0].detail
    assert "snapshot" in entry_checks[0].detail
    assert scenario_checks == []
    assert not any(c.name == "runtime_replay_evidence" for c in report.checks)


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


@pytest.mark.parametrize(
    "mode,expected_drawn",
    [
        ("shapes_only", 0),
        ("loaded_not_drawn", 0),
        ("partial_load", 0),
        ("partial_draw", 1),
        ("full_binding", 2),
    ],
)
def test_registered_gallery_assets_must_be_loaded_and_painted_with_draw_image(
    tmp_path: Path, mode: str, expected_drawn: int
) -> None:
    """[TWK-04][CON-07] 画廊登记实物必须经 AssetLoader 加载并真实画到主 Canvas，
    不能只用几何图元重画或只加载不绘制。"""
    import json

    plugin = Html5CanvasPlugin()
    if not plugin.detect_environment().headless_browser_found:
        pytest.skip("Headless browser unavailable")
    plugin.scaffold_project(tmp_path, {"title": "Gallery binding fixture"})
    image_ids = ["ART_A", "ART_B", "ART_C"]
    manifest = {"version": "1.0", "assets": {}}
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<rect x="4" y="4" width="56" height="56" fill="#e0a040"/>'
        '<circle cx="32" cy="32" r="10" fill="#0a1830"/></svg>'
    )
    for index, asset_id in enumerate(image_ids, start=1):
        rel = f"assets/svg/gallery_fixture/{index:02d}-{asset_id}.svg"
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(svg, encoding="utf-8")
        manifest["assets"][asset_id] = {
            "asset_id": asset_id,
            "path": rel,
            "kind": "svg",
            "label": f"gallery fixture {asset_id}",
        }
    (tmp_path / "asset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    loads = [] if mode == "shapes_only" else list(image_ids)
    if mode == "partial_load":
        loads = ["ART_A"]
    draws = [] if mode in ("shapes_only", "loaded_not_drawn") else ["ART_A"]
    if mode == "full_binding":
        draws = ["ART_A", "ART_B"]
    module = tmp_path / "src/modules/gallery_fixture.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(
        f"""
(function () {{
  const LOAD_IDS = {json.dumps(loads)};
  const DRAW_IDS = {json.dumps(draws)};
  let state = null;
  let images = {{}};
  function reset(game) {{
    state = {{charges: 2, elapsed: 0}};
    if (game && game.shared) game.shared.gallery_fixture = state;
  }}
  async function init(game) {{
    reset(game);
    for (const assetId of LOAD_IDS) {{
      images[assetId] = await game.assets.getImage(assetId);
    }}
  }}
  function update(dt, game) {{
    state.elapsed += dt;
    if (game && game.shared) game.shared.gallery_fixture = state;
  }}
  function handleInput(action, payload, game) {{
    if (action === "use_charge") state.charges -= 1;
    if (game && game.shared) game.shared.gallery_fixture = state;
  }}
  function snapshot() {{
    return {{charges: state.charges, elapsed: state.elapsed}};
  }}
  function render(game) {{
    const ctx = game.ctx;
    ctx.fillStyle = "#0a1830";
    ctx.fillRect(0, 0, game.canvas.width, game.canvas.height);
    DRAW_IDS.forEach(function (assetId, index) {{
      if (images[assetId]) ctx.drawImage(images[assetId], 24 + index * 72, 36, 56, 56);
    }});
    ctx.fillStyle = "#f5c96a";
    ctx.beginPath();
    ctx.arc(140 + state.charges * 12, 140, 22, 0, Math.PI * 2);
    ctx.fill();
    game.setHud("charges=" + state.charges, "fixture");
  }}
  window.GAMECRAFT_REGISTER_MODULE({{
    module_id: "gallery_fixture",
    init: init,
    update: update,
    render: render,
    handleInput: handleInput,
    inputBindings: {{keyboard: {{Space: "use_charge"}}}},
    reset: reset,
    snapshot: snapshot
  }});
}})();
""",
        encoding="utf-8",
    )
    wire_html5_module_scripts(tmp_path / "index.html", tmp_path)
    report = plugin.verify_build_and_replay(tmp_path, [])
    checks = {check.name: check for check in report.checks}
    binding = checks.get("registered_assets_rendered")
    assert binding is not None, report.errors
    if mode == "full_binding":
        assert binding.passed, binding.detail
        assert "实际绘制 2 个不同资产（要求至少 2 个）" in binding.detail
        assert report.passed, report.errors
    else:
        assert binding.passed is False, binding.detail
        assert "禁止只画几何图元替代实物" in binding.detail
        if mode == "shapes_only":
            assert "已加载 0/3" in binding.detail and "实际绘制 0 个" in binding.detail
        elif mode == "loaded_not_drawn":
            assert "已加载 3/3" in binding.detail and "实际绘制 0 个" in binding.detail
        elif mode == "partial_load":
            assert "已加载 1/3" in binding.detail
        elif mode == "partial_draw":
            assert "实际绘制 1 个不同资产（要求至少 2 个）" in binding.detail
        assert not report.passed

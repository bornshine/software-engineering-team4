from __future__ import annotations

import io
import json
import struct
import wave
from pathlib import Path

import pytest

from app.config import Settings
from app.errors import WorkbenchError
from app.plugins import (
    Godot4Plugin,
    Html5CanvasPlugin,
    PluginRegistry,
    ReservedImageGenSlot,
    SvgAssetProvider,
    WavSynthAssetProvider,
)


def _make_settings(tmp_path: Path, extra_dirs: tuple[Path, ...] = ()) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        repo_root=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        specs_dir=data_dir / "specs",
        sandboxes_dir=data_dir / "sandboxes",
        workspaces_dir=data_dir / "workspaces",
        history_dir=data_dir / "history",
        model_pool_path=tmp_path / "model_pool.json",
        external_engine_plugins_dir=tmp_path / "external_plugins",
        extra_engine_plugin_dirs=extra_dirs,
        frontend_dist_dir=tmp_path / "frontend_dist",
        contract_path=tmp_path / "api_contract.json",
        llm_max_concurrency=2,
        reasoning_char_cap=16000,
    )


def _silent_wav_bytes(frames: int = 2205, sample_rate: int = 22050) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{frames}h", *([0] * frames)))
    return buf.getvalue()


def test_svg_asset_provider_validation(tmp_path: Path) -> None:
    provider = SvgAssetProvider()
    assert provider.info().plugin_id == "svg_vector"
    assert provider.info().enabled is True

    valid_svg = """
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
      <circle cx="32" cy="32" r="24" fill="#d8b878" />
    </svg>
    """
    ok, errs = provider.validate_svg_markup(valid_svg)
    assert ok is True, errs
    assert errs == []

    # Namespaced root tag ending with svg
    ns_svg = """<svg:svg xmlns:svg="http://www.w3.org/2000/svg" viewBox="0,0,32,32"><svg:rect width="10" height="10"/></svg:svg>"""
    ok, errs = provider.validate_svg_markup(ns_svg)
    assert ok is True, errs

    # Reject script tag
    script_svg = """<svg viewBox="0 0 10 10"><rect width="5" height="5"/><script>alert(1)</script></svg>"""
    ok, errs = provider.validate_svg_markup(script_svg)
    assert ok is False
    assert any("script" in e.lower() for e in errs)

    # Reject missing viewBox
    no_vb = """<svg><path d="M0 0 L10 10"/></svg>"""
    ok, errs = provider.validate_svg_markup(no_vb)
    assert ok is False
    assert any("viewbox" in e.lower() for e in errs)

    # Reject zero/negative viewBox dimensions
    bad_vb = """<svg viewBox="0 0 0 32"><rect width="10" height="10"/></svg>"""
    ok, errs = provider.validate_svg_markup(bad_vb)
    assert ok is False

    # Reject empty vector primitives
    empty_svg = """<svg viewBox="0 0 32 32"><defs></defs></svg>"""
    ok, errs = provider.validate_svg_markup(empty_svg)
    assert ok is False

    # Reject invalid XML
    ok, errs = provider.validate_svg_markup("<svg viewBox='0 0 10 10'><rect></svg>")
    assert ok is False

    # File-level check
    svg_file = tmp_path / "hero.svg"
    svg_file.write_text(valid_svg, encoding="utf-8")
    ok, errs = provider.validate_asset(svg_file)
    assert ok is True, errs


def test_wav_synth_and_validator(tmp_path: Path) -> None:
    provider = WavSynthAssetProvider()
    assert provider.info().plugin_id == "wav_synth"
    assert provider.info().enabled is True

    outputs: dict[str, bytes] = {}
    for preset in WavSynthAssetProvider.PRESETS:
        data = WavSynthAssetProvider.synthesize_wav_bytes(preset=preset, duration_sec=0.22, freq_hz=440.0)
        ok, errs = WavSynthAssetProvider.validate_wav_bytes(data)
        assert ok is True, f"{preset}: {errs}"
        with wave.open(io.BytesIO(data), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getsampwidth() == 2
            assert wf.getframerate() == 22050
            assert wf.getnframes() > 0
        outputs[preset] = data

    # Distinct presets produce distinct audio waveforms
    assert len(set(outputs.values())) == len(WavSynthAssetProvider.PRESETS)

    # Reject malformed header
    ok, _ = WavSynthAssetProvider.validate_wav_bytes(b"NOT_A_WAV_FILE" * 10)
    assert ok is False

    # Reject silent audio
    ok, errs = WavSynthAssetProvider.validate_wav_bytes(_silent_wav_bytes())
    assert ok is False
    assert any("静音" in e for e in errs)

    # Reject low sample rate
    ok, errs = WavSynthAssetProvider.validate_wav_bytes(_silent_wav_bytes(frames=500, sample_rate=4000))
    assert ok is False
    assert any("采样率" in e for e in errs)

    wav_file = tmp_path / "click.wav"
    wav_file.write_bytes(outputs["click"])
    ok, errs = provider.validate_asset(wav_file)
    assert ok is True, errs


def test_reserved_image_gen_slot_disabled(tmp_path: Path) -> None:
    slot = ReservedImageGenSlot()
    info = slot.info()
    assert info.plugin_id == "image_gen_slot"
    assert info.enabled is False
    ok, errs = slot.validate_asset(tmp_path / "sprite.png")
    assert ok is False
    assert len(errs) >= 1


def test_plugin_registry_4_level_discovery_and_hot_reload(tmp_path: Path) -> None:
    extra_dir = tmp_path / "env_plugins"
    extra_plugin_dir = extra_dir / "env_demo"
    extra_plugin_dir.mkdir(parents=True)
    (extra_plugin_dir / "plugin.yaml").write_text(
        "plugin_id: env_demo\ndisplay_name: Env Demo\nplatform: Desktop\nlanguage: Lua\n",
        encoding="utf-8",
    )
    (extra_plugin_dir / "plugin.py").write_text(
        """
from pathlib import Path
from app.models.engine import BuildVerifyResult, EngineManifest, EnvDetectionResult, PreviewInfo
from app.plugins.base import GameEnginePlugin

class EnvDemoPlugin(GameEnginePlugin):
    def manifest(self):
        return EngineManifest(
            plugin_id="env_demo",
            display_name="Env Demo Engine",
            platform="Desktop",
            language="Lua",
            renderer="Love2D",
            supported_assets=["svg", "wav"],
        )
    def detect_environment(self):
        return EnvDetectionResult(plugin_id="env_demo", ready=True, cli_found=False)
    def scaffold_project(self, workspace: Path, profile):
        return []
    def get_write_scopes(self, kind: str, req_id: str, module_id: str):
        return [f"src/{module_id}/{req_id}.lua"]
    def verify_build_and_replay(self, workspace: Path, scenarios):
        return BuildVerifyResult(plugin_id="env_demo", passed=True, mode="static_only")
    def prepare_preview(self, workspace: Path, project_id: str = ""):
        return PreviewInfo(ready=False, note="env demo")

def create_plugin():
    return EnvDemoPlugin()
""",
        encoding="utf-8",
    )

    # Also add a broken external plugin to ensure registry degrades gracefully
    broken_dir = tmp_path / "external_plugins" / "broken_one"
    broken_dir.mkdir(parents=True)
    (broken_dir / "plugin.yaml").write_text("plugin_id: broken_one\n", encoding="utf-8")
    (broken_dir / "plugin.py").write_text("this is invalid python !!!", encoding="utf-8")

    settings = _make_settings(tmp_path, extra_dirs=(extra_dir,))
    registry = PluginRegistry(settings)

    ids = [item.manifest.plugin_id for item in registry.list_engines()]
    # Order: builtin HTML5 -> builtin Godot 4 -> local external -> env external
    assert ids[0] == "html5_canvas"
    assert ids[1] == "godot4_2d"
    assert "env_demo" in ids
    assert registry.list_engines()[0].manifest.source == "builtin"
    assert registry.list_engines()[1].manifest.source == "builtin"
    env_item = next(x for x in registry.list_engines() if x.manifest.plugin_id == "env_demo")
    assert env_item.manifest.source == "env_external"
    assert "broken_one" in registry.load_errors

    # Scaffold local external plugin and confirm immediate hot reload
    resp = registry.scaffold_external_plugin(
        plugin_id="phaser_custom",
        display_name="Phaser Custom",
        language="TypeScript",
        platform="Web",
    )
    assert resp.plugin_id == "phaser_custom"
    assert set(resp.files_created) == {"plugin.yaml", "plugin.py", "README.md"}

    ids_after = [item.manifest.plugin_id for item in registry.list_engines()]
    assert ids_after == ["html5_canvas", "godot4_2d", "phaser_custom", "env_demo"]
    custom_item = next(x for x in registry.list_engines() if x.manifest.plugin_id == "phaser_custom")
    assert custom_item.manifest.source == "local_external"

    # Mutate external plugin on disk and verify reload picks up the update
    py_path = Path(resp.plugin_dir) / "plugin.py"
    py_path.write_text(
        py_path.read_text(encoding="utf-8").replace("Phaser Custom", "Phaser Custom v2"),
        encoding="utf-8",
    )
    registry.reload()
    assert registry.get_engine("phaser_custom").manifest().display_name == "Phaser Custom v2"

    # Refuse overriding built-in ID
    with pytest.raises(WorkbenchError):
        registry.scaffold_external_plugin("html5_canvas", "Evil Override")

    # Asset plugins include SVG, WAV, and disabled image gen slot
    asset_ids = {p.plugin_id: p.enabled for p in registry.list_asset_plugins()}
    assert asset_ids == {
        "svg_vector": True,
        "wav_synth": True,
        "image_gen_slot": False,
    }


def test_builtin_engine_manifests_declare_thin_code_convention_contract() -> None:
    html5 = Html5CanvasPlugin().manifest()
    assert html5.module_format == "classic_global"
    assert html5.entry_script == "runtime/engine_loop.js"
    assert html5.asset_loader_script == "runtime/asset_loader.js"
    conv = html5.program_code_convention_text()
    assert "禁止任何顶层 import/export" in conv
    assert "window." in conv
    assert "GAMECRAFT_REGISTER_MODULE" in conv
    assert "update: function(dt, game)" in conv
    assert "禁止 type=\"module\"" in conv
    assert "runtime/asset_loader.js" in conv

    godot = Godot4Plugin().manifest()
    assert godot.module_format == "gdscript"
    assert "GDScript" in godot.program_code_convention_text()


def test_html5_scaffold_scopes_preview_and_real_headless_gate(tmp_path: Path) -> None:
    plugin = Html5CanvasPlugin()
    env = plugin.detect_environment()
    assert env.cli_found is True, f"node required: {env}"
    assert env.headless_browser_found is True, f"Edge/Chrome required: {env}"

    assert plugin.platform_managed_paths() == [
        "index.html",
        "styles.css",
        "asset_manifest.json",
        "runtime/asset_loader.js",
        "runtime/engine_loop.js",
    ]

    # Disjoint write scopes per discipline
    scopes = [
        set(plugin.get_write_scopes("foundation", "r0", "boot")),
        set(plugin.get_write_scopes("system", "r1", "combat")),
        set(plugin.get_write_scopes("art", "r1", "combat")),
        set(plugin.get_write_scopes("audio", "r1", "combat")),
        set(plugin.get_write_scopes("narrative", "r1", "combat")),
    ]
    for i in range(len(scopes)):
        for j in range(i + 1, len(scopes)):
            assert scopes[i].isdisjoint(scopes[j])

    ws = tmp_path / "html5_ok"
    assert plugin.prepare_preview(ws, "proj_1").ready is False

    created = plugin.scaffold_project(ws, {"title": "星际卡牌试玩"})
    assert "index.html" in created
    assert "runtime/asset_loader.js" in created
    assert "runtime/engine_loop.js" in created

    # Add valid SVG and WAV assets into asset_manifest.json
    svg_path = ws / "assets" / "svg" / "hero.svg"
    svg_path.parent.mkdir(parents=True, exist_ok=True)
    svg_path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="20" fill="#e4c98e"/></svg>',
        encoding="utf-8",
    )
    wav_path = ws / "assets" / "audio" / "click.wav"
    wav_path.parent.mkdir(parents=True, exist_ok=True)
    wav_path.write_bytes(WavSynthAssetProvider.synthesize_wav_bytes("coin", 0.2, 520.0))
    (ws / "asset_manifest.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "assets": {
                    "hero_icon": {"path": "assets/svg/hero.svg", "kind": "svg"},
                    "sfx_coin": {"path": "assets/audio/click.wav", "kind": "wav"},
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    preview = plugin.prepare_preview(ws, project_id="proj_alpha")
    assert preview.ready is True
    assert preview.entry_rel_path == "index.html"
    assert preview.preview_url == "/api/v1/projects/proj_alpha/l3/preview/index.html"
    assert len(preview.preview_key) == 16

    # Re-scaffolding must NOT clobber existing asset_manifest.json
    plugin.scaffold_project(ws, {"title": "星际卡牌试玩"})
    manifest_after = json.loads((ws / "asset_manifest.json").read_text(encoding="utf-8"))
    assert "hero_icon" in manifest_after["assets"]

    # Real Headless Edge 7-Point Hard Gate: PASSING playable page
    result = plugin.verify_build_and_replay(ws, scenarios=[{"keys": ["ArrowRight"]}])
    assert result.mode == "real_headless"
    check_map = {c.name: c for c in result.checks}
    expected_7 = (
        "zero_console_errors",
        "zero_uncaught_exceptions",
        "canvas_non_blank",
        "dt_and_input_progress",
        "zero_static_404",
        "hud_text_visible",
        "numeric_integrity",
    )
    for name in expected_7:
        assert name in check_map, f"missing check {name}"
        assert check_map[name].passed is True, f"{name} failed: {check_map[name].detail}"
    assert result.passed is True, result.errors


def test_html5_hard_gate_requires_registered_project_modules_and_rejects_default_shell(
    tmp_path: Path,
) -> None:
    plugin = Html5CanvasPlugin()
    ws = tmp_path / "html5_registered"
    plugin.scaffold_project(ws, {"title": "动态装配测试"})
    narrative = ws / "assets" / "data" / "demo" / "narrative.json"
    narrative.parent.mkdir(parents=True, exist_ok=True)
    narrative.write_text(
        json.dumps(
            {
                "title": "动态装配测试",
                "interaction_copy": {
                    "demo_running": "灯塔测试运行中",
                    "demo_pulse": "已经按动机关",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    manifest_path = ws / "asset_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["assets"]["demo_narrative"] = {
        "path": "assets/data/demo/narrative.json",
        "kind": "narrative",
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    app = ws / "src" / "modules" / "demo" / "app.js"
    app.parent.mkdir(parents=True, exist_ok=True)
    app.write_text(
        "(function (global) {\n"
        "  'use strict';\n"
        "  var state = { ticks: 0, pulses: 0 };\n"
        "  window.GAMECRAFT_REGISTER_MODULE({\n"
        "    module_id: 'demo_module',\n"
        "    init: function (game) { game.setState('demo_ready'); },\n"
        "    update: function (dt, game) { state.ticks += 1; },\n"
        "    reset: function (game) { state.ticks = 0; state.pulses = 0; },\n"
        "    handleInput: function (action, payload, game) {\n"
        "      if (action === 'pulse') { state.pulses += 1; game.setHud(String(state.pulses), game.readInteractionCopy('demo_pulse')); return true; }\n"
        "      return false;\n"
        "    },\n"
        "    snapshot: function (game) { return { ticks: state.ticks, pulses: state.pulses }; },\n"
        "    inputBindings: { keyboard: { Space: 'pulse' }, pointer: { pointerdown: 'pulse' } },\n"
        "    render: function (game) {\n"
        "      var c = game.ctx;\n"
        "      c.fillStyle = '#081426';\n"
        "      c.fillRect(0, 0, game.canvas.width, game.canvas.height);\n"
        "      c.fillStyle = '#f5c96a';\n"
        "      c.beginPath();\n"
        "      c.arc(120 + (state.ticks % 100), 120, 26, 0, Math.PI * 2);\n"
        "      c.fill();\n"
        "      game.setHud(String(state.ticks), game.readInteractionCopy('demo_running'));\n"
        "    }\n"
        "  });\n"
        "})(window);\n",
        encoding="utf-8",
    )
    index = ws / "index.html"
    index.write_text(
        index.read_text(encoding="utf-8").replace(
            "</body>",
            '  <script src="src/modules/demo/app.js"></script>\n</body>',
        ),
        encoding="utf-8",
    )
    result = plugin.verify_build_and_replay(ws, scenarios=[{"keys": ["Space"]}])
    check_map = {c.name: c for c in result.checks}
    assert "project_modules_active" in check_map, [c.name for c in result.checks]
    assert check_map["project_modules_active"].passed is True, check_map[
        "project_modules_active"
    ].detail
    for name in (
        "interaction_copy_context",
        "interaction_copy_no_raw_keys",
        "human_input_bridge_declared",
        "human_input_bridge_verified",
    ):
        assert check_map[name].passed is True, f"{name}: {check_map[name].detail}"
    assert result.passed is True, result.errors

    # A module script that never registers must fail the dynamic runtime gate
    # instead of silently passing on the plugin's default bootstrap shell.
    broken_ws = tmp_path / "html5_unregistered"
    plugin.scaffold_project(broken_ws, {"title": "未注册模块"})
    broken_app = broken_ws / "src" / "modules" / "demo" / "app.js"
    broken_app.parent.mkdir(parents=True, exist_ok=True)
    broken_app.write_text(
        "(function (global) { 'use strict'; global.init_demo = function () {}; })(window);\n",
        encoding="utf-8",
    )
    broken_index = broken_ws / "index.html"
    broken_index.write_text(
        broken_index.read_text(encoding="utf-8").replace(
            "</body>",
            '  <script src="src/modules/demo/app.js"></script>\n</body>',
        ),
        encoding="utf-8",
    )
    broken = plugin.verify_build_and_replay(broken_ws, scenarios=[])
    broken_checks = {c.name: c for c in broken.checks}
    assert broken.passed is False
    assert broken_checks["project_modules_active"].passed is False
    assert "默认底座" in broken_checks["project_modules_active"].detail


def _runtime_probe_project(
    tmp_path: Path,
    name: str,
    *,
    hud: str,
    handle_input: str,
    bindings: str,
    with_narrative: bool = True,
):
    plugin = Html5CanvasPlugin()
    ws = tmp_path / name
    plugin.scaffold_project(ws, {"title": "运行时探针"})
    if with_narrative:
        narrative = ws / "assets" / "data" / "demo" / "narrative.json"
        narrative.parent.mkdir(parents=True, exist_ok=True)
        narrative.write_text(
            json.dumps(
                {"interaction_copy": {"probe_ready": "探针已就绪"}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        manifest_path = ws / "asset_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["assets"]["probe_narrative"] = {
            "path": "assets/data/demo/narrative.json",
            "kind": "narrative",
        }
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
        )
    app = ws / "src" / "modules" / "demo" / "probe.js"
    app.parent.mkdir(parents=True, exist_ok=True)
    source = (
        "(function () {\n"
        "  'use strict';\n"
        "  var state = { presses: 0, ticks: 0 };\n"
        "  window.GAMECRAFT_REGISTER_MODULE({\n"
        "    module_id: 'demo_probe',\n"
        "    init: function (game) {},\n"
        "    reset: function (game) { state.presses = 0; state.ticks = 0; },\n"
        "    update: function (dt, game) { state.ticks += 1; },\n"
        "    handleInput: function (action, payload, game) { __HANDLE__ },\n"
        "    snapshot: function () { return { presses: state.presses, ticks: state.ticks }; },\n"
        "    __BINDINGS__\n"
        "    render: function (game) {\n"
        "      var c = game.ctx;\n"
        "      c.fillStyle = '#102030'; c.fillRect(0, 0, 960, 540);\n"
        "      c.fillStyle = '#f5c96a'; c.beginPath(); c.arc(100, 100, 24, 0, Math.PI * 2); c.fill();\n"
        "      __HUD__\n"
        "    }\n"
        "  });\n"
        "})();\n"
    )
    source = (
        source.replace("__HANDLE__", handle_input)
        .replace("__BINDINGS__", bindings)
        .replace("__HUD__", hud)
    )
    app.write_text(source, encoding="utf-8")
    index = ws / "index.html"
    index.write_text(
        index.read_text(encoding="utf-8").replace(
            "</body>",
            '  <script src="src/modules/demo/probe.js"></script>\n</body>',
        ),
        encoding="utf-8",
    )
    return plugin, ws


def test_html5_runtime_gate_reports_missing_copy_assets_and_raw_keys(tmp_path: Path) -> None:
    plugin, ws = _runtime_probe_project(
        tmp_path,
        "html5_missing_copy",
        hud="game.setHud('0', game.readInteractionCopy('probe_missing_key'));",
        handle_input="if (action === 'pulse') { state.presses += 1; return true; } return false;",
        bindings="inputBindings: {keyboard: {Space: 'pulse'}},",
        with_narrative=False,
    )
    result = plugin.verify_build_and_replay(ws, [])
    checks = {check.name: check for check in result.checks}
    assert result.passed is False
    assert checks["interaction_copy_context"].passed is False
    assert "missing_lookups=0" not in checks["interaction_copy_context"].detail
    assert checks["interaction_copy_no_raw_keys"].passed is False
    assert "probe_missing_key" in checks["interaction_copy_no_raw_keys"].detail
    assert checks["human_input_bridge_verified"].passed is True


def test_html5_runtime_gate_rejects_declared_input_without_state_effect(tmp_path: Path) -> None:
    plugin, ws = _runtime_probe_project(
        tmp_path,
        "html5_no_input_effect",
        hud="game.setHud('0', game.readInteractionCopy('probe_ready'));",
        handle_input="return true;",
        bindings="inputBindings: {keyboard: {Space: 'pulse'}},",
    )
    result = plugin.verify_build_and_replay(ws, [])
    checks = {check.name: check for check in result.checks}
    assert result.passed is False
    assert checks["interaction_copy_context"].passed is True
    assert checks["interaction_copy_no_raw_keys"].passed is True
    assert checks["human_input_bridge_declared"].passed is True
    assert checks["human_input_bridge_verified"].passed is False
    assert "effects_delta=0" in checks["human_input_bridge_verified"].detail


def test_html5_runtime_gate_rejects_undeclared_input_bindings(tmp_path: Path) -> None:
    plugin, ws = _runtime_probe_project(
        tmp_path,
        "html5_no_input_bindings",
        hud="game.setHud('0', game.readInteractionCopy('probe_ready'));",
        handle_input="if (action === 'pulse') { state.presses += 1; return true; } return false;",
        bindings="",
    )
    result = plugin.verify_build_and_replay(ws, [])
    checks = {check.name: check for check in result.checks}
    assert result.passed is False
    assert checks["human_input_bridge_declared"].passed is False
    assert checks["human_input_bridge_verified"].passed is False
    assert result.passed is False


def test_html5_runtime_copy_is_isolated_by_module_asset_namespace(
    tmp_path: Path,
) -> None:
    plugin = Html5CanvasPlugin()
    ws = tmp_path / "html5_namespaces"
    plugin.scaffold_project(ws, {"title": "命名空间隔离"})
    manifest_path = ws / "asset_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for namespace, text in (("alpha", "阿尔法就绪"), ("beta", "贝塔就绪")):
        narrative = ws / "assets" / "data" / namespace / "narrative.json"
        narrative.parent.mkdir(parents=True, exist_ok=True)
        narrative.write_text(
            json.dumps(
                {"interaction_copy": {"shared_status": text}}, ensure_ascii=False
            ),
            encoding="utf-8",
        )
        manifest["assets"][f"{namespace}_narrative"] = {
            "path": f"assets/data/{namespace}/narrative.json",
            "kind": "narrative",
        }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    app = ws / "src" / "modules" / "alpha" / "both.js"
    app.parent.mkdir(parents=True, exist_ok=True)
    app.write_text(
        "(function () {\n"
        "  'use strict';\n"
        "  function register(id, expected) {\n"
        "    var state = { pressed: 0 };\n"
        "    window.GAMECRAFT_REGISTER_MODULE({\n"
        "      module_id: id,\n"
        "      init: function () {},\n"
        "      update: function () {},\n"
        "      handleInput: function (action) { if (action === 'pulse') { state.pressed += 1; return true; } return false; },\n"
        "      snapshot: function () { return { pressed: state.pressed }; },\n"
        "      inputBindings: { keyboard: { Space: 'pulse' } },\n"
        "      render: function (game) {\n"
        "        var c = game.ctx;\n"
        "        c.fillStyle = '#102030'; c.fillRect(0, 0, 960, 540);\n"
        "        c.fillStyle = '#f5c96a'; c.beginPath(); c.arc(100, 100, 24, 0, Math.PI * 2); c.fill();\n"
        "        var text = game.readInteractionCopy('shared_status');\n"
        "        game.setHud('0', text === expected ? text : 'namespace_collision_detected');\n"
        "      }\n"
        "    });\n"
        "  }\n"
        "  register('alpha_mod', '阿尔法就绪');\n"
        "  register('beta_mod', '贝塔就绪');\n"
        "})();\n",
        encoding="utf-8",
    )
    index = ws / "index.html"
    index.write_text(
        index.read_text(encoding="utf-8").replace(
            "</body>",
            '  <script src="src/modules/alpha/both.js"></script>\n</body>',
        ),
        encoding="utf-8",
    )
    result = plugin.verify_build_and_replay(ws, [])
    checks = {check.name: check for check in result.checks}
    assert checks["interaction_copy_context"].passed is True, checks[
        "interaction_copy_context"
    ].detail
    assert "2/2 份资产" in checks["interaction_copy_context"].detail
    assert checks["interaction_copy_no_raw_keys"].passed is True, checks[
        "interaction_copy_no_raw_keys"
    ].detail
    assert checks["human_input_bridge_verified"].passed is True
    assert result.passed is True, result.errors


def test_html5_real_headless_gate_rejects_broken_page(tmp_path: Path) -> None:
    plugin = Html5CanvasPlugin()
    ws = tmp_path / "html5_broken"
    ws.mkdir(parents=True)
    (ws / "asset_manifest.json").write_text('{"version":"1.0","assets":{}}', encoding="utf-8")
    (ws / "index.html").write_text(
        """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <title>Broken</title>
  <script src="missing_bundle.js"></script>
</head>
<body>
  <div id="hud">得分 NaN 状态 undefined</div>
  <canvas id="game-canvas" width="320" height="200"></canvas>
  <script>
    console.error("simulated fatal boot error");
    const c = document.getElementById("game-canvas");
    const ctx = c.getContext("2d");
    ctx.fillStyle = "#000000";
    ctx.fillRect(0, 0, c.width, c.height);
    window.__GAMECRAFT_TEST__ = { score: "010", frames: 0, total_dt: 0 };
    setTimeout(() => { throw new Error("uncaught boom"); }, 20);
  </script>
</body>
</html>""",
        encoding="utf-8",
    )

    result = plugin.verify_build_and_replay(ws, scenarios=[])
    assert result.mode == "real_headless"
    assert result.passed is False
    check_map = {c.name: c for c in result.checks}
    assert check_map["zero_console_errors"].passed is False
    assert check_map["zero_uncaught_exceptions"].passed is False
    assert check_map["canvas_non_blank"].passed is False
    assert check_map["zero_static_404"].passed is False
    assert check_map["numeric_integrity"].passed is False


def test_html5_js_syntax_error_caught(tmp_path: Path) -> None:
    plugin = Html5CanvasPlugin()
    ws = tmp_path / "html5_bad_js"
    plugin.scaffold_project(ws, {"title": "Bad JS"})
    (ws / "src" / "broken.js").parent.mkdir(parents=True, exist_ok=True)
    (ws / "src" / "broken.js").write_text("function oops( { return 123;", encoding="utf-8")

    result = plugin.verify_build_and_replay(ws, scenarios=[])
    check_map = {c.name: c for c in result.checks}
    assert check_map["js_syntax_check"].passed is False
    assert result.passed is False


def test_godot4_cjk_scaffold_honest_mcp_and_fail_closed_gdscript(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GODOT_MCP_CONNECTED", raising=False)
    monkeypatch.delenv("GODOT_MCP_URL", raising=False)

    plugin = Godot4Plugin()
    assert plugin.manifest().requires_mcp is True
    env = plugin.detect_environment()
    assert env.mcp_required is True
    assert env.mcp_connected is False
    assert env.ready is False
    assert "MCP" in env.mcp_note

    ws = tmp_path / "godot_ok"
    created = plugin.scaffold_project(ws, {"title": "山海棋局"})
    assert "project.godot" in created
    assert "scripts/font_fallback.gd" in created
    assert "scripts/asset_loader.gd" in created
    font_gd = (ws / "scripts" / "font_fallback.gd").read_text(encoding="utf-8")
    assert "SystemFont" in font_gd
    assert "Microsoft YaHei" in font_gd

    ok_result = plugin.verify_build_and_replay(ws, scenarios=[])
    assert ok_result.passed is True, ok_result.errors
    assert ok_result.mode in ("static_only", "real_headless")
    checks = {c.name: c for c in ok_result.checks}
    assert checks["project_godot_exists"].passed is True
    assert checks["cjk_font_fallback"].passed is True
    assert checks["gdscript_static_syntax"].passed is True

    # Fail-closed on invalid GDScript
    bad_gd = ws / "scripts" / "bad.gd"
    bad_gd.write_text(
        "extends Node\nfunc broken(x\n\tvar s = \"unclosed\n",
        encoding="utf-8",
    )
    bad_result = plugin.verify_build_and_replay(ws, scenarios=[])
    assert bad_result.passed is False
    assert bad_result.mode == "fail_closed"
    bad_checks = {c.name: c for c in bad_result.checks}
    assert bad_checks["gdscript_static_syntax"].passed is False

    # Missing CJK font fallback also fails
    (ws / "scripts" / "font_fallback.gd").unlink()
    no_font_result = plugin.verify_build_and_replay(ws, scenarios=[])
    assert no_font_result.passed is False
    assert no_font_result.mode == "fail_closed"
    assert {c.name: c for c in no_font_result.checks}["cjk_font_fallback"].passed is False

    # Preview honestly reports desktop-only
    preview = plugin.prepare_preview(ws, "proj_g")
    assert preview.ready is False
    assert preview.entry_rel_path == "project.godot"

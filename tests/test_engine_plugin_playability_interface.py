"""Tests for engine-agnostic playability & media runtime guidance hooks on GameEnginePlugin."""

from __future__ import annotations

import base64
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine_plugins.contracts import (
    EnginePluginManifest,
    GameEnginePlugin,
)
from engine_plugins.registry import get_engine_plugin_registry
from execution_plane import integ_runtime
from se_contracts.schemas import HandoffBundle, TechProfile


def _tiny_wav_bytes() -> bytes:
    """Return a minimal valid PCM 8-bit mono WAV file."""
    sample_rate = 8000
    samples = bytes([128] * 80)
    data_size = len(samples)
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, sample_rate, sample_rate, 1, 8)
    data_chunk = struct.pack("<4sI", b"data", data_size) + samples
    riff = struct.pack("<4sI4s", b"RIFF", 4 + len(fmt_chunk) + len(data_chunk), b"WAVE")
    return riff + fmt_chunk + data_chunk


_TINY_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
    '<circle cx="32" cy="32" r="24" fill="#ff9f1c"/>'
    "</svg>\n"
)


class _DummyCustomPlugin(GameEnginePlugin):
    def manifest(self) -> EnginePluginManifest:
        return EnginePluginManifest(
            plugin_id="dummy-custom-engine",
            name="Dummy Custom Engine",
            version="0.1.0",
            engine_family="custom",
            description="Backward-compatibility test plugin.",
            default_platform="desktop",
            default_language="python",
            default_render="none",
            data_format="json",
        )

    def build_tech_profile(self, bundle: HandoffBundle, *, engine_config=None) -> TechProfile:
        raise NotImplementedError


class TestGameEnginePluginBaseHooks(unittest.TestCase):
    def test_base_class_defaults_are_backward_compatible(self) -> None:
        plugin = _DummyCustomPlugin()
        self.assertEqual(plugin.get_runtime_media_guidance(), "")
        with tempfile.TemporaryDirectory(prefix="se_dummy_engine_") as tmp:
            result = plugin.verify_playable_entry(Path(tmp))
        self.assertEqual(result["ok"], True)
        self.assertEqual(result["skipped"], True)
        self.assertEqual(result["engine_plugin_id"], "dummy-custom-engine")
        self.assertEqual(result["checks"], {})
        self.assertEqual(result["failures"], [])
        self.assertEqual(result["details"]["reason"], "plugin_has_no_playability_probe")


class TestPluginGuidanceAndPlayability(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = get_engine_plugin_registry()
        self.html_plugin = self.registry.resolve("html5-web")
        self.godot_plugin = self.registry.resolve("godot4-2d")

    def test_html5_and_godot_runtime_media_guidance(self) -> None:
        html_guidance = self.html_plugin.get_runtime_media_guidance()
        self.assertTrue(html_guidance)
        for token in ("drawImage", "AudioContext", "requestAnimationFrame", "canonInput", "RuntimeKernel"):
            self.assertIn(token, html_guidance, token)

        godot_guidance = self.godot_plugin.get_runtime_media_guidance()
        self.assertTrue(godot_guidance)
        for token in ("Sprite2D", "AudioStreamPlayer", "_process", "se_state", "se_drive"):
            self.assertIn(token, godot_guidance, token)

    def test_integ_runtime_produce_rules_injects_plugin_guidance(self) -> None:
        html_rules = integ_runtime.produce_rules_for(
            {
                "engine_family": "html5-web",
                "system_req_ids": [],
                "event_ids": [],
                "write_scope": ["game/src/main.js"],
                "required_files": ["game/src/main.js"],
            }
        )
        for token in ("drawImage", "AudioContext", "requestAnimationFrame", "canvas.dataset.activeArt"):
            self.assertIn(token, html_rules, token)
        self.assertNotIn("Sprite2D", html_rules)
        self.assertNotIn("AudioStreamPlayer", html_rules)

        godot_rules = integ_runtime.produce_rules_for(
            {
                "engine_family": "godot",
                "system_req_ids": [],
                "event_ids": [],
                "write_scope": ["game/src/main.gd"],
                "required_files": ["game/src/main.gd"],
            }
        )
        for token in ("Sprite2D", "AudioStreamPlayer", "_process", "res://assets/art/", "res://assets/audio/"):
            self.assertIn(token, godot_rules, token)
        self.assertNotIn("canvas.dataset.activeArt", godot_rules)
        self.assertNotIn("requestAnimationFrame", godot_rules)

    def test_html5_verify_skips_gracefully_when_browser_missing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se_html_nobrowser_") as tmp:
            with mock.patch(
                "execution_plane.html_release_entry.probe_html_playability",
                side_effect=RuntimeError("未找到可用于真实入口验收的 Chromium 浏览器。"),
            ):
                result = integ_runtime.verify_workspace_playability(
                    Path(tmp), engine_plugin_id="html5-web"
                )
        self.assertEqual(result["ok"], True)
        self.assertEqual(result["skipped"], True)
        self.assertEqual(result["engine_plugin_id"], "html5-web")
        self.assertIn("Chromium", result["details"]["reason"])

    def test_html5_verify_catches_dead_stub_and_passes_playable_page(self) -> None:
        # 1. Dead HTML stub (static canvas, no HUD change, un-wired art/audio)
        with tempfile.TemporaryDirectory(prefix="se_html_dead_") as tmp:
            ws = Path(tmp)
            game = ws / "game"
            (game / "assets" / "art").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "audio").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "art" / "hero.svg").write_text(_TINY_SVG, encoding="utf-8")
            (game / "assets" / "audio" / "hit.wav").write_bytes(_tiny_wav_bytes())
            (game / "index.html").write_text(
                """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Dead</title></head>
<body style="margin:0;background:#111;color:#fff">
  <button data-testid="game-start" type="button">Start</button>
  <output data-testid="game-state" data-game-state="ready">ready</output>
  <canvas id="game-canvas" width="320" height="180"></canvas>
  <script>
    const c = document.getElementById('game-canvas');
    const ctx = c.getContext('2d');
    ctx.fillStyle = '#222';
    ctx.fillRect(0, 0, c.width, c.height);
  </script>
</body></html>
""",
                encoding="utf-8",
            )
            dead_res = integ_runtime.verify_workspace_playability(ws, engine_plugin_id="html5-web")
            self.assertEqual(dead_res["engine_plugin_id"], "html5-web")
            if not dead_res["skipped"]:
                self.assertFalse(dead_res["ok"], dead_res)
                self.assertFalse(dead_res["checks"]["canvas_changed"])
                self.assertFalse(dead_res["checks"]["hud_or_state_changed"])
                self.assertFalse(dead_res["checks"]["art_assets_rendered"])
                self.assertFalse(dead_res["checks"]["audio_assets_wired"])
                self.assertTrue(dead_res["failures"])

        # 2. Playable mini HTML5 page (canvas mutates, HUD updates, SVG drawn, audio element wired)
        with tempfile.TemporaryDirectory(prefix="se_html_live_") as tmp:
            ws = Path(tmp)
            game = ws / "game"
            (game / "assets" / "art").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "audio").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "art" / "hero.svg").write_text(_TINY_SVG, encoding="utf-8")
            (game / "assets" / "audio" / "hit.wav").write_bytes(_tiny_wav_bytes())
            svg_b64 = base64.b64encode(_TINY_SVG.encode("utf-8")).decode("ascii")
            (game / "index.html").write_text(
                f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Live</title></head>
<body style="margin:0;padding:12px;background:#111;color:#fff">
  <button data-testid="game-start" type="button">Start</button>
  <output data-testid="game-state" data-game-state="ready">ready</output>
  <canvas id="game-canvas" width="320" height="180"></canvas>
  <img id="hero-sprite" src="data:image/svg+xml;base64,{svg_b64}" width="32" height="32" alt="hero">
  <audio id="hit-sfx" src="./assets/audio/hit.wav" preload="auto"></audio>
  <script>
    const canvas = document.getElementById('game-canvas');
    const ctx = canvas.getContext('2d');
    const stateEl = document.querySelector('[data-testid="game-state"]');
    const startBtn = document.querySelector('[data-testid="game-start"]');
    const heroImg = document.getElementById('hero-sprite');
    let phase = 0;
    function draw() {{
      ctx.fillStyle = phase > 0 ? '#1b4965' : '#111827';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      if (heroImg.complete && heroImg.naturalWidth > 0) {{
        ctx.drawImage(heroImg, 20 + phase * 80, 40, 48, 48);
      }}
      window.__SE_RUNTIME_TELEMETRY__ = {{
        loadedSvgCount: 1,
        renderedSvgCount: phase > 0 ? 2 : 1,
        audioDecodedCount: 1,
        audioPlayedCount: phase > 0 ? 1 : 0,
      }};
    }}
    startBtn.addEventListener('click', () => {{
      phase += 1;
      stateEl.setAttribute('data-game-state', 'playing');
      stateEl.textContent = 'playing';
      draw();
    }});
    canvas.addEventListener('click', () => {{
      phase += 1;
      stateEl.setAttribute('data-game-state', 'playing');
      stateEl.textContent = 'playing #' + phase;
      draw();
    }});
    draw();
  </script>
</body></html>
""",
                encoding="utf-8",
            )
            live_res = integ_runtime.verify_workspace_playability(ws, engine_plugin_id="html5-web")
            self.assertEqual(live_res["engine_plugin_id"], "html5-web")
            if not live_res["skipped"]:
                self.assertTrue(live_res["ok"], live_res)
                self.assertTrue(all(live_res["checks"].values()), live_res["checks"])
                self.assertEqual(live_res["failures"], [])

    def test_godot4_verify_catches_incomplete_workspace_and_passes_valid_workspace(self) -> None:
        # 1. Missing project.godot / scene / script
        with tempfile.TemporaryDirectory(prefix="se_godot_empty_") as tmp:
            res = integ_runtime.verify_workspace_playability(Path(tmp), engine_plugin_id="godot4-2d")
            self.assertEqual(res["engine_plugin_id"], "godot4-2d")
            self.assertFalse(res["skipped"])
            self.assertFalse(res["ok"])
            self.assertFalse(res["checks"]["project_godot_exists"])
            self.assertFalse(res["checks"]["main_scene_exists"])
            self.assertFalse(res["checks"]["main_script_exists"])
            self.assertTrue(res["failures"])

        # 2. Has project.godot + scene + script, but missing hooks and media wiring
        with tempfile.TemporaryDirectory(prefix="se_godot_stub_") as tmp:
            ws = Path(tmp)
            game = ws / "game"
            (game / "scenes").mkdir(parents=True, exist_ok=True)
            (game / "src").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "art").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "audio").mkdir(parents=True, exist_ok=True)
            (game / "project.godot").write_text(
                'config_version=5\n[application]\nrun/main_scene="res://scenes/main.tscn"\n',
                encoding="utf-8",
            )
            (game / "scenes" / "main.tscn").write_text(
                '[gd_scene load_steps=2 format=3]\n'
                '[ext_resource type="Script" path="res://src/main.gd" id="1"]\n'
                '[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n',
                encoding="utf-8",
            )
            (game / "src" / "main.gd").write_text("extends Node2D\nfunc _ready() -> void:\n\tpass\n", encoding="utf-8")
            (game / "assets" / "art" / "hero.svg").write_text(_TINY_SVG, encoding="utf-8")
            (game / "assets" / "audio" / "hit.wav").write_bytes(_tiny_wav_bytes())

            res = integ_runtime.verify_workspace_playability(ws, engine_plugin_id="godot4-2d")
            self.assertFalse(res["ok"], res)
            self.assertTrue(res["checks"]["project_godot_exists"])
            self.assertTrue(res["checks"]["main_scene_exists"])
            self.assertTrue(res["checks"]["main_script_exists"])
            self.assertFalse(res["checks"]["entry_hooks_present"])
            self.assertFalse(res["checks"]["art_assets_wired"])
            self.assertFalse(res["checks"]["audio_assets_wired"])

        # 3. Valid Godot 4 workspace with Sprite2D + AudioStreamPlayer + _process + se_state + se_drive
        with tempfile.TemporaryDirectory(prefix="se_godot_valid_") as tmp:
            ws = Path(tmp)
            game = ws / "game"
            (game / "scenes").mkdir(parents=True, exist_ok=True)
            (game / "src").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "art").mkdir(parents=True, exist_ok=True)
            (game / "assets" / "audio").mkdir(parents=True, exist_ok=True)
            (game / "project.godot").write_text(
                'config_version=5\n[application]\nrun/main_scene="res://scenes/main.tscn"\n',
                encoding="utf-8",
            )
            (game / "scenes" / "main.tscn").write_text(
                '[gd_scene load_steps=2 format=3]\n'
                '[ext_resource type="Script" path="res://src/main.gd" id="1"]\n'
                '[node name="Main" type="Node2D"]\nscript = ExtResource("1")\n',
                encoding="utf-8",
            )
            (game / "src" / "main.gd").write_text(
                "extends Node2D\n"
                'var se_state: String = "playing"\n'
                "var _elapsed: float = 0.0\n"
                "var _sprite: Sprite2D\n"
                "var _sfx: AudioStreamPlayer\n"
                "func _ready() -> void:\n"
                "\t_sprite = Sprite2D.new()\n"
                "\tadd_child(_sprite)\n"
                "\t_sfx = AudioStreamPlayer.new()\n"
                "\tadd_child(_sfx)\n"
                "\tif ResourceLoader.exists(\"res://assets/art/hero.svg\"):\n"
                "\t\t_sprite.texture = load(\"res://assets/art/hero.svg\")\n"
                "\tif ResourceLoader.exists(\"res://assets/audio/hit.wav\"):\n"
                "\t\t_sfx.stream = load(\"res://assets/audio/hit.wav\")\n"
                "func _process(delta: float) -> void:\n"
                "\t_elapsed += delta\n"
                "func se_drive(action: String) -> void:\n"
                '\tif action == "finish":\n'
                '\t\tse_state = "won"\n',
                encoding="utf-8",
            )
            (game / "assets" / "art" / "hero.svg").write_text(_TINY_SVG, encoding="utf-8")
            (game / "assets" / "audio" / "hit.wav").write_bytes(_tiny_wav_bytes())

            res = integ_runtime.verify_workspace_playability(ws, engine_plugin_id="godot4-2d")
            self.assertEqual(res["engine_plugin_id"], "godot4-2d")
            self.assertFalse(res["skipped"])
            self.assertTrue(res["ok"], res)
            self.assertTrue(all(res["checks"].values()), res["checks"])
            self.assertEqual(res["failures"], [])


if __name__ == "__main__":
    unittest.main()

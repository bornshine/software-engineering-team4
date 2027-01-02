"""Item 46 Phase 1B：8 项 0-Token L1 确定性视觉硬门、CDP 关键帧采集与
render_mode 探针语义升级的离线/真实浏览器定向回归。"""

from __future__ import annotations

import base64
import copy
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from se_contracts.visual_checks import (
    VISUAL_CHECK_ORDER,
    decode_png_rgba,
    encode_png_rgba,
    evaluate_visual_l1_checks,
    should_block_qa_final_visual,
    visual_gate_v1_enabled,
)
from se_contracts.visual_contract import compile_visual_style_contract

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = compile_visual_style_contract({"render_mode": "procedural_vector"})
PALETTE = CONTRACT["palette_tokens"]


def _find_browser() -> str:
    from execution_plane.html_release_entry import _browser_executable

    try:
        return str(_browser_executable(None) or "")
    except Exception:
        return ""


BROWSER = _find_browser()


def _hex_rgb(color: str):
    text = str(color).lstrip("#")
    return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)


def _make_png(width: int, height: int, bg_color: str, rects) -> bytes:
    bg = _hex_rgb(bg_color)
    buf = bytearray(bytes((*bg, 255)) * (width * height))
    for x, y, w, h, color in rects:
        px = max(0, int(x))
        py = max(0, int(y))
        pw = max(0, min(width - px, int(w)))
        ph = max(0, min(height - py, int(h)))
        if pw <= 0 or ph <= 0:
            continue
        pixel = bytes((*_hex_rgb(color), 255)) * pw
        for row in range(py, py + ph):
            off = (row * width + px) * 4
            buf[off:off + pw * 4] = pixel
    return encode_png_rgba(width, height, bytes(buf))


def _png_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


_W, _H = 160, 90
_STAGE_RECT = {"x": 0, "y": 0, "width": 1280, "height": 720}
_VIEWPORT = {"width": 1280, "height": 720}


def _default_texts():
    return [
        {
            "tag": "h1", "selector": "h1", "text": "高对比样板",
            "color": PALETTE["ink_primary"],
            "effectiveBackgroundColor": PALETTE["page_bg"],
            "backgroundColor": "#00000000",
            "fontSize": 22, "fontWeight": "700",
            "rect": {"x": 24, "y": 12, "width": 220, "height": 32},
            "clipped": False,
        },
        {
            "tag": "button", "selector": "button.start", "text": "开始游戏",
            "color": PALETTE["page_bg"],
            "effectiveBackgroundColor": PALETTE["accent_primary"],
            "backgroundColor": PALETTE["accent_primary"],
            "fontSize": 16, "fontWeight": "400",
            "rect": {"x": 40, "y": 620, "width": 140, "height": 42},
            "clipped": False,
        },
        {
            "tag": "div", "selector": "#log", "text": "准备就绪",
            "color": PALETTE["ink_muted"],
            "effectiveBackgroundColor": PALETTE["page_bg"],
            "backgroundColor": "#00000000",
            "fontSize": 16, "fontWeight": "400",
            "rect": {"x": 300, "y": 640, "width": 180, "height": 24},
            "clipped": False,
        },
    ]


def _default_controls():
    return [
        {"tag": "button", "selector": "[data-testid=\"game-start\"]", "label": "开始游戏",
         "rect": {"x": 40, "y": 620, "width": 140, "height": 42}},
        {"tag": "button", "selector": "[data-input-id=\"IN_ACT\"]", "label": "操作",
         "rect": {"x": 200, "y": 620, "width": 120, "height": 42}},
    ]


def _default_backgrounds():
    return [
        {"tag": "body", "selector": "body", "color": PALETTE["page_bg"],
         "rect": {"x": 0, "y": 0, "width": 1280, "height": 720}},
        {"tag": "div", "selector": ".hud", "color": PALETTE["surface_card"],
         "rect": {"x": 0, "y": 0, "width": 1280, "height": 56}},
        {"tag": "canvas", "selector": "#game-canvas", "color": PALETTE["stage_bg"],
         "rect": {"x": 0, "y": 60, "width": 1280, "height": 640}},
    ]


def _default_drawn():
    return [
        {
            "id": "HERO", "file": "game/assets/art/hero.svg",
            "naturalW": 64, "naturalH": 64, "drawnW": 96, "drawnH": 96,
            "layer": "core_entities", "lifecycle": "permanent",
            "aspectDistortion": 1.0,
        }
    ]


def _default_art_index():
    return {
        "items": [
            {
                "asset_id": "STAMP_MISS",
                "file": "game/assets/art/stamp_miss.svg",
                "kind": "overlay",
                "variant": "stamp_miss",
                "lifecycle": "event_transient",
            },
            {
                "asset_id": "FLASH_OVERLAY",
                "file": "game/assets/art/flash_overlay.svg",
                "kind": "overlay",
                "variant": "flash_overlay",
            },
            {
                "asset_id": "HERO",
                "file": "game/assets/art/hero.svg",
                "kind": "sprite",
                "binds": {"state_id": "ST_PHASE", "value": 1},
                "lifecycle": "state_bound",
            },
        ]
    }


def _pattern_ready():
    return _make_png(_W, _H, PALETTE["stage_bg"], [
        (10, 10, 40, 30, PALETTE["accent_secondary"]),
        (70, 30, 30, 30, PALETTE["accent_highlight"]),
    ])


def _pattern_playing():
    return _make_png(_W, _H, PALETTE["stage_bg"], [
        (10, 10, 40, 30, PALETTE["accent_secondary"]),
        (60, 20, 60, 50, PALETTE["accent_primary"]),
    ])


def _pattern_feedback():
    return _make_png(_W, _H, PALETTE["stage_bg"], [
        (10, 10, 40, 30, PALETTE["accent_secondary"]),
        (60, 20, 60, 50, PALETTE["accent_primary"]),
        (105, 10, 35, 70, PALETTE["accent_highlight"]),
    ])


def _pattern_terminal():
    return _make_png(_W, _H, PALETTE["stage_bg"], [
        (20, 20, 120, 50, PALETTE["accent_primary"]),
        (45, 35, 70, 20, PALETTE["ink_primary"]),
    ])


def _frame(state, png, *, drawn=None, texts=None, controls=None, backgrounds=None, dom_extra=None):
    dom = {
        "viewport": dict(_VIEWPORT),
        "pageBackgroundColor": PALETTE["page_bg"],
        "stageRect": dict(_STAGE_RECT),
        "game_state": state,
        "texts": _default_texts() if texts is None else texts,
        "controls": _default_controls() if controls is None else controls,
        "background_regions": _default_backgrounds() if backgrounds is None else backgrounds,
        "drawimage_probe": [],
        "telemetry_drawn_assets": [],
    }
    if dom_extra:
        dom.update(dom_extra)
    return {
        "state": state,
        "path": "",
        "png_base64": _png_b64(png),
        "width": _W,
        "height": _H,
        "sha256": "",
        "dom_telemetry": dom,
        "drawn_assets": _default_drawn() if drawn is None else drawn,
        "canvas_stats": {"stage_rect": dict(_STAGE_RECT)},
    }


def _clean_bundle():
    return {
        "schema_version": "visual_capture/v1",
        "engine": "html5-web",
        "captured": True,
        "skip_reason": "",
        "frames": [
            _frame("ready", _pattern_ready()),
            _frame("playing", _pattern_playing()),
            _frame("feedback", _pattern_feedback()),
            _frame("terminal", _pattern_terminal()),
        ],
        "viewport": dict(_VIEWPORT),
        "elapsed_ms": 12.0,
        "warnings": [],
    }


def _record(report, check_id):
    rec = report.record(check_id)
    if rec is None:
        raise AssertionError(f"missing check record {check_id}")
    return rec


class VisualChecksOfflineTests(unittest.TestCase):
    def test_png_pure_python_roundtrip_and_stats(self) -> None:
        png = _make_png(32, 20, "#F4F3EF", [(4, 4, 16, 10, "#2E6F7E")])
        w, h, rgba = decode_png_rgba(png, prefer_pillow=False)
        self.assertEqual((w, h), (32, 20))
        self.assertEqual(len(rgba), 32 * 20 * 4)
        from se_contracts.visual_checks import analyze_png_bytes

        stats_py = analyze_png_bytes(png, None, None, prefer_pillow=False)
        stats_pil = analyze_png_bytes(png, None, None, prefer_pillow=True)
        self.assertAlmostEqual(stats_py["non_bg_ratio"], stats_pil["non_bg_ratio"], places=5)
        self.assertGreater(stats_py["non_bg_ratio"], 0.2)

    def test_all_eight_checks_pass_on_clean_bundle(self) -> None:
        bundle = _clean_bundle()
        report = evaluate_visual_l1_checks(
            bundle,
            visual_style_contract=CONTRACT,
            art_index=_default_art_index(),
        )
        self.assertTrue(report.captured)
        self.assertTrue(report.passed, report.failed_checks)
        self.assertEqual([r.check_id for r in report.check_records], list(VISUAL_CHECK_ORDER))
        for rec in report.check_records:
            self.assertTrue(rec.passed, (rec.check_id, rec.violations))

    def test_non_blank_rejects_solid_dead_stage(self) -> None:
        bundle = _clean_bundle()
        solid = _make_png(_W, _H, PALETTE["stage_bg"], [])
        bundle["frames"][0] = _frame("ready", solid)
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.NON_BLANK")
        self.assertFalse(rec.passed)
        self.assertTrue(any(v.get("code") == "blank_or_solid_stage" for v in rec.violations))
        self.assertIn("VIS.NON_BLANK", report.failed_checks)

    def test_contrast_rejects_invisible_dark_on_dark_text(self) -> None:
        bundle = _clean_bundle()
        texts = _default_texts()
        texts.append({
            "tag": "h1", "selector": ".hidden-title", "text": "暗底暗字",
            "color": "#1B2A30", "effectiveBackgroundColor": "#171F2A",
            "backgroundColor": "#171F2A", "fontSize": 18, "fontWeight": "700",
            "rect": {"x": 400, "y": 20, "width": 160, "height": 24}, "clipped": False,
        })
        bundle["frames"][0]["dom_telemetry"]["texts"] = texts
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.CONTRAST_WCAG")
        self.assertFalse(rec.passed)
        hit = next(v for v in rec.violations if v.get("selector") == ".hidden-title")
        self.assertLess(hit["ratio"], 1.5)
        self.assertEqual(hit["color"], "#1B2A30")
        self.assertEqual(hit["background"], "#171F2A")

    def test_aspect_and_scale_rejects_stretched_and_tiny_assets(self) -> None:
        bundle = _clean_bundle()
        stretched = [{
            "id": "STAMP", "file": "game/assets/art/stamp_miss.svg",
            "naturalW": 96, "naturalH": 96, "drawnW": 960, "drawnH": 540,
            "layer": "core_entities", "lifecycle": "state_bound",
        }]
        bundle["frames"][0]["drawn_assets"] = stretched
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.ASPECT_AND_SCALE")
        self.assertFalse(rec.passed)
        viol = next(v for v in rec.violations if v.get("code") == "aspect_distortion")
        self.assertAlmostEqual(viol["distortion"], 1.7778, places=3)
        self.assertGreater(viol["distortion"], 1.45)

        tiny_bundle = _clean_bundle()
        tiny_bundle["frames"][0]["drawn_assets"] = [{
            "id": "PIXEL", "file": "game/assets/art/pixel.svg",
            "naturalW": 1, "naturalH": 1, "drawnW": 1, "drawnH": 1,
            "layer": "core_entities", "lifecycle": "permanent",
        }]
        tiny_report = evaluate_visual_l1_checks(
            tiny_bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        tiny_rec = _record(tiny_report, "VIS.ASPECT_AND_SCALE")
        self.assertFalse(tiny_rec.passed)
        self.assertTrue(any(v.get("code") == "drawn_size_too_small" for v in tiny_rec.violations))

    def test_transient_leak_rejects_overlay_on_ready_frame(self) -> None:
        clean = evaluate_visual_l1_checks(
            _clean_bundle(), visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        self.assertTrue(_record(clean, "VIS.TRANSIENT_LEAK").passed)
        bundle = _clean_bundle()
        bundle["frames"][0]["drawn_assets"] = [
            *_default_drawn(),
            {
                "id": "STAMP_MISS", "file": "game/assets/art/stamp_miss.svg",
                "naturalW": 96, "naturalH": 96, "drawnW": 96, "drawnH": 96,
                "layer": "motion_vfx", "lifecycle": "unknown",
            },
        ]
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.TRANSIENT_LEAK")
        self.assertFalse(rec.passed)
        self.assertTrue(any(v.get("asset_id") == "STAMP_MISS" for v in rec.violations))

    def test_state_visual_diff_rejects_static_frames(self) -> None:
        bundle = _clean_bundle()
        bundle["frames"][1] = _frame("playing", _pattern_ready())
        bundle["frames"][2] = _frame("feedback", _pattern_ready())
        bundle["frames"][3] = _frame("terminal", _pattern_ready())
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.STATE_VISUAL_DIFF")
        self.assertFalse(rec.passed)
        pairs = {v.get("pair"): v for v in rec.violations}
        self.assertIn("ready->playing", pairs)
        self.assertEqual(pairs["ready->playing"].get("code"), "state_visual_diff_too_small")

    def test_no_overlap_or_clip_rejects_overlap_out_of_viewport_and_clip(self) -> None:
        bundle = _clean_bundle()
        controls = [
            {"label": "A", "rect": {"x": 40, "y": 620, "width": 200, "height": 42}},
            {"label": "B", "rect": {"x": 120, "y": 620, "width": 200, "height": 42}},
            {"label": "C", "rect": {"x": 1200, "y": 700, "width": 160, "height": 40}},
        ]
        texts = _default_texts()
        texts.append({
            "tag": "span", "selector": ".clip", "text": "被截断的文本",
            "color": PALETTE["ink_primary"],
            "effectiveBackgroundColor": PALETTE["page_bg"],
            "fontSize": 14, "fontWeight": "400",
            "rect": {"x": 300, "y": 100, "width": 80, "height": 20},
            "clipped": True,
        })
        bundle["frames"][0]["dom_telemetry"]["controls"] = controls
        bundle["frames"][0]["dom_telemetry"]["texts"] = texts
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.NO_OVERLAP_OR_CLIP")
        self.assertFalse(rec.passed)
        codes = {v.get("code") for v in rec.violations}
        self.assertIn("controls_overlap", codes)
        self.assertIn("control_out_of_viewport", codes)
        self.assertIn("text_clipped_or_overflow", codes)

    def test_palette_coherence_rejects_dark_bar_on_light_paper_theme(self) -> None:
        clean = evaluate_visual_l1_checks(
            _clean_bundle(), visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        self.assertTrue(_record(clean, "VIS.PALETTE_COHERENCE").passed)
        bundle = _clean_bundle()
        backgrounds = _default_backgrounds()
        backgrounds.append({
            "tag": "header", "selector": ".hud.dark",
            "color": "#171F2A",
            "rect": {"x": 0, "y": 0, "width": 960, "height": 56},
        })
        bundle["frames"][0]["dom_telemetry"]["background_regions"] = backgrounds
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.PALETTE_COHERENCE")
        self.assertFalse(rec.passed)
        hit = next(v for v in rec.violations if v.get("color") == "#171F2A")
        self.assertTrue(hit.get("top_chrome"))
        self.assertEqual(hit.get("theme_polarity"), "light")

    def test_no_raw_engine_tokens_ignores_sr_only_and_rejects_visible(self) -> None:
        clean_bundle = _clean_bundle()
        clean_bundle["frames"][0]["dom_telemetry"]["texts"].append({
            "tag": "output", "selector": "[data-testid=\"game-state\"]",
            "text": "READY", "color": PALETTE["ink_primary"],
            "effectiveBackgroundColor": PALETTE["page_bg"],
            "fontSize": 12, "fontWeight": "400",
            "rect": {"x": 10, "y": 10, "width": 40, "height": 12},
            "clipped": False, "sr_only": True,
        })
        clean = evaluate_visual_l1_checks(
            clean_bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        self.assertTrue(_record(clean, "VIS.NO_RAW_ENGINE_TOKENS").passed)

        bundle = _clean_bundle()
        texts = bundle["frames"][0]["dom_telemetry"]["texts"]
        texts.append({
            "tag": "div", "selector": ".bad-state", "text": "READY",
            "color": PALETTE["ink_primary"],
            "effectiveBackgroundColor": PALETTE["page_bg"],
            "fontSize": 14, "fontWeight": "400",
            "rect": {"x": 300, "y": 40, "width": 60, "height": 20},
            "clipped": False,
        })
        texts.append({
            "tag": "div", "selector": ".bad-symbol", "text": "ST_SCORE NaN",
            "color": PALETTE["ink_primary"],
            "effectiveBackgroundColor": PALETTE["page_bg"],
            "fontSize": 14, "fontWeight": "400",
            "rect": {"x": 400, "y": 40, "width": 100, "height": 20},
            "clipped": False,
        })
        report = evaluate_visual_l1_checks(
            bundle, visual_style_contract=CONTRACT, art_index=_default_art_index()
        )
        rec = _record(report, "VIS.NO_RAW_ENGINE_TOKENS")
        self.assertFalse(rec.passed)
        tokens = {v.get("token") for v in rec.violations}
        self.assertIn("READY", tokens)
        self.assertIn("ST_SCORE", tokens)
        self.assertIn("NaN", tokens)


class VisualGateIntegrationTests(unittest.TestCase):
    def test_qa_final_visual_blocking_is_real_and_legacy_mock_safe(self) -> None:
        report = {
            "enabled": True,
            "explicit_contract": True,
            "captured": True,
            "failed_checks": ["VIS.CONTRAST_WCAG"],
        }
        self.assertTrue(should_block_qa_final_visual(
            report, verification_mode="real", legacy_plan=False
        ))
        self.assertFalse(should_block_qa_final_visual(
            report, verification_mode="mock", legacy_plan=False
        ))
        self.assertFalse(should_block_qa_final_visual(
            report, verification_mode="real", legacy_plan=True
        ))
        self.assertFalse(should_block_qa_final_visual(
            {**report, "explicit_contract": False}, verification_mode="real", legacy_plan=False
        ))
        self.assertFalse(should_block_qa_final_visual(
            {**report, "captured": False}, verification_mode="real", legacy_plan=False
        ))
        self.assertFalse(should_block_qa_final_visual(
            {**report, "enabled": False}, verification_mode="real", legacy_plan=False
        ))
        self.assertFalse(should_block_qa_final_visual(
            {**report, "failed_checks": []}, verification_mode="real", legacy_plan=False
        ))

    def test_visual_gate_feature_switch_defaults_on(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_VISUAL_GATE_V1", None)
            self.assertTrue(visual_gate_v1_enabled())
        with mock.patch.dict(os.environ, {"SE_VISUAL_GATE_V1": "0"}):
            self.assertFalse(visual_gate_v1_enabled())
        with mock.patch.dict(os.environ, {"SE_VISUAL_GATE_V1": "1"}):
            self.assertTrue(visual_gate_v1_enabled())

    def test_default_engine_plugin_capture_hook_is_backward_compatible(self) -> None:
        from engine_plugins.contracts import (
            EnginePluginManifest,
            GameEnginePlugin,
            VisualCaptureBundle,
        )
        from se_contracts.schemas import TechProfile

        class _DummyPlugin(GameEnginePlugin):
            def manifest(self) -> EnginePluginManifest:
                return EnginePluginManifest(plugin_id="dummy-engine", name="Dummy Engine")

            def build_tech_profile(self, bundle, *, engine_config=None) -> TechProfile:
                return TechProfile(engine_plugin_id="dummy-engine")

        bundle = _DummyPlugin().capture_visual_frames(Path("."))
        self.assertIsInstance(bundle, VisualCaptureBundle)
        self.assertFalse(bundle.captured)
        self.assertEqual(bundle.skip_reason, "not_implemented")
        self.assertEqual(bundle.engine, "dummy-engine")


def _write_project(root: Path, index_html: str, *, with_art_asset: bool = True) -> None:
    game = root / "game"
    game.mkdir(parents=True, exist_ok=True)
    (game / "index.html").write_text(index_html, encoding="utf-8")
    if with_art_asset:
        art = game / "assets" / "art"
        art.mkdir(parents=True, exist_ok=True)
        (art / "unused.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
            '<rect width="64" height="64" fill="#2E6F7E"/></svg>',
            encoding="utf-8",
        )


_PROCEDURAL_CANVAS_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Procedural Canvas</title>
<style>
  html, body { margin: 0; background: #f4f3ef; color: #1f2628; font-family: sans-serif; }
  #hud { padding: 12px; }
  button { padding: 8px 16px; font-size: 14px; }
  #game-canvas { display: block; width: 320px; height: 180px; margin: 8px; }
</style></head><body>
<div id="hud">分数 <span id="score">0</span></div>
<button data-testid="game-start" type="button">开始</button>
<output data-testid="game-state" data-game-state="ready">准备</output>
<canvas id="game-canvas" width="160" height="90"></canvas>
<script>
const canvas = document.getElementById('game-canvas');
const ctx = canvas.getContext('2d');
const stateEl = document.querySelector('[data-testid="game-state"]');
let phase = 'ready';
function draw() {
  ctx.fillStyle = '#ecebe5';
  ctx.fillRect(0, 0, 160, 90);
  ctx.fillStyle = '#2e6f7e';
  ctx.fillRect(10, 10, 50, 30);
  ctx.fillStyle = '#4a7d6b';
  if (phase === 'ready') ctx.fillRect(70, 20, 30, 30);
  else ctx.fillRect(70, 20, 70, 50);
}
draw();
document.querySelector('[data-testid="game-start"]').addEventListener('click', () => {
  phase = 'playing';
  stateEl.setAttribute('data-game-state', 'playing');
  stateEl.textContent = '进行中';
  document.getElementById('score').textContent = '1';
  draw();
});
</script></body></html>"""


_RASTER_ANTI_CHEAT_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Raster Sprite</title>
<style>
  html, body { margin: 0; background: #f4f3ef; color: #1f2628; font-family: sans-serif; }
  #hud { padding: 12px; }
  button { padding: 8px 16px; font-size: 14px; }
  #game-canvas { display: block; width: 320px; height: 180px; margin: 8px; }
</style></head><body>
<div id="hud">分数 <span id="score">0</span></div>
<button data-testid="game-start" type="button">开始</button>
<output data-testid="game-state" data-game-state="ready">准备</output>
<canvas id="game-canvas" width="160" height="90"></canvas>
<script>
const canvas = document.getElementById('game-canvas');
const ctx = canvas.getContext('2d');
const stateEl = document.querySelector('[data-testid="game-state"]');
const img = new Image();
let loaded = false;
let phase = 'ready';
const fakeTiny = __FAKE_TINY__;
function draw() {
  ctx.fillStyle = '#ecebe5';
  ctx.fillRect(0, 0, 160, 90);
  if (loaded) {
    ctx.drawImage(img, 20, 20, 32, 32);
    window.__SE_RUNTIME_TELEMETRY__ = {
      loadedSvgCount: 1, renderedSvgCount: 1,
      audioRegisteredCount: 0, audioLoadedCount: 0, audioDecodedCount: 0, audioPlayedCount: 0,
      drawnAssets: fakeTiny
        ? [{ id: 'CHEAT', file: 'game/assets/art/hero.svg', naturalW: 1, naturalH: 1, drawnW: 1, drawnH: 1, layer: 'core_entities' }]
        : [{ id: 'HERO', file: 'game/assets/art/hero.svg', naturalW: 64, naturalH: 64, drawnW: 32, drawnH: 32, layer: 'core_entities' }],
    };
  }
}
img.onload = () => { loaded = true; draw(); };
img.src = './assets/art/hero.svg';
draw();
document.querySelector('[data-testid="game-start"]').addEventListener('click', () => {
  phase = 'playing';
  stateEl.setAttribute('data-game-state', 'playing');
  stateEl.textContent = '进行中';
  document.getElementById('score').textContent = '1';
  ctx.fillStyle = '#2e6f7e';
  ctx.fillRect(80, 40, 50, 30);
});
</script></body></html>"""


@unittest.skipUnless(BROWSER, "当前主机未安装可用于真实浏览器验收的 Chromium/Edge 浏览器。")
class VisualProbeRenderModeTests(unittest.TestCase):
    def test_procedural_vector_uses_canvas_substance_instead_of_forced_svg(self) -> None:
        from execution_plane.html_release_entry import probe_html_playability

        with tempfile.TemporaryDirectory(prefix="item46b-probe-proc-") as tmp:
            root = Path(tmp)
            _write_project(root, _PROCEDURAL_CANVAS_HTML, with_art_asset=True)
            procedural = probe_html_playability(
                root,
                browser_executable=BROWSER,
                wait_after_input_ms=300,
                visual_style_contract={"render_mode": "procedural_vector"},
            )
            self.assertTrue(procedural["checks"]["art_assets_rendered"], procedural)
            self.assertTrue(procedural["ok"], procedural["failures"])
            self.assertEqual(
                procedural["details"]["visual_style_contract_render_mode"],
                "procedural_vector",
            )
            # 未提供契约的老口径保持：有 art 资产但未绘制 SVG/图片即 FAIL。
            legacy = probe_html_playability(
                root,
                browser_executable=BROWSER,
                wait_after_input_ms=300,
                visual_style_contract={"render_mode": "raster_sprite"},
            )
            self.assertFalse(legacy["checks"]["art_assets_rendered"], legacy)
            self.assertFalse(legacy["ok"], legacy)

    def test_raster_sprite_keeps_external_asset_gate_and_blocks_tiny_drawn_assets(self) -> None:
        from execution_plane.html_release_entry import probe_html_playability

        with tempfile.TemporaryDirectory(prefix="item46b-probe-raster-") as tmp:
            root = Path(tmp)
            html = _RASTER_ANTI_CHEAT_HTML.replace("__FAKE_TINY__", "true")
            _write_project(root, html, with_art_asset=True)
            (root / "game" / "assets" / "art" / "hero.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
                '<rect width="64" height="64" fill="#2E6F7E"/></svg>',
                encoding="utf-8",
            )
            cheat = probe_html_playability(
                root,
                browser_executable=BROWSER,
                wait_after_input_ms=300,
                visual_style_contract={"render_mode": "raster_sprite"},
            )
            self.assertFalse(cheat["checks"]["art_assets_rendered"], cheat)
            self.assertFalse(cheat["details"]["anti_pixel_guard_ok"])
            self.assertTrue(cheat["checks"]["no_failed_assets"], cheat)

        with tempfile.TemporaryDirectory(prefix="item46b-probe-raster-ok-") as tmp:
            root = Path(tmp)
            html = _RASTER_ANTI_CHEAT_HTML.replace("__FAKE_TINY__", "false")
            _write_project(root, html, with_art_asset=True)
            (root / "game" / "assets" / "art" / "hero.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
                '<rect width="64" height="64" fill="#2E6F7E"/></svg>',
                encoding="utf-8",
            )
            ok = probe_html_playability(
                root,
                browser_executable=BROWSER,
                wait_after_input_ms=300,
                visual_style_contract={"render_mode": "raster_sprite"},
            )
            self.assertTrue(ok["checks"]["art_assets_rendered"], ok)
            self.assertTrue(ok["details"]["anti_pixel_guard_ok"], ok)

    def test_procedural_vector_backward_compat_with_external_art_and_blank_canvas_fail(self) -> None:
        """默认 procedural_vector 下：真实外部美术渲染向后兼容；纯空壳 canvas 仍失败。"""
        from execution_plane.html_release_entry import probe_html_playability

        def html(external_img: bool) -> str:
            img = '<img id="hero" src="./assets/art/unused.svg" width="32" height="32" alt="hero">' if external_img else ""
            return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>Compat</title>
<style>
  html, body {{ margin: 0; background: #1f2428; color: #f3ede0; font-family: sans-serif; }}
  #game-canvas {{ display: block; }}
</style></head><body>
<button data-testid="game-start" type="button">开始</button>
<output data-testid="game-state" data-game-state="playing">正在进行</output>
{img}
<canvas id="game-canvas" width="320" height="180"></canvas>
<script>
const canvas = document.getElementById('game-canvas');
const ctx = canvas.getContext('2d');
function draw(label, bg) {{
  ctx.fillStyle = bg; ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = '#f3ede0'; ctx.font = '14px sans-serif'; ctx.fillText(label, 12, 24);
}}
draw('playing', '#1f2428');
document.querySelector('[data-testid="game-start"]').addEventListener('click', (event) => {{
  if (!event.isTrusted) return;
  const out = document.querySelector('[data-testid="game-state"]');
  out.textContent = '已通关'; out.setAttribute('data-game-state', 'won');
  draw('won', '#2c5e3b');
}});
</script></body></html>"""

        with tempfile.TemporaryDirectory(prefix="item46b-probe-compat-ok-") as tmp:
            root = Path(tmp)
            _write_project(root, html(True), with_art_asset=True)
            compat = probe_html_playability(
                root,
                browser_executable=BROWSER,
                wait_after_input_ms=250,
                visual_style_contract={"render_mode": "procedural_vector"},
            )
            self.assertTrue(compat["checks"]["art_assets_rendered"], compat)
            self.assertTrue(compat["ok"], compat["failures"])

        with tempfile.TemporaryDirectory(prefix="item46b-probe-compat-fail-") as tmp:
            root = Path(tmp)
            _write_project(root, html(False), with_art_asset=False)
            blank = probe_html_playability(
                root,
                browser_executable=BROWSER,
                wait_after_input_ms=250,
                visual_style_contract={"render_mode": "procedural_vector"},
            )
            self.assertFalse(blank["checks"]["art_assets_rendered"], blank)
            self.assertFalse(blank["ok"], blank)
            self.assertTrue(
                any("Canvas 无实质非空视觉内容" in msg for msg in blank["failures"]),
                blank["failures"],
            )


def _clean_capture_html() -> str:
    p = PALETTE
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>高对比样板</title><style>
html,body{{margin:0;width:100%;height:100%;background:{p['page_bg']};color:{p['ink_primary']};font-family:"Microsoft YaHei",sans-serif;overflow:hidden;}}
body{{display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;}}
.hud{{width:100%;height:56px;background:{p['surface_card']};color:{p['ink_primary']};display:flex;align-items:center;justify-content:center;gap:16px;border-bottom:1px solid {p['surface_border']};box-sizing:border-box;}}
button{{font-size:16px;padding:8px 16px;background:{p['accent_primary']};color:{p['page_bg']};border:none;border-radius:8px;cursor:pointer;}}
#game-canvas{{display:block;width:640px;height:360px;border:1px solid {p['surface_border']};background:{p['stage_bg']};}}
#log{{font-size:16px;color:{p['ink_muted']};}}
.sr-only{{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;}}
</style></head><body>
<div class="hud"><h1 style="margin:0;font-size:22px;">高对比样板</h1><button data-testid="game-start" type="button">开始游戏</button><button id="act" data-input-id="IN_ACT" type="button">操作</button></div>
<canvas id="game-canvas" width="640" height="360"></canvas>
<div id="log">准备就绪</div>
<output data-testid="game-state" data-game-state="ready" class="sr-only">准备</output>
<script>
const canvas=document.getElementById('game-canvas'); const ctx=canvas.getContext('2d');
let state='ready'; let step=0; let heroReady=false;
const hero=new Image(); hero.onload=()=>{{ heroReady=true; draw(); }}; hero.src='./assets/art/hero.svg';
function draw(){{
  ctx.fillStyle='{p['stage_bg']}'; ctx.fillRect(0,0,640,360);
  ctx.fillStyle='{p['accent_secondary']}'; ctx.fillRect(40,40,160,120);
  ctx.fillStyle='{p['accent_highlight']}'; ctx.beginPath(); ctx.arc(140,230,54,0,Math.PI*2); ctx.fill();
  if(state==='playing'){{ ctx.fillStyle='{p['accent_primary']}'; ctx.fillRect(300,70,200,180); }}
  if(state==='won'){{ ctx.fillStyle='{p['accent_primary']}'; ctx.fillRect(70,70,500,210); ctx.fillStyle='{p['ink_primary']}'; ctx.fillRect(180,140,280,70); }}
  if(step>0 && state==='playing'){{ ctx.fillStyle='{p['accent_highlight']}'; ctx.fillRect(420,50,130,260); }}
  if(heroReady){{ ctx.drawImage(hero,520,300,96,96); }}
  window.__SE_RUNTIME_TELEMETRY__={{loadedSvgCount: heroReady?1:0, renderedSvgCount: heroReady?1:0, audioRegisteredCount:0, audioLoadedCount:0, audioDecodedCount:0, audioPlayedCount:0}};
}}
function update(){{ const el=document.querySelector('[data-testid="game-state"]'); el.setAttribute('data-game-state', state); el.textContent= state==='ready'?'准备':state==='playing'?'进行':'完成'; document.getElementById('log').textContent='步骤 '+step; }}
document.querySelector('[data-testid="game-start"]').addEventListener('click',()=>{{ if(state==='ready'){{ state='playing'; draw(); update(); }} }});
document.getElementById('act').addEventListener('click',()=>{{ if(state!=='playing') return; step+=1; if(step>=2) state='won'; draw(); update(); }});
draw(); update();
</script></body></html>"""


def _bad_capture_html() -> str:
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>坏样板</title><style>
html,body{margin:0;width:100%;height:100%;background:#f2efe8;color:#1b2a30;font-family:sans-serif;overflow:hidden;}
body{display:flex;flex-direction:column;align-items:center;gap:8px;}
.hud{width:960px;height:56px;background:#171f2a;color:#1b2a30;display:flex;align-items:center;justify-content:center;gap:12px;box-sizing:border-box;}
.hud h1{margin:0;font-size:18px;color:#1b2a30;}
.badge{color:#2b4a54;font-size:14px;}
button{font-size:15px;padding:6px 14px;background:#1f8a5b;color:#ffffff;border:none;}
#game-canvas{display:block;width:640px;height:360px;border:1px solid #2a3444;background:#141b24;}
</style></head><body>
<header class="hud"><h1>信号截获</h1><span class="badge">READY</span><button data-testid="game-start" type="button">开始</button><button id="act" data-input-id="IN_ACT" type="button">操作</button></header>
<canvas id="game-canvas" width="640" height="360"></canvas>
<output data-testid="game-state" data-game-state="ready" style="color:#171f2a;background:#171f2a;">ready</output>
<script>
const canvas=document.getElementById('game-canvas'); const ctx=canvas.getContext('2d');
let state='ready';
const hero=new Image(); const stamp=new Image();
let heroReady=false, stampReady=false;
hero.onload=()=>{ heroReady=true; draw(); }; hero.src='./assets/art/hero.svg';
stamp.onload=()=>{ stampReady=true; draw(); }; stamp.src='./assets/art/stamp.svg';
function draw(){
  ctx.fillStyle='#f2efe8'; ctx.fillRect(0,0,640,360);
  ctx.fillStyle='#2e6f7e'; ctx.fillRect(20,20,120,80);
  if(heroReady){ ctx.drawImage(hero, 20, 120, 640, 360); }
  if(stampReady && state==='ready'){ ctx.drawImage(stamp, 10, 10, 96, 96); }
  if(state==='playing'){ ctx.fillStyle='#1f8a5b'; ctx.fillRect(300,60,200,160); }
  window.__SE_RUNTIME_TELEMETRY__={loadedSvgCount:2, renderedSvgCount:2, audioRegisteredCount:0, audioLoadedCount:0, audioDecodedCount:0, audioPlayedCount:0};
}
function sync(){ const el=document.querySelector('[data-testid="game-state"]'); el.setAttribute('data-game-state', state); el.textContent=state==='ready'?'ready':state==='playing'?'PLAYING':'WON'; }
document.querySelector('[data-testid="game-start"]').addEventListener('click',()=>{ if(state==='ready'){ state='playing'; draw(); sync(); } });
document.getElementById('act').addEventListener('click',()=>{ if(state==='playing'){ state='won'; draw(); sync(); } });
draw(); sync();
</script></body></html>"""


@unittest.skipUnless(BROWSER, "当前主机未安装可用于真实浏览器验收的 Chromium/Edge 浏览器。")
class VisualCaptureRealBrowserTests(unittest.TestCase):
    def test_clean_sample_passes_all_eight_checks(self) -> None:
        from execution_plane.html_release_entry import capture_html_visual_bundle

        with tempfile.TemporaryDirectory(prefix="item46b-clean-browser-") as tmp:
            root = Path(tmp)
            game = root / "game"
            (game / "assets" / "art").mkdir(parents=True)
            (game / "index.html").write_text(_clean_capture_html(), encoding="utf-8")
            (game / "assets" / "art" / "hero.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
                '<rect width="64" height="64" fill="#2E6F7E"/><circle cx="32" cy="32" r="16" fill="#F4F3EF"/></svg>',
                encoding="utf-8",
            )
            bundle = capture_html_visual_bundle(
                game,
                root / "out",
                visual_style_contract=CONTRACT,
                timeout_sec=30,
                browser_executable=BROWSER,
                engine="web-canvas-ts",
            )
            self.assertTrue(bundle.captured, bundle.skip_reason)
            states = [f.state for f in bundle.frames]
            self.assertIn("ready", states)
            self.assertIn("playing", states)
            for frame in bundle.frames:
                self.assertTrue(Path(frame.path).is_file())
                self.assertEqual((frame.width, frame.height), (1280, 720))
            report = evaluate_visual_l1_checks(
                bundle, visual_style_contract=CONTRACT
            )
            self.assertTrue(report.captured)
            self.assertTrue(report.passed, [
                (r.check_id, r.violations[:1]) for r in report.check_records if not r.passed
            ])

    def test_bad_sample_fails_expected_visual_checks(self) -> None:
        from execution_plane.html_release_entry import capture_html_visual_bundle

        with tempfile.TemporaryDirectory(prefix="item46b-bad-browser-") as tmp:
            root = Path(tmp)
            game = root / "game"
            (game / "assets" / "art").mkdir(parents=True)
            (game / "index.html").write_text(_bad_capture_html(), encoding="utf-8")
            svg64 = (
                '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
                '<rect width="64" height="64" fill="#2E6F7E"/></svg>'
            )
            (game / "assets" / "art" / "hero.svg").write_text(svg64, encoding="utf-8")
            (game / "assets" / "art" / "stamp.svg").write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96" viewBox="0 0 96 96">'
                '<circle cx="48" cy="48" r="40" fill="none" stroke="#D94E4E" stroke-width="6"/></svg>',
                encoding="utf-8",
            )
            baseline_contract = compile_visual_style_contract({
                "render_mode": "procedural_vector",
                "palette_tokens": PALETTE,
            })
            bundle = capture_html_visual_bundle(
                game,
                root / "out",
                visual_style_contract=baseline_contract,
                timeout_sec=30,
                browser_executable=BROWSER,
                engine="web-canvas-ts",
            )
            self.assertTrue(bundle.captured, bundle.skip_reason)
            art_index = {
                "items": [{
                    "asset_id": "STAMP_MISS",
                    "file": "game/assets/art/stamp.svg",
                    "kind": "overlay",
                    "variant": "stamp_miss",
                    "lifecycle": "event_transient",
                }]
            }
            report = evaluate_visual_l1_checks(
                bundle,
                visual_style_contract=baseline_contract,
                art_index=art_index,
            )
            expected_failures = {
                "VIS.CONTRAST_WCAG",
                "VIS.ASPECT_AND_SCALE",
                "VIS.TRANSIENT_LEAK",
                "VIS.PALETTE_COHERENCE",
                "VIS.NO_RAW_ENGINE_TOKENS",
            }
            self.assertTrue(
                expected_failures.issubset(set(report.failed_checks)),
                report.failed_checks,
            )
            contrast = _record(report, "VIS.CONTRAST_WCAG")
            self.assertTrue(any(v.get("ratio", 9) < 1.5 for v in contrast.violations))
            aspect = _record(report, "VIS.ASPECT_AND_SCALE")
            self.assertTrue(any(v.get("distortion", 0) > 1.45 for v in aspect.violations))
            transient = _record(report, "VIS.TRANSIENT_LEAK")
            self.assertTrue(transient.violations)
            raw = _record(report, "VIS.NO_RAW_ENGINE_TOKENS")
            self.assertTrue(any(v.get("code") == "raw_engine_state_token" for v in raw.violations))


if __name__ == "__main__":
    unittest.main()

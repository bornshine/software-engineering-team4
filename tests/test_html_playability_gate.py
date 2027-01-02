"""HTML 真实浏览器可玩性硬门（probe_html_playability）定向测试。

使用本机真实无头 Chromium/Edge 浏览器验证：
- 负例（冻结空壳页面）：视口外按钮、静态 canvas、冻结 HUD、未使用的 .svg/.wav 资源必须被拦下。
- 正例（真实可玩微页面）：加载真实 .svg 并绘制、解码/播放真实 .wav 并上报遥测、
  点击后 canvas 动画与 HUD 数值变化、所有按钮在视口内，全部 7 项检查通过。
- 错误检测：未捕获 JS 异常与本地 404 资源请求必须分别触发 no_js_errors=False / no_failed_assets=False。
- run_html_entry(..., verify_playability=True) 集成断言与向后兼容。
"""

from __future__ import annotations

import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

from execution_plane.html_release_entry import (
    _browser_executable,
    probe_html_playability,
    run_html_entry,
)
from execution_plane.release_contract import BrowserCase
from se_contracts.entry_contract import default_html_cases


def _find_browser() -> str | None:
    try:
        return _browser_executable(None)
    except RuntimeError:
        return None


def _minimal_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 400)
    return buf.getvalue()


_MINIMAL_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
    '<circle cx="32" cy="32" r="24" fill="#f59e0b"/>'
    "</svg>"
)

_DEAD_STUB_INDEX = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    body { margin: 0; background: #111; color: #eee; }
    #btn-upgrade { position: fixed; top: -20px; left: 10px; width: 120px; height: 32px; }
    [data-testid="game-start"] { position: fixed; top: 16px; left: 16px; width: 100px; height: 36px; }
    #game-canvas { display: block; margin-top: 64px; width: 320px; height: 180px; }
  </style>
</head>
<body>
  <button data-testid="game-start" type="button">开始</button>
  <button id="btn-upgrade" data-input-id="IN_UPGRADE" type="button">升级</button>
  <div id="hud-time">0.0s</div>
  <div id="hud-coin">0</div>
  <output data-testid="game-state" data-game-state="playing">playing</output>
  <canvas id="game-canvas" width="320" height="180"></canvas>
  <script>
    const canvas = document.getElementById('game-canvas');
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#333';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    // 静态空壳：点击无画布变化、无 HUD 变化、不加载任何 SVG/WAV
    document.querySelector('[data-testid="game-start"]').addEventListener('click', () => {
      canvas.dataset.activeAudio = 'fake_sfx';
    });
  </script>
</body>
</html>
"""

_PLAYABLE_INDEX = """<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    body { margin: 0; background: #101820; color: #fff; font-family: sans-serif; }
    .bar { display: flex; gap: 12px; padding: 12px; align-items: center; }
    button { padding: 8px 16px; }
    #game-canvas { display: block; margin: 12px; border: 1px solid #334155; }
  </style>
</head>
<body>
  <div class="bar">
    <button data-testid="game-start" type="button">开始</button>
    <button id="btn-upgrade" data-input-id="IN_UPGRADE" type="button">升级</button>
    <span id="hud-time">0.0s</span>
    <span id="hud-coin">0</span>
    <output data-testid="game-state" data-game-state="playing">playing</output>
  </div>
  <canvas id="game-canvas" width="480" height="270"></canvas>
  <audio id="sfx-click" preload="auto" src="./assets/audio/click.wav"></audio>
  <script>
    const telemetry = window.__SE_RUNTIME_TELEMETRY__ = {
      loadedSvgCount: 0,
      renderedSvgCount: 0,
      audioDecodedCount: 0,
      audioPlayedCount: 0,
    };
    const canvas = document.getElementById('game-canvas');
    const ctx = canvas.getContext('2d');
    const hudTime = document.getElementById('hud-time');
    const hudCoin = document.getElementById('hud-coin');
    const stateNode = document.querySelector('[data-testid="game-state"]');
    const sprite = new Image();
    sprite.onload = () => {
      telemetry.loadedSvgCount += 1;
      render();
    };
    sprite.src = './assets/art/hero.svg';

    let started = false;
    let startTs = 0;
    let x = 40;
    let coins = 0;

    function render() {
      ctx.fillStyle = '#0f172a';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      if (sprite.complete && sprite.naturalWidth > 0) {
        ctx.drawImage(sprite, x, 90, 64, 64);
        telemetry.renderedSvgCount += 1;
      } else {
        ctx.fillStyle = '#38bdf8';
        ctx.fillRect(x, 90, 48, 48);
      }
    }

    function tick(ts) {
      if (!started) return;
      if (!startTs) startTs = ts;
      const elapsed = (ts - startTs) / 1000;
      x = 40 + Math.sin(elapsed * 5) * 140 + 140;
      hudTime.textContent = elapsed.toFixed(1) + 's';
      hudCoin.textContent = String(coins + Math.floor(elapsed * 10));
      render();
      requestAnimationFrame(tick);
    }

    async function unlockAudio() {
      try {
        const resp = await fetch('./assets/audio/click.wav');
        const buf = await resp.arrayBuffer();
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx) {
          const ac = new AudioCtx();
          await ac.decodeAudioData(buf);
          telemetry.audioDecodedCount += 1;
        }
      } catch (_err) {
        // ignore headless audio device issues
      }
    }

    document.querySelector('[data-testid="game-start"]').addEventListener('click', () => {
      coins += 1;
      hudCoin.textContent = String(coins);
      stateNode.dataset.gameState = 'won';
      stateNode.textContent = 'won';
      if (!started) {
        started = true;
        unlockAudio();
        requestAnimationFrame(tick);
      }
    });

    canvas.addEventListener('click', () => {
      coins += 5;
      hudCoin.textContent = String(coins);
      x += 24;
      render();
    });

    render();
  </script>
</body>
</html>
"""

_ERROR_INDEX = """<!doctype html>
<html>
<body>
  <button data-testid="game-start" type="button">开始</button>
  <output data-testid="game-state" data-game-state="playing">playing</output>
  <img src="./assets/art/missing.svg" alt="missing" />
  <script>
    setTimeout(() => { throw new Error('BOOM_PLAYABILITY_ERR'); }, 20);
  </script>
</body>
</html>
"""


class HtmlPlayabilityGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.browser = _find_browser()
        if not cls.browser:
            raise unittest.SkipTest("当前主机未安装可用于真实浏览器验收的 Chromium/Edge 浏览器。")

    def _write_project(self, root: Path, index_html: str, *, with_assets: bool = True):
        game = root / "game"
        game.mkdir(parents=True, exist_ok=True)
        (game / "index.html").write_text(index_html, encoding="utf-8")
        if with_assets:
            art = game / "assets" / "art"
            audio = game / "assets" / "audio"
            art.mkdir(parents=True, exist_ok=True)
            audio.mkdir(parents=True, exist_ok=True)
            (art / "hero.svg").write_text(_MINIMAL_SVG, encoding="utf-8")
            (audio / "click.wav").write_bytes(_minimal_wav_bytes())

    def test_frozen_stub_fails_all_playability_checks(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self._write_project(root, _DEAD_STUB_INDEX, with_assets=True)
            report = probe_html_playability(
                root, browser_executable=self.browser, wait_after_input_ms=350
            )
            self.assertFalse(report["ok"], report)
            checks = report["checks"]
            self.assertTrue(checks["no_js_errors"], report)
            self.assertTrue(checks["no_failed_assets"], report)
            self.assertFalse(checks["controls_in_viewport"], report)
            self.assertFalse(checks["canvas_changed"], report)
            self.assertFalse(checks["hud_or_state_changed"], report)
            self.assertFalse(checks["art_assets_rendered"], report)
            self.assertFalse(checks["audio_assets_wired"], report)
            self.assertGreaterEqual(len(report["failures"]), 5, report["failures"])

    def test_playable_mini_game_passes_all_checks(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self._write_project(root, _PLAYABLE_INDEX, with_assets=True)
            report = probe_html_playability(
                root, browser_executable=self.browser, wait_after_input_ms=500
            )
            self.assertTrue(report["ok"], report)
            self.assertEqual(report["failures"], [])
            for name, passed in report["checks"].items():
                self.assertTrue(passed, f"{name} should pass: {report}")
            self.assertGreater(report["details"]["media_evidence"]["telemetry"]["renderedSvgCount"], 0)
            self.assertGreater(len(report["details"]["hud_changes"]), 0)

    def test_js_exception_and_404_asset_are_flagged(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self._write_project(root, _ERROR_INDEX, with_assets=False)
            report = probe_html_playability(
                root, browser_executable=self.browser, wait_after_input_ms=250
            )
            self.assertFalse(report["ok"], report)
            self.assertFalse(report["checks"]["no_js_errors"], report)
            self.assertFalse(report["checks"]["no_failed_assets"], report)

    def test_run_html_entry_verify_playability_integration(self):
        cases = [BrowserCase.model_validate(c) for c in default_html_cases()]
        with TemporaryDirectory() as temp:
            root = Path(temp)
            self._write_project(root, _PLAYABLE_INDEX, with_assets=True)
            completed = run_html_entry(
                root,
                cases,
                browser_executable=self.browser,
                verify_playability=True,
            )
            self.assertEqual(len(completed), 1)
            self.assertEqual(completed[0]["outcome"], "win")


if __name__ == "__main__":
    unittest.main()

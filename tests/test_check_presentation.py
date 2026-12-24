"""表现层检查定向测试：修好的 HTML 包通过，旧式路径清单包被判不合格。"""
import json
import tempfile
import unittest
from pathlib import Path

from tools.check_presentation import check_game

ROOT = Path(__file__).resolve().parent.parent
# 指向已修复表现层的归档包；12-21 旧包保留作历史证据，不再作为通过样本。
GAME = (ROOT / "release/html5/2026-12-24_xiyou-nverguo_v1.0.1_presentation/game")


def make_game(root: Path, renderer_js: str, *, with_art=True, with_audio=False):
    (root / "src/modules").mkdir(parents=True)
    (root / "src/generated").mkdir(parents=True)
    (root / "index.html").write_text(
        '<canvas id="game-canvas"></canvas><button>声音：关</button>',
        encoding="utf-8")
    (root / "src/main.js").write_text(
        "import { createRenderer } from './modules/renderer.js';\n",
        encoding="utf-8")
    (root / "src/modules/renderer.js").write_text(renderer_js, encoding="utf-8")
    items = []
    if with_art:
        art = root / "assets/art/art-001"
        art.mkdir(parents=True)
        (art / "stage1.svg").write_text("<svg/>", encoding="utf-8")
        (art / "hero_calm.svg").write_text("<svg/>", encoding="utf-8")
        items = [
            {"asset_id": "A1", "file": "game/assets/art/art-001/stage1.svg",
             "variant": "stage1", "binds": {"state_id": "ST_X", "value": 1}},
            {"asset_id": "A2", "file": "game/assets/art/art-001/hero_calm.svg",
             "variant": "hero_calm"},
        ]
    (root / "src/generated/art_index.json").write_text(
        json.dumps({"items": items}), encoding="utf-8")
    if with_audio:
        aud = root / "assets/audio/aud-001"
        aud.mkdir(parents=True)
        (aud / "a.wav").write_bytes(b"RIFF")
    return root


class CheckPresentationTests(unittest.TestCase):
    def test_fixed_release_game_passes(self):
        if not GAME.is_dir():
            self.skipTest("release HTML 包不在工作副本")
        self.assertEqual(check_game(GAME), [])

    def test_old_path_list_renderer_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(Path(tmp), """
export function draw(ctx, state, feedback) {
  ctx.fillText('ST_COURT_SUSPICION = ' + state.ST_COURT_SUSPICION, 64, 160);
  for (const item of feedback.art) ctx.fillText('美术: ' + item.file, 64, 200);
  ctx.fillText('音频: ./assets/audio/aud-001/a.wav', 64, 230);
}
""")
            rules = {f["rule"] for f in check_game(game)}
            self.assertIn("internal-name-visible", rules)
            self.assertIn("asset-path-visible", rules)
            self.assertIn("art-not-rendered", rules)  # 从不 drawImage

    def test_unreferenced_variant_art_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(Path(tmp), """
export function draw(ctx, core) {
  const feedback = core.getFeedback();
  for (const item of feedback.art) ctx.drawImage(item.img, 0, 0);
}
""")
            findings = check_game(game)
            self.assertTrue(any("hero_calm" in f["detail"] for f in findings),
                            findings)

    def test_good_renderer_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(Path(tmp), """
let enabled = false;
export function draw(ctx, core, state) {
  const feedback = core.getFeedback();
  for (const item of feedback.art) ctx.drawImage(item.img, 0, 0);
  const hero = 'hero_' + 'calm';
  ctx.fillText('疑心 ' + state.suspicion, 64, 160);
}
""", with_audio=True)
            # 有音频资产但无播放代码 → 仍判不合格，补播放后通过
            self.assertTrue(any(f["rule"] == "audio-not-played"
                                for f in check_game(game)))
            renderer = game / "src/modules/renderer.js"
            renderer.write_text(renderer.read_text(encoding="utf-8") +
                                "\nconst bgm = new Audio('x.wav');\n",
                                encoding="utf-8")
            self.assertEqual(check_game(game), [])


if __name__ == "__main__":
    unittest.main()

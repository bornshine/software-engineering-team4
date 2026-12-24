"""CJK font guard in tools/export_godot_web.py (Web tofu prevention)."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "export_godot_web", ROOT / "tools/export_godot_web.py")
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


def make_game(root, main_gd, project_extra="", files=None):
    game = Path(root) / "game"
    (game / "src").mkdir(parents=True)
    (game / "project.godot").write_text(
        'config_version=5\n[application]\nconfig/name="T"\n' + project_extra,
        encoding="utf-8")
    (game / "src/main.gd").write_text(main_gd, encoding="utf-8")
    for rel, content in (files or {}).items():
        path = game / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return game


class CjkFontGuardTests(unittest.TestCase):
    def test_no_cjk_no_font_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(tmp, 'extends Node2D\nvar s = "hello"\n')
            self.assertEqual(exporter.check_cjk_font(game), set())

    def test_cjk_without_font_fails_with_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(tmp, 'extends Node2D\nvar s = "按住蓄力"\n')
            with self.assertRaisesRegex(ValueError, "豆腐块.*custom_font"):
                exporter.check_cjk_font(game)

    def test_unreferenced_font_file_still_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(tmp, 'extends Node2D\nvar s = "按住蓄力"\n',
                             files={"assets/fonts/x.otf": b"not wired"})
            with self.assertRaisesRegex(ValueError, "未内嵌并引用字体"):
                exporter.check_cjk_font(game)

    def test_referenced_font_missing_glyph_fails(self):
        # A real font that lacks the used CJK glyphs must be caught when
        # fontTools is available; skip the coverage leg otherwise.
        dejavu = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
        if not dejavu.is_file() or exporter._font_coverage([dejavu]) is None:
            self.skipTest("needs DejaVuSans.ttf + fontTools for coverage check")
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(
                tmp, 'extends Node2D\nvar s = "按住蓄力"\n',
                project_extra='[gui]\ntheme/custom_font="res://assets/fonts/f.ttf"\n',
                files={"assets/fonts/f.ttf": dejavu.read_bytes()})
            with self.assertRaisesRegex(ValueError, "内嵌字体缺"):
                exporter.check_cjk_font(game)

    def test_referenced_covering_font_passes(self):
        noto = Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc")
        if not noto.is_file() or exporter._font_coverage([noto]) is None:
            self.skipTest("needs NotoSansCJK-Regular.ttc + fontTools")
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(
                tmp,
                'extends Node2D\nvar f = preload("res://assets/fonts/f.tres")\n'
                'var s = "按住蓄力，松手破门！"\n',
                project_extra='[gui]\ntheme/custom_font="res://assets/fonts/f.tres"\n',
                files={
                    "assets/fonts/f.tres":
                        '[gd_resource type="FontVariation" format=3]\n'
                        '[ext_resource type="FontFile" '
                        'path="res://assets/fonts/f.ttc" id="1"]\n'
                        '[resource]\nbase_font = ExtResource("1")\n',
                    "assets/fonts/f.ttc": noto.read_bytes(),
                })
            self.assertIn("蓄", exporter.check_cjk_font(game))

    def test_docs_chinese_not_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = make_game(tmp, 'extends Node2D\nvar s = "hello"\n',
                             files={"README.md": "# 中文说明\n"})
            self.assertEqual(exporter.check_cjk_font(game), set())


if __name__ == "__main__":
    unittest.main()

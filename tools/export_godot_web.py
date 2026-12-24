"""Export the newest installed Godot release from a disposable copy."""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile, BadZipFile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = Path.home() / "workspace/tools/godot/Godot_v4.7.2-stable_linux.x86_64"
PRESET = """[preset.0]
name="Web"
platform="Web"
runnable=true
export_filter="all_resources"
include_filter="*.json,*.csv"
exclude_filter=""
export_path=""

[preset.0.options]
variant/extensions_support=false
variant/thread_support=false
html/export_icon=true
html/canvas_resize_policy=2
html/focus_canvas_on_start=true
progressive_web_app/enabled=false
"""

# CJK ranges that Godot's built-in fallback font cannot render on Web
# (no system fonts there), so any such text needs an embedded font.
_CJK = re.compile(r"[⺀-⻿　-〿぀-ヿ㄀-ㄯ㐀-䶿一-鿿豈-﫿＀-￯]")
# Runtime text sources only; docs (.md) are not rendered in game.
_TEXT_SUFFIXES = {".gd", ".tscn", ".tres", ".godot", ".json", ".yaml", ".yml",
                  ".csv", ".cfg", ".txt"}
_FONT_SUFFIXES = {".ttf", ".otf", ".ttc", ".woff", ".woff2"}
_FONT_HINT = (
    "修法：把开源可商用 CJK 字体（如 Noto Sans SC，SIL OFL 1.1）子集化后放进"
    "工程 assets/fonts/，在 project.godot 设 [gui] theme/custom_font 指向它"
    "（或 FontVariation .tres），代码里 draw_string/Label 也用该字体，"
    "不要用 ThemeDB.fallback_font（Web 端无系统字体兜底，中文全变豆腐块）。")


def _font_coverage(font_files):
    """Union of codepoints covered by font_files, or None if unverifiable."""
    try:
        from fontTools.ttLib import TTCollection, TTFont
    except ImportError:
        return None
    covered = set()
    for path in font_files:
        try:
            fonts = (TTCollection(str(path)).fonts if path.suffix.lower() == ".ttc"
                     else [TTFont(str(path), lazy=True)])
            for font in fonts:
                covered |= set(font.getBestCmap())
        except Exception:
            return None
    return covered


def check_cjk_font(game):
    """Fail export when the game shows CJK text without an embedded font.

    Scans project text for CJK characters and requires a font file inside
    the project that is actually referenced (project.godot custom_font or
    a res:// path in scripts/scenes/resources) and, when fontTools is
    available, that covers every CJK character used. Returns the set of
    CJK characters found (empty when the check does not apply).
    """
    game = Path(game)
    used, referenced, uid_refs, uid_map = set(), set(), set(), {}
    for path in sorted(game.rglob("*")):
        if not path.is_file() or ".godot" in path.parts:
            continue
        if path.name.endswith(".import"):
            text = path.read_text(encoding="utf-8", errors="replace")
            uid = re.search(r'uid="(uid://[^"]+)"', text)
            source = re.search(r'source_file="res://([^"]+)"', text)
            if uid and source:
                uid_map[uid[1]] = source[1]
            continue
        if path.suffix.lower() in _FONT_SUFFIXES:
            continue
        if path.suffix.lower() not in _TEXT_SUFFIXES and path.name != "project.godot":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        used |= set(_CJK.findall(text))
        referenced |= {m for m in re.findall(r"res://([^\s\"'\)\]]+)", text)
                       if Path(m).suffix.lower() in _FONT_SUFFIXES | {".tres"}}
        uid_refs |= set(re.findall(r"uid://[a-z0-9]+", text))
    referenced |= {uid_map[u] for u in uid_refs if u in uid_map
                   and Path(uid_map[u]).suffix.lower() in _FONT_SUFFIXES}
    if not used:
        return used
    # Resolve referenced .tres (e.g. FontVariation) to the fonts it wraps.
    font_files, queue, seen = [], list(referenced), set()
    while queue:
        rel = queue.pop()
        if rel in seen:
            continue
        seen.add(rel)
        target = game / rel
        if not target.is_file():
            continue
        if target.suffix.lower() in _FONT_SUFFIXES:
            font_files.append(target)
        elif target.suffix.lower() == ".tres":
            queue += re.findall(r"res://([^\s\"'\)\]]+)",
                                 target.read_text(encoding="utf-8", errors="replace"))
    sample = "".join(sorted(used)[:20])
    if not font_files:
        raise ValueError(
            f"工程含 {len(used)} 个 CJK 字符（如「{sample}」）但未内嵌并引用字体，"
            f"Web 导出中文会变豆腐块。{_FONT_HINT}")
    covered = _font_coverage(font_files)
    if covered is not None:
        missing = sorted(ch for ch in used if ord(ch) not in covered)
        if missing:
            raise ValueError(
                f"内嵌字体缺 {len(missing)} 个工程用字（如「{''.join(missing[:20])}」），"
                f"这些字在 Web 端会变豆腐块。{_FONT_HINT}"
                "新增文案后须把新字加入子集重新子集化。")
    print(f"CJK 字体检查通过：{len(used)} 个 CJK 字符，内嵌字体 "
          f"{[f.name for f in font_files]}"
          + ("" if covered is not None else "（无 fontTools，未校验字覆盖）"))
    return used


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", nargs="?", type=Path)
    args = parser.parse_args()
    exe = os.getenv("SE_GODOT_EXECUTABLE") or (
        str(DEFAULT) if DEFAULT.is_file() else shutil.which("godot") or shutil.which("godot4"))
    if not exe:
        raise ValueError("未找到 Godot，请设置 SE_GODOT_EXECUTABLE")
    exe = os.path.expanduser(exe)
    version = subprocess.check_output([exe, "--version"], text=True).strip()
    print(exe, version, flush=True)
    match = re.match(r"(4\.\d+(?:\.\d+)?\.\w+)", version)
    if not match:
        raise ValueError("无法识别 Godot 4 版本")
    templates = Path.home() / ".local/share/godot/export_templates" / match[1]
    template = templates / "web_nothreads_release.zip"
    if not template.is_file():
        print(f"缺少 Godot {match[1]} 单线程 Web 发布模板 {template.name}，"
              f"请将对应版本模板解压到 {templates}/", file=sys.stderr)
        return 2
    archive = args.archive or max((ROOT / "release/godot").glob("*/*.zip"), default=None)
    if not archive:
        raise ValueError("release/godot 下没有成品 zip")
    print("源包", archive)
    target = ROOT / "build/godot-web"
    target.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        work = Path(tmp)
        with ZipFile(archive) as source:
            source.extractall(work / "source")
        game = work / "source/game"
        if not (game / "project.godot").is_file():
            raise ValueError("缺少 game/project.godot")
        check_cjk_font(game)
        (game / "export_presets.cfg").write_text(PRESET, encoding="utf-8")
        out = work / "web"
        out.mkdir()
        cmd = [exe, "--headless", "--path", str(game)]
        subprocess.run([*cmd, "--import"], check=True)
        subprocess.run([*cmd, "--export-release", "Web", str(out / "index.html")], check=True)
        for ext in ("html", "wasm", "pck", "js"):
            file = out / f"index.{ext}"
            if not file.is_file() or not file.stat().st_size:
                raise ValueError(f"产物缺失或为空 {file.name}")
            print(file.name, file.stat().st_size, "bytes")
        digest = hashlib.sha256()
        for file in sorted(out.iterdir()):
            if file.is_file():
                digest.update(file.name.encode())
                with file.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
        label = f"{archive.stem}-{digest.hexdigest()[:12]}"
        (out / "playwindow-version.txt").write_text(label, encoding="utf-8")
        if target.is_symlink():
            raise ValueError("拒绝覆盖符号链接")
        if target.exists():
            previous = work / "previous"
            target.rename(previous)
            try:
                out.rename(target)
            except OSError:
                previous.rename(target)
                raise
        else:
            out.rename(target)
    print(target / "index.html")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, BadZipFile, subprocess.CalledProcessError) as exc:
        print("导出失败", exc, file=sys.stderr)
        sys.exit(1)

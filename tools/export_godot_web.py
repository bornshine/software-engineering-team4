"""Export the newest installed Godot release from a disposable copy."""
import argparse
import hashlib
import os
from pathlib import Path, PureWindowsPath
from typing import Mapping, Optional
import re
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile, BadZipFile


def resolve_godot_templates_dir(
    version: str,
    *,
    platform_name: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Path:
    """Resolve Godot export templates directory across Windows/macOS/Linux."""
    env_map = os.environ if env is None else env
    override = str(env_map.get("SE_GODOT_TEMPLATES_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        appdata = str(env_map.get("APPDATA") or "").strip()
        base = Path(appdata) if appdata else (Path.home() / "AppData" / "Roaming")
        return base / "Godot" / "export_templates" / version
    if plat == "darwin":
        return Path.home() / "Library" / "Application Support" / "Godot" / "export_templates" / version
    xdg_data = str(env_map.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg_data) if xdg_data else (Path.home() / ".local" / "share")
    return base / "godot" / "export_templates" / version


def safe_extract_zip(archive_path: Path, dest_dir: Path) -> None:
    """Extract a zip archive while blocking Zip-Slip, absolute paths, and symlinks."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with ZipFile(archive_path) as source:
        for info in source.infolist():
            raw_name = info.filename
            norm = raw_name.replace("\\", "/")
            if (
                not norm
                or norm.startswith("/")
                or ":" in norm
                or PureWindowsPath(raw_name).is_absolute()
                or ".." in Path(norm).parts
            ):
                raise ValueError(f"拒绝不安全的 zip 成员路径：{raw_name!r}")
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise ValueError(f"拒绝 zip 内的符号链接：{raw_name!r}")
            target = (dest_root / norm).resolve()
            if not target.is_relative_to(dest_root) and target != dest_root:
                raise ValueError(f"zip 成员路径越界：{raw_name!r}")
        for info in source.infolist():
            norm = info.filename.replace("\\", "/")
            target = (dest_root / norm).resolve()
            if info.is_dir() or norm.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)

ROOT = Path(__file__).resolve().parents[1]
_GODOT_ENV_KEYS = ("SE_GODOT_EXECUTABLE", "GODOT_BIN", "GODOT4_BIN", "GODOT_EXECUTABLE")
_BAD_SUFFIXES = {".zip", ".tpz", ".txt", ".md", ".json", ".cfg", ".ini"}


def _looks_like_godot_executable(path: Path) -> bool:
    name = path.name.lower()
    if name in {"godot", "godot4", "godot.exe", "godot4.exe", "godot4.7.exe"}:
        return True
    if not name.startswith("godot_v"):
        return False
    if path.suffix.lower() in _BAD_SUFFIXES:
        return False
    return True


def _prefer_console_sibling(path: Path) -> Path:
    if path.name.lower().endswith(".exe") and not path.name.lower().endswith("_console.exe"):
        sibling = path.with_name(path.stem + "_console.exe")
        try:
            if sibling.is_file():
                return sibling
        except OSError:
            pass
    return path


def _scan_godot_dir(directory: Path, *, depth: int = 1) -> Optional[Path]:
    try:
        if not directory.is_dir():
            return None
        entries = sorted(directory.iterdir(), key=lambda p: p.name.lower(), reverse=True)
    except OSError:
        return None
    hits: list[Path] = []
    for entry in entries:
        try:
            if entry.is_file() and _looks_like_godot_executable(entry):
                hits.append(entry)
        except OSError:
            continue
    if hits:
        for hit in hits:
            if hit.name.lower().endswith("_console.exe"):
                return _prefer_console_sibling(hit)
        return _prefer_console_sibling(hits[0])
    if depth > 0:
        for entry in entries:
            try:
                if entry.is_dir() and ("godot" in entry.name.lower() or entry.name.isdigit()):
                    found = _scan_godot_dir(entry, depth=depth - 1)
                    if found is not None:
                        return found
            except OSError:
                continue
    return None


def _godot_common_search_dirs(
    *,
    platform_name: str,
    env: Mapping[str, str],
    root: Path,
) -> list[Path]:
    plat = platform_name.lower()
    dirs: list[Path] = [
        root / "tools" / "godot",
        root / "tools",
        root / ".tools" / "godot",
    ]
    if plat.startswith("win"):
        for key in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "USERPROFILE"):
            base = str(env.get(key) or "").strip()
            if not base:
                continue
            b = Path(base)
            dirs.extend([
                b / "Programs" / "Godot",
                b / "Godot",
                b / "Apps" / "Godot",
                b / "scoop" / "apps" / "godot",
                b / "scoop" / "shims",
            ])
    elif plat == "darwin":
        home = str(env.get("HOME") or "").strip()
        base = Path(home) if home else Path.home()
        dirs.extend([
            Path("/Applications/Godot.app/Contents/MacOS"),
            base / "Applications" / "Godot.app" / "Contents" / "MacOS",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            base / "tools" / "godot",
        ])
    else:
        home = str(env.get("HOME") or "").strip()
        base = Path(home) if home else Path.home()
        dirs.extend([
            base / ".local" / "bin",
            base / "bin",
            base / "tools" / "godot",
            base / "Applications",
            Path("/usr/local/bin"),
            Path("/usr/bin"),
            Path("/opt/godot"),
            Path("/snap/bin"),
        ])
    return dirs


def resolve_godot_executable(
    explicit: Optional[str] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    platform_name: Optional[str] = None,
    which=None,
    root: Optional[Path] = None,
) -> Optional[str]:
    """Resolve Godot executable with cross-platform probing.

    Priority: explicit ``--godot`` > env (SE_GODOT_EXECUTABLE / GODOT_BIN /
    GODOT4_BIN / GODOT_EXECUTABLE) > PATH > common install locations.
    Explicit/env values that point nowhere raise ValueError instead of
    silently falling back to another binary.
    """
    env_map = os.environ if env is None else env
    plat = (platform_name or sys.platform).lower()
    which_fn = shutil.which if which is None else which
    root_dir = ROOT if root is None else Path(root)

    def _resolve_value(raw: str, *, label: str) -> Optional[str]:
        value = raw.strip().strip('"').strip("'")
        if not value:
            return None
        candidate = Path(value).expanduser()
        try:
            if candidate.is_file():
                return str(_prefer_console_sibling(candidate))
            if candidate.is_dir():
                hit = _scan_godot_dir(candidate)
                if hit is not None:
                    return str(hit)
                raise ValueError(f"{label} 指向的目录中未找到 Godot 可执行文件：{value}")
        except OSError:
            pass
        if os.sep not in value and (os.altsep is None or os.altsep not in value):
            hit = which_fn(value)
            if hit:
                return str(_prefer_console_sibling(Path(hit)))
        raise ValueError(f"{label} 指向的 Godot 可执行文件不存在：{value}")

    if explicit is not None and str(explicit).strip():
        resolved = _resolve_value(str(explicit), label="--godot")
        if resolved:
            return resolved
    for key in _GODOT_ENV_KEYS:
        raw = str(env_map.get(key) or "").strip()
        if raw:
            resolved = _resolve_value(raw, label=key)
            if resolved:
                return resolved
    for name in ("godot4", "godot", "godot4.7", "godot4.6", "Godot", "Godot4", "godot.exe", "godot4.exe"):
        hit = which_fn(name)
        if hit:
            path = Path(hit)
            try:
                if path.is_file():
                    return str(_prefer_console_sibling(path))
            except OSError:
                continue
    for directory in _godot_common_search_dirs(
        platform_name=plat, env=env_map, root=root_dir
    ):
        hit = _scan_godot_dir(directory)
        if hit is not None:
            return str(hit)
    return None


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
    parser.add_argument(
        "--godot",
        default=None,
        help="Godot 4 可执行文件路径（优先级最高；也可设 SE_GODOT_EXECUTABLE / GODOT_BIN）",
    )
    args = parser.parse_args()
    exe = resolve_godot_executable(args.godot, env=os.environ)
    if not exe:
        raise ValueError(
            "未找到 Godot 4 可执行文件：请用 --godot 指定路径，或设置 "
            "SE_GODOT_EXECUTABLE / GODOT_BIN，或加入 PATH / 常见安装目录。"
        )
    exe = os.path.expanduser(exe)
    version = subprocess.check_output(
        [exe, "--version"],
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    ).strip()
    print(exe, version, flush=True)
    match = re.match(r"(4\.\d+(?:\.\d+)?\.\w+)", version)
    if not match:
        raise ValueError("无法识别 Godot 4 版本")
    templates = resolve_godot_templates_dir(match[1])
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
        safe_extract_zip(archive, work / "source")
        game = work / "source/game"
        if not (game / "project.godot").is_file():
            raise ValueError("缺少 game/project.godot")
        check_cjk_font(game)
        (game / "export_presets.cfg").write_text(PRESET, encoding="utf-8")
        out = work / "web"
        out.mkdir()
        cmd = [exe, "--headless", "--path", str(game)]
        subprocess.run([*cmd, "--import"], check=True, encoding="utf-8", errors="replace", timeout=300)
        subprocess.run([*cmd, "--export-release", "Web", str(out / "index.html")], check=True, encoding="utf-8", errors="replace", timeout=600)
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

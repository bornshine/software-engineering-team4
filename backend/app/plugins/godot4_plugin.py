from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from app.models.engine import (
    BuildVerifyCheck,
    BuildVerifyResult,
    EngineManifest,
    EnvDetectionResult,
    PreviewInfo,
)
from app.plugins.base import GameEnginePlugin
from app.plugins.svg_asset import SvgAssetProvider, WavSynthAssetProvider

_IGNORED_DIRS = frozenset({".godot", "node_modules", "__pycache__", ".git"})
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_MANAGED_PATHS = [
    "project.godot",
    "scenes/main.tscn",
    "scripts/font_fallback.gd",
    "scripts/asset_loader.gd",
    "asset_manifest.json",
]

_CJK_FONT_NAMES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Noto Sans CJK SC",
    "WenQuanYi Micro Hei",
    "Source Han Sans SC",
    "SimHei",
)

_PROJECT_GODOT_TEMPLATE = """config_version=5

[application]
config/name="{title}"
run/main_scene="res://scenes/main.tscn"
config/features=PackedStringArray("4.2", "GL Compatibility")

[autoload]
FontFallback="*res://scripts/font_fallback.gd"
AssetLoader="*res://scripts/asset_loader.gd"

[display]
window/size/viewport_width={width}
window/size/viewport_height={height}
"""

_MAIN_TSCN_TEMPLATE = """[gd_scene format=3]

[node name="Main" type="Node2D"]

[node name="HudLayer" type="CanvasLayer" parent="."]

[node name="TitleLabel" type="Label" parent="HudLayer"]
offset_left = 24.0
offset_top = 20.0
offset_right = 560.0
offset_bottom = 60.0
text = "{title}"
"""

_FONT_FALLBACK_GD = """extends Node

# 跨平台中文字体回退策略：防止 Windows/macOS/Linux 缺少默认字形时中文显示为方块
const CJK_FONT_CANDIDATES: PackedStringArray = [
	"Microsoft YaHei UI",
	"Microsoft YaHei",
	"PingFang SC",
	"Noto Sans CJK SC",
	"WenQuanYi Micro Hei",
	"Source Han Sans SC",
	"SimHei",
]

var fallback_font: SystemFont

func _ready() -> void:
	fallback_font = SystemFont.new()
	fallback_font.font_names = CJK_FONT_CANDIDATES
	fallback_font.allow_system_fallback = true
	var default_theme: Theme = ThemeDB.get_project_theme()
	if default_theme != null:
		default_theme.default_font = fallback_font
	apply_to_tree(get_tree().root)

func apply_to_tree(root: Node) -> void:
	if root == null or fallback_font == null:
		return
	if root is Control:
		(root as Control).add_theme_font_override("font", fallback_font)
	for child in root.get_children():
		apply_to_tree(child)
"""

_ASSET_LOADER_GD = """extends Node

var manifest: Dictionary = {"version": "1.0", "assets": {}}
var _cache: Dictionary = {}

func _ready() -> void:
	load_manifest()

func load_manifest(path: String = "res://asset_manifest.json") -> Dictionary:
	if not FileAccess.file_exists(path):
		return manifest
	var text: String = FileAccess.get_file_as_string(path)
	var parsed: Variant = JSON.parse_string(text)
	if parsed is Dictionary:
		manifest = parsed
	return manifest

func resolve_path(asset_id: String) -> String:
	var assets: Dictionary = manifest.get("assets", {})
	var entry: Variant = assets.get(asset_id, null)
	if entry is String:
		return "res://" + entry
	if entry is Dictionary:
		var rel: String = str(entry.get("path", entry.get("file", "")))
		if rel != "":
			return "res://" + rel
	return ""

func get_texture(asset_id: String) -> Resource:
	if _cache.has(asset_id):
		return _cache[asset_id]
	var res_path: String = resolve_path(asset_id)
	if res_path == "" or not ResourceLoader.exists(res_path):
		return null
	var res: Resource = load(res_path)
	_cache[asset_id] = res
	return res

func get_audio(asset_id: String) -> Resource:
	return get_texture(asset_id)

func get_json(asset_id: String) -> Variant:
	var res_path: String = resolve_path(asset_id)
	if res_path == "" or not FileAccess.file_exists(res_path):
		return null
	return JSON.parse_string(FileAccess.get_file_as_string(res_path))
"""


def _slug(value: str, fallback: str) -> str:
    cleaned = _SLUG_RE.sub("_", (value or "").strip()).strip("_").lower()
    return cleaned or fallback


def _find_godot_cli() -> str:
    for name in ("godot4", "godot"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _workspace_hash(workspace: Path) -> str:
    h = hashlib.sha256()
    if not workspace.exists():
        return ""
    for root, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS)
        for name in sorted(files):
            full = Path(root) / name
            try:
                st = full.stat()
            except OSError:
                continue
            rel = full.relative_to(workspace).as_posix()
            h.update(f"{rel}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8"))
    return h.hexdigest()[:16]


def _check_gdscript_static(text: str, rel_path: str) -> list[str]:
    """Fail-closed static GDScript syntax sanity checks."""
    errors: list[str] = []
    if not text.strip():
        return [f"{rel_path}: 脚本内容为空。"]

    stack: list[tuple[str, int]] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    lines = text.splitlines()

    block_header_re = re.compile(
        r"^\s*(?:static\s+)?(func|class|if|elif|else|for|while|match)\b"
    )
    func_re = re.compile(r"^\s*(?:static\s+)?func\s+[A-Za-z_][A-Za-z0-9_]*\s*\(")

    for lineno, line in enumerate(lines, start=1):
        if line.startswith(("<<<<<<<", "=======", ">>>>>>>")):
            errors.append(f"{rel_path}:{lineno}: 检测到未解决的合并冲突标记。")
            continue

        # Detect mixed leading tabs and spaces on the same line
        leading = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in leading and " " in leading:
            errors.append(f"{rel_path}:{lineno}: 缩进混用了 Tab 与空格。")

        # Strip strings and comments while verifying string closure
        in_quote: str | None = None
        escaped = False
        code_chars: list[str] = []
        i = 0
        while i < len(line):
            ch = line[i]
            if in_quote is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_quote:
                    in_quote = None
                i += 1
                continue
            if ch == "#":
                break
            if ch in ('"', "'"):
                # Triple quote handling (skip check inside single-line triple start)
                if line[i : i + 3] == ch * 3:
                    break
                in_quote = ch
                i += 1
                continue
            if ch in "([{":
                stack.append((ch, lineno))
            elif ch in ")]}":
                expected = pairs[ch]
                if not stack or stack[-1][0] != expected:
                    errors.append(f"{rel_path}:{lineno}: 括号不匹配 '{ch}'。")
                else:
                    stack.pop()
            code_chars.append(ch)
            i += 1

        if in_quote is not None:
            errors.append(f"{rel_path}:{lineno}: 字符串字面量未闭合。")

        code = "".join(code_chars).rstrip()
        if not code:
            continue

        # Only check single-line block headers when paren stack is balanced at line end
        m = block_header_re.match(code)
        if m:
            kw = m.group(1)
            if kw == "func" and not func_re.match(code):
                errors.append(f"{rel_path}:{lineno}: func 声明语法错误。")
            if not stack and not code.endswith(":"):
                errors.append(f"{rel_path}:{lineno}: '{kw}' 语句缺少冒号 ':'。")

        if "PARSE ERROR" in line.upper():
            errors.append(f"{rel_path}:{lineno}: 检测到显式 Parse Error 标记。")

    for open_ch, open_line in stack:
        errors.append(f"{rel_path}:{open_line}: 未闭合的括号 '{open_ch}'。")

    return errors


class Godot4Plugin(GameEnginePlugin):
    """Built-in Godot 4 (2D) desktop game engine plugin (honest CLI/MCP detection, CJK fallback)."""

    def __init__(self) -> None:
        self._svg = SvgAssetProvider()
        self._wav = WavSynthAssetProvider()

    def manifest(self) -> EngineManifest:
        return EngineManifest(
            plugin_id="godot4_2d",
            display_name="Godot 4 (2D)",
            platform="Desktop",
            language="GDScript",
            renderer="Godot 2D",
            supported_assets=["svg", "wav", "json"],
            requires_mcp=True,
            source="builtin",
            description="内置 Godot 4 (2D) 桌面工程载体；底座内置跨平台中文字体回退，校验严格 fail-closed。",
            module_format="gdscript",
            entry_script="project.godot",
        )

    def platform_managed_paths(self) -> list[str]:
        return list(_MANAGED_PATHS)

    def detect_environment(self) -> EnvDetectionResult:
        cli_path = _find_godot_cli()
        cli_version = ""
        issues: list[str] = []

        if cli_path:
            try:
                proc = subprocess.run(
                    [cli_path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                cli_version = (proc.stdout or proc.stderr).strip()
            except Exception as exc:
                issues.append(f"无法读取 Godot 版本：{exc}")
        else:
            issues.append("未在 PATH 中检测到 godot4 或 godot 可执行文件。")

        # Honest user-MCP status: NEVER install, download, configure, or probe undocumented services.
        mcp_flag = os.environ.get("GODOT_MCP_CONNECTED", "").strip().lower() in ("1", "true", "yes")
        mcp_url = os.environ.get("GODOT_MCP_URL", "").strip()
        mcp_connected = mcp_flag and bool(mcp_url)
        if mcp_connected:
            mcp_note = f"已通过环境变量声明连接用户自装 Godot AI MCP（{mcp_url}）。"
        else:
            mcp_note = (
                "未检测到用户自装的 Godot AI MCP 连接；平台绝不代装或代配 MCP，"
                "请在本机 Godot 编辑器中自行安装启用后连接。"
            )
            issues.append("Godot AI MCP 未连接（需用户自行配置）。")

        return EnvDetectionResult(
            plugin_id="godot4_2d",
            ready=bool(cli_path and mcp_connected),
            cli_found=bool(cli_path),
            cli_path=cli_path,
            cli_version=cli_version,
            headless_browser_found=False,
            headless_browser_path="",
            mcp_required=True,
            mcp_connected=mcp_connected,
            mcp_note=mcp_note,
            issues=issues,
        )

    def scaffold_project(self, workspace: Path, profile: dict[str, Any]) -> list[str]:
        workspace.mkdir(parents=True, exist_ok=True)
        title = str(profile.get("title") or profile.get("project_name") or "游策工作台游戏")
        safe_title = title.replace('"', '\\"')
        width = int(profile.get("width") or 1280)
        height = int(profile.get("height") or 720)

        files = {
            "project.godot": _PROJECT_GODOT_TEMPLATE.format(
                title=safe_title, width=width, height=height
            ),
            "scenes/main.tscn": _MAIN_TSCN_TEMPLATE.format(title=safe_title),
            "scripts/font_fallback.gd": _FONT_FALLBACK_GD,
            "scripts/asset_loader.gd": _ASSET_LOADER_GD,
        }

        created: list[str] = []
        for rel, content in files.items():
            target = workspace / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            created.append(rel)

        manifest_path = workspace / "asset_manifest.json"
        if not manifest_path.exists():
            manifest_path.write_text(
                json.dumps({"version": "1.0", "assets": {}}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        created.append("asset_manifest.json")
        return created

    def get_write_scopes(self, kind: str, req_id: str, module_id: str) -> list[str]:
        discipline = (kind or "").strip().lower()
        mod = _slug(module_id, "core")
        req = _slug(req_id, mod)

        if discipline == "foundation":
            return self.platform_managed_paths()
        if discipline == "system":
            return [f"scripts/modules/{mod}/{req}.gd"]
        if discipline == "art":
            return [f"assets/svg/{mod}/{req}.svg"]
        if discipline == "audio":
            return [f"assets/audio/{mod}/{req}.wav"]
        if discipline == "narrative":
            return [f"assets/data/{mod}/{req}.json"]
        return [f"scripts/ext/{mod}/{req}.gd"]

    def _validate_manifest_assets(self, workspace: Path) -> tuple[bool, list[str], int]:
        manifest_path = workspace / "asset_manifest.json"
        if not manifest_path.exists():
            return False, ["缺少 asset_manifest.json。"], 0
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return False, [f"asset_manifest.json 解析失败：{exc}"], 0

        assets = data.get("assets") if isinstance(data, dict) else None
        if not isinstance(assets, dict):
            return False, ["asset_manifest.json 缺少有效的 assets 对象。"], 0

        ws_resolved = workspace.resolve()
        errors: list[str] = []
        checked = 0
        for asset_id, entry in assets.items():
            rel = entry if isinstance(entry, str) else (entry or {}).get("path") or (entry or {}).get("file")
            if not rel or not isinstance(rel, str):
                errors.append(f"资产 {asset_id} 缺少有效 path。")
                continue
            target = (workspace / rel).resolve()
            try:
                target.relative_to(ws_resolved)
            except ValueError:
                errors.append(f"资产 {asset_id} 路径越界：{rel}")
                continue
            if not target.exists():
                errors.append(f"资产 {asset_id} 文件不存在：{rel}")
                continue
            suffix = target.suffix.lower()
            if suffix == ".svg":
                ok, errs = self._svg.validate_asset(target)
                if not ok:
                    errors.extend(f"[{asset_id}] {e}" for e in errs)
            elif suffix == ".wav":
                ok, errs = self._wav.validate_asset(target)
                if not ok:
                    errors.extend(f"[{asset_id}] {e}" for e in errs)
            elif suffix == ".json":
                try:
                    json.loads(target.read_text(encoding="utf-8"))
                except Exception as exc:
                    errors.append(f"[{asset_id}] JSON 解析失败：{exc}")
            checked += 1
        return (len(errors) == 0), errors, checked

    def verify_build_and_replay(
        self, workspace: Path, scenarios: list[dict[str, Any]]
    ) -> BuildVerifyResult:
        checks: list[BuildVerifyCheck] = []
        errors: list[str] = []

        # 1. project.godot
        proj_path = workspace / "project.godot"
        proj_ok = False
        if proj_path.exists():
            proj_text = proj_path.read_text(encoding="utf-8", errors="replace")
            proj_ok = "config_version=5" in proj_text and "run/main_scene" in proj_text
        checks.append(
            BuildVerifyCheck(
                name="project_godot_exists",
                passed=proj_ok,
                detail=(
                    "project.godot (Godot 4) 配置有效。"
                    if proj_ok
                    else "缺少有效的 project.godot（需含 config_version=5 与 run/main_scene）。"
                ),
            )
        )
        if not proj_ok:
            errors.append("缺少有效的 Godot 4 project.godot。")

        # 2. CJK font fallback
        font_path = workspace / "scripts" / "font_fallback.gd"
        font_ok = False
        if font_path.exists():
            font_text = font_path.read_text(encoding="utf-8", errors="replace")
            has_system_font = "SystemFont" in font_text
            has_cjk = any(name in font_text for name in _CJK_FONT_NAMES)
            font_ok = has_system_font and has_cjk
        checks.append(
            BuildVerifyCheck(
                name="cjk_font_fallback",
                passed=font_ok,
                detail=(
                    "已配置跨平台中文字体回退策略（SystemFont + CJK 字体族）。"
                    if font_ok
                    else "缺少 scripts/font_fallback.gd 或未包含跨平台中文字体回退配置。"
                ),
            )
        )
        if not font_ok:
            errors.append("缺少跨平台中文字体回退策略。")

        # 3. Asset manifest closure
        manifest_ok, manifest_errs, asset_count = self._validate_manifest_assets(workspace)
        checks.append(
            BuildVerifyCheck(
                name="asset_manifest_closure",
                passed=manifest_ok,
                detail=(
                    f"已校验 {asset_count} 项资产，全部闭合有效。"
                    if manifest_ok
                    else "；".join(manifest_errs[:5])
                ),
            )
        )
        if not manifest_ok:
            errors.extend(manifest_errs)

        # 4. Fail-closed GDScript static parse checks
        gd_errors: list[str] = []
        gd_count = 0
        for root, dirs, files in os.walk(workspace):
            dirs[:] = sorted(d for d in dirs if d not in _IGNORED_DIRS)
            for name in sorted(files):
                if name.lower().endswith(".gd"):
                    gd_count += 1
                    full = Path(root) / name
                    rel = full.relative_to(workspace).as_posix()
                    text = full.read_text(encoding="utf-8", errors="replace")
                    gd_errors.extend(_check_gdscript_static(text, rel))

        gd_ok = gd_count > 0 and len(gd_errors) == 0
        if gd_count == 0:
            gd_errors.append("未找到任何 .gd 脚本文件。")
        checks.append(
            BuildVerifyCheck(
                name="gdscript_static_syntax",
                passed=gd_ok,
                detail=(
                    f"GDScript 静态语法检查通过（共 {gd_count} 个脚本）。"
                    if gd_ok
                    else "；".join(gd_errors[:5])
                ),
            )
        )
        if not gd_ok:
            errors.extend(gd_errors)

        # 5. Optional real headless Godot CLI check if installed
        cli_path = _find_godot_cli()
        mode: str
        if cli_path:
            proc = subprocess.run(
                [cli_path, "--headless", "--path", str(workspace), "--quit"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
            has_err = (
                proc.returncode != 0
                or "SCRIPT ERROR" in combined
                or "Parse Error" in combined
                or "ERROR:" in combined
            )
            checks.append(
                BuildVerifyCheck(
                    name="godot_headless_cli",
                    passed=not has_err,
                    detail=(
                        "Godot 无头 CLI 校验通过。"
                        if not has_err
                        else f"Godot 无头 CLI 报错：{combined.strip()[:400]}"
                    ),
                )
            )
            if has_err:
                errors.append("Godot 无头 CLI 构建或脚本解析失败（fail-closed）。")
                mode = "fail_closed"
            elif errors:
                mode = "fail_closed"
            else:
                mode = "real_headless"
        else:
            checks.append(
                BuildVerifyCheck(
                    name="godot_headless_cli",
                    passed=True,
                    detail="本机未安装 godot4/godot CLI，已完成静态校验；如需真机无头导入请安装 Godot 4。",
                )
            )
            mode = "fail_closed" if errors else "static_only"

        return BuildVerifyResult(
            plugin_id="godot4_2d",
            passed=(len(errors) == 0),
            mode=mode,  # type: ignore[arg-type]
            checks=checks,
            errors=errors,
            metadata={
                "godot_cli_found": bool(cli_path),
                "godot_cli_path": cli_path,
                "gd_file_count": gd_count,
                "asset_count": asset_count,
            },
        )

    def prepare_preview(self, workspace: Path, project_id: str = "") -> PreviewInfo:
        proj_path = workspace / "project.godot"
        if not proj_path.exists():
            return PreviewInfo(ready=False, note="工作区尚未生成 project.godot。")
        return PreviewInfo(
            ready=False,
            entry_rel_path="project.godot",
            preview_url="",
            preview_key=_workspace_hash(workspace),
            note="Godot 4 为桌面端工程，暂不支持浏览器内嵌试玩；请在本机 Godot 编辑器中打开工程。",
        )

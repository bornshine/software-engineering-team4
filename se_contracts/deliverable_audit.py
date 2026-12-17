"""交付物真实性审计（下沉至 se_contracts，供执行层总合流 QA-FINAL 与编排层旧路径共用）。

阻止空壳工程、占位脚本与未显式选型的技术栈通过发布。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

from se_contracts.schemas import SessionState

PLACEHOLDER_SCRIPT_RE = re.compile(r"^\s*(?:echo|rem|true|exit\s+0)\b", re.IGNORECASE)
HTML5_TEMPLATE_MARKERS = (
    "该文件仅在缺失时生成",
    "编辑 src/main.js 开始实现玩法",
    "HTML5 Web (Canvas 2D / Vanilla JS) entry — injected by the html5-web engine plugin.",
)
HTML5_SKELETON_MARKERS = (
    "零构建原生 HTML5 工程",
)
ENGINE_SELECTION_ALLOWED = {
    "explicit_request",
    "handoff_preferred",
    "g1_explicit_request",
    "registry_explicit_default",
    "studio_handoff",
    "l3_handoff_explicit",
    "l3_registry_default",
}


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def audit_deliverable(session: SessionState, workdir: Path) -> Dict[str, Any]:
    """检查交付物是否具备真实可运行入口、非占位脚本与可追溯的引擎选型。"""
    root = Path(workdir)
    game_dir = root / "game"
    errors: List[str] = []
    checks: Dict[str, Any] = {}

    profile = session.tech_profile
    engine_id = (getattr(profile, "engine_plugin_id", "") or "").strip().lower()
    selection_source = getattr(profile, "engine_selection_source", None)
    selection_reason = getattr(profile, "engine_selection_reason", None)

    # 1. 引擎选型必须显式可追溯，不能是自动兜底/历史遗留空值
    if not engine_id:
        errors.append("技术档案缺少 engine_plugin_id。")
    if selection_source in (None, "") or selection_source == "auto_builtin_fallback":
        errors.append(
            f"引擎选型未显式确认（source={selection_source or 'none'}），禁止静默落到默认空壳技术栈发布。"
        )
    elif selection_source not in ENGINE_SELECTION_ALLOWED:
        errors.append(f"无法识别的引擎选型来源: {selection_source}")
    try:
        from engine_plugins.registry import get_engine_plugin_registry

        get_engine_plugin_registry().resolve(engine_id)
        checks["engine_plugin_registered"] = True
    except Exception as exc:
        checks["engine_plugin_registered"] = False
        errors.append(f"引擎插件不可用: {engine_id} ({exc})")

    checks["engine_plugin_id"] = engine_id
    checks["engine_selection_source"] = selection_source
    checks["engine_selection_reason"] = selection_reason

    # 2. package.json 构建/测试脚本不得是 echo 等占位命令
    pkg_path = game_dir / "package.json"
    if pkg_path.is_file():
        pkg = _read_json(pkg_path)
        scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
        checks["package_json"] = True
        checks["scripts"] = scripts
        for key in ("build", "test"):
            value = scripts.get(key)
            if isinstance(value, str) and PLACEHOLDER_SCRIPT_RE.match(value):
                errors.append(f"game/package.json scripts.{key} 是占位空壳命令: {value!r}")
    else:
        checks["package_json"] = False
        errors.append("缺少 game/package.json，无法执行真实构建与冒烟。")

    harness = getattr(profile, "runtime_harness", None) or {}
    for key in ("build", "unit_test"):
        if not str(harness.get(key) or "").strip():
            errors.append(f"技术档案 runtime_harness.{key} 缺失。")

    # 3. 具体引擎入口与可玩性内容检查
    if engine_id == "html5-web":
        index_path = game_dir / "index.html"
        main_js = game_dir / "src" / "main.js"
        index_ok = index_path.is_file() and index_path.stat().st_size >= 200
        if not index_ok:
            errors.append("html5-web 工程缺少有效的 game/index.html 入口页面。")
        else:
            html = index_path.read_text(encoding="utf-8", errors="replace")
            if "<script" not in html.lower() or not re.search(r'src\s*=\s*["\'][^"\']+\.m?js', html, re.IGNORECASE):
                errors.append("game/index.html 未引用可执行 JavaScript 游戏入口。")
        main_ok = main_js.is_file() and main_js.stat().st_size >= 800
        main_text = main_js.read_text(encoding="utf-8", errors="replace") if main_js.is_file() else ""
        if not main_ok:
            errors.append("html5-web 工程缺少实质可玩逻辑 game/src/main.js（不存在或过小）。")
        if any(marker in main_text for marker in HTML5_TEMPLATE_MARKERS):
            errors.append("game/src/main.js 仍是 html5-web 插件注入的空壳模板，未实现真实玩法。")
        if any(marker in main_text for marker in HTML5_SKELETON_MARKERS) and main_js.stat().st_size < 2000:
            errors.append("game/src/main.js 仍是未实现玩法的提示空壳。")
        styles_ok = (game_dir / "styles.css").is_file()
        checks["html5_entry"] = {
            "index_html": index_path.is_file(),
            "main_js": main_js.is_file(),
            "main_js_bytes": main_js.stat().st_size if main_js.is_file() else 0,
            "styles_css": styles_ok,
        }
        if not styles_ok:
            errors.append("html5-web 工程缺少 game/styles.css。")
    elif engine_id == "godot4-2d":
        project_godot = game_dir / "project.godot"
        main_gd = game_dir / "src" / "main.gd"
        if not project_godot.is_file() or "config_version=5" not in project_godot.read_text(encoding="utf-8", errors="replace"):
            errors.append("godot4-2d 工程缺少有效的 game/project.godot。")
        if not main_gd.is_file() or main_gd.stat().st_size < 150:
            errors.append("godot4-2d 工程缺少实质玩法脚本 game/src/main.gd。")
        checks["godot_entry"] = {
            "project_godot": project_godot.is_file(),
            "main_gd_bytes": main_gd.stat().st_size if main_gd.is_file() else 0,
        }
    else:
        # 通用 Web/TS 技术栈（含内置 web-canvas-ts）：必须存在真实网页入口与实质逻辑
        index_path = game_dir / "index.html"
        ts_candidates = [
            p for p in (game_dir / "src" / "main.ts", game_dir / "src" / "main.js", game_dir / "src" / "index.ts")
            if p.is_file()
        ]
        if not index_path.is_file():
            errors.append(f"{engine_id} 工程缺少 game/index.html 可玩入口。")
        if not ts_candidates:
            errors.append(f"{engine_id} 工程缺少 game/src/main.ts 或 main.js 入口逻辑。")
        else:
            main_file = ts_candidates[0]
            size = main_file.stat().st_size
            text = main_file.read_text(encoding="utf-8", errors="replace")
            checks["generic_entry"] = {"index_html": index_path.is_file(), "main_file": str(main_file.relative_to(game_dir)), "main_bytes": size}
            if size < 500 or (re.search(r"\bENGINE_READY\s*=\s*true\b", text) and size < 800) or "runReplayScenario" in text and size < 500:
                errors.append(f"{main_file.relative_to(game_dir).as_posix()} 仅含占位空壳内容（{size} 字节），未实现可玩游戏逻辑。")

    # 4. Mock 空壳特征兜底：139 字节 main.ts + echo build/test
    stub_main = game_dir / "src" / "main.ts"
    if stub_main.is_file() and stub_main.stat().st_size < 500:
        stub_text = stub_main.read_text(encoding="utf-8", errors="replace")
        if "ENGINE_READY" in stub_text:
            errors.append("检测到 Mock 空壳 game/src/main.ts（仅导出 ENGINE_READY 占位常量）。")

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "checks": checks,
        "engine_plugin_id": engine_id,
        "engine_selection_source": selection_source,
        "engine_selection_reason": selection_reason,
    }

"""交付物真实性审计（下沉至 se_contracts，供执行层总合流 QA-FINAL 与编排层共用）。

校验规则走 se_contracts.deliverable_specs 单一事实源（new-SE v6.2 口径）：
阻止空壳工程、占位脚本与未显式选型的技术栈通过发布。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

from se_contracts.deliverable_specs import (
    HTML5_SKELETON_MARKERS,
    HTML5_TEMPLATE_MARKERS,
    PLACEHOLDER_SCRIPT_RE,
    engine_requires_package_json,
    validate_package_json_scripts,
    validate_tech_substantive_outputs,
)
from se_contracts.schemas import SessionState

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

    # 2. package.json 构建/测试脚本不得是 echo 等占位命令（与 L1 共用单一事实源）
    script_errs, pkg_info = validate_package_json_scripts(root, require_non_empty=False)
    checks["package_json"] = bool(pkg_info.get("package_json"))
    if pkg_info.get("package_json"):
        checks["scripts"] = pkg_info.get("scripts") or {}
        errors.extend(script_errs)
    elif engine_requires_package_json(engine_id):
        # Godot 等引擎骨架不含 package.json（SSOT required_files），
        # 构建/冒烟走 runtime_harness 的引擎命令，不在此误杀。
        errors.append("缺少 game/package.json，无法执行真实构建与冒烟。")

    harness = getattr(profile, "runtime_harness", None) or {}
    for key in ("build", "unit_test"):
        if not str(harness.get(key) or "").strip():
            errors.append(f"技术档案 runtime_harness.{key} 缺失。")

    # 3. 具体引擎入口与可玩性内容检查（复用 se_contracts.deliverable_specs 单一事实源）
    tech_errs, tech_checks = validate_tech_substantive_outputs(engine_id, root, strict_audit=True)
    for key, val in tech_checks.items():
        if key not in ("engine_plugin_id", "required_entry_files"):
            checks[key] = val
    errors.extend(tech_errs)

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "checks": checks,
        "engine_plugin_id": engine_id,
        "engine_selection_source": selection_source,
        "engine_selection_reason": selection_reason,
    }

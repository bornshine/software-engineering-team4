"""Authoritative scenario/v1 replay harness injector (Option 4A).

After TECH-001 (BOOTSTRAP group) is activated on main, L2 deterministically injects
the authoritative `scenario_replay.mjs` template into `game/tools/scenario_replay.mjs`,
pins `game/package.json` `scripts.replay`, and normalizes `tech_profile.runtime_harness`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .schemas import SessionState
from .state_owner import atomic_write_text
from .tech_scaffold import render_engine_theme_tokens

__all__ = [
    "TEMPLATE_PATH",
    "RULE_RUNTIME_TEMPLATE_PATH",
    "HTML5_MEDIA_RUNTIME_TEMPLATE_PATH",
    "HARNESS_REL_PATH",
    "HARNESS_RULE_RUNTIME_REL",
    "PLATFORM_RULE_RUNTIME_REL",
    "PLATFORM_HTML5_MEDIA_RUNTIME_REL",
    "CANONICAL_REPLAY_CMD",
    "inject_authoritative_replay_harness",
    "inject_rule_runtime_assets",
]

TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "scenario_replay.mjs"
RULE_RUNTIME_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "rule_runtime.mjs"
HTML5_MEDIA_RUNTIME_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "html5_media_runtime.mjs"
HARNESS_REL_PATH = "game/tools/scenario_replay.mjs"
HARNESS_RULE_RUNTIME_REL = "game/tools/rule_runtime.mjs"
PLATFORM_RULE_RUNTIME_REL = "game/src/platform/rule_runtime.mjs"
PLATFORM_HTML5_MEDIA_RUNTIME_REL = "game/src/platform/html5_media_runtime.mjs"
CANONICAL_REPLAY_CMD = "node tools/scenario_replay.mjs {scenario_file}"


def inject_rule_runtime_assets(workspace: Path) -> List[str]:
    """把共享规则运行时与 HTML5 实时媒体宿主落盘到回放器旁与平台受管路径（游戏运行时按相对路径导入）。"""
    modified: List[str] = []
    if not RULE_RUNTIME_TEMPLATE_PATH.is_file():
        return modified
    text = RULE_RUNTIME_TEMPLATE_PATH.read_text(encoding="utf-8")
    for rel in (HARNESS_RULE_RUNTIME_REL, PLATFORM_RULE_RUNTIME_REL):
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, text)
        modified.append(rel)
    if HTML5_MEDIA_RUNTIME_TEMPLATE_PATH.is_file():
        media_text = HTML5_MEDIA_RUNTIME_TEMPLATE_PATH.read_text(encoding="utf-8")
        media_target = workspace / PLATFORM_HTML5_MEDIA_RUNTIME_REL
        media_target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(media_target, media_text)
        modified.append(PLATFORM_HTML5_MEDIA_RUNTIME_REL)
    return modified


def inject_authoritative_replay_harness(
    session: SessionState,
    workspace: Path,
    *,
    visual_style_contract: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Delegate harness injection to the active GameEnginePlugin.

    显式引擎插件无法解析时直接抛错，不再静默降级到内置 web-canvas-ts 空壳夹具。
    对全部 HTML 家族引擎（html5-web / web-canvas-ts / 非 Godot 默认 Web）无条件
    确保平台共享规则运行时与 HTML5 媒体宿主存在并合并进返回清单，避免插件只
    写 scenario_replay 时漏掉 game/src/platform/*。
    """
    engine_plugin_id = (
        getattr(session.tech_profile, "engine_plugin_id", None)
        if session.tech_profile is not None
        else None
    )
    engine_norm = str(engine_plugin_id or "").strip().lower()
    is_godot = "godot" in engine_norm
    modified: List[str] = []
    plugin_returned: List[str] = []

    if engine_plugin_id:
        from engine_plugins.contracts import PluginValidationError
        from engine_plugins.registry import get_engine_plugin_registry
        from .schemas import OrchestratorError

        try:
            plugin = get_engine_plugin_registry().resolve(engine_plugin_id)
        except PluginValidationError as exc:
            raise OrchestratorError(
                "ERR_ENGINE_PLUGIN_UNAVAILABLE",
                f"技术档案指定的引擎插件不可用: {engine_plugin_id} ({exc.message})",
            ) from exc
        try:
            plugin_returned = list(
                plugin.inject_harness(
                    session, workspace, visual_style_contract=visual_style_contract
                )
                or []
            )
        except TypeError:
            plugin_returned = list(plugin.inject_harness(session, workspace) or [])
        modified.extend(plugin_returned)

    # 统一主题派生文件（HTML: game/styles/theme_tokens.css；Godot:
    # game/resources/theme_tokens.gd）：显式传入契约时刷新，否则仅在缺失时补建。
    theme_engine = engine_plugin_id or "web-canvas-ts"
    theme_rel, theme_content = render_engine_theme_tokens(
        theme_engine, visual_style_contract
    )
    theme_target = Path(workspace) / theme_rel
    if isinstance(visual_style_contract, dict) or not theme_target.is_file():
        theme_target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(theme_target, theme_content)
        modified.append(theme_rel)

    # 所有非 Godot（HTML 家族）引擎都必须具备平台共享运行时与媒体宿主。
    # 幂等写盘，统一合并返回清单，避免“插件返回非空便提前 return”漏掉
    # current/new 引擎的平台文件。
    if not is_godot:
        modified.extend(inject_rule_runtime_assets(workspace))

    # web-canvas-ts 内置 inject_harness 返回空（或未指定引擎走默认 Web 兜底）时，
    # 继续补齐权威回放器与 package replay 脚本；非空插件结果不再重复覆盖。
    need_fallback = (not engine_plugin_id) or (engine_norm == "web-canvas-ts" and not plugin_returned)
    if need_fallback and TEMPLATE_PATH.is_file():
        target_harness = workspace / HARNESS_REL_PATH
        target_harness.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target_harness, TEMPLATE_PATH.read_text(encoding="utf-8"))
        modified.append(HARNESS_REL_PATH)

        pkg_path = workspace / "game" / "package.json"
        pkg: dict = {}
        if pkg_path.is_file():
            try:
                loaded = json.loads(pkg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    pkg = loaded
            except Exception:
                pkg = {}
        pkg.setdefault("name", session.project_id)
        pkg.setdefault("version", "0.1.0")
        pkg.setdefault("private", True)
        scripts = dict(pkg.get("scripts") or {})
        scripts["replay"] = "node tools/scenario_replay.mjs"
        pkg["scripts"] = scripts
        pkg_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(pkg_path, json.dumps(pkg, ensure_ascii=False, indent=2) + "\n")
        modified.append("game/package.json")

        if session.tech_profile is not None:
            harness_cfg = dict(session.tech_profile.runtime_harness or {})
            harness_cfg["scenario_replay"] = CANONICAL_REPLAY_CMD
            session.tech_profile.runtime_harness = harness_cfg
    return sorted(set(modified))

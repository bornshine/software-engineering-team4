"""Starter template for external Game Engine Plugins (copy _template/ to plugins/engines/<your-engine>/)."""

from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any, Dict, List, Optional

from engine_plugins.contracts import (
    DeliberationGuidance,
    EngineCapabilities,
    EngineEnvironmentStatus,
    EnginePluginManifest,
    GameEnginePlugin,
)
from se_contracts.schemas import HandoffBundle, SessionState, TaskKind, TechProfile


class ExampleEnginePlugin(GameEnginePlugin):
    """示例引擎插件骨架（供其他开发者参考，下划线目录 `_template` 不会被自动加载）。"""

    def manifest(self) -> EnginePluginManifest:
        return EnginePluginManifest(
            plugin_id="example-engine",
            name="Example Engine Plugin",
            version="0.1.0",
            engine_family="custom",
            description="用于示范如何为本项目编写外部游戏引擎插件。",
            author="your-name",
            entry_point="plugin.py:ExampleEnginePlugin",
            supported_scope_tiers=["micro_2d", "indie_stylized_2d"],
            default_platform="desktop",
            default_language="gdscript",
            default_render="2d",
            data_format="yaml",
            capabilities=EngineCapabilities(
                dimensions=["2d"],
                headless_replay=False,
                auto_build=False,
                auto_test=False,
                asset_formats=["png", "svg"],
                audio_formats=["wav", "ogg"],
                script_extensions=[".gd"],
            ),
        )

    def detect_environment(self) -> EngineEnvironmentStatus:
        exe = shutil.which("godot") or shutil.which("godot4")
        return EngineEnvironmentStatus(
            detected=bool(exe),
            tool_name="Example Engine CLI",
            executable_path=exe or "",
            missing_tools=[] if exe else ["godot"],
            install_hint="安装对应引擎命令行工具并加入 PATH。",
        )

    def get_deliberation_guidance(self, scope_tier: str = "indie_stylized_2d") -> DeliberationGuidance:
        return DeliberationGuidance(
            plugin_id="example-engine",
            engine_name="Example Engine Plugin",
            recommended_scope_tiers=["micro_2d", "indie_stylized_2d"],
            art_constraints=["优先输出 PNG / SVG 素材与清晰的尺寸/锚点规范"],
            audio_constraints=["输出 WAV / OGG 音效与循环声景"],
            system_constraints=["逻辑状态机使用纯数据/事件驱动，便于自动化测试"],
        )

    def build_tech_profile(
        self,
        bundle: HandoffBundle,
        *,
        engine_config: Optional[Dict[str, Any]] = None,
    ) -> TechProfile:
        return TechProfile(
            engine_plugin_id="example-engine",
            engine_config=dict(engine_config or {}),
            platform="desktop",
            language="gdscript",
            render="2d",
            data_format="yaml",
            directories={
                "systems": "game/src/systems/",
                "narrative": "game/data/narrative/",
                "art": "game/assets/art/",
                "audio": "game/assets/audio/",
                "modules": "game/src/modules/",
                "generated": "game/src/generated/",
            },
            runtime_harness={
                "build": None,
                "unit_test": None,
                "scenario_replay": None,
                "perf_probe": None,
                "save_load_roundtrip": None,
                "render_preview": None,
            },
        )

    def get_task_writable_paths(
        self,
        kind: TaskKind,
        req_id: Optional[str] = None,
        gdd_ref: Optional[str] = None,
    ) -> Optional[List[str]]:
        # 返回 None 即沿用平台默认 game/ 目录结构；如需引擎专属目录（如 Unity Assets/），在此返回路径列表
        return None

    def inject_harness(self, session: SessionState, workspace: Path) -> List[str]:
        # 在 TECH-001 激活后，可在此向 workspace 注入引擎工程文件（如 project.godot）或自动化回放脚本
        return []

    def get_execution_prompt_addon(self, task_kind: str, tech_profile: TechProfile) -> str:
        return (
            super().get_execution_prompt_addon(task_kind, tech_profile)
            + " 请严格遵循本引擎的脚本与资源目录规范。"
        )

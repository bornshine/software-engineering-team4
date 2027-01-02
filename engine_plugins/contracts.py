"""Core contracts and base classes for extensible Game Engine Plugins.

Third-party or team-authored engine plugins (Godot, Unity, Unreal, Cocos, Phaser,
PyGame, RPG Maker, etc.) subclass `GameEnginePlugin` and ship a `plugin.yaml`
manifest inside `plugins/engines/<plugin-dir>/` (or register via Python entry points).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import os
import re
import secrets
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from se_contracts.schemas import HandoffBundle, SessionState, TaskKind, TechProfile

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

#: 系统声明与系统测试路径必须与 SYS 任务写域一致：目录与文件名全部使用小写 slug。
#: 注入到所有引擎插件提示词，覆盖 bootstrap/TECH-001 生成的系统骨架路径。
SYSTEM_PATH_CASE_RULE = (
    "系统声明与系统测试路径必须严格使用小写 req_id slug："
    "game/src/systems/<req_id 小写>/<req_id 小写>_system.json 与 "
    "game/tests/systems/<req_id 小写>/；例如 SYS-001 必须写作 "
    "game/src/systems/sys-001/sys-001_system.json，"
    "禁止使用 game/src/systems/SYS-001/ 或 SYS-001_system.json 等大写路径。"
)


def normalize_system_skeleton_paths(workspace: Path) -> List[str]:
    """Normalize uppercase system skeleton directories/file names to lowercase slugs.

    Bootstrap/TECH-001 AI output sometimes writes ``game/src/systems/SYS-001/
    SYS-001_system.json`` while the SYS write domain requires
    ``game/src/systems/sys-001/sys-001_system.json``.  On case-insensitive
    filesystems (Windows) the uppercase physical path survives in the Git tree
    and later candidate verification looking for the lowercase path fails.
    This deterministic pass renames them before commit/verification and returns
    the relative POSIX paths that were renamed (or moved to lowercase).
    """
    root_ws = Path(workspace)
    modified: List[str] = []
    case_insensitive = os.name == "nt"

    def _case_only_rename(src: Path, dst: Path) -> bool:
        tmp = src.parent / f".se-case-{secrets.token_hex(6)}"
        try:
            os.rename(src, tmp)
            os.rename(tmp, dst)
        except OSError:
            try:
                if tmp.exists():
                    os.rename(tmp, src)
            except OSError:
                pass
            return False
        return True

    for rel_root in ("game/src/systems", "game/tests/systems"):
        root = root_ws / rel_root
        if not root.is_dir():
            continue
        for entry in sorted(list(root.iterdir()), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            lower_dir = entry.name.lower()
            target_dir = root / lower_dir
            if entry.name != lower_dir:
                if not case_insensitive and target_dir.exists():
                    continue
                if not _case_only_rename(entry, target_dir):
                    continue
                entry = target_dir
                modified.append(entry.relative_to(root_ws).as_posix())
            for child in sorted(list(entry.iterdir()), key=lambda p: p.name):
                if child.is_dir():
                    continue
                lower_name = child.name.lower()
                if child.name == lower_name:
                    continue
                target_file = entry / lower_name
                if not case_insensitive and target_file.exists():
                    continue
                if _case_only_rename(child, target_file):
                    modified.append(target_file.relative_to(root_ws).as_posix())
    return sorted(set(modified))


class PluginValidationError(Exception):
    """Raised when a game engine plugin manifest or class fails validation."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class EngineCapabilities(BaseModel):
    """Structured capability flags advertised by a game engine plugin."""

    model_config = ConfigDict(extra="allow")

    dimensions: List[Literal["2d", "2.5d", "3d"]] = Field(default_factory=lambda: ["2d"])
    headless_replay: bool = False
    auto_build: bool = False
    auto_test: bool = False
    asset_formats: List[str] = Field(default_factory=lambda: ["png", "svg"])
    audio_formats: List[str] = Field(default_factory=lambda: ["wav", "ogg"])
    script_extensions: List[str] = Field(default_factory=list)


class EngineEnvironmentStatus(BaseModel):
    """Result of probing whether this engine's local CLI / SDK toolchain is installed."""

    detected: bool = False
    tool_name: str = ""
    executable_path: str = ""
    version: str = ""
    missing_tools: List[str] = Field(default_factory=list)
    install_hint: str = ""
    notes: str = ""
    # 外部桥接状态：例如 Godot 插件必须通过用户自行安装的 Godot AI MCP 插件控制 Godot 编辑器，
    # 本平台不会代为安装/配置 MCP；未安装时如实标记，不能假装可操作。
    integration_mode: str = ""
    mcp_required: bool = False
    mcp_installed: bool = False
    mcp_server_running: bool = False
    mcp_editor_connected: bool = False
    mcp_sessions: int = 0
    mcp_endpoint: str = ""
    mcp_note: str = ""


class EnginePluginManifest(BaseModel):
    """Declarative metadata loaded from `plugin.yaml` / `plugin.json` or returned by a plugin."""

    model_config = ConfigDict(extra="allow")

    schema_version: str = "engine_plugin/v1"
    plugin_id: str
    name: str
    version: str = "0.1.0"
    engine_family: str = "custom"
    description: str = ""
    author: str = "community"
    homepage: str = ""
    entry_point: str = "plugin.py:Plugin"
    supported_scope_tiers: List[str] = Field(
        default_factory=lambda: ["micro_2d", "indie_stylized_2d", "indie_light_25d"]
    )
    default_platform: str = "desktop"
    default_language: str = "gdscript"
    default_render: str = "2d"
    data_format: Literal["yaml", "json"] = "yaml"
    capabilities: EngineCapabilities = Field(default_factory=EngineCapabilities)
    config_schema: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("plugin_id")
    @classmethod
    def _validate_plugin_id(cls, value: str) -> str:
        clean = (value or "").strip().lower()
        if not PLUGIN_ID_RE.match(clean):
            raise ValueError(
                f"plugin_id '{value}' 非法：仅允许小写字母、数字、连字符和下划线（2~64 字符）。"
            )
        return clean


class DeliberationGuidance(BaseModel):
    """Engine-specific high-level guidance injected into Layer 1 without leaking HOW into specs."""

    plugin_id: str
    engine_name: str
    recommended_scope_tiers: List[str] = Field(default_factory=list)
    art_constraints: List[str] = Field(default_factory=list)
    audio_constraints: List[str] = Field(default_factory=list)
    system_constraints: List[str] = Field(default_factory=list)
    notes: str = ""


class VisualFrameRecord(BaseModel):
    """One captured visual keyframe with DOM / draw / canvas telemetry."""

    model_config = ConfigDict(extra="allow")

    state: str = ""
    path: str = ""
    width: int = 0
    height: int = 0
    sha256: str = ""
    dom_telemetry: Dict[str, Any] = Field(default_factory=dict)
    drawn_assets: List[Dict[str, Any]] = Field(default_factory=list)
    canvas_stats: Dict[str, Any] = Field(default_factory=dict)


class VisualCaptureBundle(BaseModel):
    """Cross-engine standard visual keyframe capture payload."""

    model_config = ConfigDict(extra="allow")

    schema_version: str = "visual_capture/v1"
    engine: str = ""
    captured: bool = False
    skip_reason: str = ""
    frames: List[VisualFrameRecord] = Field(default_factory=list)
    viewport: Dict[str, int] = Field(default_factory=dict)
    elapsed_ms: float = 0.0
    warnings: List[str] = Field(default_factory=list)


class GameEnginePlugin(ABC):
    """
    游戏引擎插件抽象基类（供外部开发者实现 Unity / Godot / Unreal / Cocos / Phaser 等具体引擎插件）。

    接入方式：
    1. 在 `plugins/engines/<your-engine>/` 下放置 `plugin.yaml` 和 `plugin.py`；
    2. 继承 `GameEnginePlugin` 并实现 `manifest()` 与 `build_tech_profile()`（其余钩子均提供默认实现，可按需覆盖）；
    3. 在工作台「引擎插件」面板点击「刷新扫描插件」即可热加载生效。
    """

    @abstractmethod
    def manifest(self) -> EnginePluginManifest:
        """返回插件声明元数据。"""

    def detect_environment(self) -> EngineEnvironmentStatus:
        """探测本机是否已安装该引擎的命令行或构建工具（子类可覆盖）。"""
        meta = self.manifest()
        return EngineEnvironmentStatus(
            detected=False,
            tool_name=meta.engine_family,
            notes="该插件未实现本机环境探测钩子。",
        )

    def get_deliberation_guidance(self, scope_tier: str = "indie_stylized_2d") -> DeliberationGuidance:
        """第一层策划期参考约束（纯边界与资产格式建议，不引入具体代码实现细节）。"""
        meta = self.manifest()
        return DeliberationGuidance(
            plugin_id=meta.plugin_id,
            engine_name=meta.name,
            recommended_scope_tiers=list(meta.supported_scope_tiers),
            art_constraints=[f"推荐美术资源格式：{', '.join(meta.capabilities.asset_formats)}"],
            audio_constraints=[f"推荐音频资源格式：{', '.join(meta.capabilities.audio_formats)}"],
            system_constraints=[f"目标平台：{meta.default_platform} / 渲染管线：{meta.default_render}"],
            notes=meta.description,
        )

    @abstractmethod
    def build_tech_profile(
        self,
        bundle: HandoffBundle,
        *,
        engine_config: Optional[Dict[str, Any]] = None,
    ) -> TechProfile:
        """第二层 B-1 / G1 阶段：根据第一层交接包生成该引擎专属的 TechProfile 提案。"""

    def get_task_writable_paths(
        self,
        kind: TaskKind,
        req_id: Optional[str] = None,
        gdd_ref: Optional[str] = None,
    ) -> Optional[List[str]]:
        """
        可选覆盖：为第二/三层各工种任务返回引擎特定的写域路径白名单。
        返回 None 表示沿用平台标准 `game/` 目录规范。
        """
        return None

    def inject_harness(self, session: SessionState, workspace: Path) -> List[str]:
        """
        可选覆盖：在 TECH-001 激活后向项目主工作区注入引擎专属自动化验收/回放夹具。
        返回修改或新增的相对文件路径列表。
        """
        return []

    def get_execution_prompt_addon(self, task_kind: str, tech_profile: TechProfile) -> str:
        """
        第三层执行期：向 AI 生产/验收 Agent 追加的引擎专属上下文与工程规范说明。
        """
        meta = self.manifest()
        return (
            f"目标游戏引擎插件：{meta.name} ({meta.plugin_id}, v{meta.version})。"
            f"目标平台={tech_profile.platform}，开发语言={tech_profile.language}，"
            f"渲染后端={tech_profile.render}，数据格式={tech_profile.data_format}。"
            f"所有产出必须严格遵循 tech_profile.directories 中的目录结构。"
            f"{SYSTEM_PATH_CASE_RULE}"
        )

    def validate_artifact_files(
        self,
        task_kind: str,
        files: Dict[str, bytes],
        workspace: Path,
    ) -> List[str]:
        """
        可选覆盖：执行引擎特定的静态文件校验。
        返回错误描述列表；返回空列表表示校验通过。
        """
        return []

    def get_runtime_media_guidance(self) -> str:
        """
        第三层 INTEG-RUNTIME 联调期：返回引擎专属的实时主循环、单一权威状态源、
        真实美术渲染与真实音频播放规范说明。
        默认返回空字符串，保持未覆盖该钩子的自定义/模板插件 100% 向后兼容。
        """
        return ""

    def capture_visual_frames(
        self,
        workspace: Path,
        contract: Any = None,
        output_dir: Optional[Path] = None,
        timeout_sec: float = 30.0,
    ) -> VisualCaptureBundle:
        """可选跨引擎关键帧采集钩子；默认返回未实现（向后兼容）。"""
        return VisualCaptureBundle(
            engine=self.manifest().plugin_id,
            captured=False,
            skip_reason="not_implemented",
        )

    def verify_playable_entry(
        self,
        workspace: Path,
        *,
        timeout_sec: float = 25.0,
    ) -> Dict[str, Any]:
        """
        跨引擎可玩性与真实媒体硬门核验钩子。

        统一返回结构：
        ``{ok, skipped, engine_plugin_id, checks, failures, details}``。
        默认实现返回 ``skipped=True``，确保未实现探测器的插件向后兼容。
        """
        return {
            "ok": True,
            "skipped": True,
            "engine_plugin_id": self.manifest().plugin_id,
            "checks": {},
            "failures": [],
            "details": {"reason": "plugin_has_no_playability_probe"},
        }

from __future__ import annotations

import importlib.util
import inspect
import re
import time
from pathlib import Path
from typing import Literal

import yaml

from app.config import Settings
from app.errors import WorkbenchError
from app.models.engine import (
    AssetPluginInfo,
    EngineCatalogItem,
    EngineScaffoldResponse,
    EnvDetectionResult,
)
from app.plugins.base import AssetProviderPlugin, GameEnginePlugin
from app.plugins.godot4_plugin import Godot4Plugin
from app.plugins.html5_plugin import Html5CanvasPlugin
from app.plugins.svg_asset import (
    ReservedImageGenSlot,
    SvgAssetProvider,
    WavSynthAssetProvider,
)

_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,40}$")
_BUILTIN_IDS = frozenset({"html5_canvas", "godot4_2d"})

_EXTERNAL_PLUGIN_YAML = """plugin_id: {plugin_id}
display_name: "{display_name}"
platform: "{platform}"
language: "{language}"
renderer: "Custom"
supported_assets:
  - svg
  - wav
  - json
requires_mcp: false
description: "由游策工作台脚手架生成的外部游戏引擎插件。"
"""

_EXTERNAL_PLUGIN_PY = """from __future__ import annotations

import hashlib
import json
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


class ExternalEnginePlugin(GameEnginePlugin):
    def manifest(self) -> EngineManifest:
        return EngineManifest(
            plugin_id="{plugin_id}",
            display_name="{display_name}",
            platform="{platform}",
            language="{language}",
            renderer="Custom",
            supported_assets=["svg", "wav", "json"],
            requires_mcp=False,
            source="local_external",
            description="由游策工作台脚手架生成的外部游戏引擎插件。",
        )

    def detect_environment(self) -> EnvDetectionResult:
        return EnvDetectionResult(
            plugin_id="{plugin_id}",
            ready=True,
            cli_found=False,
            mcp_required=False,
            mcp_connected=False,
            mcp_note="外部插件示例默认就绪，可按需接入真实 CLI 探测。",
        )

    def scaffold_project(self, workspace: Path, profile: dict[str, Any]) -> list[str]:
        workspace.mkdir(parents=True, exist_ok=True)
        entry = workspace / "asset_manifest.json"
        if not entry.exists():
            entry.write_text(
                json.dumps({{"version": "1.0", "assets": {{}}}}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        return ["asset_manifest.json"]

    def get_write_scopes(self, kind: str, req_id: str, module_id: str) -> list[str]:
        mod = (module_id or "core").lower()
        req = (req_id or mod).lower()
        return [f"src/{{kind or 'system'}}/{{mod}}/{{req}}.txt"]

    def verify_build_and_replay(
        self, workspace: Path, scenarios: list[dict[str, Any]]
    ) -> BuildVerifyResult:
        manifest_ok = (workspace / "asset_manifest.json").exists()
        return BuildVerifyResult(
            plugin_id="{plugin_id}",
            passed=manifest_ok,
            mode="static_only",
            checks=[
                BuildVerifyCheck(
                    name="asset_manifest_exists",
                    passed=manifest_ok,
                    detail="asset_manifest.json 已存在。" if manifest_ok else "缺少 asset_manifest.json。",
                )
            ],
            errors=[] if manifest_ok else ["缺少 asset_manifest.json。"],
        )

    def prepare_preview(self, workspace: Path, project_id: str = "") -> PreviewInfo:
        key = hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:16]
        return PreviewInfo(
            ready=False,
            entry_rel_path="asset_manifest.json",
            preview_url="",
            preview_key=key,
            note="外部插件示例尚未配置浏览器预览入口。",
        )


def create_plugin() -> GameEnginePlugin:
    return ExternalEnginePlugin()
"""

_EXTERNAL_PLUGIN_README = """# {display_name} (`{plugin_id}`)

由游策工作台生成的外部游戏引擎插件骨架。

- `plugin.yaml`：插件清单元数据
- `plugin.py`：实现 `GameEnginePlugin` 6 方法标准契约（`create_plugin()` 工厂）

修改后在引擎中心点击「刷新加载」即可即时热重载。
"""


class PluginRegistry:
    """4-level hot-discovery registry for game engine & asset provider plugins."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._engines: dict[str, GameEnginePlugin] = {}
        self._sources: dict[str, Literal["builtin", "local_external", "env_external"]] = {}
        self._asset_providers: dict[str, AssetProviderPlugin] = {}
        self.load_errors: dict[str, str] = {}
        self._reload_counter = 0

        for provider in (
            SvgAssetProvider(),
            WavSynthAssetProvider(),
            ReservedImageGenSlot(),
        ):
            self._asset_providers[provider.info().plugin_id] = provider

        self.reload()

    def _register_engine(
        self,
        plugin: GameEnginePlugin,
        source: Literal["builtin", "local_external", "env_external"],
    ) -> None:
        pid = plugin.manifest().plugin_id
        self._engines[pid] = plugin
        self._sources[pid] = source

    def _load_external_dir(
        self,
        base_dir: Path,
        source: Literal["local_external", "env_external"],
    ) -> None:
        if not base_dir.exists() or not base_dir.is_dir():
            return
        for child in sorted(base_dir.iterdir()):
            if not child.is_dir():
                continue
            yaml_path = child / "plugin.yaml"
            py_path = child / "plugin.py"
            if not yaml_path.exists() or not py_path.exists():
                continue
            try:
                meta = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
                if not isinstance(meta, dict):
                    raise ValueError("plugin.yaml 必须是字典对象。")
                yaml_pid = str(meta.get("plugin_id") or child.name).strip()
                if yaml_pid in _BUILTIN_IDS:
                    raise ValueError(f"外部插件禁止覆盖内置插件 ID：{yaml_pid}")

                self._reload_counter += 1
                mod_name = f"gamecraft_ext_plugin_{yaml_pid}_{self._reload_counter}_{time.time_ns()}"
                spec = importlib.util.spec_from_file_location(mod_name, py_path)
                if spec is None or spec.loader is None:
                    raise RuntimeError(f"无法加载插件脚本：{py_path}")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)

                plugin: GameEnginePlugin | None = None
                factory = getattr(module, "create_plugin", None)
                if callable(factory):
                    candidate = factory()
                    if isinstance(candidate, GameEnginePlugin):
                        plugin = candidate
                if plugin is None:
                    for _name, obj in inspect.getmembers(module, inspect.isclass):
                        if (
                            issubclass(obj, GameEnginePlugin)
                            and obj is not GameEnginePlugin
                            and obj.__module__ == module.__name__
                        ):
                            plugin = obj()
                            break
                if plugin is None:
                    raise ValueError("plugin.py 缺少 create_plugin() 或 GameEnginePlugin 子类。")

                actual_pid = plugin.manifest().plugin_id
                if actual_pid in _BUILTIN_IDS:
                    raise ValueError(f"外部插件禁止覆盖内置插件 ID：{actual_pid}")

                self._register_engine(plugin, source)
            except Exception as exc:
                self.load_errors[child.name] = str(exc)

    def reload(self) -> list[EngineCatalogItem]:
        """4-level discovery: builtin HTML5 -> builtin Godot 4 -> local external -> env external."""
        self._engines.clear()
        self._sources.clear()
        self.load_errors.clear()

        # Level 1: built-in default HTML5 Web (Canvas 2D)
        self._register_engine(Html5CanvasPlugin(), "builtin")
        # Level 2: built-in Godot 4 (2D)
        self._register_engine(Godot4Plugin(), "builtin")
        # Level 3: local external plugin directory
        self._load_external_dir(self._settings.external_engine_plugins_dir, "local_external")
        # Level 4: extra env-configured external plugin directories
        for extra_dir in self._settings.extra_engine_plugin_dirs:
            self._load_external_dir(extra_dir, "env_external")

        return self.list_engines()

    def list_engines(self) -> list[EngineCatalogItem]:
        items: list[EngineCatalogItem] = []
        for pid, plugin in self._engines.items():
            manifest = plugin.manifest().model_copy(
                update={"source": self._sources.get(pid, "builtin")}
            )
            detection = plugin.detect_environment()
            items.append(EngineCatalogItem(manifest=manifest, detection=detection))
        return items

    def list_asset_plugins(self) -> list[AssetPluginInfo]:
        return [provider.info() for provider in self._asset_providers.values()]

    def get_engine(self, plugin_id: str) -> GameEnginePlugin:
        plugin = self._engines.get(plugin_id)
        if plugin is None:
            raise WorkbenchError(
                "ENGINE_PLUGIN_ERROR",
                meaning=f"未找到指定的游戏引擎插件：{plugin_id}",
                details={"plugin_id": plugin_id, "available": list(self._engines.keys())},
            )
        return plugin

    def detect_engine(self, plugin_id: str) -> EnvDetectionResult:
        return self.get_engine(plugin_id).detect_environment()

    def get_asset_provider(self, plugin_id: str) -> AssetProviderPlugin:
        provider = self._asset_providers.get(plugin_id)
        if provider is None:
            raise WorkbenchError(
                "ENGINE_PLUGIN_ERROR",
                meaning=f"未找到指定的资产插件：{plugin_id}",
                details={
                    "plugin_id": plugin_id,
                    "available": list(self._asset_providers.keys()),
                },
            )
        return provider

    def scaffold_external_plugin(
        self,
        plugin_id: str,
        display_name: str,
        language: str = "JavaScript",
        platform: str = "Web",
    ) -> EngineScaffoldResponse:
        pid = (plugin_id or "").strip()
        if not _PLUGIN_ID_RE.match(pid):
            raise WorkbenchError(
                "ENGINE_PLUGIN_ERROR",
                meaning=f"插件 ID 格式非法：{pid}",
                details={"plugin_id": pid},
            )
        if pid in _BUILTIN_IDS:
            raise WorkbenchError(
                "ENGINE_PLUGIN_ERROR",
                meaning=f"禁止覆盖内置引擎插件 ID：{pid}",
                details={"plugin_id": pid},
            )

        base_dir = self._settings.external_engine_plugins_dir
        base_dir.mkdir(parents=True, exist_ok=True)
        plugin_dir = base_dir / pid
        if plugin_dir.exists():
            raise WorkbenchError(
                "ENGINE_PLUGIN_ERROR",
                meaning=f"外部插件目录已存在：{pid}",
                details={"plugin_dir": str(plugin_dir)},
            )

        plugin_dir.mkdir(parents=True, exist_ok=False)
        safe_name = (display_name or pid).strip().replace('"', '\\"')
        safe_lang = (language or "JavaScript").strip().replace('"', '\\"')
        safe_platform = (platform or "Web").strip().replace('"', '\\"')

        yaml_path = plugin_dir / "plugin.yaml"
        py_path = plugin_dir / "plugin.py"
        readme_path = plugin_dir / "README.md"

        yaml_path.write_text(
            _EXTERNAL_PLUGIN_YAML.format(
                plugin_id=pid,
                display_name=safe_name,
                platform=safe_platform,
                language=safe_lang,
            ),
            encoding="utf-8",
        )
        py_path.write_text(
            _EXTERNAL_PLUGIN_PY.format(
                plugin_id=pid,
                display_name=safe_name,
                platform=safe_platform,
                language=safe_lang,
            ),
            encoding="utf-8",
        )
        readme_path.write_text(
            _EXTERNAL_PLUGIN_README.format(plugin_id=pid, display_name=safe_name),
            encoding="utf-8",
        )

        engines = self.reload()
        return EngineScaffoldResponse(
            plugin_id=pid,
            plugin_dir=str(plugin_dir),
            files_created=["plugin.yaml", "plugin.py", "README.md"],
            engines=engines,
        )

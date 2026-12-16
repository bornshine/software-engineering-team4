"""Game Engine Plugin Registry: auto-discovery, validation, hot-reload, and scaffolding."""

from __future__ import annotations

from dataclasses import dataclass
import importlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
import yaml

from .builtin.web_canvas_ts.plugin import WebCanvasTsPlugin
from .contracts import (
    PLUGIN_ID_RE,
    EngineEnvironmentStatus,
    EnginePluginManifest,
    GameEnginePlugin,
    PluginValidationError,
)

DEFAULT_ENGINE_PLUGIN_ID = "web-canvas-ts"
ENTRY_POINT_GROUP = "rjgc.engine_plugins"


@dataclass
class RegisteredEnginePlugin:
    plugin: GameEnginePlugin
    manifest: EnginePluginManifest
    source: str  # builtin | directory | entrypoint | programmatic
    plugin_dir: Optional[Path] = None
    enabled: bool = True


class EnginePluginRegistry:
    """
    游戏引擎插件注册中心与热加载器：
    - 内置默认插件 `web-canvas-ts`（保证零外部插件时系统开箱即用）；
    - 自动扫描 `plugins/engines/*` 及环境变量 `SE_ENGINE_PLUGIN_DIRS` 中的外部插件目录（读取 `plugin.yaml`/`plugin.json`）；
    - 自动发现已安装的 Python 包入口点 `rjgc.engine_plugins`；
    - 对损坏的外部插件严格隔离并记录到 `load_errors`，绝不导致主服务崩溃；
    - 支持运行期热重载 (`reload()`)、启停切换、默认引擎设定及一键脚手架生成 (`scaffold_plugin()`)。
    """

    def __init__(
        self,
        *,
        base_dir: Optional[Path] = None,
        plugin_dirs: Optional[List[Path]] = None,
        settings_path: Optional[Path] = None,
        auto_discover: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self.base_dir = (base_dir or Path(__file__).resolve().parent.parent).resolve()
        self.settings_path = settings_path or (self.base_dir / ".studio_engine_plugins.json")
        self.plugin_dirs: List[Path] = self._resolve_plugin_dirs(plugin_dirs)
        self._plugins: Dict[str, RegisteredEnginePlugin] = {}
        self._programmatic: Dict[str, GameEnginePlugin] = {}
        self._load_errors: List[Dict[str, Any]] = []
        self._disabled_ids: set[str] = set()
        # 显式启用过的插件顺序（后启用者优先），用于“启用即自动选用该技术栈”与停用回退。
        self._enabled_ids: List[str] = []
        self._legacy_external_enabled = False
        self._user_selected_default = False
        self.default_plugin_id: str = DEFAULT_ENGINE_PLUGIN_ID
        self._load_settings()
        if auto_discover:
            self.reload()

    def _resolve_plugin_dirs(self, explicit: Optional[List[Path]]) -> List[Path]:
        dirs: List[Path] = []
        if explicit is not None:
            for p in explicit:
                resolved = p.resolve() if p.is_absolute() else (self.base_dir / p).resolve()
                if resolved not in dirs:
                    dirs.append(resolved)
        else:
            default_dir = (self.base_dir / "plugins" / "engines").resolve()
            dirs.append(default_dir)
            raw_env = os.environ.get("SE_ENGINE_PLUGIN_DIRS", "").strip()
            if raw_env:
                for chunk in raw_env.split(os.pathsep):
                    chunk = chunk.strip()
                    if not chunk:
                        continue
                    p = Path(chunk)
                    resolved = p.resolve() if p.is_absolute() else (self.base_dir / p).resolve()
                    if resolved not in dirs:
                        dirs.append(resolved)
        return dirs

    def _load_settings(self) -> None:
        if not self.settings_path or not self.settings_path.is_file():
            return
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("default_plugin_id"), str) and data["default_plugin_id"].strip():
                    self.default_plugin_id = data["default_plugin_id"].strip().lower()
                if isinstance(data.get("disabled_ids"), list):
                    self._disabled_ids = {str(x).strip().lower() for x in data["disabled_ids"] if str(x).strip()}
                if isinstance(data.get("enabled_ids"), list):
                    seen: List[str] = []
                    for x in data["enabled_ids"]:
                        clean = str(x).strip().lower()
                        if clean and clean not in seen:
                            seen.append(clean)
                    self._enabled_ids = seen
                    self._legacy_external_enabled = False
                else:
                    # 兼容旧版设置文件（仅记录 disabled_ids，外部插件默认启用）
                    self._legacy_external_enabled = True
                explicit = data.get("user_selected_default")
                if isinstance(explicit, bool):
                    self._user_selected_default = explicit
                elif self.default_plugin_id != DEFAULT_ENGINE_PLUGIN_ID:
                    self._user_selected_default = True
        except Exception:
            pass

    def _save_settings(self) -> None:
        if not self.settings_path:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "default_plugin_id": self.default_plugin_id,
            "enabled_ids": list(self._enabled_ids),
            "disabled_ids": sorted(self._disabled_ids),
            "user_selected_default": bool(self._user_selected_default),
        }
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.settings_path)

    def register(
        self,
        plugin: GameEnginePlugin,
        *,
        source: str = "programmatic",
        plugin_dir: Optional[Path] = None,
        enabled: Optional[bool] = None,
    ) -> EnginePluginManifest:
        if not isinstance(plugin, GameEnginePlugin):
            raise PluginValidationError("ERR_PLUGIN_INVALID_TYPE", "插件实例必须继承自 GameEnginePlugin。")
        meta = plugin.manifest()
        if not isinstance(meta, EnginePluginManifest):
            meta = EnginePluginManifest.model_validate(meta)
        with self._lock:
            if source == "programmatic":
                self._programmatic[meta.plugin_id] = plugin
            if enabled is None:
                if meta.plugin_id == DEFAULT_ENGINE_PLUGIN_ID:
                    enabled = True
                elif meta.plugin_id in self._disabled_ids:
                    enabled = False
                elif source in ("programmatic", "entrypoint"):
                    enabled = True
                elif self._legacy_external_enabled:
                    enabled = True
                else:
                    # 外部引擎插件默认停用，用户在插件面板显式“启用”后才会自动选用其技术栈。
                    enabled = meta.plugin_id in self._enabled_ids
            self._plugins[meta.plugin_id] = RegisteredEnginePlugin(
                plugin=plugin,
                manifest=meta,
                source=source,
                plugin_dir=plugin_dir,
                enabled=bool(enabled),
            )
        return meta

    def _pick_fallback_default_locked(self) -> str:
        """在没有有效默认选择时，优先回退到最近启用且仍启用的外部插件，否则内置兜底。"""
        for pid in reversed(self._enabled_ids):
            entry = self._plugins.get(pid)
            if entry is not None and entry.enabled:
                return pid
        builtin = self._plugins.get(DEFAULT_ENGINE_PLUGIN_ID)
        if builtin is not None and builtin.enabled:
            return DEFAULT_ENGINE_PLUGIN_ID
        return DEFAULT_ENGINE_PLUGIN_ID

    def _load_manifest_file(self, folder: Path) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
        for fname in ("plugin.yaml", "plugin.yml", "plugin.json"):
            fpath = folder / fname
            if fpath.is_file():
                text = fpath.read_text(encoding="utf-8")
                raw = json.loads(text) if fname.endswith(".json") else yaml.safe_load(text)
                if not isinstance(raw, dict):
                    raise PluginValidationError("ERR_PLUGIN_MANIFEST", f"{fpath.name} 顶层必须是对象映射。")
                return fpath, raw
        return None, None

    def _instantiate_from_directory(self, folder: Path, meta: EnginePluginManifest) -> GameEnginePlugin:
        ep = (meta.entry_point or "plugin.py:Plugin").strip()
        if ":" not in ep:
            raise PluginValidationError(
                "ERR_PLUGIN_ENTRYPOINT",
                f"entry_point 格式错误 '{ep}'，应为 'plugin.py:ClassName' 或 'module:ClassName'。",
            )
        mod_ref, cls_name = ep.split(":", 1)
        mod_ref = mod_ref.strip()
        cls_name = cls_name.strip()

        if mod_ref.endswith(".py"):
            py_file = (folder / mod_ref).resolve()
        else:
            cand = (folder / f"{mod_ref.replace('.', '/')}.py").resolve()
            py_file = cand if cand.is_file() else (folder / "plugin.py").resolve()

        if not py_file.is_relative_to(folder.resolve()):
            raise PluginValidationError("ERR_PLUGIN_PATH_ESCAPE", f"entry_point 不允许越出插件目录: {mod_ref}")
        if not py_file.is_file():
            raise PluginValidationError("ERR_PLUGIN_MISSING_FILE", f"找不到插件入口文件: {py_file.name}")

        safe_mod_name = f"_rjgc_engine_plugin_{re.sub(r'[^a-zA-Z0-9_]', '_', meta.plugin_id)}"
        spec = importlib.util.spec_from_file_location(safe_mod_name, str(py_file))
        if spec is None or spec.loader is None:
            raise PluginValidationError("ERR_PLUGIN_IMPORT", f"无法加载模块规范: {py_file}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cls = getattr(module, cls_name, None)
        if cls is None:
            raise PluginValidationError("ERR_PLUGIN_CLASS_NOT_FOUND", f"入口文件 {py_file.name} 中未找到类 '{cls_name}'。")
        instance = cls() if isinstance(cls, type) else cls
        if not isinstance(instance, GameEnginePlugin):
            raise PluginValidationError("ERR_PLUGIN_INVALID_TYPE", f"'{cls_name}' 必须继承 GameEnginePlugin。")
        return instance

    def reload(self) -> Dict[str, Any]:
        """重新扫描内置插件、外部目录插件与 Python entry_points，热更新注册表。"""
        with self._lock:
            self._plugins = {}
            self._load_errors = []

            # 1. Built-in default reference plugin
            self.register(WebCanvasTsPlugin(), source="builtin")

            # 2. Re-attach programmatic registrations
            for pid, p_inst in self._programmatic.items():
                try:
                    self.register(p_inst, source="programmatic")
                except Exception as exc:
                    self._load_errors.append({"location": f"programmatic:{pid}", "error": str(exc)})

            # 3. External drop-in directories
            for root_dir in self.plugin_dirs:
                if not root_dir.is_dir():
                    continue
                for child in sorted(root_dir.iterdir()):
                    if not child.is_dir() or child.name.startswith(("_", ".")):
                        continue
                    try:
                        mpath, raw = self._load_manifest_file(child)
                        if mpath is None or raw is None:
                            continue
                        manifest = EnginePluginManifest.model_validate(raw)
                        instance = self._instantiate_from_directory(child, manifest)
                        inst_manifest = instance.manifest()
                        if inst_manifest.plugin_id != manifest.plugin_id:
                            raise PluginValidationError(
                                "ERR_PLUGIN_ID_MISMATCH",
                                f"plugin.yaml 的 plugin_id ({manifest.plugin_id}) 与代码 manifest() ({inst_manifest.plugin_id}) 不一致。",
                            )
                        self.register(instance, source="directory", plugin_dir=child.resolve())
                    except Exception as exc:
                        self._load_errors.append(
                            {
                                "location": str(child),
                                "folder": child.name,
                                "error": str(exc),
                            }
                        )

            # 4. Python installed package entry points (optional third-party pip packages)
            try:
                eps = importlib.metadata.entry_points()
                group_eps = eps.select(group=ENTRY_POINT_GROUP) if hasattr(eps, "select") else eps.get(ENTRY_POINT_GROUP, [])
                for ep in group_eps:
                    try:
                        loaded = ep.load()
                        inst = loaded() if isinstance(loaded, type) else loaded
                        self.register(inst, source="entrypoint")
                    except Exception as exc:
                        self._load_errors.append({"location": f"entrypoint:{ep.name}", "error": str(exc)})
            except Exception:
                pass

            if self.default_plugin_id not in self._plugins or not self._plugins[self.default_plugin_id].enabled:
                self._user_selected_default = False
                self.default_plugin_id = self._pick_fallback_default_locked()

            return self.get_snapshot(probe_env=False)

    def list_plugins(self, *, enabled_only: bool = False) -> List[RegisteredEnginePlugin]:
        with self._lock:
            items = list(self._plugins.values())
            if enabled_only:
                items = [x for x in items if x.enabled]
            return items

    def get(self, plugin_id: Optional[str] = None) -> Optional[GameEnginePlugin]:
        with self._lock:
            target = (plugin_id or self.default_plugin_id or DEFAULT_ENGINE_PLUGIN_ID).strip().lower()
            entry = self._plugins.get(target)
            if entry is not None and entry.enabled:
                return entry.plugin
            return None

    def resolve(self, plugin_id: Optional[str] = None) -> GameEnginePlugin:
        """
        解析目标插件：
        - 显式传入 ``plugin_id`` 且插件已加载时直接返回（即便之后被停用，已锁定该技术栈的项目仍可继续）；
        - 显式传入 ``plugin_id`` 但插件不存在时抛出 ERR_PLUGIN_NOT_FOUND，绝不静默回退到内置空壳；
        - 未指定时使用当前自动选用的技术栈插件（启用插件即自动选用）；
        - 不存在/未指定且无可用默认时回退到内置兜底 ``web-canvas-ts``。
        """
        with self._lock:
            if plugin_id:
                clean = str(plugin_id).strip().lower()
                explicit = self._plugins.get(clean)
                if explicit is not None:
                    return explicit.plugin
                available = sorted(self._plugins.keys())
                raise PluginValidationError(
                    "ERR_PLUGIN_NOT_FOUND",
                    f"未找到显式指定的游戏引擎插件: {clean}（已发现: {', '.join(available)}）",
                    {"requested": clean, "available": available},
                )
            else:
                hit = self.get(self.default_plugin_id)
                if hit is not None:
                    return hit
            fallback = self.get(self.default_plugin_id)
            if fallback is None:
                fallback = self.get(self._pick_fallback_default_locked())
            if fallback is None:
                fallback = self.get(DEFAULT_ENGINE_PLUGIN_ID)
            if fallback is not None:
                return fallback
            # 极端保底
            p = WebCanvasTsPlugin()
            self.register(p, source="builtin")
            return p

    def set_enabled(self, plugin_id: str, enabled: bool) -> Dict[str, Any]:
        clean = (plugin_id or "").strip().lower()
        with self._lock:
            entry = self._plugins.get(clean)
            if entry is None:
                raise PluginValidationError("ERR_PLUGIN_NOT_FOUND", f"未找到游戏引擎插件: {clean}")
            if clean == DEFAULT_ENGINE_PLUGIN_ID and not enabled:
                raise PluginValidationError("ERR_PLUGIN_BUILTIN_REQUIRED", "内置兜底引擎插件 web-canvas-ts 不允许停用。")
            if enabled:
                entry.enabled = True
                self._disabled_ids.discard(clean)
                if clean in self._enabled_ids:
                    self._enabled_ids.remove(clean)
                self._enabled_ids.append(clean)
                # 启用插件即视为用户选择该插件作为当前项目的技术栈，后续项目将自动选用它。
                self.default_plugin_id = clean
                self._user_selected_default = True
            else:
                entry.enabled = False
                self._enabled_ids = [pid for pid in self._enabled_ids if pid != clean]
                self._disabled_ids.add(clean)
                if self.default_plugin_id == clean:
                    self._user_selected_default = False
                    self.default_plugin_id = self._pick_fallback_default_locked()
            self._save_settings()
            return self.get_snapshot(probe_env=False)

    def set_default(self, plugin_id: str) -> Dict[str, Any]:
        clean = (plugin_id or "").strip().lower()
        with self._lock:
            entry = self._plugins.get(clean)
            if entry is None:
                raise PluginValidationError("ERR_PLUGIN_NOT_FOUND", f"未找到游戏引擎插件: {clean}")
            if not entry.enabled:
                raise PluginValidationError("ERR_PLUGIN_DISABLED", f"插件 '{clean}' 已停用，请先启用后再设为默认。")
            self.default_plugin_id = clean
            self._user_selected_default = True
            self._save_settings()
            return self.get_snapshot(probe_env=False)

    def get_snapshot(self, *, probe_env: bool = True) -> Dict[str, Any]:
        with self._lock:
            plugins_out: List[Dict[str, Any]] = []
            for pid, reg in self._plugins.items():
                env_status: Optional[EngineEnvironmentStatus] = None
                if probe_env:
                    try:
                        env_status = reg.plugin.detect_environment()
                    except Exception as exc:
                        env_status = EngineEnvironmentStatus(detected=False, notes=f"环境探测异常: {exc}")
                guidance = reg.plugin.get_deliberation_guidance()
                plugins_out.append(
                    {
                        "plugin_id": pid,
                        "is_default": pid == self.default_plugin_id,
                        "selected": pid == self.default_plugin_id,
                        "enabled": reg.enabled,
                        "source": reg.source,
                        "plugin_dir": str(reg.plugin_dir) if reg.plugin_dir else None,
                        "manifest": reg.manifest.model_dump(mode="json"),
                        "environment": env_status.model_dump(mode="json") if env_status else None,
                        "deliberation_guidance": guidance.model_dump(mode="json"),
                    }
                )
            return {
                "default_plugin_id": self.default_plugin_id,
                "active_plugin_id": self.default_plugin_id,
                "selection_mode": "explicit" if self._user_selected_default else "auto",
                "plugin_dirs": [str(d) for d in self.plugin_dirs],
                "template_dir": str((self.base_dir / "plugins" / "engines" / "_template").resolve()),
                "sdk_doc": "docs/ENGINE_PLUGIN_SDK.md",
                "plugins": plugins_out,
                "load_errors": list(self._load_errors),
            }

    def scaffold_plugin(
        self,
        plugin_id: str,
        *,
        name: str = "",
        engine_family: str = "custom",
        author: str = "team-developer",
        default_platform: str = "desktop",
        default_language: str = "gdscript",
        default_render: str = "2d",
        target_root: Optional[Path] = None,
        make_default: bool = False,
    ) -> Dict[str, Any]:
        """在 plugins/engines/<plugin_id>/ 下生成可直接开发与热加载的外部引擎插件脚手架。

        所有写入生成 Python 源码的元数据都经 ``repr`` 转义，避免引号/换行/代码片段注入；
        新插件默认仅启用（可被显式选择）而不会自动覆盖注册中心默认引擎，
        除非调用方显式传入 ``make_default=True``。
        """
        clean_id = (plugin_id or "").strip().lower()
        if not PLUGIN_ID_RE.match(clean_id):
            raise PluginValidationError(
                "ERR_PLUGIN_INVALID_ID",
                f"plugin_id '{plugin_id}' 非法：仅允许小写字母、数字、连字符和下划线（2~64 字符）。",
            )
        root = (target_root or self.plugin_dirs[0]).resolve()
        dest = (root / clean_id).resolve()
        if not dest.is_relative_to(root):
            raise PluginValidationError("ERR_PLUGIN_PATH_ESCAPE", "非法插件目录路径。")
        if dest.exists():
            raise PluginValidationError("ERR_PLUGIN_EXISTS", f"插件目录已存在: {dest}")

        display_name = (name or f"{clean_id.replace('-', ' ').title()} Engine Plugin").strip()
        class_name = "".join(part.capitalize() for part in re.split(r"[-_]+", clean_id) if part) + "Plugin"
        dest.mkdir(parents=True, exist_ok=True)

        family = engine_family.strip() or "custom"
        author_name = author.strip() or "team-developer"
        platform = default_platform.strip() or "desktop"
        language = default_language.strip() or "gdscript"
        render = default_render.strip() or "2d"
        description = f"{display_name}（外部可插拔游戏引擎适配插件）"
        # 生成 Python 源码时一律使用 repr() 转义，防止特殊字符破坏语法或注入代码。
        py = {
            "display_name": repr(display_name),
            "plugin_id": repr(clean_id),
            "family": repr(family),
            "description": repr(description),
            "author": repr(author_name),
            "class_name": class_name,
            "platform": repr(platform),
            "language": repr(language),
            "render": repr(render),
        }

        manifest_data = {
            "schema_version": "engine_plugin/v1",
            "plugin_id": clean_id,
            "name": display_name,
            "version": "0.1.0",
            "engine_family": family,
            "description": description,
            "author": author_name,
            "entry_point": f"plugin.py:{class_name}",
            "supported_scope_tiers": ["micro_2d", "indie_stylized_2d", "indie_light_25d"],
            "default_platform": platform,
            "default_language": language,
            "default_render": render,
            "data_format": "yaml",
            "capabilities": {
                "dimensions": ["2d"],
                "headless_replay": False,
                "auto_build": False,
                "auto_test": False,
                "asset_formats": ["png", "svg"],
                "audio_formats": ["wav", "ogg"],
                "script_extensions": [],
            },
        }
        (dest / "plugin.yaml").write_text(
            yaml.safe_dump(manifest_data, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

        plugin_py = f'''"""External Game Engine Plugin (generated scaffold)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from engine_plugins.contracts import (
    EngineCapabilities,
    EngineEnvironmentStatus,
    EnginePluginManifest,
    GameEnginePlugin,
)
from se_contracts.schemas import HandoffBundle, SessionState, TechProfile


class {py["class_name"]}(GameEnginePlugin):
    """在此实现本引擎插件与三层工作台的对接逻辑。"""

    def manifest(self) -> EnginePluginManifest:
        return EnginePluginManifest(
            plugin_id={py["plugin_id"]},
            name={py["display_name"]},
            version="0.1.0",
            engine_family={py["family"]},
            description={py["description"]},
            author={py["author"]},
            entry_point={repr(f"plugin.py:{class_name}")},
            supported_scope_tiers=["micro_2d", "indie_stylized_2d", "indie_light_25d"],
            default_platform={py["platform"]},
            default_language={py["language"]},
            default_render={py["render"]},
            data_format="yaml",
            capabilities=EngineCapabilities(
                dimensions=["2d"],
                headless_replay=False,
                auto_build=False,
                auto_test=False,
                asset_formats=["png", "svg"],
                audio_formats=["wav", "ogg"],
            ),
        )

    def detect_environment(self) -> EngineEnvironmentStatus:
        # TODO: 用 shutil.which(...) 探测本机是否安装了该引擎 CLI / 编辑器
        return EngineEnvironmentStatus(
            detected=False,
            tool_name={py["display_name"]},
            notes="请在本插件的 detect_environment() 中补充本机引擎 CLI 探测逻辑。",
        )

    def build_tech_profile(
        self,
        bundle: HandoffBundle,
        *,
        engine_config: Optional[Dict[str, Any]] = None,
    ) -> TechProfile:
        cfg = dict(engine_config or {{}})
        return TechProfile(
            engine_plugin_id={py["plugin_id"]},
            engine_config=cfg,
            platform={py["platform"]},
            language={py["language"]},
            render={py["render"]},
            data_format="yaml",
            directories={{
                "systems": "game/src/systems/",
                "narrative": "game/data/narrative/",
                "art": "game/assets/art/",
                "audio": "game/assets/audio/",
                "modules": "game/src/modules/",
                "generated": "game/src/generated/",
            }},
            runtime_harness={{
                "build": None,
                "unit_test": None,
                "scenario_replay": None,
                "perf_probe": None,
                "save_load_roundtrip": None,
                "render_preview": None,
            }},
        )

    def inject_harness(self, session: SessionState, workspace: Path) -> List[str]:
        # TODO: 可选在 TECH-001 激活后向工作区注入引擎工程配置或自动化回放脚本
        return []
'''
        (dest / "plugin.py").write_text(plugin_py, encoding="utf-8")
        safe_readme_name = display_name.replace("\r", " ").replace("\n", " ").strip()
        (dest / "README.md").write_text(
            f"# {safe_readme_name} (`{clean_id}`)\n\n"
            f"本目录由游策工作台引擎插件脚手架自动生成。\n"
            f"请参考项目根目录 `docs/ENGINE_PLUGIN_SDK.md` 完善 `plugin.yaml` 与 `plugin.py`，\n"
            f"随后在工作台「引擎插件」面板点击「刷新扫描插件」即可热加载生效。\n",
            encoding="utf-8",
        )
        # 新脚手架默认仅启用（可被显式选择），不自动覆盖当前默认引擎；只有显式要求才设为默认。
        self._disabled_ids.discard(clean_id)
        if clean_id in self._enabled_ids:
            self._enabled_ids.remove(clean_id)
        self._enabled_ids.append(clean_id)
        if make_default:
            self.default_plugin_id = clean_id
            self._user_selected_default = True
        self._save_settings()
        snap = self.reload()
        return {"plugin_id": clean_id, "plugin_dir": str(dest), "snapshot": snap}


_GLOBAL_LOCK = threading.RLock()
_GLOBAL_REGISTRY: Optional[EnginePluginRegistry] = None  # 兼容旧代码/测试注入的全局覆盖
_GLOBAL_REGISTRIES: Dict[str, EnginePluginRegistry] = {}


def get_engine_plugin_registry(base_dir: Optional[Path] = None) -> EnginePluginRegistry:
    """获取进程级共享游戏引擎插件注册表（按 base_dir 隔离，避免跨项目/测试串用单例）。"""
    with _GLOBAL_LOCK:
        root = (base_dir or Path(__file__).resolve().parent.parent).resolve()
        # 兼容测试/旧调用方直接注入 _GLOBAL_REGISTRY 的单例覆盖。
        if _GLOBAL_REGISTRY is not None and (
            base_dir is None or Path(_GLOBAL_REGISTRY.base_dir).resolve() == root
        ):
            return _GLOBAL_REGISTRY
        reg = _GLOBAL_REGISTRIES.get(str(root))
        if reg is None:
            reg = EnginePluginRegistry(base_dir=root)
            _GLOBAL_REGISTRIES[str(root)] = reg
        return reg

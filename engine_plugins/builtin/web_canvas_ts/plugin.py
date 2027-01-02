"""Built-in reference Game Engine Plugin: Web Canvas2D / Pixi 2.5D + TypeScript."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from typing import Any, Dict, List, Optional

from se_contracts.harness_bootstrap import inject_rule_runtime_assets
from se_contracts.integ_runtime_contract import RUNTIME_MEDIA_GUIDANCE
from se_contracts.schemas import HandoffBundle, SessionState, TechProfile
from se_contracts.state_owner import atomic_write_text
from se_contracts.tech_scaffold import (
    derive_scaffold_initial_state,
    render_engine_theme_tokens,
    refresh_managed_scaffold_files,
)

from engine_plugins.contracts import (
    DeliberationGuidance,
    EngineCapabilities,
    EngineEnvironmentStatus,
    EnginePluginManifest,
    GameEnginePlugin,
    normalize_system_skeleton_paths,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE_DIR = REPO_ROOT / "se_contracts" / "templates"
REPLAY_TEMPLATE_PATH = TEMPLATE_DIR / "scenario_replay.mjs"
RUN_TESTS_TEMPLATE_PATH = TEMPLATE_DIR / "web_canvas_ts_run_tests.mjs"
TOOL_TEMPLATE_FILES = {
    "game/tools/perf_probe.mjs": TEMPLATE_DIR / "web_canvas_ts_perf_probe.mjs",
    "game/tools/save_load_check.mjs": TEMPLATE_DIR / "web_canvas_ts_save_load_check.mjs",
    "game/tools/render_preview.mjs": TEMPLATE_DIR / "web_canvas_ts_render_preview.mjs",
}
HARNESS_REL_PATH = "game/tools/scenario_replay.mjs"
CANONICAL_REPLAY_CMD = "npm run replay -- {scenario_file}"


class WebCanvasTsPlugin(GameEnginePlugin):
    """平台内置默认引擎插件（Web + TypeScript + Canvas2D / Pixi 2.5D）。"""

    def manifest(self) -> EnginePluginManifest:
        return EnginePluginManifest(
            plugin_id="web-canvas-ts",
            name="Web HTML5 / TypeScript (Canvas2D & Pixi)",
            version="1.0.0",
            engine_family="web",
            description="内置默认 Web 轻量引擎插件：基于 TypeScript + Canvas2D / Pixi 2.5D 与 Node 无头场景回放。",
            author="RJGC-Agent Built-in",
            entry_point="engine_plugins.builtin.web_canvas_ts.plugin:WebCanvasTsPlugin",
            supported_scope_tiers=["micro_2d", "indie_stylized_2d", "indie_light_25d"],
            default_platform="web",
            default_language="typescript",
            default_render="canvas2d",
            data_format="yaml",
            capabilities=EngineCapabilities(
                dimensions=["2d", "2.5d"],
                headless_replay=True,
                auto_build=True,
                auto_test=True,
                asset_formats=["svg", "png", "webp"],
                audio_formats=["wav", "ogg", "mp3"],
                script_extensions=[".ts", ".tsx", ".mjs", ".js"],
            ),
            config_schema={
                "render_override": {
                    "type": "string",
                    "enum": ["canvas2d", "pixi_25d", "webgl2"],
                    "description": "可选覆盖渲染后端",
                }
            },
        )

    def detect_environment(self) -> EngineEnvironmentStatus:
        node_path = shutil.which("node.exe") or shutil.which("node")
        npm_path = shutil.which("npm.cmd") or shutil.which("npm")
        missing: List[str] = []
        if not node_path:
            missing.append("node")
        if not npm_path:
            missing.append("npm")
        ver = ""
        if node_path:
            try:
                out = subprocess.run(
                    [node_path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                ver = (out.stdout or "").strip()
            except Exception:
                ver = ""
        return EngineEnvironmentStatus(
            detected=bool(node_path and npm_path),
            tool_name="Node.js / npm",
            executable_path=node_path or "",
            version=ver,
            missing_tools=missing,
            install_hint="安装 Node.js 18+ (https://nodejs.org) 以启用本地构建与无头场景回放。",
            notes="内置默认 Web 引擎插件，支持零外部引擎安装的浏览器试玩与自动化验收。",
        )

    def get_deliberation_guidance(self, scope_tier: str = "indie_stylized_2d") -> DeliberationGuidance:
        return DeliberationGuidance(
            plugin_id="web-canvas-ts",
            engine_name="Web HTML5 / TypeScript (Canvas2D & Pixi)",
            recommended_scope_tiers=["micro_2d", "indie_stylized_2d", "indie_light_25d"],
            art_constraints=["优先矢量 SVG 或透明底 PNG 精灵图，控制单包体积以便浏览器秒开"],
            audio_constraints=["使用短循环 WAV/OGG 声景与事件触发音效，适配 Web Audio API"],
            system_constraints=["逻辑层与渲染层解耦，确保纯状态机可在 Node.js 无头回放验证"],
            notes="适合 2D 叙事、卡牌策略、轻量解谜与快速 Web 试玩验证。",
        )

    def build_tech_profile(
        self,
        bundle: HandoffBundle,
        *,
        engine_config: Optional[Dict[str, Any]] = None,
    ) -> TechProfile:
        cfg = dict(engine_config or {})
        nfr = bundle.system_requirements.global_constraints.get("non_functional_targets", {})
        default_render = "canvas2d" if bundle.manifest.scope_tier != "indie_light_25d" else "pixi_25d"
        render = str(cfg.get("render_override") or default_render)
        return TechProfile(
            engine_plugin_id="web-canvas-ts",
            engine_config=cfg,
            platform="web",
            language="typescript",
            render=render,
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
                "build": "npm run build",
                "unit_test": "npm test",
                "scenario_replay": CANONICAL_REPLAY_CMD,
                "perf_probe": f"npm run perf -- --fps {nfr.get('target_frame_rate_hz', 60)} --seconds 30",
                "save_load_roundtrip": "npm run saveload-check",
                "render_preview": (
                    f"npm run preview -- {{asset_file}} --size {nfr.get('min_supported_resolution', '1280x720')}"
                ),
            },
        )

    def inject_harness(
        self,
        session: SessionState,
        workspace: Path,
        *,
        visual_style_contract: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        modified: List[str] = []
        theme_rel, theme_content = render_engine_theme_tokens(
            "web-canvas-ts", visual_style_contract
        )
        theme_target = workspace / theme_rel
        if isinstance(visual_style_contract, dict) or not theme_target.is_file():
            theme_target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(theme_target, theme_content)
            modified.append(theme_rel)
        # TECH bootstrap skeleton may have used uppercase system paths; normalize
        # to the lowercase SYS write domain before commit/verification.
        modified.extend(normalize_system_skeleton_paths(workspace))
        # All HTML-family engines share the platform rule runtime and HTML5 media
        # host; keep web-canvas-ts on the same managed-runtime contract as html5-web.
        modified.extend(inject_rule_runtime_assets(workspace))
        if REPLAY_TEMPLATE_PATH.is_file():
            target_harness = workspace / HARNESS_REL_PATH
            target_harness.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target_harness, REPLAY_TEMPLATE_PATH.read_text(encoding="utf-8"))
            modified.append(HARNESS_REL_PATH)
        # 受管脚本刷新：旧工作区可能残留旧模板 tools/run_tests.mjs（旧版把
        # 失败输出截到 400 字符），统一刷新为当前权威模板。
        managed_scripts: Dict[str, str] = {}
        if RUN_TESTS_TEMPLATE_PATH.is_file():
            managed_scripts["game/tools/run_tests.mjs"] = RUN_TESTS_TEMPLATE_PATH.read_text(
                encoding="utf-8")
        for rel, template_path in TOOL_TEMPLATE_FILES.items():
            if template_path.is_file():
                managed_scripts[rel] = template_path.read_text(encoding="utf-8")
        for rel, content in managed_scripts.items():
            atomic_write_text(workspace / rel, content)
            modified.append(rel)
        # 受管框架文件保护刷新：旧版 tests/replay.test.mjs（硬断言 playing /
        # 强制特定导出）与旧版 tools/build.mjs（按首行注释判断接管、误覆写
        # AI 入口）仅在内容精确命中已知历史模板哈希时刷新；AI/用户改写过的
        # 文件绝不覆盖。
        modified.extend(
            refresh_managed_scaffold_files(
                workspace,
                initial_state=derive_scaffold_initial_state(session),
            )
        )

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
        scripts.setdefault("replay", "node tools/scenario_replay.mjs")
        scripts.setdefault("build", "node tools/build.mjs")
        scripts.setdefault("test", "node tools/run_tests.mjs")
        scripts.setdefault("perf", "node tools/perf_probe.mjs")
        scripts.setdefault("saveload-check", "node tools/save_load_check.mjs")
        scripts.setdefault("preview", "node tools/render_preview.mjs")
        pkg["scripts"] = scripts
        pkg_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(pkg_path, json.dumps(pkg, ensure_ascii=False, indent=2) + "\n")
        modified.append("game/package.json")

        if session.tech_profile is not None:
            harness_cfg = dict(session.tech_profile.runtime_harness or {})
            harness_cfg.setdefault("build", "npm run build")
            harness_cfg.setdefault("unit_test", "npm test")
            harness_cfg["scenario_replay"] = CANONICAL_REPLAY_CMD
            harness_cfg.setdefault("perf_probe", "npm run perf -- --fps 60 --seconds 30")
            harness_cfg.setdefault("save_load_roundtrip", "npm run saveload-check")
            harness_cfg.setdefault(
                "render_preview", "npm run preview -- {asset_file} --size 1280x720")
            session.tech_profile.runtime_harness = harness_cfg
        return sorted(set(modified))

    def get_runtime_media_guidance(self) -> str:
        return RUNTIME_MEDIA_GUIDANCE

    def capture_visual_frames(
        self,
        workspace: Path,
        contract: Any = None,
        output_dir: Optional[Path] = None,
        timeout_sec: float = 30.0,
    ):
        from execution_plane.html_release_entry import capture_html_visual_bundle

        visual_contract = None
        release_contract = None
        if isinstance(contract, dict) and (
            contract.get("schema_version") == "visual_style_contract/v1"
            or "palette_tokens" in contract
            or "render_mode" in contract
        ):
            visual_contract = contract
        else:
            release_contract = contract
        return capture_html_visual_bundle(
            Path(workspace),
            output_dir,
            contract=release_contract,
            visual_style_contract=visual_contract,
            timeout_sec=timeout_sec,
            engine="web-canvas-ts",
        )

    def verify_playable_entry(
        self,
        workspace: Path,
        *,
        timeout_sec: float = 25.0,
        visual_style_contract: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        # 延迟导入，避免 engine_plugins 在模块加载期耦合 execution_plane。
        from execution_plane.html_release_entry import probe_html_playability

        try:
            report = probe_html_playability(
                workspace,
                timeout_sec=timeout_sec,
                visual_style_contract=visual_style_contract,
            )
        except RuntimeError as exc:
            msg = str(exc)
            if "Chromium" in msg or "浏览器" in msg:
                return {
                    "ok": True,
                    "skipped": True,
                    "engine_plugin_id": "web-canvas-ts",
                    "checks": {},
                    "failures": [],
                    "details": {"reason": msg},
                    "skipped_reason": msg,
                }
            return {
                "ok": False,
                "skipped": False,
                "engine_plugin_id": "web-canvas-ts",
                "checks": {"entry_loaded": False},
                "failures": [msg],
                "details": {"error": msg},
            }
        return {
            "ok": bool(report.get("ok")),
            "skipped": False,
            "engine_plugin_id": "web-canvas-ts",
            "checks": dict(report.get("checks") or {}),
            "failures": list(report.get("failures") or []),
            "details": dict(report.get("details") or {}),
        }

    def get_execution_prompt_addon(self, task_kind: str, tech_profile: TechProfile) -> str:
        base = super().get_execution_prompt_addon(task_kind, tech_profile)
        return (
            f"{base} Web/TS 引擎规范：系统逻辑输出可被 Node 场景回放器执行的 JSON/TS 模块，"
            f"严禁在纯逻辑文件中强依赖 window/document 全局对象。"
        )

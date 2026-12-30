"""Single Source of Truth (SSOT) for engine-specific TECH-001 deliverable specs and validation.

Shared by:
- ``se_contracts/context.py`` (AI producer ``output_contract`` and ``notes``)
- ``se_contracts/level1.py`` (L3 & L2 ``TECH.SUBSTANTIVE.OUTPUTS`` deterministic check)
- ``orchestrator/deliverable_audit.py`` (L2 E8 deliverable authenticity audit)
- ``execution_plane/mock_producer.py`` (deterministic mock scaffold outputs)
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple

PLACEHOLDER_SCRIPT_RE = re.compile(r"^\s*(?:echo|rem|true|exit\s+0)\b", re.IGNORECASE)
_MOCK_ARTIFACT_MARKER_RE = re.compile(
    r"MOCK\s+PRODUCED|verification_mode\s*[=:]\s*[\"']?mock\b", re.IGNORECASE
)
_TS_SCRIPT_SRC_RE = re.compile(
    r"<script\b[^>]*\bsrc\s*=\s*[\"']([^\"']+?\.tsx?(?:[?#][^\"']*)?)[\"']",
    re.IGNORECASE,
)

HTML5_TEMPLATE_MARKERS: Tuple[str, ...] = (
    "该文件仅在缺失时生成",
    "HTML5 Web (Canvas 2D / Vanilla JS) entry — injected by the html5-web engine plugin.",
    "HTML5 Canvas 2D 运行入口",
)
HTML5_SKELETON_MARKERS: Tuple[str, ...] = (
    "HTML5 Canvas 2D 运行入口",
)


@dataclass(frozen=True)
class EngineDeliverableSpec:
    """Declarative deliverable contract + substantive validation rules for an engine plugin."""

    engine_id: str
    required_files: Tuple[str, ...]
    required_entry_files: Tuple[str, ...]
    entry_logic_candidates: Tuple[str, ...]
    min_entry_bytes: int
    audit_min_entry_bytes: int
    min_index_html_bytes: int = 0
    require_html_script_ref: bool = False
    require_styles_css: bool = False
    require_godot_config_v5: bool = False
    mock_extra_files: Tuple[str, ...] = ()
    contract_notes: str = ""


ENGINE_DELIVERABLE_SPECS: Dict[str, EngineDeliverableSpec] = {
    "web-canvas-ts": EngineDeliverableSpec(
        engine_id="web-canvas-ts",
        required_files=(
            "game/package.json",
            "game/tsconfig.json",
            "game/index.html",
            "game/src/main.ts",
            "game/tests/replay.test.mjs",
        ),
        required_entry_files=("game/index.html",),
        entry_logic_candidates=("game/src/main.ts", "game/src/main.js", "game/src/index.ts"),
        min_entry_bytes=500,
        audit_min_entry_bytes=500,
        min_index_html_bytes=1,
        mock_extra_files=(
            "game/tools/build_check.mjs",
            "game/tools/run_smoke_tests.mjs",
            "game/tools/scenario_replay.mjs",
        ),
        contract_notes=(
            "建立精炼可运行的最小工程骨架：1) game/package.json（scripts.build 与 scripts.test 必须为真实可执行命令，严禁 echo/true 等占位空壳，且声明的每个脚本目标必须真实存在）；"
            "2) game/index.html（实质可玩网页入口页面，包含游戏画布/界面容器与入口脚本引用）；"
            "3) game/tsconfig.json（合法 JSON）与 game/src/main.ts（实质入口逻辑 ≥500 字节，严禁仅导出 ENGINE_READY 等空壳常量，使 npm run build 可通过）；"
            "4) game/tests/replay.test.mjs（基于 node:test 的自包含或测试 dist/main.js 的最小契约/回放测试桩，使 npm test 可通过；"
            "严禁依赖自写 game/tools/scenario_replay.mjs 的私有导出，因该文件在合入主线后会由编排器统一覆盖为权威回放器，仅导出 evaluateScenario/runScenario/replayScenario）。"
            "5) 浏览器 game/index.html 的 <script> 标签必须引用构建产物 ./src/main.js，严禁直接引用 .ts；"
            "TypeScript 仅用于 Node 构建/测试链路（tools/、tests/），浏览器不可执行 .ts。"
        ),
    ),
    "html5-web": EngineDeliverableSpec(
        engine_id="html5-web",
        required_files=(
            "game/index.html",
            "game/src/main.js",
            "game/styles.css",
            "game/package.json",
            "game/tools/build_check.mjs",
            "game/tools/run_smoke_tests.mjs",
            "game/tools/scenario_replay.mjs",
        ),
        required_entry_files=("game/index.html", "game/src/main.js"),
        entry_logic_candidates=("game/src/main.js",),
        min_entry_bytes=500,
        audit_min_entry_bytes=800,
        min_index_html_bytes=200,
        require_html_script_ref=True,
        require_styles_css=True,
        contract_notes=(
            "建立零构建原生 HTML5 工程骨架：1) game/index.html（必须 ≥200 字节且通过 <script type=\"module\" src=\"./src/main.js\"> 引用入口脚本）；"
            "2) game/src/main.js（ES Module 实质入口 ≥800 字节，可直接由 Node 语法检查通过，使用 Canvas 2D 渲染，不得残留空壳模板注释）；"
            "3) game/styles.css（页面样式）；4) game/package.json（type=module，scripts.build/test/replay 等目标必须真实存在且非占位命令）；"
            "5) game/tools/ 下的 Node 工具脚本（构建校验、冒烟、权威场景回放），不得删除或伪造其输出。"
            "平台权威受管文件声明：game/tools/scenario_replay.mjs、game/tools/rule_runtime.mjs、"
            "game/src/platform/rule_runtime.mjs 与 game/src/platform/html5_media_runtime.mjs "
            "为平台权威受管文件（合入主线后由编排器统一覆盖注入）；scenario_replay.mjs 真实导出为 "
            "evaluateScenario/runScenario/replayScenario，返回对象字段为 "
            "{ passed, scenario_id, req_id, final_state, emitted_events, errors }（没有 scenario_result/v1 字段），"
            "严禁自测脚本断言不存在的私有字段。"
            "严禁产出 TypeScript/打包器依赖；游戏必须能由静态服务器直接打开试玩。"
        ),
    ),
    "godot4-2d": EngineDeliverableSpec(
        engine_id="godot4-2d",
        required_files=(
            "game/project.godot",
            "game/scenes/main.tscn",
            "game/src/main.gd",
            "game/tools/scenario_replay.gd",
            "game/tools/run_unit_tests.gd",
            "game/tools/perf_probe.gd",
            "game/tools/save_load_check.gd",
        ),
        required_entry_files=("game/project.godot", "game/src/main.gd"),
        entry_logic_candidates=("game/src/main.gd",),
        min_entry_bytes=1,
        audit_min_entry_bytes=150,
        require_godot_config_v5=True,
        mock_extra_files=("game/package.json",),
        contract_notes=(
            "建立 Godot 4 工程骨架：1) game/project.godot（config_version=5，run/main_scene 指向 res://scenes/main.tscn）；"
            "2) game/scenes/main.tscn（含 [gd_scene] 头，根节点挂载 res://src/main.gd）；3) game/src/main.gd（extends Node2D 的实质入口脚本 ≥150 字节）；"
            "4) game/tools/ 下的 GDScript 无头工具（场景回放/单测/性能/存读档），不得删除或伪造其输出；"
            "5) main.gd 必须含实质逻辑：_ready() 初始化契约状态并装配场景，var se_state: String 暴露当前状态，"
            "func se_drive(action: String) -> void 分派命名输入并根据处理结果更新 se_state，禁止空函数或硬编码结果。"
            "main.gd 注册表须完整覆盖 state_event_contract.yaml 与 contracts/state_events.json 中的 ST_/EVT_/IN_ ID，不得自造。两份契约只读，以上下文 state_event_contract 为准。"
        ),
    ),
}

DEFAULT_ENGINE_ID = "web-canvas-ts"


def normalize_engine_id(engine_plugin_id: Optional[str]) -> str:
    return str(engine_plugin_id or "").strip().lower()


def get_engine_deliverable_spec(engine_plugin_id: Optional[str]) -> Tuple[EngineDeliverableSpec, bool]:
    """Return ``(spec, is_known_engine)``, falling back to ``web-canvas-ts`` if unknown."""
    eid = normalize_engine_id(engine_plugin_id)
    if eid in ENGINE_DELIVERABLE_SPECS:
        return ENGINE_DELIVERABLE_SPECS[eid], True
    return ENGINE_DELIVERABLE_SPECS[DEFAULT_ENGINE_ID], False


def engine_requires_package_json(engine_plugin_id: Optional[str]) -> bool:
    """Whether the engine's TECH skeleton must ship ``game/package.json``.

    SSOT is ``required_files``: web/html engines list it, godot4-2d
    does not (its skeleton is project.godot + GDScript tools;
    package.json is only a mock extra).  Checkers must use this
    instead of demanding package.json unconditionally -- doing so
    hard-parked Godot TECH-001 on a same-fingerprint convergence
    gate while the producer correctly followed the Godot AC
    (2026-12-21).  Unknown engines fall back to the default spec,
    which requires it (conservative).
    """
    spec, _known = get_engine_deliverable_spec(engine_plugin_id)
    return "game/package.json" in spec.required_files


def _is_mock_marked_workdir(workdir: Path, index_text: str = "") -> bool:
    if _MOCK_ARTIFACT_MARKER_RE.search(index_text or ""):
        return True
    for rel in ("game/package.json", "game/src/main.ts", "game/src/main.js", "game/index.html"):
        fp = workdir / rel
        if not fp.is_file():
            continue
        try:
            head = fp.read_text(encoding="utf-8", errors="replace")[:512]
        except OSError:
            continue
        if _MOCK_ARTIFACT_MARKER_RE.search(head):
            return True
    return False


def get_mock_tech_paths(engine_plugin_id: Optional[str]) -> Tuple[str, ...]:
    """Ordered unique file paths produced by MockWorker for a known engine (minimal fallback if unknown)."""
    eid = normalize_engine_id(engine_plugin_id)
    spec = ENGINE_DELIVERABLE_SPECS.get(eid)
    if spec is None:
        return ("game/package.json",)
    ordered: List[str] = []
    for path in ("game/package.json", *spec.required_files, *spec.mock_extra_files):
        if path not in ordered:
            ordered.append(path)
    return tuple(ordered)


def validate_package_json_scripts(
    workdir: Path,
    *,
    require_non_empty: bool = True,
) -> Tuple[List[str], Dict[str, Any]]:
    """Validate ``game/package.json`` scripts.build and scripts.test against placeholder commands."""
    errors: List[str] = []
    info: Dict[str, Any] = {"package_json": False, "scripts": {}}
    pkg_path = workdir / "game" / "package.json"
    if not pkg_path.is_file():
        return errors, info
    info["package_json"] = True
    try:
        pkg_obj = json.loads(pkg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append(f"无法解析 game/package.json: {exc}")
        return errors, info
    scripts = pkg_obj.get("scripts") if isinstance(pkg_obj, dict) else {}
    scripts = scripts if isinstance(scripts, dict) else {}
    info["scripts"] = scripts
    for key in ("build", "test"):
        raw_cmd = scripts.get(key)
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            if require_non_empty:
                errors.append(f"game/package.json 缺少 scripts.{key} 构建/冒烟脚本。")
        elif PLACEHOLDER_SCRIPT_RE.match(raw_cmd):
            errors.append(f"game/package.json scripts.{key} 是占位空壳命令: {raw_cmd!r}")
    return errors, info


def validate_tech_substantive_outputs(
    engine_plugin_id: Optional[str],
    workdir: Path,
    *,
    strict_audit: bool = False,
) -> Tuple[List[str], Dict[str, Any]]:
    """Validate engine-specific TECH-001 entry files & substantive logic from SSOT.

    Used by both ``se_contracts/level1.py`` (``strict_audit=False``) and
    ``orchestrator/deliverable_audit.py`` (``strict_audit=True``).
    """
    raw_eid = normalize_engine_id(engine_plugin_id)
    spec, _known = get_engine_deliverable_spec(raw_eid)
    display_eid = raw_eid or spec.engine_id
    errors: List[str] = []
    checks: Dict[str, Any] = {
        "engine_plugin_id": display_eid,
        "required_entry_files": list(spec.required_entry_files),
    }

    if not strict_audit:
        # L1 checks package.json non-empty + non-placeholder scripts when package.json exists.
        script_errs, _ = validate_package_json_scripts(
            workdir, require_non_empty=spec.engine_id != "godot4-2d"
        )
        errors.extend(script_errs)

    # 1. Mandatory entry files must exist and be non-empty
    for rel in spec.required_entry_files:
        fp = workdir / rel
        if not fp.is_file() or fp.stat().st_size <= 0:
            errors.append(f"TECH-001 缺少 {display_eid} 实质入口文件: {rel}")

    # 2. Engine-specific structural & substantive logic checks
    if spec.engine_id == "html5-web":
        index_path = workdir / "game" / "index.html"
        main_js = workdir / "game" / "src" / "main.js"
        if index_path.is_file():
            if strict_audit and index_path.stat().st_size < spec.min_index_html_bytes:
                errors.append(f"html5-web 工程缺少有效的 game/index.html 入口页面（需 ≥{spec.min_index_html_bytes} 字节）。")
            if strict_audit and spec.require_html_script_ref:
                html = index_path.read_text(encoding="utf-8", errors="replace")
                if "<script" not in html.lower() or not re.search(r'src\s*=\s*["\'][^"\']+\.m?js', html, re.IGNORECASE):
                    errors.append("game/index.html 未引用可执行 JavaScript 游戏入口。")
        if main_js.is_file():
            main_text = main_js.read_text(encoding="utf-8", errors="replace")
            min_bytes = spec.audit_min_entry_bytes if strict_audit else spec.min_entry_bytes
            if main_js.stat().st_size < min_bytes or any(m in main_text for m in HTML5_TEMPLATE_MARKERS):
                errors.append("game/src/main.js 过小或仍为引擎插件空壳模板。")
            if strict_audit and any(m in main_text for m in HTML5_SKELETON_MARKERS) and main_js.stat().st_size < 2000:
                errors.append("game/src/main.js 仍是未实现玩法的提示空壳。")
        styles_ok = (workdir / "game" / "styles.css").is_file()
        checks["html5_entry"] = {
            "index_html": index_path.is_file(),
            "main_js": main_js.is_file(),
            "main_js_bytes": main_js.stat().st_size if main_js.is_file() else 0,
            "styles_css": styles_ok,
        }
        if strict_audit and spec.require_styles_css and not styles_ok:
            errors.append("html5-web 工程缺少 game/styles.css。")
    elif spec.engine_id == "godot4-2d":
        project_godot = workdir / "game" / "project.godot"
        main_gd = workdir / "game" / "src" / "main.gd"
        if strict_audit and project_godot.is_file():
            if "config_version=5" not in project_godot.read_text(encoding="utf-8", errors="replace"):
                errors.append("godot4-2d 工程缺少有效的 game/project.godot（需含 config_version=5）。")
        if strict_audit and main_gd.is_file() and main_gd.stat().st_size < spec.audit_min_entry_bytes:
            errors.append(f"godot4-2d 工程缺少实质玩法脚本 game/src/main.gd（需 ≥{spec.audit_min_entry_bytes} 字节）。")
        checks["godot_entry"] = {
            "project_godot": project_godot.is_file(),
            "main_gd_bytes": main_gd.stat().st_size if main_gd.is_file() else 0,
        }
    else:
        # Default / web-canvas-ts / generic Web+TS stack
        min_bytes = spec.audit_min_entry_bytes if strict_audit else spec.min_entry_bytes
        existing_entries = [workdir / rel for rel in spec.entry_logic_candidates if (workdir / rel).is_file()]
        if not existing_entries:
            errors.append("TECH-001 缺少实质 game/src/main.ts 或 main.js 入口逻辑。")
        else:
            main_file = existing_entries[0]
            size = main_file.stat().st_size
            text = main_file.read_text(encoding="utf-8", errors="replace")
            checks["generic_entry"] = {
                "index_html": (workdir / "game" / "index.html").is_file(),
                "main_file": str(main_file.relative_to(workdir / "game")),
                "main_bytes": size,
            }
            if not any(p.stat().st_size >= min_bytes for p in existing_entries):
                errors.append(
                    f"TECH-001 缺少实质 game/src/main.ts 或 main.js 入口逻辑（当前 {size} 字节，需 ≥{min_bytes} 字节）。"
                )
            elif strict_audit and (
                (re.search(r"\bENGINE_READY\s*=\s*true\b", text) and size < 800)
                or ("runReplayScenario" in text and size < 500)
            ):
                errors.append(
                    f"{main_file.relative_to(workdir / 'game').as_posix()} 仅含占位空壳内容（{size} 字节），未实现可玩游戏逻辑。"
                )

        if spec.engine_id == "web-canvas-ts":
            index_path = workdir / "game" / "index.html"
            if index_path.is_file():
                html = index_path.read_text(encoding="utf-8", errors="replace")
                ts_refs = [m.group(1) for m in _TS_SCRIPT_SRC_RE.finditer(html)]
                if ts_refs and not _is_mock_marked_workdir(workdir, html):
                    errors.append(
                        "web-canvas-ts game/index.html 的 <script> 不得直接引用 TypeScript（"
                        + "、".join(ts_refs)
                        + "）：浏览器无法执行 .ts，请改为引用构建产物 ./src/main.js"
                    )
                checks["web_canvas_ts_entry"] = {
                    "index_html": True,
                    "index_ts_script_refs": ts_refs,
                    "mock_marked": _is_mock_marked_workdir(workdir, html),
                }

        # Mock stub signature guard
        stub_main = workdir / "game" / "src" / "main.ts"
        if stub_main.is_file() and stub_main.stat().st_size < 500:
            stub_text = stub_main.read_text(encoding="utf-8", errors="replace")
            if "ENGINE_READY" in stub_text:
                msg = "检测到 Mock 空壳 game/src/main.ts（仅导出 ENGINE_READY 占位常量）。"
                if msg not in errors:
                    errors.append(msg)

    return errors, checks

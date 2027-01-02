from __future__ import annotations

import json
import re
import struct
import wave
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.db import Database
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.common import ProjectCreateRequest
from app.models.engine import (
    BuildVerifyCheck,
    BuildVerifyResult,
    EngineManifest,
    PreviewInfo,
)
from app.models.l2 import (
    AudioAssetContractItem,
    L2State,
    TaskGraphEdge,
    TaskGraphNode,
    TaskSpec,
    WaveTaskPackage,
)
from app.models.l3 import (
    L3GateReleaseRequest,
    L3ManualReviewRequest,
    L3RerunGroupRequest,
    L3RollbackTaskRequest,
    L3RunWaveRequest,
    MergeAndVerifyReceipt,
)
from app.models.governance import CandidateCheckRequest, RecoveryActionRequest
from app.services.l3_engine import (
    GeneratedCodeOutput,
    GeneratedSvgOutput,
    L3Engine,
    QAReviewOutput,
    compute_error_fingerprint,
    compute_preview_key,
    wire_html5_module_scripts,
)
from app.services.locks import LockManager
from app.services.projects import ProjectService


# ---------------------------------------------------------------------------
# Test fixtures & lightweight stubs (strictly tmp_path isolated)
# ---------------------------------------------------------------------------


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    settings = Settings(
        repo_root=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        specs_dir=data_dir / "specs",
        sandboxes_dir=data_dir / "sandboxes",
        workspaces_dir=data_dir / "workspaces",
        history_dir=data_dir / "history",
        model_pool_path=tmp_path / "model_pool.json",
        external_engine_plugins_dir=tmp_path / "plugins",
        extra_engine_plugin_dirs=(),
        frontend_dist_dir=tmp_path / "dist",
        contract_path=tmp_path / "api_contract.json",
        llm_max_concurrency=2,
        reasoning_char_cap=12000,
    )
    settings.ensure_dirs()
    return settings


class FakeHtml5EnginePlugin:
    def __init__(self, *, verify_passed: bool = True) -> None:
        self.verify_passed = verify_passed
        self.scaffold_calls: int = 0
        self.verify_calls: int = 0

    def manifest(self) -> EngineManifest:
        return EngineManifest(
            plugin_id="html5_web",
            display_name="HTML5 Web",
            platform="Web",
            language="JavaScript",
            renderer="Canvas 2D",
            supported_assets=["svg", "wav"],
        )

    def platform_managed_paths(self) -> list[str]:
        return [
            "index.html",
            "styles.css",
            "asset_manifest.json",
            "runtime/asset_loader.js",
            "runtime/engine_loop.js",
            "runtime/platform_stub.js",
        ]

    def scaffold_project(self, workspace: Path, profile: dict[str, Any]) -> list[str]:
        self.scaffold_calls += 1
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "runtime").mkdir(parents=True, exist_ok=True)
        title = str(profile.get("project_name", "测试游戏"))
        (workspace / "index.html").write_text(
            f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8" /><title>{title}</title><link rel="stylesheet" href="styles.css" /></head>
<body>
  <canvas id="game-canvas" width="720" height="460"></canvas>
  <script src="runtime/asset_loader.js"></script>
  <script src="runtime/engine_loop.js"></script>
  <script src="runtime/platform_stub.js"></script>
</body>
</html>
""",
            encoding="utf-8",
        )
        (workspace / "styles.css").write_text("body { background: #141820; color: #f2ece0; }\n", encoding="utf-8")
        (workspace / "runtime" / "asset_loader.js").write_text(
            """window.AssetLoader = {
  assets: {},
  images: {},
  audioCache: {},
  loadAll: async function () {
    const res = await fetch("asset_manifest.json");
    if (!res.ok) return;
    const data = await res.json();
    const map = (data && data.assets) || {};
    Object.keys(map).forEach((id) => {
      this.assets[id] = map[id];
      if (map[id].kind === "svg") {
        const img = new Image();
        img.src = map[id].path;
        this.images[id] = img;
      } else if (map[id].kind === "wav") {
        const audio = new Audio(map[id].path);
        this.audioCache[id] = audio;
      }
    });
  },
  getImage: function (id) { return this.images[id] || null; },
  playAudio: function (id) {
    const a = this.audioCache[id];
    if (a && a.play) { try { a.currentTime = 0; a.play().catch(() => {}); } catch (_) {} }
  },
};
""",
            encoding="utf-8",
        )
        (workspace / "runtime" / "engine_loop.js").write_text("window.EngineLoop = { ready: true };\n", encoding="utf-8")
        (workspace / "runtime" / "platform_stub.js").write_text("window.__PLATFORM_STUB__ = true;\n", encoding="utf-8")
        (workspace / "asset_manifest.json").write_text(
            json.dumps({"version": "1.0", "assets": {}}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return self.platform_managed_paths()

    def verify_build_and_replay(self, workspace: Path, scenarios: list[Any]) -> BuildVerifyResult:
        self.verify_calls += 1
        if not self.verify_passed:
            return BuildVerifyResult(
                plugin_id="html5_web",
                passed=False,
                mode="real_headless",
                checks=[
                    BuildVerifyCheck(
                        name="canvas_non_blank",
                        passed=False,
                        detail="画布检测到纯色空白，未渲染有效内容。",
                    )
                ],
                errors=["画布检测到纯色空白，未渲染有效内容。"],
            )
        has_index = (workspace / "index.html").exists()
        return BuildVerifyResult(
            plugin_id="html5_web",
            passed=has_index,
            mode="real_headless",
            checks=[
                BuildVerifyCheck(name="zero_console_errors", passed=True, detail="零控制台报错"),
                BuildVerifyCheck(name="zero_uncaught_exceptions", passed=True, detail="零未捕获异常"),
                BuildVerifyCheck(name="canvas_non_blank", passed=has_index, detail="画布渲染正常"),
                BuildVerifyCheck(name="dt_interaction_advances", passed=True, detail="dt 与输入推进正常"),
                BuildVerifyCheck(name="zero_404_assets", passed=True, detail="零静态资源 404"),
                BuildVerifyCheck(name="hud_text_visible", passed=True, detail="中文 HUD 可见"),
                BuildVerifyCheck(name="numeric_counters_valid", passed=True, detail="数值计数正常"),
            ],
            errors=[] if has_index else ["缺少 index.html"],
        )

    def prepare_preview(self, workspace: Path, project_id: str) -> PreviewInfo:
        entry = workspace / "index.html"
        if not entry.exists():
            return PreviewInfo(ready=False)
        return PreviewInfo(
            ready=True,
            entry_rel_path="index.html",
            preview_url=f"/api/v1/projects/{project_id}/l3/preview/index.html",
            preview_key=compute_preview_key(workspace),
            note="试玩入口已就绪",
        )


class FakePluginRegistry:
    def __init__(self, engine: FakeHtml5EnginePlugin) -> None:
        self.engine = engine

    def get_engine(self, engine_id: str) -> FakeHtml5EnginePlugin:
        return self.engine


class FakeLLMResult:
    def __init__(self, data: Any, model_id: str, family: str) -> None:
        self.data = data
        self.model_id = model_id
        self.family = family


class FakeLLMClient:
    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def invoke_structured(self, slot: str, **kwargs: Any) -> Any:
        self.calls.append((slot, kwargs))
        return await self.handler(slot, **kwargs)


class FakeL2Engine:
    """Minimal L2Engine test double mirroring L2Engine's public cross-layer API."""

    def __init__(self, projects: ProjectService) -> None:
        self.projects = projects
        self.receipts: list[MergeAndVerifyReceipt] = []
        self.audio_contract: list[AudioAssetContractItem] = []

    def next_ready_wave_packages(self, project_id: str) -> list[WaveTaskPackage]:
        _, _, l2, _ = self.projects.load_all(project_id)
        if l2.status != "RUNNING":
            return []
        node_map = {n.node_id: n for n in l2.nodes}
        ready: list[TaskGraphNode] = []
        for node in l2.nodes:
            if node.status not in ("ready", "dirty"):
                continue
            deps = [e.source for e in l2.edges if e.target == node.node_id]
            if all(node_map[d].status in ("merged", "cut") for d in deps):
                ready.append(node)
        ready.sort(key=lambda n: (n.wave_index, n.node_id))
        return [self.build_wave_task_package(project_id, n.node_id) for n in ready]

    def build_wave_task_package(self, project_id: str, group_id: str) -> WaveTaskPackage:
        _, _, l2, _ = self.projects.load_all(project_id)
        node = next(n for n in l2.nodes if n.node_id == group_id)
        all_scopes: list[str] = []
        all_assets: list[str] = []
        all_clauses: list[str] = []
        for t in node.tasks:
            all_scopes.extend(t.write_scopes)
            all_assets.extend(t.asset_ids)
            all_clauses.extend(t.acceptance_clauses)
        return WaveTaskPackage(
            project_id=project_id,
            spec_version=l2.spec_version or "v1.0.0",
            engine_id=l2.selected_engine or "html5_web",
            group_id=node.node_id,
            title=node.title,
            kind=node.kind,
            wave_index=node.wave_index,
            is_pilot_slice=node.is_pilot_slice,
            is_human_inspect_anchor=node.is_human_inspect_anchor,
            highlight_anchor_id=node.highlight_anchor_id,
            est_minutes=node.est_minutes,
            hard_constraints_summary="沉静卡牌桌深炭金风格；单局 3-5 分钟",
            tasks=node.tasks,
            adjacent_interfaces=[],
            asset_ids=all_assets,
            write_scopes=all_scopes,
            acceptance_clauses=all_clauses,
            audio_contract=(
                self.audio_contract
                if any(t.discipline == "audio" for t in node.tasks)
                else []
            ),
            slice_contract=getattr(node, "slice_contract", None),
            source_revision_id=getattr(l2, "revision_id", "") or "",
        )

    async def ingest_l3_receipt(
        self,
        project_id: str,
        receipt: MergeAndVerifyReceipt,
        *,
        persist: bool = True,
    ) -> L2State:
        self.receipts.append(receipt)
        _, _, l2, _ = self.projects.load_all(project_id)
        node = next(n for n in l2.nodes if n.node_id == receipt.group_id)
        if receipt.circuit_breaker_tripped:
            node.status = "blocked"
            l2.status = "AWAITING_ADJUDICATION"
            return self.projects.save_l2(project_id, l2) if persist else l2
        if receipt.merged:
            node.status = "merged"
            # Unlock downstream nodes whose dependencies are now satisfied
            node_map = {n.node_id: n for n in l2.nodes}
            for cand in l2.nodes:
                if cand.status == "pending":
                    deps = [e.source for e in l2.edges if e.target == cand.node_id]
                    if all(node_map[d].status in ("merged", "cut") for d in deps):
                        cand.status = "ready"
            if all(n.status in ("merged", "cut") for n in l2.nodes):
                l2.status = "AWAITING_RELEASE"
        else:
            node.status = "dirty"
        return self.projects.save_l2(project_id, l2) if persist else l2


def _seed_full_l2_dag(projects: ProjectService, project_id: str) -> None:
    nodes = [
        TaskGraphNode(
            node_id="grp_foundation",
            title="技术底座",
            kind="foundation",
            wave_index=0,
            status="ready",
            tasks=[
                TaskSpec(
                    task_id="task_foundation",
                    group_id="grp_foundation",
                    discipline="foundation",
                    title="HTML5 底座脚手架",
                    slot="deterministic",
                    requirement_summary="初始化 HTML5 Canvas 2D 基础框架与资产加载器",
                    write_scopes=[
                        "index.html",
                        "styles.css",
                        "asset_manifest.json",
                        "runtime/*.js",
                    ],
                    acceptance_clauses=["入口文件与资产清单存在且合法"],
                )
            ],
        ),
        TaskGraphNode(
            node_id="grp_pilot",
            title="最小可玩核心切片",
            kind="pilot_slice",
            wave_index=1,
            is_pilot_slice=True,
            is_human_inspect_anchor=True,
            highlight_anchor_id="anchor_core",
            status="pending",
            tasks=[
                TaskSpec(
                    task_id="task_pilot_sys",
                    group_id="grp_pilot",
                    discipline="system",
                    title="核心玩法系统",
                    slot="system_code",
                    requirement_summary="实现可移动主角、收集星核、尖刺碰撞与胜负重开循环",
                    write_scopes=["src/modules/core_game.js"],
                    acceptance_clauses=["支持方向键/WASD/点击操控并更新 HUD 与测试遥测"],
                ),
                TaskSpec(
                    task_id="task_pilot_art",
                    group_id="grp_pilot",
                    discipline="art",
                    title="核心 SVG 精灵",
                    slot="content_design",
                    requirement_summary="产出主角、星核、尖刺 3 个 SVG 矢量精灵",
                    write_scopes=["assets/svg/*.svg"],
                    asset_ids=["hero_sprite", "target_orb", "hazard_spike"],
                    acceptance_clauses=["所有 SVG 含合法 viewBox 与矢量图元"],
                ),
                TaskSpec(
                    task_id="task_pilot_audio",
                    group_id="grp_pilot",
                    discipline="audio",
                    title="核心 WAV 音效",
                    slot="deterministic",
                    requirement_summary="0-Token 合成收集、受击与点击音效",
                    write_scopes=["assets/audio/*.wav"],
                    asset_ids=["sfx_collect", "sfx_hit", "sfx_click"],
                    acceptance_clauses=["所有 WAV 为 22.05kHz 非静音 PCM"],
                ),
                TaskSpec(
                    task_id="task_pilot_narrative",
                    group_id="grp_pilot",
                    discipline="narrative",
                    title="核心叙事文案",
                    slot="content_design",
                    requirement_summary="产出主角名册与 HUD 简短提示文案",
                    write_scopes=["data/narrative/pilot_copy.json"],
                    acceptance_clauses=["JSON 合法且包含角色名册与提示"],
                ),
            ],
        ),
        TaskGraphNode(
            node_id="grp_feature",
            title="扩展连击与首领波次切片",
            kind="feature_slice",
            wave_index=2,
            status="pending",
            tasks=[
                TaskSpec(
                    task_id="task_feat_sys",
                    group_id="grp_feature",
                    discipline="system",
                    title="扩展波次模块",
                    slot="system_code",
                    requirement_summary="追加额外星核刷新与扩展徽章显示",
                    write_scopes=["src/modules/grp_feature.js"],
                    acceptance_clauses=["合法 JS 且自动挂载至核心游戏扩展注册表"],
                ),
                TaskSpec(
                    task_id="task_feat_art",
                    group_id="grp_feature",
                    discipline="art",
                    title="首领与背景 SVG",
                    slot="content_design",
                    requirement_summary="产出 boss_emblem 与 stage_backdrop",
                    write_scopes=["assets/svg/*.svg"],
                    asset_ids=["boss_emblem", "stage_backdrop"],
                    acceptance_clauses=["合法 SVG 并注册到 asset_manifest.json"],
                ),
                TaskSpec(
                    task_id="task_feat_audio",
                    group_id="grp_feature",
                    discipline="audio",
                    title="胜负结算 WAV 音效",
                    slot="deterministic",
                    requirement_summary="0-Token 合成 victory 与 defeat 音效",
                    write_scopes=["assets/audio/*.wav"],
                    asset_ids=["sfx_victory", "sfx_defeat"],
                    acceptance_clauses=["22.05kHz 合法 WAV"],
                ),
                TaskSpec(
                    task_id="task_feat_narrative",
                    group_id="grp_feature",
                    discipline="narrative",
                    title="终章与结局文案",
                    slot="content_design",
                    requirement_summary="产出扩展与结局文案",
                    write_scopes=["data/narrative/grp_feature.json"],
                    acceptance_clauses=["合法 JSON 文案"],
                ),
            ],
        ),
        TaskGraphNode(
            node_id="grp_integration",
            title="跨模块 0-Token 联调核验",
            kind="integration_check",
            wave_index=3,
            status="pending",
            tasks=[],
        ),
        TaskGraphNode(
            node_id="grp_final",
            title="总终验与无头硬门",
            kind="final_release",
            wave_index=4,
            status="pending",
            tasks=[],
        ),
    ]
    edges = [
        TaskGraphEdge(source="grp_foundation", target="grp_pilot"),
        TaskGraphEdge(source="grp_pilot", target="grp_feature"),
        TaskGraphEdge(source="grp_feature", target="grp_integration"),
        TaskGraphEdge(source="grp_integration", target="grp_final"),
    ]
    l2 = L2State(
        status="RUNNING",
        spec_version="v1.0.0",
        handshake_passed=True,
        selected_engine="html5_web",
        slice_inspect_mode="direct_passthrough",
        nodes=nodes,
        edges=edges,
    )
    projects.save_l2(project_id, l2, current_layer="l3")


def _build_env(
    tmp_path: Path,
    *,
    execution_mode: str = "mock",
    verify_passed: bool = True,
    llm_handler: Any = None,
) -> tuple[Settings, ProjectService, FakeHtml5EnginePlugin, FakeLLMClient, FakeL2Engine, L3Engine, str]:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    bus = EventBus(db)
    locks = LockManager()
    projects = ProjectService(settings, db, bus, locks)
    engine_plugin = FakeHtml5EnginePlugin(verify_passed=verify_passed)
    plugins = FakePluginRegistry(engine_plugin)

    async def _default_llm(slot: str, **kwargs: Any) -> Any:
        raise AssertionError(f"Unexpected LLM call in slot={slot}")

    llm = FakeLLMClient(llm_handler or _default_llm)
    l2 = FakeL2Engine(projects)
    l3 = L3Engine(
        settings=settings,
        db=db,
        event_bus=bus,
        locks=locks,
        projects=projects,
        llm_client=llm,
        pool=None,
        plugins=plugins,
        l2_engine=l2,
    )
    ov = projects.create_project(
        ProjectCreateRequest(
            project_name="星核巡航者",
            idea_text="控制飞船在深炭星盘收集星核并躲避尖刺，累计连击冲击最高波次。",
            execution_mode=execution_mode,  # type: ignore[arg-type]
            time_budget_minutes=25.0,
        )
    )
    _seed_full_l2_dag(projects, ov.project_id)
    return settings, projects, engine_plugin, llm, l2, l3, ov.project_id


# ---------------------------------------------------------------------------
# Test 1: Sandbox isolation, write-scope guard, platform allowlist & cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sandbox_write_scope_guard_allowlist_and_cleanup(tmp_path: Path) -> None:
    async def rogue_llm(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            # Attempts to write OUTSIDE allowed write_scopes & platform allowlist
            return FakeLLMResult(
                GeneratedCodeOutput(
                    file_path="evil/rogue_escape.js",
                    code="window.__PWNED__ = true;\n",
                ),
                model_id="coder-a",
                family="family_a",
            )
        return FakeLLMResult(
            QAReviewOutput(passed=True, summary="ok"),
            model_id="qa-b",
            family="family_b",
        )

    settings, projects, plugin, llm, l2, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=rogue_llm
    )
    # Run ONLY foundation first (succeeds via 0-token scaffold using platform_managed_paths allowlist)
    _, _, l2_state, _ = projects.load_all(pid)
    # Replace pilot tasks with single system task to test rogue write directly
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0]]
    projects.save_l2(pid, l2_state)

    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=True))
    assert state.status == "BLOCKED"
    workspace = settings.workspaces_dir / pid
    assert (workspace / "runtime" / "platform_stub.js").exists()  # platform-managed allowlist passed!
    assert not (workspace / "evil" / "rogue_escape.js").exists()  # rogue file blocked from merge!

    # Verify write_scope_guard failure was caught AND circuit breaker tripped on identical fingerprint
    pilot_receipt = next(r for r in state.receipts if r.group_id == "grp_pilot")
    assert pilot_receipt.merged is False
    assert pilot_receipt.circuit_breaker_tripped is True
    mech_map = {c.name: c for c in pilot_receipt.mechanical_checks}
    assert mech_map["write_scope_guard"].passed is False
    assert "evil/rogue_escape.js" in mech_map["write_scope_guard"].detail

    # Verify L2 received the circuit breaker receipt and moved to AWAITING_ADJUDICATION
    assert any(r.group_id == "grp_pilot" and r.circuit_breaker_tripped for r in l2.receipts)
    _, _, l2_after, _ = projects.load_all(pid)
    assert l2_after.status == "AWAITING_ADJUDICATION"

    # Verify QA was NEVER called for grp_pilot when mechanical write_scope_guard failed
    assert pilot_receipt.independent_qa is None
    assert all(
        "grp_pilot" not in str(kwargs.get("user_prompt", ""))
        for slot, kwargs in llm.calls
        if slot == "independent_qa"
    )

    # Verify temporary sandbox directory was completely removed after failure/merge
    proj_sandbox_root = settings.sandboxes_dir / pid
    assert not proj_sandbox_root.exists() or list(proj_sandbox_root.iterdir()) == []


@pytest.mark.asyncio
async def test_cache_dirs_ignored_on_artifact_listing(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))

    workspace = settings.workspaces_dir / pid
    for cache in (".godot", "node_modules", "__pycache__"):
        d = workspace / cache
        d.mkdir(parents=True, exist_ok=True)
        (d / "trash.tmp").write_text("ignore me", encoding="utf-8")

    artifacts = l3.list_artifacts(pid)
    paths = [item.rel_path for item in artifacts.items]
    assert not any(".godot" in p or "node_modules" in p or "__pycache__" in p for p in paths)
    assert "index.html" in paths


# ---------------------------------------------------------------------------
# Test 2: Rework never re-runs 0-token scaffold; same-error breaker + real error honesty
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_foundation_rework_never_falls_back_to_static_scaffold(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    # First run: foundation uses 0-token scaffold ONCE
    await l3.rerun_group(pid, "grp_foundation", L3RerunGroupRequest())
    assert plugin.scaffold_calls == 1

    # Rework WITH feedback MUST NOT blindly re-run engine.scaffold_project!
    await l3.rerun_group(
        pid,
        "grp_foundation",
        L3RerunGroupRequest(feedback="修复 styles.css 间距与标题对比度"),
    )
    assert plugin.scaffold_calls == 1

    css_text = (settings.workspaces_dir / pid / "styles.css").read_text(encoding="utf-8")
    assert "rework-repair" in css_text


def test_twk05_wire_html5_module_scripts_is_byte_idempotent(tmp_path: Path) -> None:
    """[TWK-05] 自动挂载模块脚本必须幂等：重复合流只增删目标模块，不污染 index.html 其他字节。"""
    workspace = tmp_path / "ws"
    (workspace / "src" / "modules").mkdir(parents=True)
    html = (
        "<!DOCTYPE html>\n<html>\n<body>\n"
        '  <script src="runtime/asset_loader.js"></script>\n'
        "</body>\n</html>\n"
    )
    index = workspace / "index.html"
    index.write_text(html, encoding="utf-8")
    (workspace / "src" / "modules" / "core_game.js").write_text("// core\n", encoding="utf-8")

    assert wire_html5_module_scripts(index, workspace) is True
    once = index.read_text(encoding="utf-8")
    assert once.count("<!-- GAMECRAFT_MODULES_START -->") == 1
    assert '  <script src="src/modules/core_game.js"></script>' in once

    # Re-wiring with no module change must not touch the file at all
    assert wire_html5_module_scripts(index, workspace) is False
    assert index.read_text(encoding="utf-8") == once
    assert wire_html5_module_scripts(index, workspace) is False

    # Adding a target module adds exactly one script line, no accumulating blank lines
    (workspace / "src" / "modules" / "grp_feature.js").write_text("// feature\n", encoding="utf-8")
    assert wire_html5_module_scripts(index, workspace) is True
    twice = index.read_text(encoding="utf-8")
    assert twice.count("<!-- GAMECRAFT_MODULES_START -->") == 1
    assert "\n\n<!-- GAMECRAFT_MODULES_START -->" not in twice
    assert '  <script src="src/modules/grp_feature.js"></script>' in twice
    assert twice == once.replace(
        "  <!-- GAMECRAFT_MODULES_END -->",
        '  <script src="src/modules/grp_feature.js"></script>\n  <!-- GAMECRAFT_MODULES_END -->',
    )
    # And further re-wiring is still a no-op
    assert wire_html5_module_scripts(index, workspace) is False
    assert index.read_text(encoding="utf-8") == twice


@pytest.mark.asyncio
async def test_hum04_foundation_reject_rework_produces_previewable_candidate(tmp_path: Path) -> None:
    """[HUM-04][HUM-08] 首组 foundation 候选被退回后重跑仍产出可预览候选，不因缺 index.html 卡死闭环。"""
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    first = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    assert first.status == "AWAITING_MANUAL_REVIEW"
    task = first.tasks["task_foundation"]
    assert task.status == "awaiting_manual_review"
    first_candidate = l3.get_task_candidate(pid, "task_foundation")
    assert first_candidate.preview_index_html != ""
    assert first_candidate.candidate_version == 1
    assert "<html" in first_candidate.preview_index_html.lower()

    # [HUM-03][HUM-04] 退回需要具体原因并原样进入返工反馈
    rejected = l3.review_task(
        pid,
        "task_foundation",
        L3ManualReviewRequest(
            approved=False,
            note="请增强标题对比度与 HUD 可读性",
            candidate_version=first_candidate.candidate_version,
            candidate_fingerprint=first_candidate.candidate_fingerprint,
            client_request_id="reject-foundation-1",
        ),
    )
    assert rejected.tasks["task_foundation"].status == "rework"
    assert rejected.tasks["task_foundation"].last_feedback == "请增强标题对比度与 HUD 可读性"

    # second strict round: foundation rework must still deliver a persisted, previewable candidate
    second = await l3.run_waves(
        pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True)
    )
    assert second.status == "AWAITING_MANUAL_REVIEW"
    task2 = second.tasks["task_foundation"]
    assert task2.status == "awaiting_manual_review"
    assert task2.candidate_version == 2
    candidate_dir = Path(task2.candidate_dir)
    assert (candidate_dir / "index.html").is_file()
    assert (candidate_dir / "styles.css").is_file()
    cand = l3.get_task_candidate(pid, "task_foundation")
    assert cand.candidate_version == 2
    assert cand.candidate_fingerprint == task2.candidate_fingerprint
    assert cand.auto_qa_passed is True
    assert cand.review_status == "awaiting"
    check = l3.check_task_candidate(pid, "task_foundation", CandidateCheckRequest())
    assert check.passed is True, check.issues
    assert check.candidate_version == 2
    assert check.preview_index_html != ""
    # the human rejection reason reached the rework output
    assert "rework-repair" in (candidate_dir / "styles.css").read_text(encoding="utf-8")

    approved = l3.review_task(
        pid,
        "task_foundation",
        L3ManualReviewRequest(
            approved=True,
            note="返工后通过",
            candidate_version=cand.candidate_version,
            candidate_fingerprint=cand.candidate_fingerprint,
            client_request_id="approve-foundation-2",
        ),
    )
    assert approved.tasks["task_foundation"].status == "merged"
    assert approved.tasks["task_foundation"].review_status == "approved"
    assert any(r.group_id == "grp_foundation" and r.merged for r in approved.receipts)
    decisions = projects.list_decisions(pid)
    assert {"rejected", "approved"} <= {d.action for d in decisions}


@pytest.mark.asyncio
async def test_real_mode_model_failure_records_attention_and_raises(tmp_path: Path) -> None:
    async def failing_llm(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            raise WorkbenchError("MODEL_TRUNCATED", layer="llm", meaning="输出达到长度上限被截断")
        return FakeLLMResult(
            QAReviewOutput(passed=True, summary="foundation ok"),
            model_id="qa-b",
            family="family_b",
        )

    settings, projects, plugin, llm, l2, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=failing_llm
    )
    with pytest.raises(WorkbenchError) as exc_info:
        await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert exc_info.value.envelope.code == "MODEL_TRUNCATED"

    overview = projects.get_overview(pid)
    assert any(item.kind == "model_failure" and item.payload.get("slot") == "system_code" for item in overview.attention_items)
    assert overview.is_running is False
    assert overview.l3_status == "BLOCKED"
    state = l3.get_state(pid)
    assert state.tasks["task_foundation"].status == "merged"
    assert state.tasks["task_pilot_sys"].status == "blocked"
    # Sibling tasks are produced concurrently inside the slice; when one
    # discipline fails the interrupted group parks every launched task blocked.
    assert state.tasks["task_pilot_art"].status == "blocked"
    assert [r.wave_index for r in state.receipts if r.merged] == [0]
    assert {package.group_id for package in l2.next_ready_wave_packages(pid)} == {"grp_pilot"}

    state.status = "RUNNING"
    state.tasks["task_pilot_sys"].status = "running"
    projects.save_l3(pid, state)
    assert l3.get_state(pid).status == "BLOCKED"
    assert projects.build_screen_snapshot(pid).l3_status == "BLOCKED"


@pytest.mark.asyncio
async def test_error_fingerprint_stability_and_breaker(tmp_path: Path) -> None:
    from app.models.l3 import MechanicalCheckItem

    fp1 = compute_error_fingerprint(
        [MechanicalCheckItem(name="js_or_script_syntax", passed=False, detail="SyntaxError at run_abc123 C:\\tmp\\foo.js")]
    )
    fp2 = compute_error_fingerprint(
        [MechanicalCheckItem(name="js_or_script_syntax", passed=False, detail="SyntaxError at run_xyz789 D:\\other\\bar.js")]
    )
    assert fp1 == fp2
    assert len(fp1) == 16
    check = MechanicalCheckItem(name="runtime_scenario:jump:2", passed=False, detail="实测高度 1")
    same_assertion = check.model_copy(update={"detail": "实测高度 2"})
    other_assertion = check.model_copy(update={"name": "runtime_scenario:jump:3"})
    assert compute_error_fingerprint([check]) == compute_error_fingerprint([same_assertion])
    assert compute_error_fingerprint([check]) != compute_error_fingerprint([other_assertion])


# ---------------------------------------------------------------------------
# Test 3: Incremental asset_manifest merge + history snapshot + rollback_task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_incremental_manifest_merge_and_rollback_task(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    workspace = settings.workspaces_dir / pid

    manifest = json.loads((workspace / "asset_manifest.json").read_text(encoding="utf-8"))
    assets = manifest["assets"]
    # Both pilot_slice AND feature_slice assets must coexist without clobbering!
    for expected_id in (
        "hero_sprite",
        "target_orb",
        "hazard_spike",
        "sfx_collect",
        "sfx_hit",
        "sfx_click",
        "boss_emblem",
        "stage_backdrop",
        "sfx_victory",
        "sfx_defeat",
    ):
        assert expected_id in assets, f"Missing merged asset: {expected_id}"
        assert (workspace / assets[expected_id]["path"]).exists()
    audio_paths = [workspace / assets[asset_id]["path"] for asset_id in ("sfx_collect", "sfx_hit", "sfx_click")]
    assert len(set(audio_paths)) == 3
    assert len({path.read_bytes() for path in audio_paths}) == 3

    # Record v1 content and preview key
    core_js_path = workspace / "src" / "modules" / "core_game.js"
    v1_content = core_js_path.read_text(encoding="utf-8")
    v1_preview_key = state.preview_key

    # Rerun pilot_slice to produce v2 snapshot with rework marker
    state_v2 = await l3.rerun_group(
        pid,
        "grp_pilot",
        L3RerunGroupRequest(feedback="提高主角移动手感", target_disciplines=["system"]),
    )
    v2_content = core_js_path.read_text(encoding="utf-8")
    assert v2_content != v1_content
    assert "rework-repair" in v2_content
    assert state_v2.tasks["task_pilot_sys"].history_versions == [1, 2]
    assert state_v2.preview_key != v1_preview_key

    # One-click rollback to v1!
    state_rb = l3.rollback_task(pid, "task_pilot_sys", L3RollbackTaskRequest(version=1))
    assert state_rb.tasks["task_pilot_sys"].current_version == 1
    assert core_js_path.read_text(encoding="utf-8") == v1_content
    assert state_rb.preview_key != state_v2.preview_key
    assert state_rb.final_report is None
    _, _, l2_rb, _ = projects.load_all(pid)
    rb_nodes = {n.node_id: n.status for n in l2_rb.nodes}
    assert rb_nodes["grp_feature"] != "merged"
    assert rb_nodes["grp_integration"] != "merged"
    assert rb_nodes["grp_final"] != "merged"
    assert l2_rb.status != "AWAITING_RELEASE"

    # Feature slice assets must remain intact after rollback
    manifest_after = json.loads((workspace / "asset_manifest.json").read_text(encoding="utf-8"))
    assert "boss_emblem" in manifest_after["assets"]
    assert "sfx_victory" in manifest_after["assets"]


# ---------------------------------------------------------------------------
# Test 4: 0-Token seam check (zero duplicate AI QA) & broken reference catch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_token_seam_check_detects_missing_bindings(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    workspace = settings.workspaces_dir / pid

    # Confirm zero LLM calls occurred during integration_check / seam verification
    assert len(llm.calls) == 0
    integ_receipt = next(r for r in l3.get_state(pid).receipts if r.group_id == "grp_integration")
    assert integ_receipt.seam_check is not None
    assert integ_receipt.seam_check.passed is True
    assert integ_receipt.independent_qa is None  # ZERO duplicate AI QA post-merge!

    # Break an asset file and an index.html script reference -> seam check must catch both!
    (workspace / "assets" / "svg" / "hero_sprite.svg").unlink()
    index_path = workspace / "index.html"
    index_path.write_text(
        index_path.read_text(encoding="utf-8").replace(
            "</body>",
            '  <script src="src/modules/nonexistent_module.js"></script>\n</body>',
        ),
        encoding="utf-8",
    )
    seam_broken = l3._run_seam_check(workspace, "html5_web")
    assert seam_broken.passed is False
    assert any("hero_sprite" in m for m in seam_broken.missing_assets)
    assert any("nonexistent_module.js" in m for m in seam_broken.missing_imports)


# ---------------------------------------------------------------------------
# Test 5: Full mock playable HTML5 game + SVG/WAV/JS validity + honest verdict_truth
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mock_full_wave_playable_artifacts_and_honest_verdict_truth(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock", verify_passed=True)
    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))

    workspace = settings.workspaces_dir / pid
    assert state.preview_ready is True
    assert state.preview_url == f"/api/v1/projects/{pid}/l3/preview/index.html"
    assert state.final_report is not None
    assert state.final_report.verdict_truth == "mock"
    assert state.final_report.hard_gate_passed is True
    assert state.final_report.independent_qa_passed is True
    assert state.final_report.release_ready is True
    assert state.status == "AWAITING_RELEASE_GATE"

    # Verify index.html wired core_game.js and grp_feature.js cleanly
    html = (workspace / "index.html").read_text(encoding="utf-8")
    assert 'src="src/modules/core_game.js"' in html
    assert 'src="src/modules/grp_feature.js"' in html
    assert "window.__GAMECRAFT_TEST__" in (workspace / "src" / "modules" / "core_game.js").read_text(encoding="utf-8")

    # Verify SVG validity
    svg_files = list((workspace / "assets" / "svg").glob("*.svg"))
    assert len(svg_files) >= 5
    for svg in svg_files:
        raw = svg.read_text(encoding="utf-8")
        assert "<script" not in raw.lower()
        root = ET.fromstring(raw)
        assert root.attrib.get("viewBox")

    # Verify WAV validity (RIFF/WAVE, 22.05kHz, non-silent)
    wav_files = list((workspace / "assets" / "audio").glob("*.wav"))
    assert len(wav_files) >= 5
    for wf_path in wav_files:
        data = wf_path.read_bytes()
        assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
        with wave.open(BytesIO(data), "rb") as wf:
            assert wf.getframerate() == 22050
            assert wf.getnframes() > 0
            frames = wf.readframes(min(wf.getnframes(), 2048))
            samples = struct.unpack(f"<{len(frames) // 2}h", frames)
            assert max(abs(s) for s in samples) > 100

    # Verify sandbox cleaned up after successful full run
    proj_sandbox_root = settings.sandboxes_dir / pid
    assert not proj_sandbox_root.exists() or list(proj_sandbox_root.iterdir()) == []

    # Verify artifact read & path traversal guard
    content = l3.read_artifact_content(pid, "src/modules/core_game.js")
    assert content.kind == "code"
    assert "__GAMECRAFT_TEST__" in content.content
    with pytest.raises(WorkbenchError) as trav_exc:
        l3.read_artifact_content(pid, "../app.db")
    assert trav_exc.value.envelope.code == "VALIDATION_ERROR"

    # [HUM-06] mock 终验只用于演练：即使 release_ready 为真也不得冒充真实交付正式封版
    with pytest.raises(WorkbenchError) as mock_exc:
        l3.gate_release(
            pid,
            L3GateReleaseRequest(
                approved=True,
                note="试玩通过封版",
                artifact_version=state.artifact_version,
                workspace_fingerprint=state.workspace_fingerprint,
                evidence_digest=state.final_report.evidence_digest,
                spec_version=state.final_report.spec_version,
            ),
        )
    assert mock_exc.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"
    still_pending = l3.get_state(pid)
    assert still_pending.status == "AWAITING_RELEASE_GATE"
    assert still_pending.released_at == ""


@pytest.mark.asyncio
async def test_gate_release_blocks_when_hard_gate_fails_and_supports_rework(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock", verify_passed=False)
    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))

    assert state.final_report is not None
    assert state.final_report.verdict_truth == "mock"
    assert state.final_report.hard_gate_passed is False
    assert state.final_report.release_ready is False
    assert state.status == "BLOCKED"

    # Approving release MUST raise L3_RELEASE_GATE_BLOCKED
    with pytest.raises(WorkbenchError) as exc_info:
        l3.gate_release(pid, L3GateReleaseRequest(approved=True))
    assert exc_info.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"

    # Rejecting with targeted rework groups sends L2/L3 back to RUNNING/READY
    reworked = l3.gate_release(
        pid,
        L3GateReleaseRequest(
            approved=False,
            rework_group_ids=["grp_feature"],
            note="修复空白渲染并强化反馈",
        ),
    )
    assert reworked.status == "READY"
    assert reworked.final_report is None
    _, _, l2_after, _ = projects.load_all(pid)
    assert l2_after.status == "RUNNING"
    feat_node = next(n for n in l2_after.nodes if n.node_id == "grp_feature")
    assert feat_node.status == "ready"


@pytest.mark.asyncio
async def test_manual_review_pause_approve_and_reject(tmp_path: Path) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    paused = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=True, require_manual_review=True))
    assert paused.status == "AWAITING_MANUAL_REVIEW"
    waiting_task = next(t for t in paused.tasks.values() if t.status == "awaiting_manual_review")

    rejected = l3.review_task(
        pid,
        waiting_task.task_id,
        L3ManualReviewRequest(approved=False, note="需要优化样式层次"),
    )
    assert rejected.tasks[waiting_task.task_id].status == "rework"
    assert rejected.tasks[waiting_task.task_id].rework_count == 1
    assert "样式层次" in rejected.tasks[waiting_task.task_id].last_feedback


@pytest.mark.asyncio
async def test_new_round_resets_stale_same_error_breaker_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    done = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert done.status == "AWAITING_RELEASE_GATE"

    # Simulate the state left behind by the blocked round that triggered adjudication.
    _, _, _, stale = projects.load_all(pid)
    pilot_records = [rec for rec in stale.tasks.values() if rec.group_id == "grp_pilot"]
    assert pilot_records
    for rec in pilot_records:
        rec.status = "blocked"
        rec.consecutive_same_error = 1
        rec.last_error_fingerprint = "stale-old-error-fingerprint"
    projects.save_l3(pid, stale)

    observed_at_round_start: list[tuple[str, int, str]] = []
    original_produce = l3._produce_single_task

    async def spy_produce(*args: Any, **kwargs: Any) -> Any:
        rec = kwargs.get("rec")
        if rec is not None:
            observed_at_round_start.append(
                (rec.task_id, rec.consecutive_same_error, rec.last_error_fingerprint)
            )
        return await original_produce(*args, **kwargs)

    monkeypatch.setattr(l3, "_produce_single_task", spy_produce)
    resumed = await l3.rerun_group(
        pid,
        "grp_pilot",
        L3RerunGroupRequest(feedback="按裁决意见开启新一轮重做"),
    )

    assert observed_at_round_start, "新一轮应实际进入执行"
    assert all(count == 0 and fingerprint == "" for _, count, fingerprint in observed_at_round_start)
    assert resumed.tasks["task_pilot_sys"].status == "merged"


@pytest.mark.asyncio
async def test_real_audio_contract_blocks_unregistered_ids_and_recovers_with_feedback(
    tmp_path: Path,
) -> None:
    contract = [
        AudioAssetContractItem(asset_id="sfx_collect", label="收集"),
        AudioAssetContractItem(asset_id="sfx_hit", label="主动命中"),
        AudioAssetContractItem(asset_id="sfx_click", label="点击"),
        AudioAssetContractItem(asset_id="sfx_fail", label="失败熄灯"),
    ]
    system_attempt = {"n": 0}

    async def audio_contract_llm(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            system_attempt["n"] += 1
            if system_attempt["n"] == 1:
                # The LLM invents an alias that the deterministic producer never emits.
                code = 'window.GAME = { defeat(game) { game.playSound("sfx_defeat"); } };\n'
                code += "// Existing behavior.\n" * 800 + "window.keepExistingBehavior = true;\n"
            else:
                code = 'window.GAME = { defeat(game) { game.playSound("sfx_fail"); } };\n'
            return FakeLLMResult(
                GeneratedCodeOutput(file_path="src/modules/core_game.js", code=code),
                model_id="coder-real",
                family="family_c",
            )
        if slot == "independent_qa":
            return FakeLLMResult(
                QAReviewOutput(passed=True, summary="主程序仅引用已登记 sfx_fail"),
                model_id="qa-real",
                family="family_q",
            )
        raise AssertionError(f"Unexpected slot in real audio-contract test: {slot}")

    settings, projects, plugin, llm, l2, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=audio_contract_llm
    )
    l2.audio_contract = contract
    # Keep only the system + deterministic audio tasks for a focused real run.
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    pilot.tasks = [pilot.tasks[0], pilot.tasks[2]]
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    assert state.tasks["task_pilot_sys"].status == "merged"
    receipt = next(r for r in state.receipts if r.group_id == "grp_pilot")
    assert receipt.merged is True
    mech_map = {c.name: c for c in receipt.mechanical_checks}
    assert mech_map["audio_asset_contract"].passed is True
    assert "4 个登记音频" in mech_map["audio_asset_contract"].detail
    # Every registered cue, including sfx_fail (not named by the system task),
    # was deterministically produced and registered.
    workspace = settings.workspaces_dir / pid
    manifest = json.loads((workspace / "asset_manifest.json").read_text(encoding="utf-8"))
    for item in contract:
        assert item.asset_id in manifest["assets"]
        assert (workspace / manifest["assets"][item.asset_id]["path"]).is_file()

    system_calls = [kwargs for slot, kwargs in llm.calls if slot == "system_code"]
    assert len(system_calls) == 2
    first_prompt = system_calls[0]["user_prompt"]
    second_prompt = system_calls[1]["user_prompt"]
    assert "权威音频资产契约" in first_prompt
    assert "sfx_fail" in first_prompt and "sfx_collect" in first_prompt
    assert "sfx_defeat" in second_prompt and "未登记" in second_prompt
    assert "sfx_fail" in second_prompt  # actionable replacement hint survives feedback path
    assert "window.keepExistingBehavior = true" in second_prompt
    qa_calls = [kwargs for slot, kwargs in llm.calls if slot == "independent_qa"]
    assert qa_calls and "权威音频资产契约" in qa_calls[0]["user_prompt"]
    assert "sfx_fail" in qa_calls[0]["user_prompt"]

    # A later slice reuses the WAV. The file is unchanged but still reviewable.
    await l3._run_single_independent_qa(
        project_id=pid,
        execution_mode="real",
        sandbox_dir=workspace,
        pkg=l2.build_wave_task_package(pid, "grp_pilot"),
        changed_files=["src/modules/core_game.js"],
        producer_families=["family_c"],
    )
    reused_prompt = llm.calls[-1][1]["user_prompt"]
    audio_facts = json.loads(reused_prompt.split("WAV 客观指标：", 1)[1])
    cue = audio_facts[manifest["assets"]["sfx_fail"]["path"]]
    assert cue["asset_ids"] == ["sfx_fail"] and cue["reused"] is True
    assert cue["seconds"] > 0 and cue["pcm16_peak"] > 0 and cue["sha256"]


@pytest.mark.asyncio
async def test_exhausted_varying_qa_failures_preserve_candidate_without_same_error_breaker(
    tmp_path: Path,
) -> None:
    """Divergent retries must not send run_waves back to the same dirty node forever."""
    qa_calls = {"n": 0}

    async def always_different_qa(slot: str, **kwargs: Any) -> Any:
        if slot == "system_code":
            return FakeLLMResult(
                GeneratedCodeOutput(
                    file_path="src/modules/core_game.js",
                    code="window.__RETRY_GUARD__ = true;\n",
                ),
                model_id="coder-real",
                family="family_c",
            )
        if slot == "independent_qa":
            qa_calls["n"] += 1
            n = qa_calls["n"]
            return FakeLLMResult(
                QAReviewOutput(
                    passed=False,
                    summary=f"第 {n} 次质检发现不同的真实实现缺陷",
                    defects=[f"缺陷编号 {n}: 每次反馈都不同，不能靠同错指纹熔断"],
                ),
                model_id="qa-real",
                family="family_q",
            )
        raise AssertionError(f"Unexpected slot: {slot}")

    settings, projects, plugin, llm, l2, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=always_different_qa
    )
    from app.services.l2_engine import L2Engine
    scheduler = L2Engine(settings, l3.db, l3.event_bus, l3.locks, projects, llm, None, l3.plugins, None)
    l2.ingest_l3_receipt = scheduler.ingest_l3_receipt
    _, _, l2_state, _ = projects.load_all(pid)
    l2_state.budget.unlimited_authorized = True
    foundation = next(n for n in l2_state.nodes if n.node_id == "grp_foundation")
    foundation.status = "merged"
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    # Only the real system task, so QA is the only failing gate.
    pilot.tasks = [pilot.tasks[0]]
    pilot.status = "ready"
    projects.save_l2(pid, l2_state)

    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))

    pilot_receipt = next(r for r in state.receipts if r.group_id == "grp_pilot")
    assert pilot_receipt.merged is False
    assert not pilot_receipt.circuit_breaker_tripped
    assert pilot_receipt.technical_block == "retry_exhausted"
    assert pilot_receipt.failed_candidate_id
    saved = settings.history_dir / pid / "rework" / pilot_receipt.failed_candidate_id
    assert (saved / "files" / "src/modules/core_game.js").is_file()
    assert state.status == "BLOCKED"
    assert qa_calls["n"] == 3  # exactly MAX_REWORK_ATTEMPTS, no outer-loop spin
    _, _, l2_after, _ = projects.load_all(pid)
    assert l2_after.status == "RUNNING"
    assert not l2_after.adjudication_cases
    assert all(
        rec.status == "blocked"
        for rec in state.tasks.values()
        if rec.group_id == "grp_pilot"
    )


# ---------------------------------------------------------------------------
# P0 transaction integrity: stale-report rejection, downstream invalidation,
# concurrent-control exclusion and crash recovery.
# ---------------------------------------------------------------------------


def _tree_content(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


@pytest.mark.asyncio
async def test_release_rejects_artifact_tampered_after_final_verification(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert state.status == "AWAITING_RELEASE_GATE"
    assert state.final_report is not None and state.final_report.release_ready is True

    workspace = settings.workspaces_dir / pid
    core = workspace / "src" / "modules" / "core_game.js"
    core.write_text(core.read_text(encoding="utf-8") + "\n// tampered after final verification\n", encoding="utf-8")

    with pytest.raises(WorkbenchError) as exc_info:
        l3.gate_release(pid, L3GateReleaseRequest(approved=True, note="试玩通过"))
    assert exc_info.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"

    blocked = l3.get_state(pid)
    assert blocked.status == "BLOCKED"
    assert blocked.final_report is not None
    assert blocked.final_report.release_ready is False
    assert any("终验报告不一致" in issue for issue in blocked.final_report.blocking_issues)
    _, _, l2_after, _ = projects.load_all(pid)
    assert l2_after.status != "RELEASED"


@pytest.mark.asyncio
async def test_accepted_rerun_invalidates_downstream_and_old_final_report(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert state.final_report is not None and state.final_report.release_ready is True
    old_version = state.artifact_version

    await l3.rerun_group(
        pid,
        "grp_pilot",
        L3RerunGroupRequest(feedback="强化玩家移动手感与基础反馈", target_disciplines=["system"]),
    )
    after = l3.get_state(pid)
    assert after.final_report is None
    assert after.status != "AWAITING_RELEASE_GATE"
    assert after.artifact_version == old_version + 1
    _, _, l2_after, _ = projects.load_all(pid)
    nodes = {n.node_id: n.status for n in l2_after.nodes}
    assert nodes["grp_foundation"] == "merged"
    assert nodes["grp_pilot"] == "merged"
    assert nodes["grp_feature"] != "merged"
    assert nodes["grp_feature"] in {"pending", "ready"}
    assert nodes["grp_integration"] != "merged"
    assert nodes["grp_final"] != "merged"
    assert l2_after.status != "AWAITING_RELEASE"
    events = [e for e in after.receipts if e.group_id == "grp_pilot" and e.merged]
    assert len(events) >= 2

    with pytest.raises(WorkbenchError) as exc_info:
        l3.gate_release(pid, L3GateReleaseRequest(approved=True))
    assert exc_info.value.envelope.code == "L3_RELEASE_GATE_BLOCKED"


@pytest.mark.asyncio
async def test_sync_manual_controls_reject_mutation_while_job_active(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    state = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert state.status == "AWAITING_RELEASE_GATE"
    task_id = next(t.task_id for t in state.tasks.values() if t.group_id == "grp_pilot")

    async with l3.locks.exclusive_job(
        project_id=pid,
        layer="l3",
        operation="测试占用后台任务",
        actor="测试",
    ):
        calls = [
            lambda: l3.gate_release(pid, L3GateReleaseRequest(approved=False, note="重来")),
            lambda: l3.review_task(pid, task_id, L3ManualReviewRequest(approved=True, note="通过")),
            lambda: l3.rollback_task(pid, task_id, L3RollbackTaskRequest(version=1)),
        ]
        for call in calls:
            with pytest.raises(WorkbenchError) as exc_info:
                call()
            assert exc_info.value.envelope.code == "JOB_CONFLICT"
    # Releasing the simulated job leaves the real state untouched.
    assert l3.get_state(pid).status == "AWAITING_RELEASE_GATE"


@pytest.mark.asyncio
async def test_interrupted_merge_journal_restores_workspace_on_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, projects, plugin, llm, l2, l3, pid = _build_env(tmp_path, execution_mode="mock")
    initial = await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert initial.status == "AWAITING_RELEASE_GATE"
    workspace = settings.workspaces_dir / pid
    baseline = _tree_content(workspace)
    baseline_version = initial.artifact_version

    flags = {"deny_commit": True, "allow_recovery": False}
    original_save = projects.save_l2_l3_transaction
    original_recover = l3._recover_active_transaction_locked

    def flaky_save(*args: Any, **kwargs: Any) -> Any:
        if flags["deny_commit"]:
            raise RuntimeError("simulated crash before database commit")
        return original_save(*args, **kwargs)

    def gated_recover(project_id: str) -> bool:
        if not flags["allow_recovery"]:
            return False
        return original_recover(project_id)

    monkeypatch.setattr(projects, "save_l2_l3_transaction", flaky_save)
    monkeypatch.setattr(l3, "_recover_active_transaction_locked", gated_recover)

    with pytest.raises(RuntimeError, match="simulated crash"):
        await l3.rerun_group(
            pid,
            "grp_pilot",
            L3RerunGroupRequest(feedback="新的崩溃恢复测试反馈", target_disciplines=["system"]),
        )

    # Simulate a hard process death: the live files/database are still in the
    # half-applied state and the durable journal must survive to the next boot.
    _, _, l2_mid, l3_mid = projects.load_all(pid)
    assert l3_mid.active_transaction is not None
    assert l3_mid.active_transaction.status in {"prepared", "recovery_required"}
    assert _tree_content(workspace) != baseline

    flags["deny_commit"] = False
    flags["allow_recovery"] = True
    recovered = l3.recover_incomplete_transactions(pid)
    assert recovered == [pid]

    after = l3.get_state(pid)
    assert after.active_transaction is None
    assert after.status == "BLOCKED"
    assert after.artifact_version == baseline_version
    assert _tree_content(workspace) == baseline
    recovered_events = [e for e in after.receipts if e.group_id == "grp_pilot" and e.merged]
    assert len(recovered_events) == len([e for e in initial.receipts if e.group_id == "grp_pilot" and e.merged])
    tx_root = settings.data_dir / "transactions" / pid
    assert not tx_root.exists() or list(tx_root.iterdir()) == []

    # [CON-07][ST-08] 事务恢复后仍保留待人工选择的恢复标记，不冒充正常运行
    assert after.recovery is not None
    assert after.recovery.status == "interrupted"
    assert after.recovery.requires_human_choice is True
    assert set(after.recovery.options) >= {"reverify", "rerun"}

    # [CON-07][CON-08] reverify 重新核对最后完整版本，成功后才清除待恢复状态
    resolved = l3.apply_recovery_action(
        pid, RecoveryActionRequest(action="reverify", note="核对最后完整版本")
    )
    assert resolved.recovery is not None
    assert resolved.recovery.status == "recovered"
    assert resolved.recovery.resolved_action == "reverify"
    assert resolved.recovery.resolved_at != ""
    assert resolved.recovery.requires_human_choice is False
    assert resolved.artifact_version == baseline_version
    assert _tree_content(workspace) == baseline
    assert resolved.active_transaction is None
    row_after = projects.db.get_project_row(pid)
    assert row_after is not None and row_after["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_first_attempt", [False, True])
async def test_real_multi_file_art_task_produces_and_registers_every_planned_svg(
    tmp_path: Path, malformed_first_attempt: bool,
) -> None:
    """[HUM-08] 多规范文件美术任务须按规范路径逐份产出并登记全部资产，
    避免真实模型一次只返回一个 SVG 导致同一“未登记”错误反复返工直到熔断。"""
    assets = [
        "ui_aura_timer_bar",
        "fx_lamp_focus_cone",
        "fx_light_shot",
        "fx_hit_spark",
        "art_coin_drop",
    ]
    scopes = [
        f"assets/svg/mod_shield_parry/art_keeper_and_shield/{index:02d}-{aid}.svg"
        for index, aid in enumerate(assets, start=4)
    ]
    art_prompts: list[str] = []
    requested_paths: list[str] = []

    async def multi_svg_llm(slot: str, **kwargs: Any) -> Any:
        if slot == "content_design":
            prompt = kwargs["user_prompt"]
            art_prompts.append(prompt)
            target_match = re.search(r"本次规范文件路径：([^\n]+)", prompt)
            assert target_match is not None
            target = target_match.group(1).strip()
            duplicate_attribute = (
                ' r="23"' if malformed_first_attempt and target == scopes[2] and target not in requested_paths
                else ""
            )
            requested_paths.append(target)
            ids_match = re.search(r"目标 asset_ids：\[(.*?)\]", prompt)
            assert ids_match is not None
            aid = ids_match.group(1).split(",")[0].strip().strip("'\"")
            # The real model returns exactly one SVG per structured call.
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
                f'<circle cx="32" cy="32" r="22"{duplicate_attribute} fill="#ffd54f"/>'
                f"<title>{aid}</title></svg>"
            )
            return FakeLLMResult(
                GeneratedSvgOutput(asset_id=aid, file_path=target, svg_markup=svg, label=aid),
                model_id="art-real",
                family="family_art",
            )
        if slot == "independent_qa":
            return FakeLLMResult(
                QAReviewOutput(passed=True, summary="全部规范 SVG 已产出并登记"),
                model_id="qa-real",
                family="family_qa",
            )
        raise AssertionError(f"Unexpected slot in real multi-svg art test: {slot}")

    settings, projects, plugin, llm, l2, l3, pid = _build_env(
        tmp_path, execution_mode="real", llm_handler=multi_svg_llm
    )
    _, _, l2_state, _ = projects.load_all(pid)
    pilot = next(n for n in l2_state.nodes if n.node_id == "grp_pilot")
    art_task = next(t for t in pilot.tasks if t.discipline == "art")
    art_task.asset_ids = list(assets)
    art_task.write_scopes = list(scopes)
    pilot.tasks = [art_task]
    projects.save_l2(pid, l2_state)

    state = await l3.rerun_group(pid, "grp_pilot", L3RerunGroupRequest())

    task = state.tasks[art_task.task_id]
    assert task.status == "merged"
    receipt = next(r for r in state.receipts if r.group_id == "grp_pilot")
    assert receipt.merged is True
    mech_map = {c.name: c for c in receipt.mechanical_checks}
    assert mech_map["asset_naming_contract"].passed is True
    workspace = settings.workspaces_dir / pid
    manifest = json.loads((workspace / "asset_manifest.json").read_text(encoding="utf-8"))
    for aid, scope in zip(assets, scopes):
        assert manifest["assets"][aid]["path"] == scope
        assert (workspace / scope).is_file()
        assert aid in (workspace / scope).read_text(encoding="utf-8")
    assert len(art_prompts) == len(assets) + int(malformed_first_attempt)
    assert all(requested_paths.count(path) == 1 + int(malformed_first_attempt and path == scopes[2]) for path in scopes)
    assert len(llm.calls) >= len(assets)

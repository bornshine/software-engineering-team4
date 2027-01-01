from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.db import Database, utc_now_iso
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.common import ProjectCreateRequest
from app.models.engine import BuildVerifyResult, EngineManifest, EnvDetectionResult
from app.models.l1 import (
    CopywritingPack,
    ExperienceBeat,
    FrozenPlanBundle,
    HardConstraints,
    HighlightAnchor,
    L1ApplyRevisionRequest,
    L1State,
    RequirementItem,
    SkeletonDraft,
    SkeletonModule,
)
from app.models.l2 import (
    AcceptanceScenario,
    L2AdjudicationDecideRequest,
    L2ControlRequest,
    L2GateEngineRequest,
    L2GatePlanRequest,
    L2OpenAdjudicationRequest,
    L2SliceInspectRequest,
    TaskGraphEdge,
    TaskGraphNode,
    TaskSpec,
)
from app.models.l3 import IndependentQAResult, MergeAndVerifyReceipt
from app.services.l2_engine import (
    L2Engine,
    compute_cpm_schedule,
    compute_snapshot_canonical_sha256,
    compute_transitive_dirty_nodes,
    self_check_acceptance_scenarios,
    validate_dag_kahn,
)
from app.services.locks import LockManager
from app.services.projects import ProjectService


# ---------------------------------------------------------------------------
# Lightweight stubs (zero access to real user config or external services)
# ---------------------------------------------------------------------------


class StubEnginePlugin:
    def __init__(self, plugin_id: str = "html5_canvas") -> None:
        self._plugin_id = plugin_id

    def manifest(self) -> EngineManifest:
        return EngineManifest(
            plugin_id=self._plugin_id,
            display_name="HTML5 Web (Canvas 2D)",
            platform="Web",
            language="JavaScript",
            renderer="Canvas2D",
            supported_assets=["svg", "wav"],
        )

    def get_write_scopes(self, kind: str, req_id: str, module_id: str) -> list[str]:
        if kind == "foundation":
            return ["index.html", "src/runtime.js", "asset_manifest.json"]
        if kind == "art":
            return [f"assets/svg/{module_id}_{req_id}.svg", "asset_manifest.json"]
        if kind == "audio":
            return [f"assets/audio/{module_id}_{req_id}.wav", "asset_manifest.json"]
        if kind == "narrative":
            return [f"data/narrative/{module_id}_{req_id}.json"]
        return [f"src/modules/{module_id}_{req_id}.js"]

    def verify_build_and_replay(self, workspace: Path, scenarios: list[Any]) -> BuildVerifyResult:
        return BuildVerifyResult(
            plugin_id=self._plugin_id,
            passed=True,
            mode="static_only",
            checks=[],
            errors=[],
        )


class StubPluginRegistry:
    def __init__(self, ready: bool = True) -> None:
        self._plugin = StubEnginePlugin()
        self._ready = ready

    def get_engine(self, plugin_id: str) -> StubEnginePlugin:
        if plugin_id != "html5_canvas":
            raise WorkbenchError("ENGINE_PLUGIN_ERROR", meaning=f"未知引擎: {plugin_id}")
        return self._plugin

    def detect_engine(self, plugin_id: str) -> EnvDetectionResult:
        return EnvDetectionResult(
            plugin_id=plugin_id,
            ready=self._ready,
            cli_found=True,
            cli_version="node v22",
        )


class StubModelPool:
    def __init__(self, calibrations: dict[str, tuple[float, float]] | None = None) -> None:
        self.calibrations = calibrations or {}

    def get_slot_calibration(self, slot: str) -> tuple[float, float]:
        return self.calibrations.get(slot, (1.0, 0.0))


class StubL1Engine:
    def __init__(self, projects: ProjectService, settings: Settings) -> None:
        self.projects = projects
        self.settings = settings
        self.received_orders: list[L1ApplyRevisionRequest] = []

    async def apply_controlled_revision(self, project_id: str, req: L1ApplyRevisionRequest) -> L1State:
        self.received_orders.append(req)
        _, l1, _, _ = self.projects.load_all(project_id)
        assert l1.frozen_bundle is not None
        new_version = "v1.1.0"
        snap_dir = self.settings.specs_dir / project_id / new_version
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "master_plan.md").write_text(
            l1.frozen_bundle.master_plan_markdown + f"\n\n## 修订 {new_version}\n{req.revision_summary}\n",
            encoding="utf-8",
        )
        new_sha = compute_snapshot_canonical_sha256(snap_dir)
        updated_bundle = l1.frozen_bundle.model_copy(
            update={
                "spec_version": new_version,
                "canonical_sha256": new_sha,
                "snapshot_dir": str(snap_dir),
                "signed_by": req.director_name,
                "signed_at": utc_now_iso(),
            }
        )
        l1.frozen_bundle = updated_bundle
        l1.stage = "FROZEN"
        l1.revision_history.append(
            {
                "spec_version": new_version,
                "adjudication_case_id": req.adjudication_case_id,
                "summary": req.revision_summary,
            }
        )
        return self.projects.save_l1(project_id, l1)


class StubLLMClient:
    def __init__(self, should_fail: bool = False) -> None:
        self.should_fail = should_fail

    async def invoke_structured(self, **kwargs: Any) -> Any:
        if self.should_fail:
            raise WorkbenchError("MODEL_UNAVAILABLE", meaning="真实模式模型不可用（测试阻断）")
        raise AssertionError("mock 模式不应调用 LLMClient")


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / ".data"
    settings = Settings(
        repo_root=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        specs_dir=data_dir / "specs",
        sandboxes_dir=data_dir / "sandboxes",
        workspaces_dir=data_dir / "workspaces",
        history_dir=data_dir / "history",
        model_pool_path=tmp_path / "model_pool.json",
        external_engine_plugins_dir=tmp_path / "plugins" / "engines",
        extra_engine_plugin_dirs=(),
        frontend_dist_dir=tmp_path / "dist",
        contract_path=tmp_path / "api_contract.json",
        llm_max_concurrency=2,
        reasoning_char_cap=36000,
    )
    settings.ensure_dirs()
    return settings


def _build_env(
    tmp_path: Path,
    *,
    calibrations: dict[str, tuple[float, float]] | None = None,
    time_budget_minutes: float = 30.0,
    execution_mode: str = "mock",
    llm_client: Any = None,
) -> tuple[str, L2Engine, ProjectService, StubL1Engine, Settings]:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    bus = EventBus(db)
    locks = LockManager()
    projects = ProjectService(settings, db, bus, locks)
    pool = StubModelPool(calibrations=calibrations)
    plugins = StubPluginRegistry()
    l1_engine = StubL1Engine(projects, settings)
    llm_client = llm_client or StubLLMClient(should_fail=True)
    l2_engine = L2Engine(
        settings=settings,
        db=db,
        event_bus=bus,
        locks=locks,
        projects=projects,
        llm_client=llm_client,
        pool=pool,
        plugins=plugins,
        l1_engine=l1_engine,
    )
    ov = projects.create_project(
        ProjectCreateRequest(
            project_name="星尘弹珠",
            idea_text="一款轻快治愈的 2D 节奏弹珠冒险游戏",
            execution_mode=execution_mode,  # type: ignore[arg-type]
            time_budget_minutes=time_budget_minutes,
        )
    )
    _seed_frozen_l1(projects, settings, ov.project_id, time_budget_minutes=time_budget_minutes)
    return ov.project_id, l2_engine, projects, l1_engine, settings


def _seed_frozen_l1(
    projects: ProjectService,
    settings: Settings,
    project_id: str,
    *,
    time_budget_minutes: float = 30.0,
    tamper_sha: bool = False,
) -> FrozenPlanBundle:
    snap_dir = settings.specs_dir / project_id / "v1.0.0"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "master_plan.md").write_text("# 星尘弹珠总策划案\r\n核心循环清晰。\r\n", encoding="utf-8-sig")
    (snap_dir / "requirements.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    canonical_sha = compute_snapshot_canonical_sha256(snap_dir)
    if tamper_sha:
        canonical_sha = "0" * 64

    modules = [
        SkeletonModule(
            module_id="core_loop",
            name="核心弹射闭环",
            summary="拖拽瞄准、弹射撞击与计分反馈",
            interaction_contract="emit(score_changed)",
        ),
        SkeletonModule(
            module_id="visual_stage",
            name="星空主题关卡",
            summary="动态星轨背景与节奏障碍",
            interaction_contract="consume(core_loop)",
            depends_on=["core_loop"],
        ),
        SkeletonModule(
            module_id="ending_gallery",
            name="结算与勋章展示",
            summary="通关动画、重开入口与收集勋章",
            interaction_contract="consume(core_loop)",
            depends_on=["core_loop"],
        ),
    ]
    anchors = [
        HighlightAnchor(
            anchor_id="anc_core",
            title="核心弹射闭环",
            kind="core_loop",
            description="首分钟即可体验撞击弹珠与清脆回响",
            related_module_ids=["core_loop"],
            player_check_hint="拖拽发射后分数增加且有清脆反馈",
        ),
        HighlightAnchor(
            anchor_id="anc_visual",
            title="星空主视觉定调",
            kind="visual_tone",
            description="深炭星空配香槟金星轨",
            related_module_ids=["visual_stage"],
            player_check_hint="画风温暖干净无杂色",
        ),
        HighlightAnchor(
            anchor_id="anc_ending",
            title="结算与重开闭环",
            kind="ending_loop",
            description="结算展示分数并可一键重开",
            related_module_ids=["ending_gallery"],
            player_check_hint="结算页可点击重开回到开局",
        ),
    ]
    bundle = FrozenPlanBundle(
        project_id=project_id,
        spec_version="v1.0.0",
        canonical_sha256=canonical_sha,
        signed_by="人类导演",
        signed_at=utc_now_iso(),
        snapshot_dir=str(snap_dir),
        hard_constraints=HardConstraints(
            mode="refine",
            session_duration="3-5 分钟",
            art_style_lock="沉静深炭星空",
            taboos=["恐怖血腥", "充值抽卡"],
            time_budget_minutes=time_budget_minutes,
        ),
        pitch_10s="三分钟一局的治愈星空弹珠",
        master_plan_markdown="# 星尘弹珠总策划案",
        experience_beats=[
            ExperienceBeat(
                beat_index=1,
                stage_label="开局3秒",
                player_action="点击启动",
                system_feedback="星盘点亮",
                emotion_goal="好奇",
            )
        ],
        modules=modules,
        highlight_anchors=anchors,
        system_requirements=[
            RequirementItem(
                req_id="REQ_SYS_01",
                category="system",
                module_id="core_loop",
                title="弹射与计分",
                description="弹珠碰撞加分，无需存档",
                acceptance_criteria="score >= 10 且无报错",
            ),
            RequirementItem(
                req_id="REQ_SYS_02",
                category="system",
                module_id="visual_stage",
                title="星轨障碍推进",
                description="关卡节奏递进",
                acceptance_criteria="wave >= 1",
            ),
            RequirementItem(
                req_id="REQ_SYS_03",
                category="system",
                module_id="ending_gallery",
                title="结算重开",
                description="支持一键重开",
                acceptance_criteria="restart_reset == 1",
            ),
        ],
        scene_requirements=[],
        art_requirements=[
            RequirementItem(
                req_id="REQ_ART_01",
                category="art",
                module_id="core_loop",
                title="弹珠与发射器 SVG",
                description="矢量透明底图",
                acceptance_criteria="SVG 含有效 viewBox",
                asset_ids=["svg_ball", "svg_launcher"],
            )
        ],
        audio_requirements=[
            RequirementItem(
                req_id="REQ_AUD_01",
                category="audio",
                module_id="core_loop",
                title="碰撞音效 WAV",
                description="清脆短促",
                acceptance_criteria="合法 RIFF/WAVE 头",
                asset_ids=["sfx_hit"],
            )
        ],
        copywriting=CopywritingPack(narration_briefing="欢迎来到星尘弹珠。"),
        restatements=[],
        design_decisions=["优先保证 3 分钟单局爽感"],
    )
    _, l1, _, _ = projects.load_all(project_id)
    l1.stage = "FROZEN"
    l1.skeleton = SkeletonDraft(
        version="v1",
        pitch_10s=bundle.pitch_10s,
        modules=modules,
        highlight_anchors=anchors,
        frozen=True,
    )
    l1.frozen_bundle = bundle
    projects.save_l1(project_id, l1)
    return bundle


def _make_receipt(
    group_id: str,
    wave_index: int,
    *,
    merged: bool = True,
    actual_minutes: float = 1.5,
    circuit_breaker_tripped: bool = False,
    error_summary: str = "",
    spec_defect_suspected: bool = False,
) -> MergeAndVerifyReceipt:
    return MergeAndVerifyReceipt(
        group_id=group_id,
        wave_index=wave_index,
        merged=merged,
        actual_minutes=actual_minutes,
        snapshot_version=1,
        independent_qa=IndependentQAResult(
            passed=merged,
            reviewer_model_id="qa-model",
            reviewer_family="other",
            cross_family_verified=True,
            summary="qa summary",
            spec_defect_suspected=spec_defect_suspected,
        ),
        circuit_breaker_tripped=circuit_breaker_tripped,
        error_summary=error_summary,
        completed_at=utc_now_iso(),
    )


def _bind_snapshot(projects: ProjectService, project_id: str) -> dict[str, object]:
    """Return current slice-inspection snapshot fields (HUM-02).

    Fake-receipt tests never run the real L3 workspace producer, so the L3
    workspace fingerprint may still be empty. Bind a deterministic non-empty
    fingerprint to the current artifact version so inspection calls carry a
    real (version, fingerprint) pair.
    """
    _, _, _, l3 = projects.load_all(project_id)
    if int(l3.artifact_version) < 1:
        # Fake receipts do not run the real L3 producer; bind the first merged
        # candidate artifact version before inspecting a docked slice.
        l3.artifact_version = 1
        l3.workspace_fingerprint = "sha256:test-snapshot-v1"
        projects.save_l3(project_id, l3)
        _, _, _, l3 = projects.load_all(project_id)
    if not l3.workspace_fingerprint:
        l3.workspace_fingerprint = f"sha256:test-snapshot-v{l3.artifact_version}"
        projects.save_l3(project_id, l3)
        _, _, _, l3 = projects.load_all(project_id)
    return {
        "snapshot_version": int(l3.artifact_version),
        "snapshot_fingerprint": l3.workspace_fingerprint,
    }


# ---------------------------------------------------------------------------
# 1. Handshake security check
# ---------------------------------------------------------------------------


def test_handshake_rejects_tampered_sha256_and_accepts_valid(tmp_path: Path) -> None:
    """[CON-05] 冻结快照握手必须以 SHA-256 绑定，被篡改的快照必须 fail-closed 拒绝。"""
    project_id, l2_engine, projects, _, settings = _build_env(tmp_path)

    # Tamper SHA-256 -> must fail closed with L2_HANDSHAKE_FAILED.
    _seed_frozen_l1(projects, settings, project_id, tamper_sha=True)
    with pytest.raises(WorkbenchError) as exc_info:
        l2_engine.handshake_from_l1(project_id)
    assert exc_info.value.envelope.code == "L2_HANDSHAKE_FAILED"
    assert "SHA-256" in exc_info.value.envelope.meaning

    # Also fail closed if snapshot file content is modified after signing.
    _seed_frozen_l1(projects, settings, project_id, tamper_sha=False)
    _, l1, _, _ = projects.load_all(project_id)
    assert l1.frozen_bundle is not None
    snap_file = Path(l1.frozen_bundle.snapshot_dir) / "master_plan.md"
    snap_file.write_text("# 被篡改的内容", encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info2:
        l2_engine.handshake_from_l1(project_id)
    assert exc_info2.value.envelope.code == "L2_HANDSHAKE_FAILED"

    # Valid bundle passes (also verifies BOM removal + CRLF -> LF normalization).
    _seed_frozen_l1(projects, settings, project_id, tamper_sha=False)
    state = l2_engine.handshake_from_l1(project_id)
    assert state.handshake_passed is True
    assert state.status == "AWAITING_ENGINE"
    assert state.spec_version == "v1.0.0"
    assert projects.get_overview(project_id).current_layer == "l2"


def test_handshake_rejects_cross_discipline_asset_id_conflict(tmp_path: Path) -> None:
    project_id, l2_engine, projects, _, settings = _build_env(tmp_path)
    bundle = _seed_frozen_l1(projects, settings, project_id)
    bundle.audio_requirements[0].asset_ids = [
        *bundle.audio_requirements[0].asset_ids,
        "svg_ball",
    ]
    _, l1, _, _ = projects.load_all(project_id)
    assert l1.frozen_bundle is not None
    l1.frozen_bundle = bundle
    projects.save_l1(project_id, l1)
    with pytest.raises(WorkbenchError) as exc_info:
        l2_engine.handshake_from_l1(project_id)
    assert exc_info.value.envelope.code == "L2_HANDSHAKE_FAILED"
    assert "跨工种资产 ID 冲突" in exc_info.value.envelope.meaning
    assert "svg_ball" in exc_info.value.envelope.meaning


# ---------------------------------------------------------------------------
# 2. Kahn validator distinguishes duplicate node IDs vs true dependency cycles
# ---------------------------------------------------------------------------


def test_kahn_distinguishes_duplicate_ids_from_true_cycles() -> None:
    """[REV-04] 任务重派生所用 DAG 必须区分重复节点 id 与真实环，非法图拒绝生成。"""
    dup_nodes = [
        TaskGraphNode(node_id="grp_a", title="A1", kind="foundation", wave_index=0),
        TaskGraphNode(node_id="grp_a", title="A2", kind="pilot_slice", wave_index=1),
    ]
    ok_dup, err_dup = validate_dag_kahn(dup_nodes, [])
    assert ok_dup is False
    assert any("重复节点编号" in e and "非依赖环路" in e for e in err_dup)

    cycle_nodes = [
        TaskGraphNode(node_id="grp_a", title="A", kind="pilot_slice", wave_index=1),
        TaskGraphNode(node_id="grp_b", title="B", kind="feature_slice", wave_index=2),
    ]
    cycle_edges = [
        TaskGraphEdge(source="grp_a", target="grp_b"),
        TaskGraphEdge(source="grp_b", target="grp_a"),
    ]
    ok_cyc, err_cyc = validate_dag_kahn(cycle_nodes, cycle_edges)
    assert ok_cyc is False
    assert any("真实依赖环路" in e for e in err_cyc)
    assert not any("重复节点编号" in e for e in err_cyc)

    valid_edges = [TaskGraphEdge(source="grp_a", target="grp_b")]
    ok_valid, err_valid = validate_dag_kahn(cycle_nodes, valid_edges)
    assert ok_valid is True
    assert err_valid == []


# ---------------------------------------------------------------------------
# 3. CPM time calibration & auto overrun -> Emergency Adjudication Room
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cpm_calibration_and_auto_overrun_adjudication(tmp_path: Path) -> None:
    """[BUD-01][BUD-02][BUD-05] CPM 标定后预计耗时超原预算，开裁决案并给出 A–E 五个真实选项。"""
    # Pure CPM unit verification first.
    n0 = TaskGraphNode(
        node_id="n0",
        title="底座",
        kind="foundation",
        wave_index=0,
        tasks=[
            TaskSpec(
                task_id="t0",
                group_id="n0",
                discipline="foundation",
                title="t0",
                slot="deterministic",
                requirement_summary="s",
                base_minutes=1.0,
            )
        ],
    )
    n1 = TaskGraphNode(
        node_id="n1",
        title="主线",
        kind="pilot_slice",
        wave_index=1,
        tasks=[
            TaskSpec(
                task_id="t1",
                group_id="n1",
                discipline="system",
                title="t1",
                slot="system_code",
                requirement_summary="s",
                base_minutes=4.0,
            )
        ],
    )
    n2 = TaskGraphNode(
        node_id="n2",
        title="支线",
        kind="feature_slice",
        wave_index=1,
        tasks=[
            TaskSpec(
                task_id="t2",
                group_id="n2",
                discipline="art",
                title="t2",
                slot="content_design",
                requirement_summary="s",
                base_minutes=2.0,
            )
        ],
    )
    edges = [TaskGraphEdge(source="n0", target="n1"), TaskGraphEdge(source="n0", target="n2")]
    summary = compute_cpm_schedule(
        [n0, n1, n2],
        edges,
        time_budget_minutes=10.0,
        elapsed_minutes=0.0,
        slot_calibrations={"system_code": (1.5, 0.25), "content_design": (1.0, 0.0)},
    )
    # t1 = 4.0 * 1.5 * 1.25 = 7.5 min; total critical = 1.0 + 7.5 = 8.5 min.
    assert n1.tasks[0].est_minutes == pytest.approx(7.5)
    assert n1.is_critical is True
    assert n2.is_critical is False
    assert n2.slack_minutes == pytest.approx(5.5)
    assert n0.priority_rank < n1.priority_rank < n2.priority_rank
    assert summary.over_budget is False
    assert summary.estimated_total_minutes == pytest.approx(8.5)

    # Full pipeline with heavy calibration & tight budget -> auto-opens time_budget_overrun case.
    project_id, l2_engine, _, _, _ = _build_env(
        tmp_path,
        calibrations={"system_code": (2.0, 0.5), "content_design": (1.5, 0.2)},
        time_budget_minutes=12.0,
    )
    l2_engine.handshake_from_l1(project_id)
    l2_engine.select_engine(project_id, L2GateEngineRequest(engine_id="html5_canvas"))
    state = await l2_engine.generate_plan(project_id)

    assert state.schedule is not None
    assert state.schedule.over_budget is True
    assert state.status == "AWAITING_ADJUDICATION"
    assert len(state.adjudication_cases) == 1
    assert state.adjudication_cases[0].trigger == "time_budget_overrun"
    # BUD-07: a budget question must offer real alternatives: workaround, revise
    # spec, cut scope, explicitly add budget, or pause/stop.
    option_ids = [o.option_id for o in state.adjudication_cases[0].options]
    assert option_ids == [
        "A_workaround",
        "B_revise_spec",
        "C_scope_tradeoff",
        "D_add_budget",
        "E_pause_or_stop",
    ]
    for option in state.adjudication_cases[0].options:
        assert option.description
        assert option.keeps
        assert option.loses
        assert option.projected_total_minutes is not None
    assert state.schedule.calibration_notes


# ---------------------------------------------------------------------------
# 4. Pilot Slice Hard Gate blocks Wave 2+ until pilot merges & passes inspect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pilot_dispatch_expands_a_legacy_audio_scope_per_asset(tmp_path: Path) -> None:
    """[REV-05][TWK-03] 分发的波次任务包按最终任务写域展开旧版 audio 通配范围，并携带来源版本。"""
    project_id, engine, projects, _, _ = _build_env(tmp_path, time_budget_minutes=60.0)
    engine.handshake_from_l1(project_id)
    engine.select_engine(project_id, L2GateEngineRequest(engine_id="html5_canvas"))
    plan = await engine.generate_plan(project_id)
    pilot = next(node for node in plan.nodes if node.kind == "pilot_slice")
    audio = next(task for task in pilot.tasks if task.discipline == "audio")
    audio.asset_ids = ["sfx_1", "sfx_2", "sfx_3"]
    audio.write_scopes = ["assets/audio/pilot.wav"]
    projects.save_l2(project_id, plan)

    package = engine.build_wave_task_package(project_id, pilot.node_id)
    packaged_audio = next(task for task in package.tasks if task.discipline == "audio")
    packed_paths = packaged_audio.write_scopes
    assert packed_paths == [
        "assets/audio/pilot.wav",
        "assets/audio/pilot/02-sfx_2.wav",
        "assets/audio/pilot/03-sfx_3.wav",
    ]
    assert set(packed_paths) <= set(package.write_scopes)


@pytest.mark.asyncio
async def test_pilot_slice_hard_gate_blocks_wave2_until_inspected(tmp_path: Path) -> None:
    """[ST-02][HUM-02][HUM-03] 试点切片未人工检验前锁定下游波次；审批必须绑定当前合流快照。"""
    project_id, l2_engine, projects, _, _ = _build_env(tmp_path, time_budget_minutes=60.0)
    l2_engine.handshake_from_l1(project_id)
    l2_engine.select_engine(project_id, L2GateEngineRequest(engine_id="html5_canvas"))
    plan_state = await l2_engine.generate_plan(project_id)
    assert plan_state.status == "AWAITING_PLAN_APPROVAL"

    # Approve with dock_on_highlight mode.
    state = l2_engine.approve_plan(
        project_id,
        L2GatePlanRequest(approved=True, slice_inspect_mode="dock_on_highlight"),
    )
    assert state.status == "RUNNING"

    # Initially ONLY Wave 0 foundation is ready.
    ready = l2_engine.next_ready_wave_packages(project_id)
    assert [p.group_id for p in ready] == ["grp_foundation"]

    # Complete Wave 0 -> unlocks ONLY pilot slice (Wave 2+ remain locked!).
    state = await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_foundation", 0))
    ready = l2_engine.next_ready_wave_packages(project_id)
    assert [p.group_id for p in ready] == ["grp_pilot_slice"]
    assert all(
        n.status == "pending" for n in state.nodes if n.kind in ("feature_slice", "integration_check", "final_release")
    )

    # Complete pilot slice under dock_on_highlight -> docks in AWAITING_SLICE_INSPECT!
    state = await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_pilot_slice", 1))
    assert state.status == "AWAITING_SLICE_INSPECT"
    assert state.pilot_gate_passed is False
    assert l2_engine.next_ready_wave_packages(project_id) == []

    # Approve pilot slice -> pilot gate passes and Wave 2 feature slices unlock!
    snap = _bind_snapshot(projects, project_id)
    state = await l2_engine.inspect_slice(
        project_id,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            snapshot_version=int(snap["snapshot_version"]),
            snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
        ),
    )
    assert state.status == "RUNNING"
    assert state.pilot_gate_passed is True
    ready_after = l2_engine.next_ready_wave_packages(project_id)
    assert ready_after
    assert all(p.kind == "feature_slice" for p in ready_after)
    # Minimal context packager includes adjacent pilot interface.
    assert any(iface.module_id == "core_loop" for iface in ready_after[0].adjacent_interfaces)

    # Switching to direct_passthrough while docked releases immediately.
    first_feat_id = ready_after[0].group_id
    state = await l2_engine.ingest_l3_receipt(project_id, _make_receipt(first_feat_id, 2))
    if state.status == "AWAITING_SLICE_INSPECT":
        state = await l2_engine.control(
            project_id,
            L2ControlRequest(action="set_inspect_mode", slice_inspect_mode="direct_passthrough"),
        )
        assert state.status == "RUNNING"
        assert state.slice_inspect_mode == "direct_passthrough"


# ---------------------------------------------------------------------------
# 5. Highlight Slice Inspect + 2-Stage Scope Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scope_guard_in_scope_visual_vs_out_of_scope_rewrite(tmp_path: Path) -> None:
    """[TWK-01][TWK-02][TWK-06] 切片内微调建单并保留原始要求；越界微调转裁决且不标脏节点。"""
    project_id, l2_engine, projects, _, _ = _build_env(tmp_path, time_budget_minutes=60.0)
    l2_engine.handshake_from_l1(project_id)
    l2_engine.select_engine(project_id, L2GateEngineRequest(engine_id="html5_canvas"))
    await l2_engine.generate_plan(project_id)
    l2_engine.approve_plan(project_id, L2GatePlanRequest(approved=True, slice_inspect_mode="dock_on_highlight"))
    await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_foundation", 0))
    await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_pilot_slice", 1))

    # Reject slice inspection on non-slice foundation node.
    snap = _bind_snapshot(projects, project_id)
    with pytest.raises(WorkbenchError) as exc_info:
        await l2_engine.inspect_slice(
            project_id,
            "grp_foundation",
            L2SliceInspectRequest(
                action="approve",
                snapshot_version=int(snap["snapshot_version"]),
                snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
            ),
        )
    assert exc_info.value.envelope.code == "INVALID_STATE"

    # In-scope visual tweak -> art only (system untouched), stays local dirty.
    state = await l2_engine.inspect_slice(
        project_id,
        "grp_pilot_slice",
        L2SliceInspectRequest(action="micro_tweak", tweak_request="主角弹珠配色更暖，亮度对比度微调"),
    )
    assert state.status == "RUNNING"
    pilot = next(n for n in state.nodes if n.node_id == "grp_pilot_slice")
    assert pilot.status == "dirty"
    guard = state.slice_inspections[-1].scope_guard
    assert guard is not None
    assert guard.in_scope is True
    assert guard.target_disciplines == ["art"]
    assert "system" not in guard.target_disciplines

    # Out-of-scope gameplay rewrite -> escalates to Emergency Adjudication Room!
    state = await l2_engine.inspect_slice(
        project_id,
        "grp_pilot_slice",
        L2SliceInspectRequest(action="micro_tweak", tweak_request="把整个游戏改成3D并且支持多人联机"),
    )
    assert state.status == "AWAITING_ADJUDICATION"
    assert state.adjudication_cases[-1].trigger == "scope_guard_violation"
    assert l2_engine.next_ready_wave_packages(project_id) == []


# ---------------------------------------------------------------------------
# 6. 3-Option Adjudication Room: Option B (reuse ledger) & Option C (cut non-core)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adjudication_option_b_transitive_reuse_and_option_c_cut(tmp_path: Path) -> None:
    """[REV-04][REV-07][ST-05][BUD-05] 方案 B 只重派生受影响节点并复用其余交付；方案 C 裁剪受影响范围。"""
    project_id, l2_engine, _, l1_engine, _ = _build_env(tmp_path, time_budget_minutes=60.0)
    l2_engine.handshake_from_l1(project_id)
    l2_engine.select_engine(project_id, L2GateEngineRequest(engine_id="html5_canvas"))
    await l2_engine.generate_plan(project_id)
    l2_engine.approve_plan(project_id, L2GatePlanRequest(approved=True, slice_inspect_mode="direct_passthrough"))

    # Merge foundation, pilot, and BOTH feature slices.
    await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_foundation", 0, actual_minutes=1.0))
    await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_pilot_slice", 1, actual_minutes=2.0))
    state = await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_feature_slice_1", 2, actual_minutes=2.0))
    state = await l2_engine.ingest_l3_receipt(project_id, _make_receipt("grp_feature_slice_2", 2, actual_minutes=2.0))

    # Sanity check direct helper compute_transitive_dirty_nodes.
    dirty_check, reused_check = compute_transitive_dirty_nodes(
        {"grp_feature_slice_1"}, state.nodes, state.edges
    )
    assert "grp_feature_slice_1" in dirty_check
    assert "grp_integration" in dirty_check
    assert "grp_final_release" in dirty_check
    assert "grp_foundation" in reused_check
    assert "grp_pilot_slice" in reused_check
    assert "grp_feature_slice_2" in reused_check

    # Open player revision request targeting grp_feature_slice_1 -> pick Option B.
    state = await l2_engine.open_adjudication(
        project_id,
        L2OpenAdjudicationRequest(
            trigger="player_revision_request",
            title="调整星空关卡核心节奏",
            problem_statement="希望星轨障碍增加双拍变速机制",
            target_group_id="grp_feature_slice_1",
        ),
    )
    assert state.status == "AWAITING_ADJUDICATION"
    case_b = state.adjudication_cases[-1]
    assert len(case_b.options) == 3

    state = await l2_engine.decide_adjudication(
        project_id,
        case_b.case_id,
        L2AdjudicationDecideRequest(option_id="B_revise_spec", decision_note="新增双拍变速机制"),
    )
    assert len(l1_engine.received_orders) == 1
    assert state.spec_version == "v1.1.0"
    assert state.status == "RUNNING"
    node_map = {n.node_id: n for n in state.nodes}
    assert node_map["grp_feature_slice_1"].status == "dirty"
    # Untouched merged nodes remain 100% preserved!
    assert node_map["grp_foundation"].status == "merged"
    assert node_map["grp_pilot_slice"].status == "merged"
    assert node_map["grp_feature_slice_2"].status == "merged"
    assert len(state.reuse_ledger) == 1
    ledger = state.reuse_ledger[0]
    assert ledger.spec_version == "v1.1.0"
    assert ledger.saved_minutes > 0
    assert set(ledger.reused_node_ids) == {"grp_foundation", "grp_pilot_slice", "grp_feature_slice_2"}

    # Option C test in a fresh project: cuts non-core feature slice to protect budget.
    proj_c, l2_c, _, l1_c, _ = _build_env(tmp_path / "opt_c", time_budget_minutes=60.0)
    l2_c.handshake_from_l1(proj_c)
    l2_c.select_engine(proj_c, L2GateEngineRequest(engine_id="html5_canvas"))
    await l2_c.generate_plan(proj_c)
    l2_c.approve_plan(proj_c, L2GatePlanRequest(approved=True, slice_inspect_mode="direct_passthrough"))
    await l2_c.ingest_l3_receipt(proj_c, _make_receipt("grp_foundation", 0))
    state_c = await l2_c.ingest_l3_receipt(
        proj_c,
        _make_receipt(
            "grp_pilot_slice",
            1,
            merged=False,
            circuit_breaker_tripped=True,
            error_summary="连续两次命中同一碰撞错误指纹",
        ),
    )
    assert state_c.status == "AWAITING_ADJUDICATION"
    case_c = state_c.adjudication_cases[-1]
    assert case_c.trigger == "l3_circuit_breaker"
    opt_c = next(o for o in case_c.options if o.option_id == "C_scope_tradeoff")
    assert len(opt_c.cut_node_ids) >= 1

    state_c = await l2_c.decide_adjudication(
        proj_c,
        case_c.case_id,
        L2AdjudicationDecideRequest(option_id="C_scope_tradeoff", decision_note="裁减支线保总期"),
    )
    assert state_c.status == "RUNNING"
    cut_nodes = [n for n in state_c.nodes if n.status == "cut"]
    assert len(cut_nodes) >= 1
    assert any(n.node_id in opt_c.cut_node_ids for n in cut_nodes)
    assert len(l1_c.received_orders) == 1
    assert state_c.spec_version == "v1.1.0"
    assert state_c.adjudication_cases[-1].revision_order.status == "applied"
    resumed = next(node for node in state_c.nodes if node.node_id == "grp_pilot_slice")
    assert resumed.slice_contract["spec_version"] == state_c.spec_version


# ---------------------------------------------------------------------------
# 7. Acceptance scenario 0-token self-check (Chapter 7.2C #9)
# ---------------------------------------------------------------------------


async def test_runtime_scenario_requires_threshold_from_frozen_requirement(tmp_path: Path) -> None:
    project_id, engine, projects, _, _ = _build_env(tmp_path)
    bundle = projects.load_all(project_id)[1].frozen_bundle
    requirement = bundle.system_requirements[0]
    criterion = "充能进度达到 2 点"
    bundle.system_requirements[0] = requirement.model_copy(update={"acceptance_criteria": criterion})

    class ScenarioLLM:
        async def invoke_structured(self, **kwargs: Any) -> tuple[Any, None]:
            return kwargs["schema"].model_validate({"scenarios": [
                {
                    "scenario_id": f"energy_{expected}", "title": "充能验收",
                    "target_req_ids": [requirement.req_id], "steps": ["执行充能动作"],
                    "assertions": [criterion], "runtime_steps": [{
                        "op": "assert", "requirement_id": requirement.req_id, "criterion": criterion,
                        "path": "energy", "comparison": "eq", "expected": expected,
                    }],
                } for expected in (2, 4)
            ]}), None

    engine.llm_client = ScenarioLLM()
    grounded, unsupported = await engine._generate_acceptance_scenarios(
        project_id=project_id, execution_mode="real", bundle=bundle,
    )
    assert grounded.runtime_steps[0].expected == 2
    assert not unsupported.runtime_steps
    assert "比较值" in unsupported.self_check_notes[0]


def test_acceptance_scenario_self_check_operators_negations_and_empty_steps() -> None:
    """[REV-06] 验收场景自检识别否定/操作符语义并拒绝空步骤场景。"""
    scenarios = [
        AcceptanceScenario(
            scenario_id="scn_good",
            title="正向+否定剥离+比较符",
            steps=["启动游戏", "发射弹珠撞击目标"],
            assertions=["score >= 10", "反例为分数小于0", "不需要存档功能", "error_count <= 0"],
            forbidden_events=["闪退"],
        ),
        AcceptanceScenario(
            scenario_id="scn_empty_steps",
            title="空步骤应被拦截",
            steps=["   "],
            assertions=["score >= 1"],
        ),
        AcceptanceScenario(
            scenario_id="scn_numeric_conflict",
            title="数值自相矛盾",
            steps=["进入关卡"],
            assertions=["score >= 100", "score < 50"],
        ),
        AcceptanceScenario(
            scenario_id="scn_forbidden_conflict",
            title="正向断言与禁止事件冲突",
            steps=["点击开始"],
            assertions=["触发闪退并结算"],
            forbidden_events=["闪退"],
        ),
    ]
    checked = self_check_acceptance_scenarios(scenarios, ["本游戏不需要存档，禁止闪退"])
    by_id = {s.scenario_id: s for s in checked}

    assert by_id["scn_good"].self_check_passed is True
    assert any("已剥离否定表述" in n for n in by_id["scn_good"].self_check_notes)
    assert any("不需要存档" in e for e in by_id["scn_good"].forbidden_events)

    assert by_id["scn_empty_steps"].self_check_passed is False
    assert any("操作步骤为空" in n for n in by_id["scn_empty_steps"].self_check_notes)

    assert by_id["scn_numeric_conflict"].self_check_passed is False
    assert any("自相矛盾" in n for n in by_id["scn_numeric_conflict"].self_check_notes)

    assert by_id["scn_forbidden_conflict"].self_check_passed is False
    assert any("相互矛盾" in n for n in by_id["scn_forbidden_conflict"].self_check_notes)

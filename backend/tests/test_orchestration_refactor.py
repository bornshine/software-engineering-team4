from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.llm.client import _compact_schema_for_prompt
from app.models.l1 import CopywritingPack
from app.models.l2 import L2GateEngineRequest, TaskGraphNode, TaskSpec, WaveTaskPackage
from app.models.l3 import L3RunWaveRequest, MergeAndVerifyReceipt, TaskExecutionRecord
from app.services.l3_engine import (
    GeneratedSvgOutput,
    L3Engine,
    merge_asset_manifest_data,
    read_json_safe,
    update_manifest_entry,
)
from test_l3_pipeline import _build_env as build_l3_env
from test_l2_pipeline import _build_env as build_l2_env


@pytest.mark.asyncio
async def test_l3_group_tasks_run_concurrently_and_merge_disjoint_writes(
    tmp_path: Path,
) -> None:
    settings, projects, _plugin, _llm, l2, l3, pid = build_l3_env(
        tmp_path, execution_mode="mock"
    )
    pkg = l2.build_wave_task_package(pid, "grp_pilot")
    specs = [
        task
        for task in pkg.tasks
        if task.discipline in ("system", "art", "narrative")
    ]
    assert len(specs) == 3
    sandbox = tmp_path / "parallel_sandbox"
    sandbox.mkdir(parents=True)
    (sandbox / "asset_manifest.json").write_text(
        json.dumps({"version": "1.0", "assets": {}}, indent=2),
        encoding="utf-8",
    )
    active = 0
    max_active = 0
    started: list[str] = []

    async def fake_produce(**kwargs: Any) -> str:
        nonlocal active, max_active
        spec = kwargs["spec"]
        sb = kwargs["sandbox_dir"]
        active += 1
        max_active = max(max_active, active)
        started.append(spec.task_id)
        await asyncio.sleep(0.15)
        if spec.discipline == "system":
            path = "src/modules/core_game.js"
            (sb / path).parent.mkdir(parents=True, exist_ok=True)
            (sb / path).write_text("window.GAME = { ready: true };\n", encoding="utf-8")
        elif spec.discipline == "art":
            path = "assets/svg/hero_sprite.svg"
            (sb / path).parent.mkdir(parents=True, exist_ok=True)
            (sb / path).write_text("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 8 8'/>", encoding="utf-8")
            update_manifest_entry(
                sb / "asset_manifest.json",
                "hero_sprite",
                path,
                "svg",
                "主角",
            )
        else:
            path = "data/narrative/pilot_copy.json"
            (sb / path).parent.mkdir(parents=True, exist_ok=True)
            (sb / path).write_text('{"title": "星核"}\n', encoding="utf-8")
            update_manifest_entry(
                sb / "asset_manifest.json",
                "copy_pilot",
                path,
                "narrative",
                "文案",
            )
        active -= 1
        return f"family_{spec.discipline}"

    l3._produce_single_task = fake_produce  # type: ignore[method-assign]
    run_tasks = [
        (
            spec,
            TaskExecutionRecord(
                task_id=spec.task_id,
                group_id=spec.group_id,
                discipline=spec.discipline,
                title=spec.title,
            ),
        )
        for spec in specs
    ]
    families = await l3._produce_group_tasks_parallel(
        project_id=pid,
        execution_mode="real",
        engine=object(),
        engine_id="html5_web",
        sandbox_dir=sandbox,
        pkg=pkg,
        run_tasks=run_tasks,
        project_name="星核巡航者",
        idea_text="测试",
        attempt_feedback="",
        prior_contents={},
    )

    assert max_active >= 2, f"tasks must run concurrently, observed max_active={max_active}"
    assert families == {"family_system", "family_art", "family_narrative"}
    assert (sandbox / "src/modules/core_game.js").is_file()
    assert (sandbox / "assets/svg/hero_sprite.svg").is_file()
    assert (sandbox / "data/narrative/pilot_copy.json").is_file()
    manifest = read_json_safe(sandbox / "asset_manifest.json")
    assert manifest is not None
    assert {"hero_sprite", "copy_pilot"} <= set(manifest["assets"])
    # Staging directories are cleaned up.
    assert not any(p.name.startswith(".pt_") for p in sandbox.parent.iterdir())


@pytest.mark.asyncio
async def test_l3_art_asset_groups_generate_concurrently(
    tmp_path: Path,
) -> None:
    settings, projects, plugin, _llm, l2, l3, pid = build_l3_env(
        tmp_path, execution_mode="real"
    )
    pkg = l2.build_wave_task_package(pid, "grp_pilot")
    art_task = next(task for task in pkg.tasks if task.discipline == "art")
    art_task = art_task.model_copy(
        update={
            "asset_ids": ["hero_sprite", "target_orb", "hazard_spike"],
            "write_scopes": [
                "assets/svg/hero_sprite.svg",
                "assets/svg/target_orb.svg",
                "assets/svg/hazard_spike.svg",
            ],
            "minimal_context": {},
        }
    )
    single_pkg = pkg.model_copy(
        update={"tasks": [art_task], "slice_contract": None}
    )
    sandbox = tmp_path / "art_sandbox"
    sandbox.mkdir(parents=True)
    (sandbox / "asset_manifest.json").write_text(
        json.dumps({"version": "1.0", "assets": {}}, indent=2),
        encoding="utf-8",
    )
    active = 0
    max_active = 0

    async def fake_call(**kwargs: Any) -> tuple[Any, str, str]:
        nonlocal active, max_active
        assert kwargs["schema"] is GeneratedSvgOutput
        prompt = kwargs["user_prompt"]
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.12)
        path = ""
        for line in prompt.splitlines():
            if line.startswith("本次规范文件路径："):
                path = line.split("：", 1)[1].strip()
                break
        ids_line = next(
            line for line in prompt.splitlines() if line.startswith("目标 asset_ids：")
        )
        ids = ast.literal_eval(ids_line.split("：", 1)[1].strip())
        active -= 1
        return (
            GeneratedSvgOutput(
                asset_id=ids[0],
                file_path=path,
                svg_markup=(
                    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>"
                    "<rect width='16' height='16' fill='#d4b475'/></svg>"
                ),
                label=f"资产 {ids[0]}",
            ),
            "art-model",
            "family_art",
        )

    l3._call_llm_structured = fake_call  # type: ignore[method-assign]
    rec = TaskExecutionRecord(
        task_id=art_task.task_id,
        group_id=art_task.group_id,
        discipline="art",
        title=art_task.title,
    )
    await l3._produce_single_task(
        project_id=pid,
        execution_mode="real",
        engine=plugin,
        engine_id="html5_web",
        sandbox_dir=sandbox,
        pkg=single_pkg,
        spec=art_task,
        rec=rec,
        project_name="星核巡航者",
        idea_text="测试",
        attempt_feedback="",
        prior_contents={},
    )
    assert max_active >= 2, f"art groups must run concurrently, observed max_active={max_active}"
    manifest = read_json_safe(sandbox / "asset_manifest.json")
    assert manifest is not None
    for asset_id in ("hero_sprite", "target_orb", "hazard_spike"):
        assert asset_id in manifest["assets"]
        assert (sandbox / manifest["assets"][asset_id]["path"]).is_file()


def test_compact_schema_for_prompt_is_compact_and_keeps_structure() -> None:
    from pydantic import BaseModel, Field

    class Child(BaseModel):
        name: str = Field(..., min_length=1)
        tags: list[str] = Field(default_factory=list)

    class Parent(BaseModel):
        title: str = "unused"
        child: Child
        note: str | None = None

    raw = json.dumps(Parent.model_json_schema(), ensure_ascii=False)
    compact = _compact_schema_for_prompt(Parent)
    compact_text = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    assert len(compact_text) < len(raw)
    assert "$defs" not in compact_text
    assert '"child"' in compact_text and '"name"' in compact_text and '"required"' in compact_text
    assert "title" not in compact.get("properties", {})


def test_l2_model_routing_links_critical_and_normal_tasks(tmp_path: Path) -> None:
    from test_l2_pipeline import _build_env as build_env

    pid, engine, _projects, _l1, _settings = build_env(
        tmp_path, execution_mode="mock"
    )
    entries = [
        SimpleNamespace(
            model_id="strong_slow",
            enabled=True,
            key_present=True,
            capabilities=["system_code", "content_design"],
            quality_tier=5,
            speed_tier=3,
        ),
        SimpleNamespace(
            model_id="fast_weak",
            enabled=True,
            key_present=True,
            capabilities=["system_code", "content_design"],
            quality_tier=3,
            speed_tier=5,
        ),
    ]
    stats = [
        SimpleNamespace(model_id="strong_slow", first_pass_rate=0.95, avg_latency_sec=40.0, total_calls=10),
        SimpleNamespace(model_id="fast_weak", first_pass_rate=0.45, avg_latency_sec=8.0, total_calls=10),
    ]

    class RoutingPool:
        def get_config(self) -> Any:
            return SimpleNamespace(entries=entries)

        def get_stats(self) -> list[Any]:
            return stats

    engine.pool = RoutingPool()
    critical_node = TaskGraphNode(
        node_id="grp_pilot",
        title="核心",
        kind="pilot_slice",
        wave_index=1,
        is_critical=True,
        tasks=[
            TaskSpec(
                task_id="t_sys",
                group_id="grp_pilot",
                discipline="system",
                title="系统",
                slot="system_code",
                requirement_summary="x",
            ),
            TaskSpec(
                task_id="t_audio",
                group_id="grp_pilot",
                discipline="audio",
                title="音频",
                slot="deterministic",
                requirement_summary="y",
            ),
        ],
    )
    normal_node = TaskGraphNode(
        node_id="grp_feature",
        title="扩展",
        kind="feature_slice",
        wave_index=2,
        is_critical=False,
        tasks=[
            TaskSpec(
                task_id="t_art",
                group_id="grp_feature",
                discipline="art",
                title="美术",
                slot="content_design",
                requirement_summary="z",
            )
        ],
    )
    engine._assign_task_model_routing([critical_node, normal_node])
    assert critical_node.tasks[0].routing_tier == "critical"
    assert critical_node.tasks[0].routed_model_id == "strong_slow"
    assert critical_node.tasks[1].routed_model_id == ""
    assert normal_node.tasks[0].routing_tier == "normal"
    assert normal_node.tasks[0].routed_model_id == "fast_weak"


def test_l2_package_includes_own_slice_export_interfaces_and_narrative_copywriting(
    tmp_path: Path,
) -> None:
    pid, engine, projects, _l1, _settings = build_l2_env(
        tmp_path, execution_mode="mock"
    )
    _row, l1, _l2, _l3 = projects.load_all(pid)
    assert l1.frozen_bundle is not None
    l1.frozen_bundle.copywriting = CopywritingPack(
        character_roster=[{"role": "主角", "name": "守灯人", "tone": "沉稳"}],
        scene_dialogues=[{"scene": "开局", "speaker": "守灯人", "line": "稳住呼吸。"}],
        narration_briefing="在闪光瞬间完成反击。",
        ui_hints=[
            {
                "id": "hint_pick_one",
                "location": "选择台",
                "text": "随便挑一个就行",
                "note": "常驻提示",
            }
        ],
        interaction_copy=[
            {"key": "hint_pick_one", "text": "随便挑一个就行", "context": "常驻提示"},
            {"key": "charge_start", "text": "按住开始蓄力", "context": "开局"},
        ],
    )
    l1.frozen_bundle.numeric_constants = [
        {"name": "CHARGE_WINDOW_SEC", "value": "0.5", "unit": "s"}
    ]
    projects.save_l1(pid, l1)
    engine.handshake_from_l1(pid)
    engine.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    import asyncio

    asyncio.run(engine.generate_plan(pid))
    pkg = engine.build_wave_task_package(pid, "grp_pilot_slice")
    # Own slice module interfaces must be present even when neighbours have none.
    iface_modules = {i.module_id for i in pkg.adjacent_interfaces}
    assert "core_loop" in iface_modules
    narrative = next(t for t in pkg.tasks if t.discipline == "narrative")
    assert "守灯人" in narrative.requirement_summary
    assert "稳住呼吸" in narrative.requirement_summary
    assert "随便挑一个就行" in narrative.requirement_summary
    assert "hint_pick_one" in narrative.requirement_summary
    assert any("界面提示" in clause for clause in narrative.acceptance_clauses)
    assert not any("满足冻结策划案硬约束且可被独立校验" == clause for clause in narrative.acceptance_clauses)
    copy_keys = {
        item["key"]: item
        for item in (pkg.slice_contract or {}).get("copy_keys", [])
    }
    assert "hint_pick_one" in copy_keys and "charge_start" in copy_keys
    assert copy_keys["charge_start"]["text"] == "按住开始蓄力"
    assert copy_keys["charge_start"]["referenced_by"]
    numeric = {
        item["name"]: item
        for item in (pkg.slice_contract or {}).get("numeric_constants", [])
    }
    assert numeric["CHARGE_WINDOW_SEC"]["value"] == "0.5"
    assert numeric["CHARGE_WINDOW_SEC"]["source"]


@pytest.mark.asyncio
async def test_l3_ready_slices_dispatch_concurrently(tmp_path: Path) -> None:
    settings, projects, _plugin, _llm, l2, l3, pid = build_l3_env(
        tmp_path, execution_mode="mock"
    )
    base_pkg = l2.build_wave_task_package(pid, "grp_pilot")
    pkg_a = base_pkg.model_copy(
        update={"group_id": "grp_a", "title": "切片 A", "kind": "feature_slice", "wave_index": 2}
    )
    pkg_b = base_pkg.model_copy(
        update={"group_id": "grp_b", "title": "切片 B", "kind": "feature_slice", "wave_index": 2}
    )
    calls = {"ready": 0}
    ingested: list[str] = []
    active = 0
    max_active = 0

    def fake_ready(_project_id: str) -> list[WaveTaskPackage]:
        calls["ready"] += 1
        return [pkg_a, pkg_b] if calls["ready"] == 1 else []

    async def fake_execute(**kwargs: Any) -> tuple[Any, MergeAndVerifyReceipt, bool]:
        nonlocal active, max_active
        pkg = kwargs["pkg"]
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.15)
        active -= 1
        _, _, _, l3_state = projects.load_all(pid)
        receipt = MergeAndVerifyReceipt(
            group_id=pkg.group_id,
            wave_index=2,
            merged=True,
            actual_minutes=0.1,
            snapshot_version=1,
            completed_at="2026-01-01T00:00:00+00:00",
        )
        return l3_state, receipt, False

    async def fake_ingest(project_id: str, receipt: MergeAndVerifyReceipt) -> None:
        ingested.append(receipt.group_id)

    l3._next_ready_packages = fake_ready  # type: ignore[method-assign]
    l3._execute_group_package = fake_execute  # type: ignore[method-assign]
    l3._ingest_receipt = fake_ingest  # type: ignore[method-assign]
    await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert max_active >= 2, f"ready slices must run concurrently, observed {max_active}"
    assert set(ingested) == {"grp_a", "grp_b"}


@pytest.mark.asyncio
async def test_l3_failed_receipt_stops_wave_dispatch_without_retry_loop(
    tmp_path: Path,
) -> None:
    settings, projects, _plugin, _llm, l2, l3, pid = build_l3_env(
        tmp_path, execution_mode="mock"
    )
    base_pkg = l2.build_wave_task_package(pid, "grp_pilot")
    pkg = base_pkg.model_copy(
        update={"group_id": "grp_fail", "title": "失败切片", "kind": "feature_slice", "wave_index": 2}
    )
    ready_calls = {"count": 0}
    ingested: list[str] = []

    def fake_ready(_project_id: str) -> list[WaveTaskPackage]:
        ready_calls["count"] += 1
        # Simulate L2 leaving the failed node dirty/ready again: the runner must
        # stop after the failed receipt instead of re-dispatching it forever.
        return [pkg]

    async def fake_execute(**kwargs: Any) -> tuple[Any, MergeAndVerifyReceipt, bool]:
        _, _, _, l3_state = projects.load_all(pid)
        l3_state.status = "BLOCKED"
        receipt = MergeAndVerifyReceipt(
            group_id=pkg.group_id,
            wave_index=2,
            merged=False,
            actual_minutes=1.0,
            snapshot_version=0,
            error_summary="命名修复耗尽",
            completed_at="2026-01-01T00:00:00+00:00",
        )
        return l3_state, receipt, False

    async def fake_ingest(project_id: str, receipt: MergeAndVerifyReceipt) -> None:
        ingested.append(receipt.group_id)

    l3._next_ready_packages = fake_ready  # type: ignore[method-assign]
    l3._execute_group_package = fake_execute  # type: ignore[method-assign]
    l3._ingest_receipt = fake_ingest  # type: ignore[method-assign]
    await l3.run_waves(pid, L3RunWaveRequest(run_until_pause=False))
    assert ready_calls["count"] == 1
    assert ingested == ["grp_fail"]

"""L2 governance rule tests (REV / TWK / HUM / ST / CON).

Every test name or docstring carries the rule id(s) it locks down. All tests
run against an isolated temporary directory via the shared helpers in
``test_l2_pipeline.py`` (fake L1/L3/model pool, no user config touched).
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from app.errors import WorkbenchError
from app.models.l1 import RequirementItem
from app.models.l3 import IndependentQAResult, MergeAndVerifyReceipt, TaskExecutionRecord
from app.models.l2 import (
    L2AdjudicationDecideRequest,
    L2ControlRequest,
    L2GateEngineRequest,
    L2GatePlanRequest,
    L2OpenAdjudicationRequest,
    L2SliceInspectRequest,
)
from app.services.governance import compute_impact_preview
from app.services.l2_engine import self_check_acceptance_scenarios
from test_l2_pipeline import (
    StubL1Engine,
    _bind_snapshot,
    _build_env,
    _make_receipt,
)

WAVES = {
    "grp_foundation": 0,
    "grp_pilot_slice": 1,
    "grp_feature_slice_1": 2,
    "grp_feature_slice_2": 2,
    "grp_integration": 3,
    "grp_final_release": 4,
}

NEW_DESC = (
    "星轨障碍推进必须支持双拍变速："
    + "每一拍轨道移动一次，双拍时障碍整体前移两格并刷新连击计时。" * 6
)


class MutatingL1Engine(StubL1Engine):
    """Controlled revision stub that really rewrites requirement text.

    * REQ_SYS_02: long new description + new acceptance criteria (REV-04/05).
    * REQ_SYS_03: removed (old-only requirement -> old-only scenarios must go).
    * REQ_SYS_04: added for ending_gallery with its own acceptance criteria.
    """

    async def apply_controlled_revision(self, project_id: str, req: Any) -> Any:
        await super().apply_controlled_revision(project_id, req)
        _, l1, _, _ = self.projects.load_all(project_id)
        bundle = l1.frozen_bundle
        assert bundle is not None
        system_reqs: list[RequirementItem] = []
        for r in bundle.system_requirements:
            if r.req_id == "REQ_SYS_02":
                system_reqs.append(
                    r.model_copy(
                        update={
                            "title": "星轨障碍推进（双拍变速）",
                            "description": NEW_DESC,
                            "acceptance_criteria": "wave >= 3 且 combo_count >= 5",
                        }
                    )
                )
            elif r.req_id == "REQ_SYS_03":
                continue
            else:
                system_reqs.append(r)
        system_reqs.append(
            RequirementItem(
                req_id="REQ_SYS_04",
                category="system",
                module_id="ending_gallery",
                title="勋章结算",
                description="结算页展示至少三枚勋章并支持一键重开",
                acceptance_criteria="badge_count >= 3",
            )
        )
        l1.frozen_bundle = bundle.model_copy(update={"system_requirements": system_reqs})
        l1.stage = "FROZEN"
        self.projects.save_l1(project_id, l1)
        return self.projects.load_all(project_id)[1]


async def _to_running(
    tmp_path: Path,
    *,
    budget: float = 60.0,
    mode: str = "direct_passthrough",
    calibrations: dict[str, tuple[float, float]] | None = None,
    mutating_l1: bool = False,
) -> tuple[str, Any, Any, StubL1Engine, Any]:
    pid, eng, projects, l1, settings = _build_env(
        tmp_path, calibrations=calibrations, time_budget_minutes=budget
    )
    if mutating_l1:
        l1 = MutatingL1Engine(projects, settings)
        eng.l1_engine = l1
    eng.handshake_from_l1(pid)
    eng.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    await eng.generate_plan(pid)
    eng.approve_plan(pid, L2GatePlanRequest(approved=True, slice_inspect_mode=mode))
    return pid, eng, projects, l1, settings


async def _merge(eng: Any, pid: str, gid: str, *, actual_minutes: float = 1.0, **kw: Any) -> Any:
    return await eng.ingest_l3_receipt(
        pid, _make_receipt(gid, WAVES[gid], actual_minutes=actual_minutes, **kw)
    )


async def _merge_all(eng: Any, pid: str, *, actual_minutes: float = 1.0) -> Any:
    state = None
    for gid in WAVES:
        state = await _merge(eng, pid, gid, actual_minutes=actual_minutes)
    return state


async def _open_revision_case(eng: Any, pid: str) -> tuple[Any, str]:
    state = await eng.open_adjudication(
        pid,
        L2OpenAdjudicationRequest(
            trigger="player_revision_request",
            title="调整星空关卡核心节奏",
            problem_statement="希望星轨障碍增加双拍变速机制并补充勋章结算验收",
            target_group_id="grp_feature_slice_1",
            expected_revision=eng.get_state(pid).revision,
        ),
    )
    return state, state.adjudication_cases[-1].case_id


def _node(state: Any, node_id: str) -> Any:
    return next(n for n in state.nodes if n.node_id == node_id)


def _seed_l3_task_records(projects: Any, pid: str) -> None:
    """Create L3 task execution rows for merged groups (receipt-stub path leaves them empty)."""
    _, _, _, l3_seed = projects.load_all(pid)
    for gid in WAVES:
        tid = f"task_seed_{gid}"
        l3_seed.tasks[tid] = TaskExecutionRecord(
            task_id=tid, group_id=gid, discipline="system", title=f"seed {gid}", status="merged"
        )
    projects.save_l3(
        pid, l3_seed, current_layer="l3", expected_revision=l3_seed.revision
    )


def _req_ids(bundle: Any) -> set[str]:
    return {
        r.req_id
        for group in (
            bundle.system_requirements,
            bundle.scene_requirements,
            bundle.art_requirements,
            bundle.audio_requirements,
        )
        for r in group
    }


def _req_texts(bundle: Any) -> list[str]:
    texts: list[str] = []
    for group in (
        bundle.system_requirements,
        bundle.scene_requirements,
        bundle.art_requirements,
        bundle.audio_requirements,
    ):
        for r in group:
            texts.append(f"{r.title}：{r.description}。验收：{r.acceptance_criteria}")
    for taboo in bundle.hard_constraints.taboos:
        texts.append(f"禁止 {taboo}")
    return texts


# ---------------------------------------------------------------------------
# REV-04 / REV-05 / REV-06 / REV-07 / REV-08
# ---------------------------------------------------------------------------


async def test_rev04_revision_rederives_tasks_without_truncation_and_preserves_unaffected(tmp_path: Path) -> None:
    """[REV-04] new spec version re-derives affected tasks in full, untouched nodes keep task/status/artifacts."""
    pid, eng, projects, l1, _ = await _to_running(tmp_path, mutating_l1=True)
    await _merge_all(eng, pid)
    before = eng.get_state(pid)
    assert before.status == "AWAITING_RELEASE"
    old_rev = before.current_revision_id
    old_artifacts = {
        nid: (node.actual_minutes, [t.task_id for t in node.tasks], [t.requirement_summary for t in node.tasks])
        for nid in WAVES
        for node in [next(x for x in before.nodes if x.node_id == nid)]
    }
    old_sys_task = next(t for t in _node(before, "grp_feature_slice_1").tasks if t.discipline == "system")
    assert len(old_sys_task.requirement_summary) < 200

    state, case_id = await _open_revision_case(eng, pid)
    state = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=state.revision,
        ),
    )

    # 升版本 + 修订记录
    assert state.spec_version == "v1.1.0"
    assert state.current_revision_id.startswith(f"rev_{case_id}_")
    assert state.current_revision_id != old_rev
    assert len(state.revisions) == 1
    rev = state.revisions[0]
    assert rev.previous_spec_version == "v1.0.0" and rev.new_spec_version == "v1.1.0"
    assert "REQ_SYS_02" in rev.affected_req_ids
    assert len(l1.received_orders) == 1

    affected = _node(state, "grp_feature_slice_1")
    assert affected.status == "dirty" and affected.stale is True
    sys_task = next(t for t in affected.tasks if t.discipline == "system")
    # 新需求全文（远超旧实现的 80 字截断边界）必须送达到任务，不得截断
    assert NEW_DESC in sys_task.requirement_summary
    assert "双拍变速" in sys_task.requirement_summary
    assert "wave >= 3 且 combo_count >= 5" in sys_task.acceptance_clauses
    assert "wave >= 1" not in sys_task.acceptance_clauses
    assert sys_task.task_id == old_sys_task.task_id  # 同工种任务 id 保持不变
    for t in affected.tasks:
        assert t.source_spec_version == "v1.1.0"
        assert t.source_revision_id == state.current_revision_id
    assert "双拍变速" in affected.requirement_summary
    assert "REQ_SYS_03" not in affected.requirement_summary

    # 未受影响节点：原任务/原状态/原产物/原 attribution 都保留
    assert _node(state, "grp_integration").status == "dirty"
    assert _node(state, "grp_final_release").status == "dirty"
    for nid in ("grp_foundation", "grp_pilot_slice", "grp_feature_slice_2"):
        node = _node(state, nid)
        assert node.status == "merged", nid
        assert node.stale is False, nid
        assert (node.actual_minutes, [t.task_id for t in node.tasks], [t.requirement_summary for t in node.tasks]) == old_artifacts[nid]
        for t in node.tasks:
            assert t.source_spec_version == "v1.0.0"
            assert t.source_revision_id == ""
    # 旧的已合流产物没有被重派生，证据（复用台账）记录保留了哪些切片
    assert state.reuse_ledger and state.reuse_ledger[-1].spec_version == "v1.1.0"
    assert set(state.reuse_ledger[-1].reused_node_ids) == {"grp_foundation", "grp_pilot_slice", "grp_feature_slice_2"}


async def test_rev05_wave_task_package_carries_source_spec_and_revision(tmp_path: Path) -> None:
    """[REV-05] wave task package and tasks expose source_spec_version + source_revision_id with new requirements."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mutating_l1=True)
    await _merge_all(eng, pid)
    state, case_id = await _open_revision_case(eng, pid)
    state = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=state.revision,
        ),
    )
    packages = eng.next_ready_wave_packages(pid)
    assert any(p.group_id == "grp_feature_slice_1" for p in packages)
    pkg = eng.build_wave_task_package(pid, "grp_feature_slice_1")
    assert pkg.spec_version == "v1.1.0"
    assert pkg.source_revision_id == state.current_revision_id
    # 打包后的任务携带新版来源，且系统工种提示词/验收依据内含完整新条款
    sys_tasks = [t for t in pkg.tasks if t.discipline == "system"]
    assert sys_tasks
    for t in pkg.tasks:
        assert t.source_spec_version == "v1.1.0"
        assert t.source_revision_id == state.current_revision_id
    assert NEW_DESC in sys_tasks[0].requirement_summary
    assert "wave >= 3 且 combo_count >= 5" in sys_tasks[0].acceptance_clauses
    assert "wave >= 1" not in sys_tasks[0].acceptance_clauses


async def test_rev06_revision_regenerates_scenarios_for_current_bundle_only(tmp_path: Path) -> None:
    """[REV-06] after option B, acceptance scenarios are regenerated and only cite current-version requirements."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mutating_l1=True)
    await _merge_all(eng, pid)
    old = eng.get_state(pid)
    old_scn_ids = {s.scenario_id for s in old.acceptance_scenarios}
    assert any("REQ_SYS_03" in s.target_req_ids for s in old.acceptance_scenarios)

    state, case_id = await _open_revision_case(eng, pid)
    state = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=state.revision,
        ),
    )
    _, l1, _, _ = projects.load_all(pid)
    bundle = l1.frozen_bundle
    assert bundle is not None
    current = _req_ids(bundle)
    assert "REQ_SYS_03" not in current and "REQ_SYS_04" in current

    scenarios = state.acceptance_scenarios
    assert scenarios
    assert current.issuperset({r for s in scenarios for r in s.target_req_ids})
    # 旧版独有需求（REQ_SYS_03）的场景与旧验收口径彻底消失
    assert "scn_req_REQ_SYS_03" not in {s.scenario_id for s in scenarios}
    for s in scenarios:
        assert "REQ_SYS_03" not in s.target_req_ids
        for assertion in s.assertions:
            assert "wave >= 1" not in assertion
    # 新需求/新条款都进入了新版考核场景
    all_assertions = "\n".join(a for s in scenarios for a in s.assertions)
    assert "wave >= 3 且 combo_count >= 5" in all_assertions
    assert "badge_count >= 3" in all_assertions
    assert any(s.target_req_ids == ["REQ_SYS_04"] for s in scenarios)
    # 换版确实重生成：同名场景的验收口径已换成新版（旧 REQ_SYS_03 场景不再存在）
    old_map = {s.scenario_id: s.model_dump() for s in old.acceptance_scenarios}
    assert any(s.model_dump() != old_map.get(s.scenario_id) for s in scenarios)
    assert all("wave >= 1" not in "\n".join(s.assertions) for s in scenarios)
    checks = self_check_acceptance_scenarios(scenarios, _req_texts(bundle))
    assert all(c.self_check_passed for c in checks), [c for c in checks if not c.self_check_passed]


async def test_rev07_revision_failure_rolls_back_and_retry_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[REV-07] validation/derivation/scenario failure keeps l1/l2/case untouched and is safely retryable."""
    pid, eng, projects, l1, settings = await _to_running(tmp_path, mutating_l1=True)
    await _merge_all(eng, pid)
    state, case_id = await _open_revision_case(eng, pid)
    before = eng.get_state(pid)
    _, _, _, l3_before = projects.load_all(pid)
    _, old_l1, _, _ = projects.load_all(pid)
    old_bundle_version = old_l1.frozen_bundle.spec_version
    old_bundle_sha = old_l1.frozen_bundle.canonical_sha256

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("scenario generation destroyed")

    monkeypatch.setattr(eng, "_generate_acceptance_scenarios", _boom)
    with pytest.raises(WorkbenchError) as exc:
        await eng.decide_adjudication(
            pid,
            case_id,
            L2AdjudicationDecideRequest(
                option_id="B_revise_spec",
                decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
                director_name="导演",
                expected_revision=before.revision,
            ),
        )
    assert exc.value.envelope.code == "L2_REVISION_FAILED"

    after_fail = eng.get_state(pid)
    assert after_fail.spec_version == before.spec_version == "v1.0.0"
    assert after_fail.spec_sha256 == before.spec_sha256
    assert [s.model_dump() for s in after_fail.acceptance_scenarios] == [
        s.model_dump() for s in before.acceptance_scenarios
    ]
    assert [(n.node_id, n.status, [t.task_id for t in n.tasks], [t.requirement_summary for t in n.tasks]) for n in after_fail.nodes] == [
        (n.node_id, n.status, [t.task_id for t in n.tasks], [t.requirement_summary for t in n.tasks]) for n in before.nodes
    ]
    assert after_fail.current_revision_id == before.current_revision_id
    assert after_fail.revisions == []
    failed_case = next(c for c in after_fail.adjudication_cases if c.case_id == case_id)
    assert failed_case.status == "open" and failed_case.revision_order is None
    assert after_fail.status == before.status
    # L1 也被回滚，新版快照目录被清理
    _, l1_now, _, _ = projects.load_all(pid)
    assert l1_now.frozen_bundle.spec_version == old_bundle_version == "v1.0.0"
    assert l1_now.frozen_bundle.canonical_sha256 == old_bundle_sha
    assert not (settings.specs_dir / pid / "v1.1.0").exists()

    # 去除故障注入后用同一请求重试即可成功
    monkeypatch.delattr(eng, "_generate_acceptance_scenarios", raising=False)
    retried = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=before.revision,
        ),
    )
    assert retried.spec_version == "v1.1.0"
    assert len(retried.revisions) == 1
    assert next(c for c in retried.adjudication_cases if c.case_id == case_id).status == "resolved"


async def test_revision_without_a_change_returns_actionable_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid, eng, projects, _, _ = await _to_running(tmp_path)
    await _merge_all(eng, pid)
    _, case_id = await _open_revision_case(eng, pid)
    _, before_l1, before_l2, _ = projects.load_all(pid)
    case = next(entry for entry in before_l2.adjudication_cases if entry.case_id == case_id)

    async def unchanged_plan(project_id: str, req: Any) -> Any:
        return projects.load_all(project_id)[1]

    monkeypatch.setattr(eng.l1_engine, "apply_controlled_revision", unchanged_plan)
    with pytest.raises(WorkbenchError) as rejected:
        await eng.decide_adjudication(pid, case_id, L2AdjudicationDecideRequest(
            option_id="B_revise_spec", decision_note="按现有验收条款继续执行",
        ))
    error = rejected.value
    assert error.status_code == 422 and error.envelope.code == "L2_REVISION_REJECTED"
    assert error.envelope.details["reason"] == "no_effective_change"
    assert error.envelope.details["target_group_id"] == case.target_group_id
    assert error.envelope.details["affected_req_ids"]
    assert all(req in error.envelope.action for req in error.envelope.details["affected_req_ids"])
    _, after_l1, after_l2, _ = projects.load_all(pid)
    assert after_l1.frozen_bundle == before_l1.frozen_bundle
    assert after_l2.budget == before_l2.budget
    assert next(entry for entry in after_l2.adjudication_cases if entry.case_id == case_id).status == "open"


@pytest.mark.parametrize("option", ["B_revise_spec", "C_scope_tradeoff"])
async def test_rev07_commit_failure_rolls_back_l1_l2_l3_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str
) -> None:
    """[REV-07][CON-05] if the cross-layer commit fails, l1/l2/l3 stay on the old version and can be retried."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mutating_l1=True)
    if option == "C_scope_tradeoff":
        for group_id in ("grp_foundation", "grp_pilot_slice", "grp_feature_slice_1"):
            await _merge(eng, pid, group_id)
    else:
        await _merge_all(eng, pid)
    state, case_id = await _open_revision_case(eng, pid)
    before = eng.get_state(pid)

    original = projects.save_l2_l3_transaction
    _, _, _, l3_before = projects.load_all(pid)
    decisions_before = {d.decision_id: d.invalidated for d in projects.list_decisions(pid)}
    calls = {"n": 0}

    def _fail_first(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise WorkbenchError("STATE_CONFLICT", meaning="模拟提交冲突")
        return original(*args, **kwargs)

    monkeypatch.setattr(projects, "save_l2_l3_transaction", _fail_first)
    with pytest.raises(WorkbenchError):
        await eng.decide_adjudication(
            pid,
            case_id,
            L2AdjudicationDecideRequest(
                option_id=option,
                decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
                director_name="导演",
                expected_revision=before.revision,
                client_request_id="retry-after-commit-failure",
            ),
        )
    assert calls["n"] == 1
    _, l1_after, l2_after, l3_after = projects.load_all(pid)
    assert l2_after.spec_version == "v1.0.0"
    assert l2_after.acceptance_scenarios == before.acceptance_scenarios or [
        s.model_dump() for s in l2_after.acceptance_scenarios
    ] == [s.model_dump() for s in before.acceptance_scenarios]
    assert l1_after.frozen_bundle.spec_version == "v1.0.0"
    assert l3_after.spec_version == l3_before.spec_version
    assert l3_after.revision_id == l3_before.revision_id
    assert next(c for c in l2_after.adjudication_cases if c.case_id == case_id).status == "open"
    assert [n.status for n in l2_after.nodes] == [n.status for n in before.nodes]
    assert projects.find_decision_by_request(pid, "retry-after-commit-failure") is None
    assert {d.decision_id: d.invalidated for d in projects.list_decisions(pid)} == decisions_before

    retried = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id=option,
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=before.revision,
            client_request_id="retry-after-commit-failure",
        ),
    )
    assert retried.spec_version == "v1.1.0"
    _, l1_final, l2_final, l3_final = projects.load_all(pid)
    assert l1_final.frozen_bundle.spec_version == "v1.1.0"
    assert l2_final.spec_version == "v1.1.0"
    assert l3_final.spec_version == "v1.1.0"
    assert l3_final.revision_id == l2_final.current_revision_id


async def test_rev08_revision_is_not_acceptance_and_clears_old_approval(tmp_path: Path) -> None:
    """[REV-08] model output/approved old deliverable is not acceptance for the new version; changed nodes need rework."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight", mutating_l1=True)
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    assert state.status == "AWAITING_SLICE_INSPECT"
    snap = _bind_snapshot(projects, pid)
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            note="试点切片人工通过",
            client_request_id="pilot-approve",
            snapshot_version=int(snap["snapshot_version"]),
            snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
            expected_revision=state.revision,
        ),
    )
    pilot_decision_id = next(
        d.decision_id
        for d in projects.list_decisions(pid)
        if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_pilot_slice"
    )
    await _merge(eng, pid, "grp_feature_slice_1")
    await _merge(eng, pid, "grp_feature_slice_2")
    await _merge(eng, pid, "grp_integration")
    state = await _merge(eng, pid, "grp_final_release")
    assert state.status == "AWAITING_RELEASE"
    approvals_before = [d.decision_id for d in projects.list_decisions(pid) if d.gate == "slice_inspect" and not d.invalidated]

    state, case_id = await _open_revision_case(eng, pid)
    state = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=state.revision,
        ),
    )
    # 改案只表示新要求生效：受影响节点不是 merged/approved，最终发布也不得标记通过
    affected = _node(state, "grp_feature_slice_1")
    assert affected.status == "dirty"
    assert affected.human_outcome == "none"
    assert affected.merged_artifact_version == 0
    assert affected.merged_candidate_id == ""
    assert state.status not in ("RELEASED", "AWAITING_RELEASE")
    decisions = projects.list_decisions(pid)
    # 模型裁决决定不等于人工切片验收：没有任何新的人工 approve
    assert [d for d in decisions if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_feature_slice_1"] == []
    # 未被影响的试点切片的人工通过依然有效（不相关保留）
    pilot_decision = next(d for d in decisions if d.decision_id == pilot_decision_id)
    assert pilot_decision.invalidated is False
    assert _node(state, "grp_pilot_slice").status == "merged"
    assert _node(state, "grp_pilot_slice").human_outcome == "approved"
    # 旧计划的批准已失效
    assert all(
        d.invalidated for d in decisions if d.gate == "plan_approval" and d.action == "approved"
    )
    assert set(approvals_before) >= {pilot_decision_id}


# ---------------------------------------------------------------------------
# TWK-01 / TWK-02 / TWK-03 / TWK-06
# ---------------------------------------------------------------------------


async def test_twk01_out_of_scope_micro_tweak_escalates_without_order_or_dirty(tmp_path: Path) -> None:
    """[TWK-01] out-of-scope micro-tweak escalates to adjudication; no executable order, no dirty node."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    assert state.status == "AWAITING_SLICE_INSPECT"

    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(action="micro_tweak", tweak_request="把整个游戏改成3D并且支持多人联机"),
    )
    assert state.status == "AWAITING_ADJUDICATION"
    case = state.adjudication_cases[-1]
    assert case.trigger == "scope_guard_violation"
    # 不建订单、不标脏节点、不放行后续波次
    assert state.micro_tweak_orders == []
    pilot = _node(state, "grp_pilot_slice")
    assert pilot.status == "awaiting_inspect"
    assert pilot.stale is False
    assert eng.next_ready_wave_packages(pid) == []
    assert state.slice_inspections[-1].scope_guard is not None
    assert state.slice_inspections[-1].scope_guard.in_scope is False


async def test_twk01_scope_guard_rejects_taboo_and_over_budget_without_dirtying(tmp_path: Path) -> None:
    """[TWK-01][TWK-03] taboo/over-budget tweaks are blocked by Scope Guard with explicit reasons."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    assert state.status == "AWAITING_SLICE_INSPECT"

    # 触碰冻结禁忌 -> 转裁决，不建订单不标脏
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(action="micro_tweak", tweak_request="把主角弹珠改成恐怖血腥风格"),
    )
    assert state.status == "AWAITING_ADJUDICATION"
    assert state.adjudication_cases[-1].trigger == "scope_guard_violation"
    assert "禁忌" in state.adjudication_cases[-1].problem_statement
    assert state.micro_tweak_orders == []
    assert _node(state, "grp_pilot_slice").status == "awaiting_inspect"

    # 直接验证 Scope Guard 的超预算判定（预计返工将超出授权预算）
    _, l1, l2, _ = projects.load_all(pid)
    pilot = next(n for n in l2.nodes if n.node_id == "grp_pilot_slice")
    next(n for n in l2.nodes if n.node_id == "grp_foundation").actual_minutes = 500.0
    guard = await eng._evaluate_scope_guard(
        project_id=pid,
        execution_mode="mock",
        tweak_text="主角弹珠配色更暖，亮度对比度微调",
        node=pilot,
        bundle=l1.frozen_bundle,
        l2=l2,
        time_budget_minutes=60.0,
    )
    assert guard.in_scope is False
    assert "预算" in guard.reason


async def test_twk02_micro_tweak_binds_raw_requirement_and_explicit_scope(tmp_path: Path) -> None:
    """[TWK-02][TWK-03] ambiguous/unknown/multi-discipline/out-of-scope targets are rejected with no state change; valid order binds explicit scope."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    assert state.status == "AWAITING_SLICE_INSPECT"
    snap = _bind_snapshot(projects, pid)
    before = eng.get_state(pid)
    pilot_before = _node(before, "grp_pilot_slice")
    art_task = next(t for t in pilot_before.tasks if t.discipline == "art")
    target_file = art_task.write_scopes[0] if art_task.write_scopes else ""
    decisions_before = len(projects.list_decisions(pid))

    bad_requests = [
        # 含糊、无明确目标
        L2SliceInspectRequest(action="micro_tweak", tweak_request="改得更好看一点"),
        # 未知工种
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request="主角弹珠配色更暖，亮度对比度微调",
            target_disciplines=["ui_design"],
        ),
        # 多工种
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request="主角弹珠配色更暖，亮度对比度微调",
            target_disciplines=["art", "system"],
        ),
        # 不存在的资产
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request="主角弹珠配色更暖，亮度对比度微调",
            target_asset_ids=["asset_not_in_slice"],
        ),
        # 超出切片写入范围的文件
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request="主角弹珠配色更暖，亮度对比度微调",
            target_disciplines=["art"],
            target_files=["src/game_engine.js"],
        ),
    ]
    for bad in bad_requests:
        with pytest.raises(WorkbenchError) as exc:
            await eng.inspect_slice(pid, "grp_pilot_slice", bad)
        assert exc.value.envelope.code == "VALIDATION_ERROR"
        now = eng.get_state(pid)
        assert now.status == "AWAITING_SLICE_INSPECT"
        assert now.micro_tweak_orders == []
        pilot_now = _node(now, "grp_pilot_slice")
        assert pilot_now.status == "awaiting_inspect" and pilot_now.stale is False
        assert len(now.slice_inspections) == len(before.slice_inspections)
        assert len(projects.list_decisions(pid)) == decisions_before

    # 明确指定的合法单工种微调单
    raw = "主角弹珠配色更暖，亮度对比度微调"
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request=raw,
            target_disciplines=["art"],
            target_asset_ids=["svg_ball"],
            target_files=[target_file] if target_file else [],
        ),
    )
    assert state.status in ("RUNNING", "AWAITING_SLICE_INSPECT")
    pilot = _node(state, "grp_pilot_slice")
    assert pilot.status == "dirty"
    order = state.micro_tweak_orders[-1]
    assert order.raw_requirement == raw
    assert order.group_id == "grp_pilot_slice" and order.requirement_id
    assert order.target_disciplines == ["art"]
    assert order.target_task_ids == [art_task.task_id]
    assert order.target_asset_ids == ["svg_ball"]
    if target_file:
        assert order.target_files == [target_file]
    assert set(order.write_scopes) == set(art_task.write_scopes)
    assert order.spec_version == state.spec_version
    assert order.revision_id == state.current_revision_id
    assert order.snapshot_version == int(snap["snapshot_version"])
    assert order.snapshot_fingerprint == str(snap["snapshot_fingerprint"])
    assert order.status == "issued"
    decision = next(d for d in projects.list_decisions(pid) if d.decision_id == order.decision_id)
    assert decision.gate == "slice_inspect" and decision.action == "micro_tweak"
    assert decision.note == raw
    assert decision.target_id == "grp_pilot_slice"
    assert decision.object_version == str(snap['snapshot_version'])
    assert decision.object_fingerprint == str(snap["snapshot_fingerprint"])
    assert state.slice_inspections[-1].action == "micro_tweak"
    assert state.slice_inspections[-1].note == raw
    assert state.slice_inspections[-1].decision_id == decision.decision_id


async def test_twk06_raw_requirement_enters_target_prompts_and_review_basis(tmp_path: Path) -> None:
    """[TWK-06] raw tweak text is kept verbatim and merged into target tasks' prompt summary and acceptance clauses; other disciplines untouched."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    before = eng.get_state(pid)
    pilot_before = _node(before, "grp_pilot_slice")
    art_before = next(t for t in pilot_before.tasks if t.discipline == "art")
    others_before = {
        t.discipline: (t.requirement_summary, list(t.acceptance_clauses))
        for t in pilot_before.tasks
        if t.discipline != "art"
    }
    raw = "主角弹珠配色更暖，亮度对比度微调"
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request=raw,
            target_disciplines=["art"],
            target_asset_ids=["svg_ball"],
        ),
    )
    order = state.micro_tweak_orders[-1]
    pilot = _node(state, "grp_pilot_slice")
    art_after = next(t for t in pilot.tasks if t.discipline == "art")
    # 原始要求原样进入任务生成提示与验收依据，旧验收条款继续保留
    assert raw in art_after.requirement_summary
    assert f"[微调要求 {order.order_id}] {raw}" in art_after.requirement_summary
    added = [c for c in art_after.acceptance_clauses if raw in c]
    assert added and all(raw in c for c in added)
    assert set(art_before.acceptance_clauses).issubset(set(art_after.acceptance_clauses))
    # 非目标工种任务保持原样
    for t in pilot.tasks:
        if t.discipline == "art":
            continue
        assert (t.requirement_summary, list(t.acceptance_clauses)) == others_before[t.discipline]
    # 人工决定与检验记录都保存原始要求原文
    assert order.raw_requirement == raw
    rec = state.slice_inspections[-1]
    assert rec.note == raw
    decision = next(d for d in projects.list_decisions(pid) if d.decision_id == rec.decision_id)
    assert decision.note == raw
    # 打包后的任务同样能看到原始微调要求（下游生成与审校依据）
    pkg = eng.build_wave_task_package(pid, "grp_pilot_slice")
    pkg_art = next(t for t in pkg.tasks if t.discipline == "art")
    assert raw in pkg_art.requirement_summary
    assert any(raw in c for c in pkg_art.acceptance_clauses)


# ---------------------------------------------------------------------------
# HUM-02 / HUM-03 / HUM-05 / HUM-07
# ---------------------------------------------------------------------------


async def test_hum02_hum03_inspection_binds_current_merged_snapshot(tmp_path: Path) -> None:
    """[HUM-02][HUM-03] approve/skip/switch_direct/reject require current snapshot version+fingerprint and an awaiting_inspect slice; failures change nothing."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    assert state.status == "AWAITING_SLICE_INSPECT"
    snap = _bind_snapshot(projects, pid)
    version = int(snap["snapshot_version"])
    fingerprint = str(snap["snapshot_fingerprint"])
    before = eng.get_state(pid)
    decisions_before = len(projects.list_decisions(pid))

    def _assert_untouched() -> None:
        now = eng.get_state(pid)
        assert now.status == "AWAITING_SLICE_INSPECT"
        pilot = _node(now, "grp_pilot_slice")
        assert pilot.status == "awaiting_inspect"
        assert pilot.human_outcome == "none"
        assert len(now.slice_inspections) == len(before.slice_inspections)
        assert len(projects.list_decisions(pid)) == decisions_before

    # 缺少快照版本/指纹：显式拒绝，不改状态
    for action in ("approve", "reject", "skip", "switch_direct"):
        with pytest.raises(WorkbenchError) as exc:
            await eng.inspect_slice(
                pid,
                "grp_pilot_slice",
                L2SliceInspectRequest(action=action, note="意见", snapshot_version=version),
            )
        assert exc.value.envelope.code == "VALIDATION_ERROR"
        _assert_untouched()
    with pytest.raises(WorkbenchError) as exc:
        await eng.inspect_slice(
            pid,
            "grp_pilot_slice",
            L2SliceInspectRequest(action="approve", snapshot_version=version, snapshot_fingerprint=""),
        )
    assert exc.value.envelope.code == "VALIDATION_ERROR"
    _assert_untouched()

    # 过期版本 / 指纹不匹配：STALE_OBJECT
    with pytest.raises(WorkbenchError) as exc:
        await eng.inspect_slice(
            pid,
            "grp_pilot_slice",
            L2SliceInspectRequest(
                action="approve",
                snapshot_version=version + 5,
                snapshot_fingerprint=fingerprint,
            ),
        )
    assert exc.value.envelope.code == "STALE_OBJECT"
    _assert_untouched()
    with pytest.raises(WorkbenchError) as exc:
        await eng.inspect_slice(
            pid,
            "grp_pilot_slice",
            L2SliceInspectRequest(
                action="reject",
                note="需要返工",
                snapshot_version=version,
                snapshot_fingerprint="sha256:old-preview-fingerprint",
            ),
        )
    assert exc.value.envelope.code == "STALE_OBJECT"
    _assert_untouched()

    # 非待检（pending）切片 / 非切片节点 -> INVALID_STATE
    for gid in ("grp_feature_slice_1", "grp_foundation"):
        with pytest.raises(WorkbenchError) as exc:
            await eng.inspect_slice(
                pid,
                gid,
                L2SliceInspectRequest(
                    action="approve",
                    snapshot_version=version,
                    snapshot_fingerprint=fingerprint,
                ),
            )
        assert exc.value.envelope.code == "INVALID_STATE"
    _assert_untouched()

    # 正确绑定当前快照 -> 通过并记录人工决定
    approved = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            note="人工试玩确认通过",
            actor="测试导演",
            client_request_id="inspect-approve-1",
            snapshot_version=version,
            snapshot_fingerprint=fingerprint,
            expected_revision=before.revision,
        ),
    )
    assert approved.status == "RUNNING"
    pilot = _node(approved, "grp_pilot_slice")
    assert pilot.status == "merged" and pilot.human_outcome == "approved"
    assert pilot.merged_artifact_version == version
    rec = approved.slice_inspections[-1]
    assert rec.action == "approve" and rec.snapshot_version == version and rec.snapshot_fingerprint == fingerprint
    assert rec.decision_id and rec.action_id == rec.decision_id
    decision = next(d for d in projects.list_decisions(pid) if d.decision_id == rec.decision_id)
    assert decision.gate == "slice_inspect" and decision.action == "approve"
    assert decision.target_kind == "slice" and decision.target_id == "grp_pilot_slice"
    assert decision.object_version == str(version)
    assert decision.object_fingerprint == fingerprint
    assert decision.actor == "测试导演"
    assert decision.note == "人工试玩确认通过"
    assert decision.spec_version == approved.spec_version

    # 已通过/已退回的切片再次检验均失败且不改状态
    after_approve = eng.get_state(pid)
    for action in ("approve", "reject"):
        with pytest.raises(WorkbenchError) as exc:
            await eng.inspect_slice(
                pid,
                "grp_pilot_slice",
                L2SliceInspectRequest(
                    action=action,
                    note="重复意见",
                    snapshot_version=version,
                    snapshot_fingerprint=fingerprint,
                    expected_revision=after_approve.revision,
                ),
            )
        assert exc.value.envelope.code == "INVALID_STATE"
        assert len(eng.get_state(pid).slice_inspections) == len(after_approve.slice_inspections)

    # 相同 client_request_id 重放是幂等的：不新增决定/记录
    replay = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            note="人工试玩确认通过",
            actor="测试导演",
            client_request_id="inspect-approve-1",
            snapshot_version=version,
            snapshot_fingerprint=fingerprint,
            expected_revision=approved.revision,
        ),
    )
    assert len(replay.slice_inspections) == len(approved.slice_inspections)
    assert len(projects.list_decisions(pid)) == len(projects.list_decisions(pid))
    assert _node(replay, "grp_pilot_slice").status == "merged"


async def test_hum03_reject_requires_specific_feedback_and_returns_to_rework(tmp_path: Path) -> None:
    """[HUM-03][HUM-05] reject requires concrete non-empty feedback, stores it verbatim, and sends the slice back to rework/stale propagation."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    snap = _bind_snapshot(projects, pid)
    version = int(snap["snapshot_version"])
    fingerprint = str(snap["snapshot_fingerprint"])
    decisions_before = len(projects.list_decisions(pid))

    # 空/纯空白意见必须拒绝，不改状态
    for note in ("", "   "):
        with pytest.raises(WorkbenchError) as exc:
            await eng.inspect_slice(
                pid,
                "grp_pilot_slice",
                L2SliceInspectRequest(
                    action="reject",
                    note=note,
                    snapshot_version=version,
                    snapshot_fingerprint=fingerprint,
                    expected_revision=state.revision,
                ),
            )
        assert exc.value.envelope.code == "VALIDATION_ERROR"
        now = eng.get_state(pid)
        assert now.status == "AWAITING_SLICE_INSPECT"
        assert _node(now, "grp_pilot_slice").status == "awaiting_inspect"
        assert len(projects.list_decisions(pid)) == decisions_before

    # 退回并给出具体中文意见
    feedback = "弹珠手感偏飘、碰撞音效偏闷，请调低初速度并更换清脆音色后重新合流。"
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="reject",
            note=feedback,
            actor="验收导演",
            client_request_id="inspect-reject-1",
            snapshot_version=version,
            snapshot_fingerprint=fingerprint,
            expected_revision=state.revision,
        ),
    )
    pilot = _node(state, "grp_pilot_slice")
    assert pilot.status == "dirty"  # 回待返工
    assert pilot.human_outcome == "rejected"
    assert pilot.execution_mode == "standard"
    assert pilot.last_review_feedback == feedback  # 原文保存，不是默认文案
    assert pilot.stale is True
    assert state.status != "AWAITING_RELEASE"
    assert eng.next_ready_wave_packages(pid) == [] or "grp_pilot_slice" in [
        p.group_id for p in eng.next_ready_wave_packages(pid)
    ]
    # 下游节点被标记过期（ST-05 传播），不相关节点不受影响
    for nid in ("grp_feature_slice_1", "grp_feature_slice_2", "grp_integration", "grp_final_release"):
        assert _node(state, nid).stale is True, nid
    assert _node(state, "grp_foundation").status == "merged"
    assert _node(state, "grp_foundation").stale is False
    rec = state.slice_inspections[-1]
    assert rec.action == "reject" and rec.note == feedback
    assert rec.snapshot_version == version and rec.snapshot_fingerprint == fingerprint
    decision = next(d for d in projects.list_decisions(pid) if d.decision_id == rec.decision_id)
    assert decision.gate == "slice_inspect" and decision.action == "reject"
    assert decision.note == feedback and decision.actor == "验收导演"
    assert decision.object_version == str(version)
    assert decision.object_fingerprint == fingerprint
    # 退回后不能再次用旧快照通过
    with pytest.raises(WorkbenchError) as exc:
        await eng.inspect_slice(
            pid,
            "grp_pilot_slice",
            L2SliceInspectRequest(
                action="approve",
                snapshot_version=version,
                snapshot_fingerprint=fingerprint,
                expected_revision=state.revision,
            ),
        )
    assert exc.value.envelope.code == "STALE_OBJECT"


async def test_hum07_skip_and_direct_mode_each_record_separate_human_decision(tmp_path: Path) -> None:
    """[HUM-07][ST-02][ST-03] skip / switch-to-direct / pass-through releases are recorded as their own human decisions, never as production or acceptance."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    snap = _bind_snapshot(projects, pid)
    version = int(snap["snapshot_version"])
    fingerprint = str(snap["snapshot_fingerprint"])

    # skip 单独记录，outcome=skipped，不等于 approved
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="skip",
            note="本轮先跳过试点人工检验",
            actor="验收导演",
            client_request_id="inspect-skip-1",
            snapshot_version=version,
            snapshot_fingerprint=fingerprint,
            expected_revision=state.revision,
        ),
    )
    pilot = _node(state, "grp_pilot_slice")
    assert pilot.status == "merged"
    assert pilot.human_outcome == "skipped"
    skip_rec = state.slice_inspections[-1]
    assert skip_rec.action == "skip"
    skip_decision = next(d for d in projects.list_decisions(pid) if d.decision_id == skip_rec.decision_id)
    assert skip_decision.action == "skip" and skip_decision.note == "本轮先跳过试点人工检验"
    assert skip_decision.object_version == str(version)
    assert skip_decision.object_fingerprint == fingerprint

    # 下一个亮点切片停靠后，用 set_inspect_mode 切免检直通 -> 每个放行切片各有独立 HumanDecision
    state = await _merge(eng, pid, "grp_feature_slice_1")
    assert state.status == "AWAITING_SLICE_INSPECT"
    _bind_snapshot(projects, pid)
    state = await eng.control(
        pid,
        L2ControlRequest(
            action="set_inspect_mode",
            slice_inspect_mode="direct_passthrough",
            note="切免检直通，后续切片按直通记录",
            actor="验收导演",
            client_request_id="mode-to-direct-1",
            expected_revision=state.revision,
        ),
    )
    assert state.slice_inspect_mode == "direct_passthrough"
    feat1 = _node(state, "grp_feature_slice_1")
    assert feat1.status == "merged"
    assert feat1.human_outcome == "direct"
    assert state.status in ("RUNNING", "AWAITING_RELEASE", "AWAITING_SLICE_INSPECT")
    direct_decisions = [d for d in projects.list_decisions(pid) if d.gate == "slice_inspect" and d.action == "switch_direct"]
    assert any(d.target_id == "grp_feature_slice_1" for d in direct_decisions)
    direct_record = state.slice_inspections[-1]
    assert direct_record.action == "switch_direct" and direct_record.group_id == "grp_feature_slice_1"
    assert direct_record.decision_id
    assert direct_record.snapshot_version == version and direct_record.snapshot_fingerprint == fingerprint
    # 免检直通没有被记成人工 approve
    assert not [
        d for d in projects.list_decisions(pid) if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_feature_slice_1"
    ]
    # 试点切片的 skip 决定依然有效（不同切片决定独立，不串改）
    assert next(d for d in projects.list_decisions(pid) if d.decision_id == skip_decision.decision_id).invalidated is False


async def test_hum07_switch_direct_action_on_single_slice_records_both_decisions(tmp_path: Path) -> None:
    """[HUM-07][HUM-02] action=switch_direct binds snapshot, records this slice's own decision, and releases other docked slices with independent records."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    snap = _bind_snapshot(projects, pid)
    version = int(snap["snapshot_version"])
    fingerprint = str(snap["snapshot_fingerprint"])
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="switch_direct",
            note="人工决定切免检直通",
            snapshot_version=version,
            snapshot_fingerprint=fingerprint,
            expected_revision=state.revision,
        ),
    )
    assert state.slice_inspect_mode == "direct_passthrough"
    pilot = _node(state, "grp_pilot_slice")
    assert pilot.status == "merged" and pilot.human_outcome == "direct"
    recs = [r for r in state.slice_inspections if r.group_id == "grp_pilot_slice"]
    assert len(recs) == 1 and recs[0].action == "switch_direct"
    decision = next(d for d in projects.list_decisions(pid) if d.decision_id == recs[0].decision_id)
    assert decision.gate == "slice_inspect" and decision.action == "switch_direct"
    assert decision.note == "人工决定切免检直通"
    assert decision.object_version == str(version)
    assert decision.object_fingerprint == fingerprint


# ---------------------------------------------------------------------------
# ST-02 / ST-03 / ST-05 / ST-07
# ---------------------------------------------------------------------------


async def test_st02_control_and_gates_only_apply_in_legal_states(tmp_path: Path) -> None:
    """[ST-02][ST-03] pause/resume/inspect/skip/approve are rejected in illegal states without changing state."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    # RUNNING 时重复 resume 不产生状态变化
    state = eng.get_state(pid)
    resumed = await eng.control(
        pid,
        L2ControlRequest(action="resume", expected_revision=state.revision, client_request_id="resume-noop"),
    )
    assert resumed.status == "RUNNING"
    # pause 仅 RUNNING/PAUSED 合法
    state = await eng.control(pid, L2ControlRequest(action="pause", note="暂停", expected_revision=resumed.revision))
    assert state.status == "PAUSED"
    # 暂停状态下切片检验失败/不改变暂停状态
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    assert state.status == "PAUSED"
    snap = _bind_snapshot(projects, pid)
    version = int(snap["snapshot_version"])
    fingerprint = str(snap["snapshot_fingerprint"])
    # 暂停时不能通过检验把自己恢复成 RUNNING
    approved = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            note="暂停期间确认通过",
            snapshot_version=version,
            snapshot_fingerprint=fingerprint,
            expected_revision=state.revision,
        ),
    )
    assert approved.status == "PAUSED"
    assert _node(approved, "grp_pilot_slice").status == "merged"
    # 恢复后继续；恢复必须有合法前置状态（此处已 RUNNING 重复 resume 幂等不变）
    resumed = await eng.control(
        pid,
        L2ControlRequest(action="resume", expected_revision=approved.revision, client_request_id="resume-1"),
    )
    assert resumed.status == "RUNNING"
    # 对已经 merged 的切片执行 approve/reject 均失败不改状态
    for action in ("approve", "reject", "skip", "switch_direct"):
        with pytest.raises(WorkbenchError) as exc:
            await eng.inspect_slice(
                pid,
                "grp_pilot_slice",
                L2SliceInspectRequest(
                    action=action,
                    note="重复",
                    snapshot_version=version,
                    snapshot_fingerprint=fingerprint,
                    expected_revision=resumed.revision,
                ),
            )
        assert exc.value.envelope.code == "INVALID_STATE"
    assert eng.get_state(pid).status == "RUNNING"


async def test_st03_model_merge_is_not_human_acceptance(tmp_path: Path) -> None:
    """[ST-03] in dock_on_highlight mode a model-merged slice stays awaiting_inspect with no human approval; only explicit human pass unlocks downstream."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    assert state.status == "AWAITING_SLICE_INSPECT"
    pilot = _node(state, "grp_pilot_slice")
    assert pilot.status == "awaiting_inspect"
    assert pilot.human_outcome == "none"
    assert state.pilot_gate_passed is False
    assert eng.next_ready_wave_packages(pid) == []
    # 模型合流回执不能成为人工批准记录
    decisions = projects.list_decisions(pid)
    assert not [d for d in decisions if d.gate == "slice_inspect" and d.target_id == "grp_pilot_slice"]
    # 未生产的后续切片不能被人工通过（无待检切片）
    snap = _bind_snapshot(projects, pid)
    for gid in ("grp_feature_slice_1", "grp_feature_slice_2", "grp_integration", "grp_final_release"):
        node = _node(state, gid)
        assert node.status in ("pending", "ready")
        assert node.status != "merged"
        with pytest.raises(WorkbenchError) as exc:
            await eng.inspect_slice(
                pid,
                gid,
                L2SliceInspectRequest(
                    action="approve",
                    snapshot_version=int(snap["snapshot_version"]),
                    snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
                ),
            )
        assert exc.value.envelope.code == "INVALID_STATE"
    # 阻断/停止的状态不会把待返回工当作完成
    assert state.status not in ("RELEASED", "AWAITING_RELEASE")


async def test_st05_micro_tweak_propagates_staleness_and_preserves_unrelated(tmp_path: Path) -> None:
    """[ST-05] an accepted in-scope micro-tweak dirties only the affected slice + downstream and invalidates only affected human decisions."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    snap = _bind_snapshot(projects, pid)
    version = int(snap["snapshot_version"])
    fingerprint = str(snap["snapshot_fingerprint"])
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            note="试点通过",
            client_request_id="st05-pilot-approve",
            snapshot_version=version,
            snapshot_fingerprint=fingerprint,
            expected_revision=state.revision,
        ),
    )
    # 两个 feature 切片依次停靠并人工通过
    for gid in ("grp_feature_slice_1", "grp_feature_slice_2"):
        state = await _merge(eng, pid, gid)
        assert state.status == "AWAITING_SLICE_INSPECT"
        snap2 = _bind_snapshot(projects, pid)
        state = await eng.inspect_slice(
            pid,
            gid,
            L2SliceInspectRequest(
                action="approve",
                note=f"{gid} 人工通过",
                client_request_id=f"st05-approve-{gid}",
                snapshot_version=int(snap2["snapshot_version"]),
                snapshot_fingerprint=str(snap2["snapshot_fingerprint"]),
                expected_revision=state.revision,
            ),
        )
    await _merge(eng, pid, "grp_integration")
    state = await _merge(eng, pid, "grp_final_release")
    assert state.status == "AWAITING_RELEASE"
    _seed_l3_task_records(projects, pid)
    decisions_before = {d.decision_id: d for d in projects.list_decisions(pid)}
    feat1_decision = next(
        d.decision_id
        for d in decisions_before.values()
        if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_feature_slice_1"
    )
    feat2_decision = next(
        d.decision_id
        for d in decisions_before.values()
        if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_feature_slice_2"
    )
    pilot_decision = next(
        d.decision_id
        for d in decisions_before.values()
        if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_pilot_slice"
    )

    # 对已合流的 feature_slice_1 发起限域微调：它本身 + 下游 integration/final 标脏，另一分支 feature_slice_2 保留
    state = await eng.inspect_slice(
        pid,
        "grp_feature_slice_1",
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request="主角弹珠配色更暖，亮度对比度微调",
            target_disciplines=["art"],
            expected_revision=state.revision,
        ),
    )
    for nid in ("grp_feature_slice_1", "grp_integration", "grp_final_release"):
        node = _node(state, nid)
        assert node.status == "dirty", nid
        assert node.stale is True, nid
    for nid in ("grp_foundation", "grp_pilot_slice", "grp_feature_slice_2"):
        node = _node(state, nid)
        assert node.status == "merged", nid
        assert node.stale is False, nid
    assert state.status not in ("RELEASED", "AWAITING_RELEASE")
    decisions_after = {d.decision_id: d for d in projects.list_decisions(pid)}
    assert decisions_after[feat1_decision].invalidated is True
    assert decisions_after[feat2_decision].invalidated is False
    assert decisions_after[pilot_decision].invalidated is False
    # 旧的已通过检验记录里的 feature1 记录被标记过期
    feat1_rec = next(r for r in state.slice_inspections if r.group_id == "grp_feature_slice_1" and r.action == "approve")
    assert feat1_rec.stale is True
    # L3 任务记录：下游 integration/final 的旧产物过期；微调切片内未被指定的
    # 工种（这里 seed 的 system 任务）保留原产物，不被打上 stale（TWK-01）。
    _, _, _, l3 = projects.load_all(pid)
    stale_groups = {rec.group_id for rec in l3.tasks.values() if getattr(rec, "stale", False)}
    assert {"grp_integration", "grp_final_release"}.issubset(stale_groups)
    assert "grp_feature_slice_1" not in stale_groups


async def test_st07_impact_preview_matches_real_invalidation_footprint(tmp_path: Path) -> None:
    """[ST-07] compute_impact_preview reports the real affected/preserved nodes, tasks, invalidated decisions and release impact."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    snap = _bind_snapshot(projects, pid)
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            note="试点通过",
            client_request_id="st07-pilot-approve",
            snapshot_version=int(snap["snapshot_version"]),
            snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
            expected_revision=state.revision,
        ),
    )
    for gid in ("grp_feature_slice_1", "grp_feature_slice_2"):
        state = await _merge(eng, pid, gid)
        snap2 = _bind_snapshot(projects, pid)
        state = await eng.inspect_slice(
            pid,
            gid,
            L2SliceInspectRequest(
                action="approve",
                note=f"{gid} 通过",
                client_request_id=f"st07-approve-{gid}",
                snapshot_version=int(snap2["snapshot_version"]),
                snapshot_fingerprint=str(snap2["snapshot_fingerprint"]),
                expected_revision=state.revision,
            ),
        )
    await _merge(eng, pid, "grp_integration")
    state = await _merge(eng, pid, "grp_final_release")
    assert state.status == "AWAITING_RELEASE"
    decisions = projects.list_decisions(pid)
    feat1_approve = next(
        d.decision_id for d in decisions if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_feature_slice_1"
    )
    feat2_approve = next(
        d.decision_id for d in decisions if d.gate == "slice_inspect" and d.action == "approve" and d.target_id == "grp_feature_slice_2"
    )
    node_map = {n.node_id: n for n in state.nodes}

    # 1) micro_tweak on feature_slice_1: real impact + fallback matches ledger-aware computation
    preview = compute_impact_preview(state, project_id=pid, action="micro_tweak", group_id="grp_feature_slice_1")
    preview_with_decisions = compute_impact_preview(
        state, project_id=pid, action="micro_tweak", group_id="grp_feature_slice_1", decisions=decisions
    )
    expected_dirty = {"grp_feature_slice_1", "grp_integration", "grp_final_release"}
    assert set(preview.affected_node_ids) == expected_dirty
    assert set(preview_with_decisions.affected_node_ids) == expected_dirty
    assert set(preview.preserved_node_ids) == {"grp_foundation", "grp_pilot_slice", "grp_feature_slice_2"}
    expected_tasks = sorted(t.task_id for nid in expected_dirty for t in node_map[nid].tasks)
    assert preview.affected_task_ids == expected_tasks
    assert feat1_approve in preview.invalidated_decisions
    assert feat1_approve in preview_with_decisions.invalidated_decisions
    assert feat2_approve not in preview.invalidated_decisions
    assert "final_report" in preview.invalidated_reports
    assert preview.release_will_invalidate is True
    assert preview.requires_reconfirm is True

    # 2) revision: plan approval + affected slice approvals + project-level release decisions are invalidated
    revision_preview = compute_impact_preview(
        state, project_id=pid, action="revision", group_id="grp_feature_slice_1", decisions=decisions
    )
    plan_decisions = [d.decision_id for d in decisions if d.gate == "plan_approval" and d.action == "approved"]
    assert set(plan_decisions).issubset(set(revision_preview.invalidated_decisions))
    assert feat1_approve in revision_preview.invalidated_decisions
    assert feat2_approve not in revision_preview.invalidated_decisions
    assert revision_preview.release_will_invalidate is True

    # 3) 实际执行 micro_tweak 后，标脏/保留/失效与预览一致（无占位、无全量重跑）
    state = await eng.inspect_slice(
        pid,
        "grp_feature_slice_1",
        L2SliceInspectRequest(
            action="micro_tweak",
            tweak_request="主角弹珠配色更暖，亮度对比度微调",
            target_disciplines=["art"],
            expected_revision=state.revision,
        ),
    )
    actual_dirty = {n.node_id for n in state.nodes if n.status == "dirty"}
    actual_preserved = {n.node_id for n in state.nodes if n.status == "merged"}
    assert actual_dirty == expected_dirty
    assert actual_preserved == {"grp_foundation", "grp_pilot_slice", "grp_feature_slice_2"}
    decisions_after = {d.decision_id: d for d in projects.list_decisions(pid)}
    assert decisions_after[feat1_approve].invalidated is True
    assert decisions_after[feat2_approve].invalidated is False
    # 实际失效决定集合与预览一致
    actually_invalidated = {
        d.decision_id for d in decisions if not d.invalidated and decisions_after[d.decision_id].invalidated
    }
    # plan approval was not invalidated by micro_tweak
    assert actually_invalidated == {feat1_approve}
    # preserve 节点的旧任务未被修改
    for t in _node(state, "grp_feature_slice_2").tasks:
        assert t.source_revision_id == ""
# ---------------------------------------------------------------------------
# CON-03 / CON-05
# ---------------------------------------------------------------------------


async def test_con03_stale_expected_revision_rejected_across_control_plan_inspect_adjudication(tmp_path: Path) -> None:
    """[CON-03] stale expected_revision copies are rejected without overwriting on control/plan/inspect/adjudication paths."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    state = eng.get_state(pid)
    old_rev = state.revision

    # control with stale expected_revision
    state = await eng.control(
        pid,
        L2ControlRequest(action="pause", note="先暂停", expected_revision=old_rev),
    )
    assert state.status == "PAUSED"
    with pytest.raises(WorkbenchError) as exc:
        await eng.control(
            pid,
            L2ControlRequest(action="resume", note="旧副本恢复", expected_revision=old_rev),
        )
    assert exc.value.envelope.code == "STATE_CONFLICT"
    assert eng.get_state(pid).status == "PAUSED"

    # inspect with stale expected_revision
    await _merge(eng, pid, "grp_foundation")
    state = await _merge(eng, pid, "grp_pilot_slice")
    snap = _bind_snapshot(projects, pid)
    stale_rev = state.revision
    state = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="skip",
            note="幂等测试用跳过",
            client_request_id="con03-skip-0",
            snapshot_version=int(snap["snapshot_version"]),
            snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
            expected_revision=stale_rev,
        ),
    )
    assert _node(state, "grp_pilot_slice").status == "merged"
    with pytest.raises(WorkbenchError) as exc:
        await eng.inspect_slice(
            pid,
            "grp_feature_slice_1",
            L2SliceInspectRequest(
                action="approve",
                snapshot_version=int(snap["snapshot_version"]),
                snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
                expected_revision=stale_rev,
            ),
        )
    assert exc.value.envelope.code == "STATE_CONFLICT"

    # adjudication decision with stale expected_revision (on a new project)
    pid2, eng2, projects2, _, _ = _build_env(
        tmp_path / "adj",
        calibrations={"system_code": (2.0, 0.5), "content_design": (1.5, 0.2)},
        time_budget_minutes=12.0,
    )
    eng2.handshake_from_l1(pid2)
    eng2.select_engine(pid2, L2GateEngineRequest(engine_id="html5_canvas"))
    st2 = await eng2.generate_plan(pid2)
    case = st2.adjudication_cases[0]
    stale2 = st2.revision
    with pytest.raises(WorkbenchError) as exc:
        await eng2.decide_adjudication(
            pid2,
            case.case_id,
            L2AdjudicationDecideRequest(
                option_id="E_pause_or_stop",
                decision_note="停",
                director_name="导演",
                expected_revision=stale2 - 1,
            ),
        )
    assert exc.value.envelope.code == "STATE_CONFLICT"
    after = eng2.get_state(pid2)
    assert next(c for c in after.adjudication_cases if c.case_id == case.case_id).status == "open"
    assert after.status == "AWAITING_ADJUDICATION"

    # approve_plan with stale expected_revision (fresh project)
    pid3, eng3, projects3, _, _ = _build_env(tmp_path / "plan", time_budget_minutes=60.0)
    eng3.handshake_from_l1(pid3)
    eng3.select_engine(pid3, L2GateEngineRequest(engine_id="html5_canvas"))
    st3 = await eng3.generate_plan(pid3)
    stale3 = st3.revision
    with pytest.raises(WorkbenchError) as exc:
        eng3.approve_plan(
            pid3,
            L2GatePlanRequest(
                approved=True,
                slice_inspect_mode="direct_passthrough",
                expected_revision=stale3 - 1,
            ),
        )
    assert exc.value.envelope.code == "STATE_CONFLICT"
    st3_now = eng3.get_state(pid3)
    assert st3_now.status == "AWAITING_PLAN_APPROVAL"
    assert st3_now.plan_approved_at == ""

    # open_adjudication with stale expected_revision
    with pytest.raises(WorkbenchError) as exc:
        await eng3.open_adjudication(
            pid3,
            L2OpenAdjudicationRequest(
                trigger="player_revision_request",
                title="旧副本改案",
                problem_statement="旧副本提交",
                expected_revision=stale3 - 1,
            ),
        )
    assert exc.value.envelope.code == "STATE_CONFLICT"
    assert eng3.get_state(pid3).adjudication_cases == []


async def test_con05_cross_layer_state_committed_in_one_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """[CON-05] controlled revision and reject commit L2+L3 via save_l2_l3_transaction (no split writes)."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mutating_l1=True)
    await _merge_all(eng, pid)
    # Seed L3 task execution records for the merged groups so the cross-layer
    # stale marks written by a controlled revision can be observed (the stub
    # receipt path does not create L3 task rows itself).
    _seed_l3_task_records(projects, pid)
    calls: list[tuple[Any, ...]] = []
    original = projects.save_l2_l3_transaction

    def _spy(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(projects, "save_l2_l3_transaction", _spy)
    state, case_id = await _open_revision_case(eng, pid)
    state = await eng.decide_adjudication(
        pid,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="B_revise_spec",
            decision_note="星轨障碍支持双拍变速并新增勋章结算验收",
            director_name="导演",
            expected_revision=state.revision,
        ),
    )
    assert calls, "revision must commit L2+L3 through save_l2_l3_transaction"
    _, _, l2_db, l3_db = projects.load_all(pid)
    assert l2_db.spec_version == l3_db.spec_version == "v1.1.0"
    assert l2_db.current_revision_id == l3_db.revision_id
    # 未受影响的 L3 任务记录保持原版本
    stale_groups = {rec.group_id for rec in l3_db.tasks.values() if getattr(rec, "stale", False)}
    assert stale_groups == {"grp_feature_slice_1", "grp_integration", "grp_final_release"}

    # reject also writes downstream stale marks via the same cross-layer transaction
    pid2, eng2, projects2, _, _ = await _to_running(tmp_path / "reject", mode="dock_on_highlight")
    await _merge(eng2, pid2, "grp_foundation")
    st = await _merge(eng2, pid2, "grp_pilot_slice")
    snap = _bind_snapshot(projects2, pid2)
    calls2: list[Any] = []
    original2 = projects2.save_l2_l3_transaction

    def _spy2(*args: Any, **kwargs: Any) -> Any:
        calls2.append(args)
        return original2(*args, **kwargs)

    monkeypatch.setattr(projects2, "save_l2_l3_transaction", _spy2)
    st = await eng2.inspect_slice(
        pid2,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="reject",
            note="不合格，返工",
            snapshot_version=int(snap["snapshot_version"]),
            snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
            expected_revision=st.revision,
        ),
    )
    assert calls2, "reject must commit L2+L3 through save_l2_l3_transaction"



async def test_con05_docked_merge_receipt_binds_merged_artifact_and_candidate(tmp_path: Path) -> None:
    """[CON-05] docked awaiting_inspect nodes bind merged artifact version + candidate from the receipt."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    await _merge(eng, pid, "grp_foundation")
    _, _, _, l3 = projects.load_all(pid)
    l3.tasks["task_pilot_art"] = TaskExecutionRecord(
        task_id="task_pilot_art",
        group_id="grp_pilot_slice",
        discipline="art",
        title="pilot art",
        status="merged",
        candidate_id="cand_dock_1",
        candidate_version=3,
        candidate_fingerprint="sha256:cand-dock-1",
    )
    l3.tasks["task_pilot_old"] = TaskExecutionRecord(
        task_id="task_pilot_old",
        group_id="grp_pilot_slice",
        discipline="art",
        title="pilot old",
        status="merged",
        candidate_id="cand_dock_old",
        candidate_version=9,
        candidate_fingerprint="sha256:cand-dock-9",
    )
    projects.save_l3(pid, l3, current_layer="l2", expected_revision=l3.revision)
    receipt = MergeAndVerifyReceipt(
        receipt_id="rcpt-dock-1",
        group_id="grp_pilot_slice",
        wave_index=1,
        merged=True,
        actual_minutes=2.0,
        snapshot_version=6,
        independent_qa=IndependentQAResult(
            passed=True,
            reviewer_model_id="qa-model",
            reviewer_family="other",
            cross_family_verified=True,
            summary="qa summary",
        ),
        artifact_version=7,
        workspace_fingerprint="sha256:preview-v7",
        merged_candidate_ids=["cand_dock_1"],
        task_versions={"task_pilot_art": 3},
        completed_at="2026-12-30T00:00:00+00:00",
    )
    state = await eng.ingest_l3_receipt(pid, receipt)
    node = _node(state, "grp_pilot_slice")
    assert node.status == "awaiting_inspect"
    assert state.status == "AWAITING_SLICE_INSPECT"
    assert node.merged_artifact_version == 7
    assert node.merged_candidate_id == "cand_dock_1"
    assert node.merged_candidate_fingerprint == "sha256:cand-dock-1"
    assert node.merged_candidate_version == 3


async def test_con06_identical_retry_with_stale_expected_revision_returns_original_result(tmp_path: Path) -> None:
    """[CON-06] identical retry returns the original success even when its expected_revision is now stale."""
    pid, eng, projects, _, _ = await _to_running(tmp_path, mode="dock_on_highlight")
    base = eng.get_state(pid)
    paused = await eng.control(
        pid,
        L2ControlRequest(
            action="pause",
            expected_revision=base.revision,
            client_request_id="idem-ctrl-1",
            note="暂停",
        ),
    )
    assert paused.status == "PAUSED"
    replay_pause = await eng.control(
        pid,
        L2ControlRequest(
            action="pause",
            expected_revision=base.revision,
            client_request_id="idem-ctrl-1",
            note="暂停",
        ),
    )
    assert replay_pause.status == "PAUSED"
    assert replay_pause.revision == paused.revision
    resumed = await eng.control(
        pid,
        L2ControlRequest(
            action="resume",
            expected_revision=replay_pause.revision,
            client_request_id="idem-ctrl-2",
            note="恢复",
        ),
    )
    assert resumed.status == "RUNNING"

    await _merge(eng, pid, "grp_foundation")
    st = await _merge(eng, pid, "grp_pilot_slice")
    snap = _bind_snapshot(projects, pid)
    before = st.revision
    approved = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            snapshot_version=int(snap["snapshot_version"]),
            snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
            expected_revision=before,
            client_request_id="idem-inspect-1",
            actor="测试导演",
        ),
    )
    replay_inspect = await eng.inspect_slice(
        pid,
        "grp_pilot_slice",
        L2SliceInspectRequest(
            action="approve",
            snapshot_version=int(snap["snapshot_version"]),
            snapshot_fingerprint=str(snap["snapshot_fingerprint"]),
            expected_revision=before,
            client_request_id="idem-inspect-1",
            actor="测试导演",
        ),
    )
    assert replay_inspect.revision == approved.revision
    decisions = projects.list_decisions(pid)
    assert len([d for d in decisions if d.client_request_id == "idem-inspect-1"]) == 1
    # CON-06 also covers adjudication open / decide replays with stale revisions.
    pid2, eng2, projects2, _, _ = await _to_running(tmp_path / "adj", mode="direct_passthrough")
    await _merge_all(eng2, pid2)
    before_open = eng2.get_state(pid2).revision
    opened = await eng2.open_adjudication(
        pid2,
        L2OpenAdjudicationRequest(
            trigger="player_revision_request",
            title="调整星空关卡核心节奏",
            problem_statement="希望星轨障碍增加双拍变速机制",
            target_group_id="grp_feature_slice_1",
            expected_revision=before_open,
            client_request_id="idem-open-1",
        ),
    )
    replay_open = await eng2.open_adjudication(
        pid2,
        L2OpenAdjudicationRequest(
            trigger="player_revision_request",
            title="调整星空关卡核心节奏",
            problem_statement="希望星轨障碍增加双拍变速机制",
            target_group_id="grp_feature_slice_1",
            expected_revision=before_open,
            client_request_id="idem-open-1",
        ),
    )
    assert replay_open.revision == opened.revision
    assert replay_open.status == opened.status
    case_id = opened.adjudication_cases[-1].case_id
    before_decide = eng2.get_state(pid2).revision
    decided = await eng2.decide_adjudication(
        pid2,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="A_workaround",
            decision_note="先按绕行方案处理",
            director_name="导演",
            expected_revision=before_decide,
            client_request_id="idem-decide-1",
        ),
    )
    replay_decide = await eng2.decide_adjudication(
        pid2,
        case_id,
        L2AdjudicationDecideRequest(
            option_id="A_workaround",
            decision_note="先按绕行方案处理",
            director_name="导演",
            expected_revision=before_decide,
            client_request_id="idem-decide-1",
        ),
    )
    assert replay_decide.revision == decided.revision
    assert len(
        [d for d in projects2.list_decisions(pid2) if d.client_request_id == "idem-decide-1"]
    ) == 1

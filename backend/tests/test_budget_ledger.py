"""Budget ledger rule tests (BUD-01..08) for the L2 side.

All tests use the isolated fake L1/L3/model pool from ``test_l2_pipeline.py``.
Every test name/docstring carries the BUD rule id(s) it locks down.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from app.errors import WorkbenchError
from app.models.l2 import (
    AdjudicationOption,
    L2AdjudicationDecideRequest,
    L2ControlRequest,
    L2GateEngineRequest,
    L2GatePlanRequest,
)
from app.models.l3 import MechanicalCheckItem
from app.services.governance import (
    budget_context,
    ensure_budget_ledger,
    project_budget_blocked,
    sync_budget_ledger,
)
from test_l2_pipeline import _build_env, _make_receipt

WAVES = {
    "grp_foundation": 0,
    "grp_pilot_slice": 1,
    "grp_feature_slice_1": 2,
    "grp_feature_slice_2": 2,
    "grp_integration": 3,
    "grp_final_release": 4,
}
OVER_BUDGET_CALIBRATIONS = {"system_code": (2.0, 0.5), "content_design": (1.5, 0.2)}


def _node(state: Any, node_id: str) -> Any:
    return next(n for n in state.nodes if n.node_id == node_id)


def _option(case: Any, option_id: str) -> Any:
    return next(o for o in case.options if o.option_id == option_id)


async def _running(tmp_path: Path, *, budget: float = 60.0, calibrations: dict[str, tuple[float, float]] | None = None) -> tuple[str, Any, Any]:
    pid, eng, projects, _, _ = _build_env(tmp_path, calibrations=calibrations, time_budget_minutes=budget)
    eng.handshake_from_l1(pid)
    eng.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    await eng.generate_plan(pid)
    eng.approve_plan(pid, L2GatePlanRequest(approved=True, slice_inspect_mode="direct_passthrough"))
    return pid, eng, projects


async def _merge(eng: Any, pid: str, gid: str, *, actual_minutes: float = 1.0, **kw: Any) -> Any:
    return await eng.ingest_l3_receipt(
        pid, _make_receipt(gid, WAVES[gid], actual_minutes=actual_minutes, **kw)
    )


async def test_bud01_single_authoritative_ledger_components(tmp_path: Path) -> None:
    """[BUD-01] one authoritative ledger tracks original budget / cumulative authorizations / actual / remaining / projected; original is never rewritten."""
    pid, eng, projects = await _running(tmp_path, budget=60.0)
    state = eng.get_state(pid)
    ledger = state.budget
    assert ledger.original_budget_minutes == pytest.approx(60.0)
    assert ledger.authorized_minutes is None and ledger.unlimited_authorized is False
    assert ledger.actual_minutes == pytest.approx(0.0)
    assert ledger.remaining_estimated_minutes == pytest.approx(state.schedule.estimated_remaining_minutes)
    assert ledger.estimated_total_minutes == pytest.approx(
        state.budget.actual_minutes + state.budget.remaining_estimated_minutes
    )
    assert state.schedule.estimated_total_minutes == pytest.approx(ledger.estimated_total_minutes)
    assert ledger.last_evaluated_at

    # 实际耗时随回执累计进同一本台账
    state = await _merge(eng, pid, "grp_foundation", actual_minutes=1.25)
    assert state.budget.actual_minutes == pytest.approx(1.25)
    assert state.budget.estimated_total_minutes == pytest.approx(
        state.budget.actual_minutes + state.budget.remaining_estimated_minutes
    )
    # ensure_budget_ledger 不会另起炉灶丢历史
    again = ensure_budget_ledger(state, 60.0)
    assert again.original_budget_minutes == pytest.approx(60.0)
    assert again.events

    # 超预算规划：D 追加授权后，原始预算保持 60，历次授权可累计，预计总耗与授权总额分列
    pid2, eng2, _projects2, _, _ = _build_env(
        tmp_path / "over", calibrations=OVER_BUDGET_CALIBRATIONS, time_budget_minutes=12.0
    )
    eng2.handshake_from_l1(pid2)
    eng2.select_engine(pid2, L2GateEngineRequest(engine_id="html5_canvas"))
    st = await eng2.generate_plan(pid2)
    assert st.status == "AWAITING_ADJUDICATION"
    case = st.adjudication_cases[0]
    projected = case.projected_total_at_open_minutes
    gap = round(projected - 12.0, 2)
    assert gap > 0
    assert st.budget.original_budget_minutes == pytest.approx(12.0)
    assert st.budget.unapproved_overrun_minutes == pytest.approx(gap, abs=0.05)
    st = await eng2.decide_adjudication(
        pid2,
        case.case_id,
        L2AdjudicationDecideRequest(
            option_id="D_add_budget",
            decision_note="追加预算确保排期",
            director_name="导演",
            authorized_extra_minutes=gap,
            expected_revision=st.revision,
        ),
    )
    ledger = st.budget
    assert ledger.original_budget_minutes == pytest.approx(12.0)  # 原预算不被覆盖
    assert ledger.authorized_minutes == pytest.approx(12.0 + gap, abs=0.05)
    assert len(ledger.authorizations) == 1
    assert ledger.authorizations[0].minutes == pytest.approx(gap)
    assert ledger.authorizations[0].authorized_total_minutes == pytest.approx(ledger.authorized_minutes)
    assert ledger.authorizations[0].projected_total_minutes == pytest.approx(projected)
    assert ledger.authorizations[0].option_id == "D_add_budget"
    assert ledger.authorizations[0].case_id == case.case_id
    assert ledger.unapproved_overrun_minutes == pytest.approx(0.0)
    assert not project_budget_blocked(st, 12.0)
    # 持久化后的台账与返回一致（同一权威来源）
    assert eng2.get_state(pid2).budget.authorizations[0].minutes == pytest.approx(gap)


async def test_bud02_overrun_without_pending_work_only_warns(tmp_path: Path) -> None:
    """[BUD-02] projected overrun is visible as a warning and never interrupts; optional authorization is only requested at safe checkpoints when more work is pending."""
    pid, eng, projects = await _running(tmp_path, budget=60.0)
    state = None
    # 前五个波次都在原预算 60 分钟内（合计 50 分钟，预计总耗始终不超过 60）；
    # 最后一次交付后实际达到 70 分钟——此时没有待完成工作，只标记超期警告。
    for gid in list(WAVES)[:-1]:
        state = await _merge(eng, pid, gid, actual_minutes=10.0)
    state = await _merge(eng, pid, list(WAVES)[-1], actual_minutes=20.0)
    assert state is not None
    # 全部合流后实际 70 分钟 > 原始预算 60：只警告，不抛错、不阻断交付、不再开裁决案件
    assert state.status == "AWAITING_RELEASE"
    assert state.adjudication_cases == []
    ledger = state.budget
    assert ledger.actual_minutes == pytest.approx(70.0)
    assert ledger.original_budget_minutes == pytest.approx(60.0)
    assert ledger.estimated_total_minutes == pytest.approx(70.0)
    assert ledger.overrun_visible is True
    assert ledger.unapproved_overrun_minutes == pytest.approx(0.0)
    assert project_budget_blocked(state, 60.0) is False
    ctx = budget_context(state, 60.0)
    assert ctx.overrun_minutes == pytest.approx(10.0)
    assert "预计超支 10.0 分钟" in ctx.note
    assert "未经人类批准" not in ctx.note

    # 有未完成工作时同一本账会标记“需人类授权”（项目该被拦截，而不是静默继续）
    state_copy = state.model_copy(deep=True)
    next(n for n in state_copy.nodes if n.node_id == "grp_final_release").status = "dirty"
    ledger2 = sync_budget_ledger(state_copy, 60.0)
    assert ledger2.unapproved_overrun_minutes > 0
    assert project_budget_blocked(state_copy, 60.0) is True
    assert "未经人类批准的追加授权" in budget_context(state_copy, 60.0).note


async def test_bud03_checkpoints_at_plan_merge_and_failure_save_results_first(tmp_path: Path) -> None:
    """[BUD-03] checkpoints at plan completion / merge or failure close / adjudication end evaluate budget and persist results before stopping."""
    # 规划完成检查点
    pid, eng, _projects, _, _ = _build_env(
        tmp_path / "plan", calibrations=OVER_BUDGET_CALIBRATIONS, time_budget_minutes=12.0
    )
    eng.handshake_from_l1(pid)
    eng.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    st = await eng.generate_plan(pid)
    assert st.status == "AWAITING_ADJUDICATION"
    assert len(st.adjudication_cases) == 1
    case = st.adjudication_cases[0]
    assert case.trigger == "time_budget_overrun"
    assert case.budget.original_budget_minutes == pytest.approx(12.0)
    assert case.budget.projected_total_minutes > 12.0
    assert case.budget.unapproved is True
    kinds = [(e.kind, e.source) for e in st.budget.events]
    assert ("initial", "plan_generated") in kinds
    assert st.budget.last_evaluated_at

    # 失败收尾检查点：成果（失败尝试的真实耗时）先保存，再停在裁决
    pid2, eng2, _ = await _running(tmp_path / "fail", budget=60.0)
    st2 = await _merge(eng2, pid2, "grp_foundation", actual_minutes=1.0)
    st2 = await _merge(
        eng2,
        pid2,
        "grp_pilot_slice",
        actual_minutes=80.0,
        merged=False,
        error_summary="连续两次命中同一碰撞错误指纹",
    )
    assert st2.status == "AWAITING_ADJUDICATION"
    pilot = _node(st2, "grp_pilot_slice")
    assert pilot.actual_minutes == pytest.approx(80.0)  # 失败尝试耗时如实累计并入账
    assert pilot.status == "dirty"
    assert st2.budget.actual_minutes == pytest.approx(81.0)
    assert st2.budget.original_budget_minutes == pytest.approx(60.0)
    assert st2.budget.unapproved_overrun_minutes > 0
    assert any(
        e.kind == "checkpoint" and e.source == "receipt_failed:grp_pilot_slice"
        for e in st2.budget.events
    )
    # 失败收尾的未决案件携带真实预算上下文
    open_cases = [c for c in st2.adjudication_cases if c.status == "open"]
    assert open_cases
    assert open_cases[-1].budget.actual_minutes == pytest.approx(81.0)
    # 持久化（先保存成果再停）
    persisted = eng2.get_state(pid2)
    assert _node(persisted, "grp_pilot_slice").actual_minutes == pytest.approx(80.0)
    assert persisted.status == "AWAITING_ADJUDICATION"
    # 停靠状态（等待人工检验）同样会评估预算并持久化
    pid3, eng3, _projects3, _, _ = _build_env(tmp_path / "dock", time_budget_minutes=60.0)
    eng3.handshake_from_l1(pid3)
    eng3.select_engine(pid3, L2GateEngineRequest(engine_id="html5_canvas"))
    await eng3.generate_plan(pid3)
    eng3.approve_plan(pid3, L2GatePlanRequest(approved=True, slice_inspect_mode="dock_on_highlight"))
    await _merge(eng3, pid3, "grp_foundation", actual_minutes=1.0)
    st3 = await _merge(eng3, pid3, "grp_pilot_slice", actual_minutes=1.0)
    assert st3.status == "AWAITING_SLICE_INSPECT"
    assert any(
        e.kind == "checkpoint" and e.source == "receipt_merged:grp_pilot_slice"
        for e in st3.budget.events
    )
    assert eng3.get_state(pid3).budget.last_evaluated_at


async def test_bud04_no_duplicate_inquiry_after_authorization_and_new_reason_required(tmp_path: Path) -> None:
    """[BUD-04] once approved an authorization is not re-asked; asking again requires a new reason (extra overrun / new work) recorded on the case."""
    pid, eng, _projects, _, _ = _build_env(
        tmp_path, calibrations=OVER_BUDGET_CALIBRATIONS, time_budget_minutes=12.0
    )
    eng.handshake_from_l1(pid)
    eng.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    st = await eng.generate_plan(pid)
    case1 = st.adjudication_cases[0]
    gap = round(case1.projected_total_at_open_minutes - 12.0, 2)
    st = await eng.decide_adjudication(
        pid,
        case1.case_id,
        L2AdjudicationDecideRequest(
            option_id="D_add_budget",
            decision_note="追加预算",
            director_name="导演",
            authorized_extra_minutes=gap,
            expected_revision=st.revision,
        ),
    )
    authorized_total = st.budget.authorized_minutes
    assert authorized_total == pytest.approx(12.0 + gap, abs=0.05)
    # 批准计划（已批准范围内不应再次询问）
    if st.status == "AWAITING_PLAN_APPROVAL":
        st = eng.approve_plan(
            pid, L2GatePlanRequest(approved=True, slice_inspect_mode="direct_passthrough")
        )
    assert st.status == "RUNNING"
    assert len(st.adjudication_cases) == 1
    # 多个检查点（合流）都不重复问已批准账
    st = await _merge(eng, pid, "grp_foundation", actual_minutes=1.0)
    st = await _merge(eng, pid, "grp_pilot_slice", actual_minutes=1.0)
    assert len(st.adjudication_cases) == 1
    assert st.status in ("RUNNING", "AWAITING_SLICE_INSPECT")
    assert not project_budget_blocked(st, 12.0)

    # 新增工作导致超过最近授权额度 -> 需要新理由，再开一案
    st = await _merge(
        eng,
        pid,
        "grp_feature_slice_1",
        actual_minutes=40.0,
        merged=False,
        error_summary="新版渲染管线连续失败",
    )
    assert st.status == "AWAITING_ADJUDICATION"
    assert len(st.adjudication_cases) == 2
    case2 = st.adjudication_cases[-1]
    assert case2.case_id != case1.case_id and case2.status == "open"
    assert case2.parent_case_id == case1.case_id
    assert case2.budget_inquiry_reason
    assert "超过最近" in case2.budget_inquiry_reason or "新" in case2.budget_inquiry_reason
    assert case2.previous_authorization_minutes == pytest.approx(authorized_total, abs=0.05)
    assert case2.new_gap_minutes > 0
    assert case2.budget_updates
    assert case2.budget.actual_minutes == pytest.approx(42.0)
    # 用户再次看到真实选择并授权后，案件解决且不再追加问
    gap2 = case2.new_gap_minutes
    st = await eng.decide_adjudication(
        pid,
        case2.case_id,
        L2AdjudicationDecideRequest(
            option_id="D_add_budget",
            decision_note="再次追加预算",
            director_name="导演",
            authorized_extra_minutes=gap2,
            expected_revision=st.revision,
        ),
    )
    assert st.adjudication_cases[-1].status == "resolved"
    assert len(st.budget.authorizations) == 2
    assert st.budget.authorized_minutes == pytest.approx(authorized_total + gap2, abs=0.05)
    assert st.budget.original_budget_minutes == pytest.approx(12.0)
    assert st.status == "RUNNING"


async def test_budget_authorization_requeues_circuit_breaker_slice(tmp_path: Path) -> None:
    pid, engine, _ = await _running(tmp_path, budget=60.0)
    await _merge(engine, pid, "grp_foundation")
    await _merge(engine, pid, "grp_pilot_slice")
    failed = await _merge(
        engine,
        pid,
        "grp_feature_slice_1",
        merged=False,
        actual_minutes=80.0,
        circuit_breaker_tripped=True,
        error_summary="接口校验失败",
    )
    case = next(case for case in failed.adjudication_cases if case.status == "open")
    assert case.trigger == "l3_circuit_breaker"
    assert _node(failed, case.target_group_id).status == "blocked"
    assert engine.next_ready_wave_packages(pid) == []

    resumed = await engine.decide_adjudication(
        pid,
        case.case_id,
        L2AdjudicationDecideRequest(
            option_id="D_add_budget",
            director_name="导演",
            authorized_extra_minutes=_option(case, "D_add_budget").delta_minutes + 10.0,
        ),
    )
    assert resumed.status == "RUNNING"
    assert resumed.spec_version == failed.spec_version
    assert _node(resumed, "grp_pilot_slice").status == "merged"
    assert _node(resumed, case.target_group_id).status == "dirty"
    assert case.target_group_id in {pkg.group_id for pkg in engine.next_ready_wave_packages(pid)}


async def test_bud05_inquiry_offers_five_real_choices_with_consequences(tmp_path: Path) -> None:
    """[BUD-05] budget inquiry presents real options (add budget / cut scope / change approach / pause-stop) with delta, keeps, loses and reacceptance facts."""
    pid, eng, _projects, _, _ = _build_env(
        tmp_path, calibrations=OVER_BUDGET_CALIBRATIONS, time_budget_minutes=12.0
    )
    eng.handshake_from_l1(pid)
    eng.select_engine(pid, L2GateEngineRequest(engine_id="html5_canvas"))
    st = await eng.generate_plan(pid)
    case = st.adjudication_cases[0]
    assert [o.option_id for o in case.options] == [
        "A_workaround",
        "B_revise_spec",
        "C_scope_tradeoff",
        "D_add_budget",
        "E_pause_or_stop",
    ]
    for opt in case.options:
        assert opt.title.strip()
        assert opt.description.strip()
        assert opt.keeps.strip()
        assert opt.loses.strip()
        assert opt.tradeoff_note.strip()
        assert opt.projected_total_minutes > 0
        assert isinstance(opt.requires_reacceptance, bool)
    a = _option(case, "A_workaround")
    b = _option(case, "B_revise_spec")
    c = _option(case, "C_scope_tradeoff")
    d = _option(case, "D_add_budget")
    e = _option(case, "E_pause_or_stop")
    # 各方案预计总耗/新增投入真实反映差异
    assert b.projected_total_minutes > a.projected_total_minutes
    assert c.cut_node_ids, "C 必须给出真实可裁减的节点"
    assert c.projected_total_minutes <= b.projected_total_minutes
    assert "裁减" in c.description or "砍" in c.description or "缩减" in c.description
    assert b.dirty_node_ids and a.dirty_node_ids
    # 追加额度：明确差额、预计总耗与保住/失去的内容；暂停停止：无新增投入且需重新验收
    assert d.delta_minutes == pytest.approx(case.new_gap_minutes, abs=0.05)
    assert d.projected_total_minutes == pytest.approx(case.projected_total_at_open_minutes, abs=0.05)
    assert "预算" in d.description or "额度" in d.description or "追加" in d.description
    assert e.delta_minutes == pytest.approx(0.0)
    assert e.projected_total_minutes == pytest.approx(case.projected_total_at_open_minutes, abs=0.05)
    assert e.new_authorized_minutes is None
    assert e.requires_reacceptance is True
    assert "暂停" in e.title or "停止" in e.title

    # D 必须显式给出追加额度，不能静默授权
    with pytest.raises(WorkbenchError) as exc:
        await eng.decide_adjudication(
            pid,
            case.case_id,
            L2AdjudicationDecideRequest(
                option_id="D_add_budget",
                decision_note="追加预算",
                director_name="导演",
                expected_revision=st.revision,
            ),
        )
    assert exc.value.envelope.code == "VALIDATION_ERROR"
    still_open = eng.get_state(pid)
    assert next(c for c in still_open.adjudication_cases if c.case_id == case.case_id).status == "open"
    assert still_open.budget.authorizations == []


async def test_technical_adjudication_filters_legacy_revision_options(tmp_path: Path) -> None:
    pid, eng, projects = await _running(tmp_path)
    await _merge(eng, pid, "grp_foundation")
    receipt = _make_receipt("grp_pilot_slice", 1, merged=False, circuit_breaker_tripped=True)
    receipt.mechanical_checks = [MechanicalCheckItem(
        name="svg_structure_check", passed=False, detail="assets/svg/scene.svg: duplicate attribute",
    )]
    _, _, _, l3 = projects.load_all(pid)
    l3.receipts.append(receipt)
    projects.save_l3(pid, l3)

    state = await eng.ingest_l3_receipt(pid, receipt)
    case = state.adjudication_cases[0]
    assert [opt.option_id for opt in case.options] == ["A_workaround", "E_pause_or_stop"]
    case.options.append(AdjudicationOption(
        option_id="B_revise_spec", title="旧版方案 B", description="迁移资产路径",
        delta_minutes=1, tradeoff_note="", dirty_node_ids=[receipt.group_id],
    ))
    projects.save_l2(pid, state)

    assert not _option(eng.get_state(pid).adjudication_cases[0], "A_workaround").workaround_mode
    item = next(i for i in projects.get_overview(pid).attention_items if i.kind == "l2_adjudication")
    assert [opt["option_id"] for opt in item.payload["options"]] == ["A_workaround", "E_pause_or_stop"]
    with pytest.raises(WorkbenchError, match="无效的裁决方案编号"):
        await eng.decide_adjudication(pid, case.case_id, L2AdjudicationDecideRequest(
            option_id="B_revise_spec", decision_note="迁移资产路径",
        ))
    resumed = await eng.decide_adjudication(pid, case.case_id, L2AdjudicationDecideRequest(option_id="A_workaround"))
    assert resumed.spec_version == state.spec_version
    assert _node(resumed, receipt.group_id).status == "dirty"
    assert _node(resumed, receipt.group_id).human_outcome != "workaround"


async def test_bud06_related_cases_merged_into_one_decision(tmp_path: Path) -> None:
    """[BUD-06] when budget pressure surfaces while another case is already open, facts/choices merge into that same case and a single decision resolves it."""
    pid, eng, projects = await _running(tmp_path, budget=60.0)
    st = await _merge(eng, pid, "grp_foundation", actual_minutes=1.0)
    # 执行熔断先开案，同时失败尝试把预算推过授权线：必须并入同一案件
    st = await _merge(
        eng,
        pid,
        "grp_pilot_slice",
        actual_minutes=80.0,
        merged=False,
        circuit_breaker_tripped=True,
        error_summary="连续两次命中同一碰撞错误指纹",
    )
    assert st.status == "AWAITING_ADJUDICATION"
    assert len(st.adjudication_cases) == 1
    case = st.adjudication_cases[0]
    assert case.trigger == "l3_circuit_breaker"
    ids = [o.option_id for o in case.options]
    assert ids.count("D_add_budget") == 1 and ids.count("E_pause_or_stop") == 1
    assert ids == ["A_workaround", "D_add_budget", "E_pause_or_stop"]
    assert len(case.budget_updates) >= 2
    assert case.budget_inquiry_reason
    assert case.new_gap_minutes > 0
    assert case.budget.unapproved is True
    assert case.budget.actual_minutes == pytest.approx(81.0)
    # 一个决定同时解决熔断与预算：追加足额后案件解决且不再自动开第二个
    gap = case.new_gap_minutes
    st = await eng.decide_adjudication(
        pid,
        case.case_id,
        L2AdjudicationDecideRequest(
            option_id="D_add_budget",
            decision_note="熔断返工并追加预算一次拍板",
            director_name="导演",
            authorized_extra_minutes=gap,
            expected_revision=st.revision,
        ),
    )
    assert len(st.adjudication_cases) == 1
    assert st.adjudication_cases[0].status == "resolved"
    assert st.status == "RUNNING"
    assert st.budget.authorized_minutes == pytest.approx(60.0 + gap, abs=0.05)
    assert st.budget.original_budget_minutes == pytest.approx(60.0)


async def test_bud07_actual_minutes_count_failed_attempts_rework_not_waiting(tmp_path: Path) -> None:
    """[BUD-07] actual effort accumulates failed attempts and rework from receipts; paused/waiting time is never counted."""
    pid, eng, projects = await _running(tmp_path, budget=60.0)
    st = await _merge(eng, pid, "grp_foundation", actual_minutes=1.0)
    assert st.budget.actual_minutes == pytest.approx(1.0)
    # 第一次失败尝试（含返工）计入执行耗时
    st = await _merge(
        eng,
        pid,
        "grp_pilot_slice",
        actual_minutes=2.5,
        merged=False,
        error_summary="独立 QA 检出碰撞穿透",
    )
    pilot = _node(st, "grp_pilot_slice")
    assert pilot.status == "dirty"
    assert pilot.actual_minutes == pytest.approx(2.5)
    assert st.budget.actual_minutes == pytest.approx(3.5)
    # 失败后重做成功：再次计入，不是覆盖
    st = await _merge(eng, pid, "grp_pilot_slice", actual_minutes=0.75)
    pilot = _node(st, "grp_pilot_slice")
    assert pilot.status == "merged"
    assert pilot.actual_minutes == pytest.approx(3.25)
    assert st.budget.actual_minutes == pytest.approx(1.0 + 2.5 + 0.75)
    # 暂停等待期间不增加实际耗时
    before_pause = st.budget.actual_minutes
    st = await eng.control(pid, L2ControlRequest(action="pause", note="等待导演确认", expected_revision=st.revision))
    assert st.status == "PAUSED"
    time.sleep(0.05)
    st_after_pause = eng.get_state(pid)
    assert st_after_pause.budget.actual_minutes == pytest.approx(before_pause)
    st = await eng.control(pid, L2ControlRequest(action="resume", expected_revision=st_after_pause.revision))
    assert st.status == "RUNNING"
    assert st.budget.actual_minutes == pytest.approx(before_pause)
    # 合并/失败检查点事件都记录了真实累计，无等待时间项
    assert all(e.actual_minutes >= 0 for e in st.budget.events)
    last_checkpoint = [e for e in st.budget.events if e.kind == "checkpoint"][-1]
    assert last_checkpoint.actual_minutes == pytest.approx(before_pause)
    assert last_checkpoint.source.startswith("receipt_")


async def test_bud08_delivery_state_exposes_budget_authorization_actual_overrun(tmp_path: Path) -> None:
    """[BUD-08] at delivery/lock boundary the ledger and budget context expose original budget, authorization, actual time and overrun."""
    pid, eng, projects = await _running(tmp_path, budget=60.0)
    st = None
    for gid in WAVES:
        st = await _merge(eng, pid, gid, actual_minutes=12.0)
    assert st is not None
    assert st.status == "AWAITING_RELEASE"
    ctx = budget_context(st, 60.0)
    assert ctx.original_budget_minutes == pytest.approx(60.0)
    assert ctx.authorized_minutes is None  # 未追加授权，按原预算计
    assert ctx.unlimited is False
    assert ctx.actual_minutes == pytest.approx(72.0)
    assert ctx.projected_total_minutes == pytest.approx(72.0)
    assert ctx.overrun_minutes == pytest.approx(12.0)
    assert ctx.remaining_estimated_minutes == pytest.approx(0.0)
    for piece in ("原始预算 60.0 分钟", "当前授权 60.0 分钟", "已耗时 72.0 分钟", "预计总耗时 72.0 分钟", "预计超支 12.0 分钟"):
        assert piece in ctx.note or piece in ctx.note.replace("总耗时", "总耗时")
    assert "预计总耗时 72.0 分钟" in ctx.note
    # 持久化台账与上下文一致，交付/封版读取的就是这本账
    persisted = eng.get_state(pid)
    assert persisted.budget.original_budget_minutes == pytest.approx(ctx.original_budget_minutes)
    assert persisted.budget.actual_minutes == pytest.approx(ctx.actual_minutes)
    assert persisted.budget.estimated_total_minutes == pytest.approx(ctx.projected_total_minutes)
    assert persisted.budget.overrun_visible is True

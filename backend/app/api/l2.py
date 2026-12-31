from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, Depends

from app.api import AppContainer, get_container
from app.models.engine import BuildVerifyResult
from app.models.l2 import (
    L2AdjudicationDecideRequest,
    L2ControlRequest,
    L2GateEngineRequest,
    L2GatePlanRequest,
    L2OpenAdjudicationRequest,
    L2SliceInspectRequest,
    L2State,
)

router = APIRouter(prefix="/api/v1/projects/{project_id}/l2", tags=["l2"])


@router.get("/state", response_model=L2State, summary="获取 L2 制作排程、切片与裁决状态")
async def get_l2_state(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L2State:
    return c.l2_engine.get_state(project_id)


@router.post("/handshake", response_model=L2State, summary="接收 L1 冻结策划包并执行交接安检")
async def handshake(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L2State:
    return c.l2_engine.handshake_from_l1(project_id)


@router.post("/gate/engine", response_model=L2State, summary="门禁 1 选定交付引擎载体")
async def gate_engine(
    project_id: str,
    req: L2GateEngineRequest,
    c: AppContainer = Depends(get_container),
) -> L2State:
    return c.l2_engine.select_engine(project_id, req)


@router.post("/plan", response_model=L2State, summary="生成垂直切片任务图、真实时间 CPM 排期与验收场景")
async def generate_plan(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L2State:
    return await c.l2_engine.generate_plan(project_id)


@router.post("/gate/plan", response_model=L2State, summary="门禁 2 批准排期与切片检验模式")
async def gate_plan(
    project_id: str,
    req: L2GatePlanRequest = Body(default_factory=L2GatePlanRequest),
    c: AppContainer = Depends(get_container),
) -> L2State:
    return c.l2_engine.approve_plan(project_id, req)


@router.post("/control", response_model=L2State, summary="暂停 / 恢复 L2 调度或切换切片检验模式")
async def control_l2(
    project_id: str,
    req: L2ControlRequest,
    c: AppContainer = Depends(get_container),
) -> L2State:
    return await c.l2_engine.control(project_id, req)


@router.post(
    "/slices/{group_id}/inspect",
    response_model=L2State,
    summary="大粒度亮点切片人工检验（通过/跳过/切免检/限域微调）",
)
async def inspect_slice(
    project_id: str,
    group_id: str,
    req: L2SliceInspectRequest,
    c: AppContainer = Depends(get_container),
) -> L2State:
    return await c.l2_engine.inspect_slice(project_id, group_id, req)


@router.post("/adjudication/open", response_model=L2State, summary="手动发起 L2 紧急裁决（改策划案或减重）")
async def open_adjudication(
    project_id: str,
    req: L2OpenAdjudicationRequest,
    c: AppContainer = Depends(get_container),
) -> L2State:
    return await c.l2_engine.open_adjudication(project_id, req)


@router.post(
    "/adjudication/{case_id}/decide",
    response_model=L2State,
    summary="拍板 L2 紧急裁决 3 套时间账单方案",
)
async def decide_adjudication(
    project_id: str,
    case_id: str,
    req: L2AdjudicationDecideRequest,
    c: AppContainer = Depends(get_container),
) -> L2State:
    decided = await c.l2_engine.decide_adjudication(project_id, case_id, req)
    if decided.status == "RUNNING":
        # A human adjudication only resolves the decision gate.  Resume the
        # runnable L3 waves in the background so the operator does not have to
        # click "运行就绪波次" again after every decision.
        c.l3_engine.schedule_auto_resume(project_id)
        # Let the background task register its active job before the response
        # is returned, so the UI immediately reflects the running state.
        await asyncio.sleep(0)
    return decided


@router.post("/smoke-verify", response_model=BuildVerifyResult, summary="触发当前工作区构建与冒烟校验")
async def smoke_verify(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> BuildVerifyResult:
    return await asyncio.to_thread(c.l2_engine.smoke_verify, project_id)

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

from fastapi import APIRouter, Body, Depends

from app.api import AppContainer, get_container
from app.models.l1 import (
    L1ApplyRevisionRequest,
    L1AuditRepairRequest,
    L1BoundaryRequest,
    L1DealRequest,
    L1FreezeRequest,
    L1FuseRequest,
    L1LockPillarRequest,
    L1NoteCreateRequest,
    L1ResolveReviewRequest,
    L1State,
    L1TrayUpdateRequest,
    L1UnlockPillarRequest,
)

router = APIRouter(prefix="/api/v1/projects/{project_id}/l1", tags=["l1"])

T = TypeVar("T")


async def _run_l1_job(
    c: AppContainer,
    project_id: str,
    *,
    operation: str,
    actor: str,
    fn: Callable[[], Awaitable[T]],
) -> T:
    """Register active L1 job in LockManager and broadcast live overview so the UI
    honestly displays running green light, active actor, and active operation while LLMs run.
    """
    async with c.locks.exclusive_job(
        project_id=project_id,
        layer="l1",
        operation=operation,
        actor=actor,
    ):
        try:
            ov = c.projects.get_overview(project_id)
            c.event_bus.emit_overview(project_id, ov.model_dump(mode="json"))
        except Exception:
            pass
        try:
            return await fn()
        finally:
            pass
    # unreachable; overview off-broadcast runs right after exclusive_job exits


async def _tracked_l1(
    c: AppContainer,
    project_id: str,
    *,
    operation: str,
    actor: str,
    fn: Callable[[], Awaitable[T]],
) -> T:
    try:
        return await _run_l1_job(c, project_id, operation=operation, actor=actor, fn=fn)
    finally:
        try:
            ov = c.projects.get_overview(project_id)
            c.event_bus.emit_overview(project_id, ov.model_dump(mode="json"))
        except Exception:
            pass


@router.get("/state", response_model=L1State, summary="获取 L1 策划构思完整状态")
async def get_l1_state(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return c.l1_engine.get_state(project_id)


@router.post("/boundary", response_model=L1State, summary="Step 0 定界确认与生成初始白板图")
async def confirm_boundary(
    project_id: str,
    req: L1BoundaryRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 0 · 灵感定界与边界提取",
        actor="灵感定界器",
        fn=lambda: c.l1_engine.confirm_boundary(project_id, req),
    )


@router.post("/notes", response_model=L1State, summary="新增「我想说」定向想法注记")
async def add_note(
    project_id: str,
    req: L1NoteCreateRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return c.l1_engine.add_note(project_id, req)


@router.post("/ideation/deal", response_model=L1State, summary="Step 1 按支柱发牌与可行性初筛")
async def deal_cards(
    project_id: str,
    req: L1DealRequest = Body(default_factory=L1DealRequest),
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 1 · 多 Flash 小模型并发发牌",
        actor="创意发牌小组",
        fn=lambda: c.l1_engine.deal_cards(project_id, req),
    )


@router.post("/ideation/tray", response_model=L1State, summary="Step 1 更新持久选牌托盘")
async def update_tray(
    project_id: str,
    req: L1TrayUpdateRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return c.l1_engine.update_tray(project_id, req)


@router.post("/ideation/fuse", response_model=L1State, summary="Step 1 托盘卡片两两融合兼容检验")
async def fuse_tray(
    project_id: str,
    req: L1FuseRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 1 · 卡片融合兼容检验",
        actor="融合判官",
        fn=lambda: c.l1_engine.fuse_tray(project_id, req),
    )


@router.post("/ideation/lock", response_model=L1State, summary="Step 1 锁定当前支柱并推进下一柱")
async def lock_pillar(
    project_id: str,
    req: L1LockPillarRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return c.l1_engine.lock_pillar(project_id, req)


@router.post("/ideation/unlock", response_model=L1State, summary="Step 1 解锁上游支柱回溯重选")
async def unlock_pillar(
    project_id: str,
    req: L1UnlockPillarRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return c.l1_engine.unlock_pillar(project_id, req)


@router.post("/skeleton/draft", response_model=L1State, summary="Step 2 主策起草唯一骨架 v0 与亮点锚点")
async def draft_skeleton(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 2 · 起草唯一骨架 v0",
        actor="主策划",
        fn=lambda: c.l1_engine.draft_skeleton(project_id),
    )


@router.post("/skeleton/review", response_model=L1State, summary="Step 2 四方圆桌并行盲评与堆 A/B 分拣")
async def review_skeleton(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 2 · 四方圆桌并行盲评",
        actor="四方圆桌评审团",
        fn=lambda: c.l1_engine.run_roundtable_review(project_id),
    )


@router.post("/skeleton/resolve", response_model=L1State, summary="Step 2 批复堆 A / 裁决堆 B 硬冲突")
async def resolve_review(
    project_id: str,
    req: L1ResolveReviewRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return c.l1_engine.resolve_review(project_id, req)


@router.post("/skeleton/merge", response_model=L1State, summary="Step 2 主策合稿冻结骨架 v1 并刷新白板图")
async def merge_skeleton(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 2 · 合稿冻结骨架 v1",
        actor="主策划",
        fn=lambda: c.l1_engine.merge_skeleton(project_id),
    )


@router.post("/detail/fill", response_model=L1State, summary="Step 3 并行展开四类详设、文案与理解复述")
async def fill_details(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await c.l1_engine.fill_details(project_id)


@router.post("/audit/run", response_model=L1State, summary="Step 4 运行写后双轨体检 (4A+4B)")
async def run_audit(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 4 · 运行双轨质量体检 (4A+4B)",
        actor="质量体检官",
        fn=lambda: c.l1_engine.run_audit(project_id),
    )


@router.post("/audit/repair", response_model=L1State, summary="Step 4 定向单节点修补或人工豁免")
async def repair_audit(
    project_id: str,
    req: L1AuditRepairRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 4 · 定向修补与复检",
        actor="质量修补官",
        fn=lambda: c.l1_engine.repair_audit(project_id, req),
    )


@router.post("/freeze", response_model=L1State, summary="Step 5 导演终审签字冻结策划包")
async def freeze_bundle(
    project_id: str,
    req: L1FreezeRequest = Body(default_factory=L1FreezeRequest),
    c: AppContainer = Depends(get_container),
) -> L1State:
    return c.l1_engine.freeze_bundle(project_id, req)


@router.post("/revisions/apply", response_model=L1State, summary="按 L2 受控改案单升版策划包 (v1.x)")
async def apply_revision(
    project_id: str,
    req: L1ApplyRevisionRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await _tracked_l1(
        c,
        project_id,
        operation="Step 5 · 应用受控改案升版 (v1.x)",
        actor="主策划",
        fn=lambda: c.l1_engine.apply_controlled_revision(project_id, req),
    )

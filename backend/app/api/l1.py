from __future__ import annotations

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
    return await c.l1_engine.confirm_boundary(project_id, req)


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
    return await c.l1_engine.deal_cards(project_id, req)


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
    return await c.l1_engine.fuse_tray(project_id, req)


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
    return await c.l1_engine.draft_skeleton(project_id)


@router.post("/skeleton/review", response_model=L1State, summary="Step 2 四方圆桌并行盲评与堆 A/B 分拣")
async def review_skeleton(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await c.l1_engine.run_roundtable_review(project_id)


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
    return await c.l1_engine.merge_skeleton(project_id)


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
    return await c.l1_engine.run_audit(project_id)


@router.post("/audit/repair", response_model=L1State, summary="Step 4 定向单节点修补或人工豁免")
async def repair_audit(
    project_id: str,
    req: L1AuditRepairRequest,
    c: AppContainer = Depends(get_container),
) -> L1State:
    return await c.l1_engine.repair_audit(project_id, req)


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
    return await c.l1_engine.apply_controlled_revision(project_id, req)

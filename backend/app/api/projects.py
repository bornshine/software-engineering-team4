from __future__ import annotations

import asyncio
from typing import AsyncIterator

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import StreamingResponse

from app.api import AppContainer, get_container
from app.events import format_sse_frame
from app.models.common import (
    DeleteProjectResponse,
    EventListResponse,
    ProjectCreateRequest,
    ProjectListResponse,
    ProjectOverview,
    RetryModelAttentionRequest,
    RetryModelAttentionResponse,
    ScreenSnapshotResponse,
)

router = APIRouter(prefix="/api/v1/projects", tags=["projects"])


@router.get("", response_model=ProjectListResponse, summary="列出全部项目")
async def list_projects(c: AppContainer = Depends(get_container)) -> ProjectListResponse:
    return c.projects.list_projects()


@router.post("", response_model=ProjectOverview, status_code=201, summary="创建新游戏项目")
async def create_project(
    req: ProjectCreateRequest,
    c: AppContainer = Depends(get_container),
) -> ProjectOverview:
    return c.projects.create_project(req)


@router.get("/{project_id}", response_model=ProjectOverview, summary="获取项目总览与待处理项")
async def get_project(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> ProjectOverview:
    return c.projects.get_overview(project_id)


@router.delete("/{project_id}", response_model=DeleteProjectResponse, summary="删除项目及运行态数据")
async def delete_project(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> DeleteProjectResponse:
    return c.projects.delete_project(project_id)


@router.get("/{project_id}/events", response_model=EventListResponse, summary="查询项目持久化协作事件日志")
async def list_project_events(
    project_id: str,
    limit: int = Query(default=120, ge=1, le=500),
    c: AppContainer = Depends(get_container),
) -> EventListResponse:
    return c.projects.list_events(project_id, limit=limit)


@router.get("/{project_id}/stream", summary="单项目唯一 SSE 实时流")
async def stream_project_events(
    project_id: str,
    request: Request,
    c: AppContainer = Depends(get_container),
) -> StreamingResponse:
    # Fail fast with unified 404 ErrorEnvelope if project does not exist.
    initial_overview = c.projects.get_overview(project_id)
    queue = c.event_bus.subscribe(project_id)

    async def event_generator() -> AsyncIterator[str]:
        try:
            yield format_sse_frame("overview", initial_overview.model_dump(mode="json"))
            while True:
                if await request.is_disconnected():
                    break
                try:
                    frame_name, payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield format_sse_frame(frame_name, payload)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": keepalive\n\n"
        except asyncio.CancelledError:
            raise
        finally:
            c.event_bus.unsubscribe(project_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{project_id}/screen", response_model=ScreenSnapshotResponse, summary="获取实时执行大屏只读快照")
async def get_project_screen(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> ScreenSnapshotResponse:
    return c.projects.build_screen_snapshot(project_id)


@router.post(
    "/{project_id}/attention/{item_id}/retry-model",
    response_model=RetryModelAttentionResponse,
    summary="弹窗一键探活切模并重试失败操作",
)
async def retry_model_attention(
    project_id: str,
    item_id: str,
    req: RetryModelAttentionRequest = Body(default_factory=RetryModelAttentionRequest),
    c: AppContainer = Depends(get_container),
) -> RetryModelAttentionResponse:
    overview = c.projects.get_overview(project_id)
    matched = next(
        (item for item in overview.attention_items if item.item_id == item_id),
        None,
    )
    slot = (req.slot or "").strip()
    if not slot and matched is not None:
        slot = str(matched.payload.get("slot") or "").strip()
    if not slot:
        # Infer from item_id pattern model_failure:<slot>:<hash> if present.
        parts = item_id.split(":")
        if len(parts) >= 2 and parts[0] == "model_failure":
            slot = parts[1]
    if not slot:
        slot = "architect"

    probe_ok, new_model_id, message = await c.llm_client.probe_and_switch_slot(
        slot,
        project_id=project_id,
    )
    if probe_ok:
        c.projects.clear_model_failure_attention(project_id, item_id=item_id)
        if matched is not None and matched.payload.get("slot"):
            c.projects.clear_model_failure_attention(
                project_id,
                slot=str(matched.payload["slot"]),
            )
    updated_overview = c.projects.get_overview(project_id)
    return RetryModelAttentionResponse(
        project_id=project_id,
        item_id=item_id,
        switched_slot=slot,
        new_model_id=new_model_id,
        probe_ok=probe_ok,
        message=message,
        overview=updated_overview,
    )

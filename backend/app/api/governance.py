from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api import AppContainer, get_container
from app.models.governance import (
    HumanDecisionListResponse,
    ImpactPreview,
    ImpactPreviewRequest,
    JobListResponse,
    JobRecord,
)
from app.services.governance import compute_impact_preview
from app.services.projects import JOB_LAYERS

router = APIRouter(prefix="/api/v1/projects/{project_id}/governance", tags=["governance"])


@router.get(
    "/decisions",
    response_model=HumanDecisionListResponse,
    summary="查看项目人工决定账本（含失效标记与幂等编号）",
)
def list_decisions(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> HumanDecisionListResponse:
    c.projects.ensure_project(project_id)
    return HumanDecisionListResponse(project_id=project_id, items=c.projects.list_decisions(project_id))


@router.get(
    "/jobs",
    response_model=JobListResponse,
    summary="查看项目作业记录（含活跃作业与中断作业）",
)
def list_jobs(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> JobListResponse:
    c.projects.ensure_project(project_id)
    items = c.projects.list_job_records(project_id)
    # Defensive: if a LockManager was wired without a Database, the live local
    # job may not have been persisted; still expose it as the active job.
    active = c.locks.get_active_job(project_id)
    if active is not None and not any(item.job_id == active.job_id for item in items):
        items = items + [
            JobRecord(
                job_id=active.job_id,
                project_id=project_id,
                layer=active.layer if active.layer in JOB_LAYERS else "api",  # type: ignore[arg-type]
                operation=active.operation,
                actor=active.actor,
                target=active.target,
                status="running",
                current_step=active.operation,
                started_at=active.started_at,
                updated_at=active.started_at,
            )
        ]
    return JobListResponse(project_id=project_id, items=items)


@router.post(
    "/impact",
    response_model=ImpactPreview,
    summary="预览人工操作将失效的切片、任务、决定与报告（只读，不写状态）",
)
def preview_impact(
    project_id: str,
    req: ImpactPreviewRequest,
    c: AppContainer = Depends(get_container),
) -> ImpactPreview:
    c.projects.ensure_project(project_id)
    _, _l1, l2, _l3 = c.projects.load_all(project_id)
    decisions = [d.model_dump(mode="json") for d in c.projects.list_decisions(project_id)]
    return compute_impact_preview(
        l2,
        project_id=project_id,
        action=req.action,
        group_id=req.group_id,
        task_id=req.task_id,
        rework_group_ids=req.rework_group_ids,
        decisions=decisions,
    )

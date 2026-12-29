from __future__ import annotations

import mimetypes
import re
from pathlib import Path

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import Response

from app.api import AppContainer, get_container
from app.errors import WorkbenchError
from app.models.l3 import (
    L3ArtifactContentResponse,
    L3ArtifactListResponse,
    L3GateReleaseRequest,
    L3ManualReviewRequest,
    L3RerunGroupRequest,
    L3RollbackTaskRequest,
    L3RunWaveRequest,
    L3State,
)

router = APIRouter(prefix="/api/v1/projects/{project_id}/l3", tags=["l3"])

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

_MIME_OVERRIDES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".wasm": "application/wasm",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
}

_NO_STORE_EXTS = frozenset({".html", ".htm", ".js", ".mjs", ".css", ".json", ".svg"})


def _guess_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _MIME_OVERRIDES:
        return _MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _resolve_safe_workspace_file(workspace_root: Path, raw_path: str) -> Path:
    if "\x00" in raw_path or "\\" in raw_path:
        raise WorkbenchError(
            "VALIDATION_ERROR",
            layer="l3",
            status_code=400,
            meaning="预览文件路径包含非法字符。",
        )
    rel = raw_path.strip().lstrip("/")
    if not rel or rel.endswith("/"):
        rel = f"{rel}index.html"
    parts = [p for p in rel.split("/") if p]
    if any(p in (".", "..") or ":" in p for p in parts):
        raise WorkbenchError(
            "VALIDATION_ERROR",
            layer="l3",
            status_code=403,
            meaning="禁止越界访问工作区以外的文件路径。",
        )
    root_resolved = workspace_root.resolve()
    target = (root_resolved / Path(*parts)).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise WorkbenchError(
            "VALIDATION_ERROR",
            layer="l3",
            status_code=403,
            meaning="禁止越界访问工作区以外的文件路径。",
        ) from exc
    return target


def _parse_range_header(header_value: str, total_size: int) -> tuple[int, int] | None:
    """Parse HTTP Range bytes header. Returns (start, end) inclusive, or None if invalid."""
    if total_size <= 0:
        return None
    match = _RANGE_RE.match(header_value.strip())
    if not match:
        return None
    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        return None
    if start_str and end_str:
        start = int(start_str)
        end = int(end_str)
    elif start_str:
        start = int(start_str)
        end = total_size - 1
    else:
        suffix = int(end_str)
        if suffix <= 0:
            return None
        start = max(0, total_size - suffix)
        end = total_size - 1
    if start >= total_size or start > end:
        return None
    return (start, min(end, total_size - 1))


@router.get("/state", response_model=L3State, summary="获取 L3 执行产出、实物与试玩状态")
async def get_l3_state(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L3State:
    return c.l3_engine.get_state(project_id)


@router.post("/waves/run", response_model=L3State, summary="执行当前就绪波次（支持单波或连续推进至停靠/终验）")
async def run_waves(
    project_id: str,
    req: L3RunWaveRequest = Body(default_factory=L3RunWaveRequest),
    c: AppContainer = Depends(get_container),
) -> L3State:
    return await c.l3_engine.run_waves(project_id, req)


@router.post("/groups/{group_id}/rerun", response_model=L3State, summary="重跑指定任务组或局部热微调")
async def rerun_group(
    project_id: str,
    group_id: str,
    req: L3RerunGroupRequest = Body(default_factory=L3RerunGroupRequest),
    c: AppContainer = Depends(get_container),
) -> L3State:
    return await c.l3_engine.rerun_group(project_id, group_id, req)


@router.post("/tasks/{task_id}/review", response_model=L3State, summary="L3 人工实物审阅（批准或退回重做）")
async def review_task(
    project_id: str,
    task_id: str,
    req: L3ManualReviewRequest,
    c: AppContainer = Depends(get_container),
) -> L3State:
    return c.l3_engine.review_task(project_id, task_id, req)


@router.post("/tasks/{task_id}/rollback", response_model=L3State, summary="将单任务产出回滚到指定历史快照版本")
async def rollback_task(
    project_id: str,
    task_id: str,
    req: L3RollbackTaskRequest,
    c: AppContainer = Depends(get_container),
) -> L3State:
    return c.l3_engine.rollback_task(project_id, task_id, req)


@router.get("/artifacts", response_model=L3ArtifactListResponse, summary="列出项目主工作区 SVG/WAV/代码实物与历史版本")
async def list_artifacts(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L3ArtifactListResponse:
    return c.l3_engine.list_artifacts(project_id)


@router.get("/artifacts/content", response_model=L3ArtifactContentResponse, summary="读取工作区指定文本/SVG 实物内容")
async def get_artifact_content(
    project_id: str,
    rel_path: str = Query(..., min_length=1),
    c: AppContainer = Depends(get_container),
) -> L3ArtifactContentResponse:
    return c.l3_engine.read_artifact_content(project_id, rel_path)


@router.post("/final-verify", response_model=L3State, summary="执行总终验与真实引擎无头运行硬门")
async def final_verify(
    project_id: str,
    c: AppContainer = Depends(get_container),
) -> L3State:
    return await c.l3_engine.run_final_verify(project_id)


@router.post("/gate/release", response_model=L3State, summary="门禁 4 人类试玩封版或打回指定模块返工")
async def gate_release(
    project_id: str,
    req: L3GateReleaseRequest,
    c: AppContainer = Depends(get_container),
) -> L3State:
    return c.l3_engine.gate_release(project_id, req)


@router.get("/preview/{file_path:path}", summary="同源托管项目试玩入口与 Range-206 媒体文件")
async def serve_preview_file(
    project_id: str,
    file_path: str,
    request: Request,
    c: AppContainer = Depends(get_container),
) -> Response:
    # Ensure project exists so missing projects return unified 404 JSON envelope.
    c.projects.get_overview(project_id)

    workspace_root = (c.settings.workspaces_dir / project_id).resolve()
    target = _resolve_safe_workspace_file(workspace_root, file_path)
    if not target.exists() or not target.is_file():
        raise WorkbenchError(
            "PROJECT_NOT_FOUND",
            layer="l3",
            status_code=404,
            meaning=f"未在项目工作区中找到预览文件：{file_path}",
            action="请先运行对应波次合流生成游戏实物后再试玩。",
            details={"project_id": project_id, "file_path": file_path},
        )

    data = target.read_bytes()
    total_size = len(data)
    media_type = _guess_media_type(target)
    headers: dict[str, str] = {"Accept-Ranges": "bytes"}
    if target.suffix.lower() in _NO_STORE_EXTS:
        headers["Cache-Control"] = "no-store"

    range_header = request.headers.get("range")
    if range_header:
        parsed = _parse_range_header(range_header, total_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total_size}", "Accept-Ranges": "bytes"},
            )
        start, end = parsed
        chunk = data[start : end + 1]
        headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
        headers["Content-Length"] = str(len(chunk))
        return Response(
            content=chunk,
            status_code=206,
            media_type=media_type,
            headers=headers,
        )

    headers["Content-Length"] = str(total_size)
    return Response(
        content=data,
        status_code=200,
        media_type=media_type,
        headers=headers,
    )

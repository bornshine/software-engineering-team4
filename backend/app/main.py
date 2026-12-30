from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import AppContainer
from app.api import governance as governance_router
from app.api import l1 as l1_router
from app.api import l2 as l2_router
from app.api import l3 as l3_router
from app.api import projects as projects_router
from app.api import system as system_router
from app.config import Settings
from app.errors import ErrorEnvelope, WorkbenchError

logger = logging.getLogger(__name__)


def _safe_subpath(root: Path, rel_path: str) -> Path | None:
    if "\x00" in rel_path or "\\" in rel_path:
        return None
    parts = [p for p in rel_path.lstrip("/").split("/") if p]
    if not parts or any(p in (".", "..") or ":" in p for p in parts):
        return None
    root_resolved = root.resolve()
    candidate = (root_resolved / Path(*parts)).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate


def create_app(settings: Settings | None = None) -> FastAPI:
    effective_settings = settings or Settings.from_env()
    effective_settings.ensure_dirs()
    container = AppContainer(effective_settings)

    app = FastAPI(
        title="游策工作台 API",
        version="1.0.0",
        description="三层多智能体游戏生成工作台统一网关（L1 策划构思 / L2 制作排程 / L3 隔离执行与试玩）",
    )
    app.state.container = container

    @app.on_event("shutdown")
    async def _release_runtime_locks() -> None:
        container.shutdown()

    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(WorkbenchError)
    async def handle_workbench_error(_request: Request, exc: WorkbenchError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.envelope.model_dump(mode="json"),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        errs = [
            {
                "loc": [str(part) for part in err.get("loc", ())],
                "msg": str(err.get("msg", "")),
                "type": str(err.get("type", "")),
            }
            for err in exc.errors()
        ]
        envelope = ErrorEnvelope(
            code="VALIDATION_ERROR",
            title="请求参数不符合接口契约",
            meaning="传入的字段名、类型或枚举值未通过严格契约校验。",
            action="请检查输入项后重试。",
            layer="system",
            retryable=False,
            details={"errors": errs},
        )
        return JSONResponse(status_code=422, content=envelope.model_dump(mode="json"))

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "PROJECT_NOT_FOUND" if exc.status_code == 404 else "VALIDATION_ERROR"
        title = "未找到目标资源" if exc.status_code == 404 else "请求处理失败"
        envelope = ErrorEnvelope(
            code=code,
            title=title,
            meaning=str(exc.detail or "请求的接口或资源不存在。"),
            action="请检查请求路径和方法是否符合接口契约。",
            layer="system",
            retryable=False,
            details={"status_code": exc.status_code},
        )
        return JSONResponse(status_code=exc.status_code, content=envelope.model_dump(mode="json"))

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled workbench error: %s", exc)
        envelope = ErrorEnvelope(
            code="INTERNAL_ERROR",
            title="系统内部处理异常",
            meaning="服务端发生未预期的运行错误，详情已记录到协作日志。",
            action="请查看错误详情后重试或反馈排查。",
            layer="system",
            retryable=True,
            details={"error_type": type(exc).__name__, "message": str(exc)[:300]},
        )
        return JSONResponse(status_code=500, content=envelope.model_dump(mode="json"))

    # Mount unified /api/v1 routers
    app.include_router(system_router.router)
    app.include_router(projects_router.router)
    app.include_router(l1_router.router)
    app.include_router(l2_router.router)
    app.include_router(l3_router.router)
    app.include_router(governance_router.router)

    # SPA hosting when frontend_v2/dist exists (never returning 404 for SPA client routes)
    dist_dir = effective_settings.frontend_dist_dir

    @app.get("/assets/{asset_path:path}", include_in_schema=False)
    async def serve_spa_asset(asset_path: str) -> Response:
        assets_root = dist_dir / "assets"
        if not assets_root.exists():
            return JSONResponse(
                status_code=404,
                content=ErrorEnvelope(
                    code="PROJECT_NOT_FOUND",
                    title="静态资源不存在",
                    meaning="尚未构建前端静态产物目录 frontend_v2/dist/assets。",
                    action="请先构建前端或通过开发服务器访问。",
                    layer="system",
                    retryable=False,
                ).model_dump(mode="json"),
            )
        target = _safe_subpath(assets_root, asset_path)
        if target is None or not target.exists() or not target.is_file():
            return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "meaning": "静态资源未找到。"})
        return FileResponse(target)

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa_fallback(full_path: str) -> Response:
        if full_path.startswith("api/"):
            return JSONResponse(
                status_code=404,
                content=ErrorEnvelope(
                    code="PROJECT_NOT_FOUND",
                    title="接口路径不存在",
                    meaning=f"未注册接口路径：/{full_path}",
                    action="请参照 /api/v1 接口契约调用。",
                    layer="system",
                    retryable=False,
                ).model_dump(mode="json"),
            )
        index_html = dist_dir / "index.html"
        if not index_html.exists():
            return JSONResponse(
                status_code=404,
                content=ErrorEnvelope(
                    code="PROJECT_NOT_FOUND",
                    title="前端尚未构建",
                    meaning="未检测到 frontend_v2/dist/index.html。",
                    action="请先构建 frontend_v2 后再访问托管页面。",
                    layer="system",
                    retryable=False,
                ).model_dump(mode="json"),
            )
        if full_path:
            static_file = _safe_subpath(dist_dir, full_path)
            if static_file is not None and static_file.exists() and static_file.is_file():
                return FileResponse(static_file)
        return FileResponse(index_html, media_type="text/html; charset=utf-8")

    return app


app = create_app()

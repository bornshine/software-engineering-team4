from __future__ import annotations

from fastapi import APIRouter, Body, Depends

from app.api import AppContainer, get_container
from app.errors import list_error_catalog
from app.models.common import ErrorCatalogEntry, ErrorCatalogResponse, HealthResponse
from app.models.engine import (
    EngineListResponse,
    EngineScaffoldRequest,
    EngineScaffoldResponse,
    EnvDetectionResult,
)
from app.models.llm import (
    ModelDeleteResponse,
    ModelEntryUpsertRequest,
    ModelPoolConfig,
    ModelPoolUpdateRequest,
    ModelProbeRequest,
    ModelProbeResponse,
    ModelScanRequest,
    ModelScanResponse,
    ModelStatsResponse,
    RoutingStrategyRequest,
)

router = APIRouter(prefix="/api/v1", tags=["system", "models", "engines"])


@router.get("/health", response_model=HealthResponse, summary="系统健康检查")
async def get_health(c: AppContainer = Depends(get_container)) -> HealthResponse:
    db_ready = False
    try:
        with c.db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        db_ready = True
    except Exception:
        db_ready = False
    return HealthResponse(
        status="ok",
        service="gamecraft-workbench",
        version="1.0.0",
        api_prefix="/api/v1",
        db_ready=db_ready,
        engine_count=len(c.plugins.list_engines()),
        model_count=len(c.pool.get_config().entries),
    )


@router.get("/error-catalog", response_model=ErrorCatalogResponse, summary="统一中文错误目录")
async def get_error_catalog() -> ErrorCatalogResponse:
    entries = [ErrorCatalogEntry.model_validate(item) for item in list_error_catalog()]
    return ErrorCatalogResponse(items=entries)


# --- Models ---


@router.get("/models/pool", response_model=ModelPoolConfig, summary="获取多厂商动态模型池与槽位绑定")
async def get_model_pool(c: AppContainer = Depends(get_container)) -> ModelPoolConfig:
    return c.pool.get_config()


@router.put("/models/pool", response_model=ModelPoolConfig, summary="更新模型池配置与槽位绑定")
async def update_model_pool(
    req: ModelPoolUpdateRequest,
    c: AppContainer = Depends(get_container),
) -> ModelPoolConfig:
    return c.pool.update_pool(req)


@router.post("/models/entries", response_model=ModelPoolConfig, summary="新增或更新单个模型条目")
async def upsert_model_entry(
    req: ModelEntryUpsertRequest,
    c: AppContainer = Depends(get_container),
) -> ModelPoolConfig:
    return c.pool.upsert_entry(req.entry)


@router.delete("/models/entries/{model_id}", response_model=ModelDeleteResponse, summary="删除模型条目")
async def delete_model_entry(
    model_id: str,
    c: AppContainer = Depends(get_container),
) -> ModelDeleteResponse:
    return c.pool.delete_entry(model_id)


@router.post("/models/strategy", response_model=ModelPoolConfig, summary="应用一键路由策略")
async def apply_routing_strategy(
    req: RoutingStrategyRequest,
    c: AppContainer = Depends(get_container),
) -> ModelPoolConfig:
    return c.pool.apply_strategy(req.strategy, single_model_id=req.single_model_id)


@router.post("/models/scan", response_model=ModelScanResponse, summary="显式刷新扫描可用本地/环境模型")
async def scan_models(
    req: ModelScanRequest | None = Body(default=None),
    c: AppContainer = Depends(get_container),
) -> ModelScanResponse:
    return await c.pool.scan_available(req)


@router.post("/models/probe", response_model=ModelProbeResponse, summary="显式测通当前模型列表或指定模型")
async def probe_models(
    req: ModelProbeRequest | None = None,
    c: AppContainer = Depends(get_container),
) -> ModelProbeResponse:
    model_ids = req.model_ids if req and req.model_ids else None
    disable_failed = req.disable_failed if req else False
    deep_probe = req.deep_probe if req else True
    return await c.pool.probe_models(
        model_ids,
        disable_failed=disable_failed,
        deep_probe=deep_probe,
    )


@router.get("/models/stats", response_model=ModelStatsResponse, summary="查询各模型滚动耗时与一次通过率统计")
async def get_model_stats(c: AppContainer = Depends(get_container)) -> ModelStatsResponse:
    return ModelStatsResponse(items=c.pool.get_stats())


# --- Engines ---


@router.get("/engines", response_model=EngineListResponse, summary="列出已注册游戏引擎插件与资产插件")
async def list_engines(c: AppContainer = Depends(get_container)) -> EngineListResponse:
    return EngineListResponse(
        engines=c.plugins.list_engines(),
        asset_plugins=c.plugins.list_asset_plugins(),
    )


@router.post("/engines/reload", response_model=EngineListResponse, summary="热重新加载全部引擎插件")
async def reload_engines(c: AppContainer = Depends(get_container)) -> EngineListResponse:
    engines = c.plugins.reload()
    return EngineListResponse(
        engines=engines,
        asset_plugins=c.plugins.list_asset_plugins(),
    )


@router.post("/engines/scaffold", response_model=EngineScaffoldResponse, summary="生成外部引擎插件脚手架")
async def scaffold_engine(
    req: EngineScaffoldRequest,
    c: AppContainer = Depends(get_container),
) -> EngineScaffoldResponse:
    return c.plugins.scaffold_external_plugin(
        plugin_id=req.plugin_id,
        display_name=req.display_name,
        language=req.language,
        platform=req.platform,
    )


@router.get("/engines/{plugin_id}/detect", response_model=EnvDetectionResult, summary="探测指定引擎插件本机环境")
async def detect_engine(
    plugin_id: str,
    c: AppContainer = Depends(get_container),
) -> EnvDetectionResult:
    return c.plugins.detect_engine(plugin_id)

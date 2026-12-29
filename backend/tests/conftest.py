from __future__ import annotations

from pathlib import Path
from typing import Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture
def isolated_settings(tmp_path: Path) -> Settings:
    """Strictly isolated Settings scoped to tmp_path (never touches home dir or repo .data/)."""
    repo_root = Path(__file__).resolve().parents[2]
    data_dir = tmp_path / "data"
    dist_dir = tmp_path / "frontend_dist"
    settings = Settings(
        repo_root=repo_root,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        specs_dir=data_dir / "specs",
        sandboxes_dir=data_dir / "sandboxes",
        workspaces_dir=data_dir / "workspaces",
        history_dir=data_dir / "history",
        model_pool_path=tmp_path / "model_pool.json",
        external_engine_plugins_dir=tmp_path / "plugins" / "engines",
        extra_engine_plugin_dirs=(),
        frontend_dist_dir=dist_dir,
        contract_path=repo_root / "contracts" / "api_contract.json",
        llm_max_concurrency=4,
        reasoning_char_cap=36000,
    )
    settings.ensure_dirs()
    return settings


@pytest.fixture
def app(isolated_settings: Settings) -> FastAPI:
    return create_app(isolated_settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as tc:
        yield tc


@pytest.fixture
async def async_client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_PATH_CONVERTER_RE = re.compile(r"\{([^}:]+):[^}]+\}")
_HTTP_METHODS = frozenset({"get", "post", "put", "delete", "patch", "head", "options"})


def _normalize_path(path: str) -> str:
    return _PATH_CONVERTER_RE.sub(r"{\1}", path)


def _contains_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def test_openapi_matches_api_contract_bidirectionally(app: FastAPI) -> None:
    contract_path = Path(__file__).resolve().parents[2] / "contracts" / "api_contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    api_prefix = contract["api_prefix"]

    contract_routes: set[tuple[str, str]] = {
        (route["method"].upper(), _normalize_path(route["path"]))
        for route in contract["routes"]
    }

    schema = app.openapi()
    openapi_routes: set[tuple[str, str]] = set()
    for path, methods in schema.get("paths", {}).items():
        if not path.startswith(api_prefix):
            continue
        for method in methods.keys():
            if method.lower() in _HTTP_METHODS:
                openapi_routes.add((method.upper(), _normalize_path(path)))

    missing = sorted(contract_routes - openapi_routes)
    extra = sorted(openapi_routes - contract_routes)
    assert not missing, f"接口契约中定义但后端缺失的路由: {missing}"
    assert not extra, f"后端新增但未写入 api_contract.json 的野生路由: {extra}"


def test_openapi_schema_properties_are_strictly_snake_case(app: FastAPI) -> None:
    schema = app.openapi()
    components: dict[str, Any] = schema.get("components", {}).get("schemas", {})
    assert components, "OpenAPI components.schemas 不应为空"

    violations: list[str] = []
    for schema_name, definition in components.items():
        props = definition.get("properties")
        if not isinstance(props, dict):
            continue
        for prop_name in props.keys():
            if not _SNAKE_CASE_RE.match(prop_name):
                violations.append(f"{schema_name}.{prop_name}")

    assert not violations, f"检测到非 snake_case 的 Schema 字段（疑似 camelCase 漂移）: {violations}"


def test_error_catalog_returns_valid_chinese_definitions(client: TestClient) -> None:
    resp = client.get("/api/v1/error-catalog")
    assert resp.status_code == 200
    data = resp.json()
    items = data["items"]
    assert len(items) >= 10
    codes = {item["code"] for item in items}
    for required in (
        "PROJECT_NOT_FOUND",
        "MODEL_UNAVAILABLE",
        "L2_HANDSHAKE_FAILED",
        "L3_RELEASE_GATE_BLOCKED",
        "VALIDATION_ERROR",
    ):
        assert required in codes
    for item in items:
        assert _contains_cjk(item["title"]), f"{item['code']} title 应为中文: {item['title']}"
        assert _contains_cjk(item["meaning"]), f"{item['code']} meaning 应为中文: {item['meaning']}"
        assert _contains_cjk(item["action"]), f"{item['code']} action 应为中文: {item['action']}"
        assert isinstance(item["retryable"], bool)
        assert isinstance(item["status_code"], int)


def test_health_and_system_endpoints(client: TestClient) -> None:
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["api_prefix"] == "/api/v1"
    assert body["db_ready"] is True
    assert body["engine_count"] >= 2
    assert body["model_count"] >= 1

    # Unified 404 ErrorEnvelope on unknown API path
    missing = client.get("/api/v1/nonexistent-endpoint")
    assert missing.status_code == 404
    err = missing.json()
    assert "code" in err and "title" in err and "meaning" in err and "action" in err

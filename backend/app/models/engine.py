from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class EngineManifest(BaseModel):
    plugin_id: str
    display_name: str
    platform: str
    language: str
    renderer: str
    supported_assets: list[str]
    requires_mcp: bool = False
    source: Literal["builtin", "local_external", "env_external"] = "builtin"
    description: str = ""


class EnvDetectionResult(BaseModel):
    plugin_id: str
    ready: bool
    cli_found: bool
    cli_path: str = ""
    cli_version: str = ""
    headless_browser_found: bool = False
    headless_browser_path: str = ""
    mcp_required: bool = False
    mcp_connected: bool = False
    mcp_note: str = ""
    issues: list[str] = Field(default_factory=list)


class AssetPluginInfo(BaseModel):
    plugin_id: str
    display_name: str
    kind: Literal["svg_vector", "wav_synth", "image_gen_slot"]
    enabled: bool
    description: str


class EngineCatalogItem(BaseModel):
    manifest: EngineManifest
    detection: EnvDetectionResult


class EngineListResponse(BaseModel):
    engines: list[EngineCatalogItem]
    asset_plugins: list[AssetPluginInfo]


class EngineScaffoldRequest(BaseModel):
    plugin_id: str = Field(..., pattern=r"^[a-z][a-z0-9_-]{1,40}$")
    display_name: str = Field(..., min_length=1, max_length=80)
    language: str = "JavaScript"
    platform: str = "Web"


class EngineScaffoldResponse(BaseModel):
    plugin_id: str
    plugin_dir: str
    files_created: list[str]
    engines: list[EngineCatalogItem]


class BuildVerifyCheck(BaseModel):
    name: str
    passed: bool
    detail: str


class BuildVerifyResult(BaseModel):
    plugin_id: str
    passed: bool
    mode: Literal["real_headless", "static_only", "fail_closed"]
    checks: list[BuildVerifyCheck] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PreviewInfo(BaseModel):
    ready: bool
    entry_rel_path: str = ""
    preview_url: str = ""
    preview_key: str = ""
    note: str = ""

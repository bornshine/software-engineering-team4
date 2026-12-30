from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

CapabilitySlot = Literal[
    "architect",
    "creative_review",
    "system_code",
    "content_design",
    "independent_qa",
    "fast_utility",
]
ReservedSlot = Literal["image_gen"]
RoutingStrategy = Literal[
    "balanced_cross_family",
    "quality_first",
    "fast_budget",
    "single_model",
]
TransportKind = Literal["http", "cli"]
ProviderKind = Literal[
    "openai",
    "gemini",
    "anthropic",
    "deepseek",
    "ollama",
    "lmstudio",
    "custom_openai",
    "cli",
]


class ModelEntry(BaseModel):
    model_id: str = Field(..., min_length=1, max_length=120)
    display_name: str = Field(..., min_length=1, max_length=120)
    provider: ProviderKind
    family: str = Field(..., min_length=1, max_length=60)
    transport: TransportKind = "http"
    model_name: str = Field(..., min_length=1, max_length=160)
    base_url: str = ""
    api_key_env: str = ""
    custom_base_url: bool = False
    custom_api_key_env: bool = False
    cli_command: str = ""
    cli_args: list[str] = Field(default_factory=list)
    enabled: bool = True
    supports_vision: bool = False
    supports_json_mode: bool = True
    max_output_tokens: int = Field(default=8192, ge=512, le=131072)
    timeout_sec: float = Field(default=120.0, ge=5.0, le=600.0)
    streaming: bool = True
    first_output_timeout_sec: float | None = Field(default=None, ge=1.0, le=600.0)
    stream_idle_timeout_sec: float | None = Field(default=None, ge=1.0, le=600.0)
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    quality_tier: int = Field(default=3, ge=1, le=5)
    speed_tier: int = Field(default=3, ge=1, le=5)
    capabilities: list[CapabilitySlot] = Field(default_factory=list)
    key_present: bool = False
    cooldown_until: str = ""
    last_probe_ok: bool | None = None
    last_probe_latency_ms: float | None = None
    last_probe_error: str = ""
    last_probed_at: str = ""
    origin: Literal["builtin", "discovered", "manual"] = "builtin"
    source_name: str = ""


class ModelSourceStatus(BaseModel):
    source_id: str
    name: str
    kind: Literal["local_http", "custom_http", "cli", "cloud_env"]
    online: bool
    endpoint: str = ""
    model_count: int = 0
    detail: str = ""


class SlotBindings(BaseModel):
    architect: str = ""
    creative_review: str = ""
    system_code: str = ""
    content_design: str = ""
    independent_qa: str = ""
    fast_utility: str = ""
    image_gen: str = ""


class ModelPoolConfig(BaseModel):
    strategy: RoutingStrategy = "balanced_cross_family"
    cross_family_isolated: bool = True
    cross_family_warning: str = ""
    image_gen_enabled: bool = False
    slots: SlotBindings = Field(default_factory=SlotBindings)
    entries: list[ModelEntry] = Field(default_factory=list)
    config_path: str = ""
    custom_endpoints: list[str] = Field(default_factory=list)
    sources: list[ModelSourceStatus] = Field(default_factory=list)
    last_scanned_at: str = ""


class ModelPoolUpdateRequest(BaseModel):
    strategy: RoutingStrategy | None = None
    slots: SlotBindings | None = None
    entries: list[ModelEntry] | None = None
    custom_endpoints: list[str] | None = None


class ModelEntryUpsertRequest(BaseModel):
    entry: ModelEntry


class ModelDeleteResponse(BaseModel):
    deleted: bool
    model_id: str
    pool: ModelPoolConfig


class RoutingStrategyRequest(BaseModel):
    strategy: RoutingStrategy
    single_model_id: str = ""


class ModelScanRequest(BaseModel):
    custom_endpoints: list[str] | None = None
    allow_cli: bool = True
    allow_local_gateways: bool = True


class ModelScanResponse(BaseModel):
    discovered_count: int
    discovered_ids: list[str]
    notes: list[str]
    sources: list[ModelSourceStatus] = Field(default_factory=list)
    pool: ModelPoolConfig


class ModelProbeRequest(BaseModel):
    model_ids: list[str] = Field(default_factory=list)
    disable_failed: bool = False
    deep_probe: bool = True


class ModelProbeItem(BaseModel):
    model_id: str
    ok: bool
    latency_ms: float
    message: str


class ModelProbeSummary(BaseModel):
    total: int = 0
    ok: int = 0
    fail: int = 0


class ModelProbeResponse(BaseModel):
    results: list[ModelProbeItem]
    summary: ModelProbeSummary = Field(default_factory=ModelProbeSummary)
    pool: ModelPoolConfig


class ModelStatItem(BaseModel):
    model_id: str
    slot: str
    total_calls: int
    first_pass_successes: int
    avg_latency_sec: float
    first_pass_rate: float
    last_error: str
    updated_at: str


class ModelStatsResponse(BaseModel):
    items: list[ModelStatItem]

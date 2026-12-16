"""Shared low-level LLM HTTP & CLI transport layer (zero business logic)."""

from .cli_client import (
    GENERIC_MODEL_PLACEHOLDERS,
    RUNTIME_DEFAULT_ENV_KEYS,
    RUNTIME_EXE_CANDIDATES,
    CliCallResult,
    CliLlmClient,
    build_cli_env,
    detect_local_magpie,
    detect_local_runtimes,
    extract_json_object,
    resolve_cli_executable,
)
from .http_client import (
    DEFAULT_MAGPIE_API_BASE,
    MODEL_PRICING_PER_1M,
    HttpLlmClient,
    build_llm_http_request,
    extract_llm_content,
    extract_usage_and_cost,
    get_local_gateway_semaphore,
    is_loopback_url,
    open_http_request,
    resolve_provider_api_key,
)

__all__ = [
    "DEFAULT_MAGPIE_API_BASE",
    "GENERIC_MODEL_PLACEHOLDERS",
    "MODEL_PRICING_PER_1M",
    "RUNTIME_DEFAULT_ENV_KEYS",
    "RUNTIME_EXE_CANDIDATES",
    "CliCallResult",
    "CliLlmClient",
    "HttpLlmClient",
    "build_cli_env",
    "build_llm_http_request",
    "detect_local_magpie",
    "detect_local_runtimes",
    "extract_json_object",
    "extract_llm_content",
    "extract_usage_and_cost",
    "get_local_gateway_semaphore",
    "is_loopback_url",
    "open_http_request",
    "resolve_cli_executable",
    "resolve_provider_api_key",
]

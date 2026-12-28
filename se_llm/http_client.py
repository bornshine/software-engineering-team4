"""Shared stateless HTTP LLM transport (OpenAI-compat, DeepSeek, Google Gemini, Anthropic, Magpie)."""

from __future__ import annotations

from se_llm.http_limits import gateway_slot, read_body
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import nullcontext
from typing import Any, Dict, Optional, Tuple

from .cli_client import extract_json_object

logger = logging.getLogger(__name__)

DEFAULT_MAGPIE_API_BASE = "http://127.0.0.1:3425/v1"
DEFAULT_OPENAI_API_BASE = "https://api.openai.com/v1"
DEFAULT_DEEPSEEK_API_BASE = "https://api.deepseek.com/v1"
DEFAULT_GOOGLE_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_ANTHROPIC_API_BASE = "https://api.anthropic.com/v1"
DEFAULT_OLLAMA_API_BASE = "http://127.0.0.1:11434/v1"
DEFAULT_LMSTUDIO_API_BASE = "http://127.0.0.1:1234/v1"
# Hard ceiling on retry amplification so a mis-configured caller cannot multiply
# attempts across layers (shared transport must stay bounded).
MAX_HTTP_RETRIES = 4


def normalize_http_provider(provider: Any) -> str:
    """Normalize HTTP provider aliases (``gemini`` -> ``google``, ``claude`` -> ``anthropic``)."""
    prov = str(provider or "openai").strip().lower()
    if prov == "gemini":
        return "google"
    if prov == "claude":
        return "anthropic"
    return prov or "openai"


def default_api_key_env_for_provider(provider: Any) -> str:
    """Return the canonical API key env var name for any supported provider/CLI runtime."""
    p = str(provider or "").strip().lower()
    if p == "magpie":
        return "MAGPIE_API_KEY"
    if p in ("google", "gemini", "gemini-cli", "agy-cli"):
        return "GEMINI_API_KEY"
    if p in ("anthropic", "claude", "claude-cli"):
        return "ANTHROPIC_API_KEY"
    if p == "deepseek":
        return "DEEPSEEK_API_KEY"
    if p == "ollama":
        return "OLLAMA_API_KEY"
    return "OPENAI_API_KEY"


def default_api_base_for_provider(provider: Any) -> str:
    """Return the official/default base URL for an HTTP LLM provider (empty for custom ``compatible``)."""
    prov = normalize_http_provider(provider)
    if prov == "magpie":
        return (os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE).strip().rstrip("/")
    if prov == "google":
        return DEFAULT_GOOGLE_API_BASE
    if prov == "anthropic":
        return DEFAULT_ANTHROPIC_API_BASE
    if prov == "deepseek":
        return DEFAULT_DEEPSEEK_API_BASE
    if prov == "ollama":
        raw_host = (os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").strip().rstrip("/")
        if not raw_host.startswith(("http://", "https://")):
            raw_host = f"http://{raw_host}"
        return raw_host if raw_host.endswith("/v1") else f"{raw_host}/v1"
    if prov == "lmstudio":
        return (os.environ.get("LMSTUDIO_BASE_URL") or DEFAULT_LMSTUDIO_API_BASE).strip().rstrip("/")
    if prov == "compatible":
        return ""
    return (os.environ.get("OPENAI_BASE_URL") or DEFAULT_OPENAI_API_BASE).strip().rstrip("/")


_KNOWN_PROVIDER_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "magpie": {
        "base": DEFAULT_MAGPIE_API_BASE,
        "envs": ("MAGPIE_API_KEY",),
    },
    "openai": {
        "base": DEFAULT_OPENAI_API_BASE,
        "envs": ("OPENAI_API_KEY",),
    },
    "deepseek": {
        "base": DEFAULT_DEEPSEEK_API_BASE,
        "envs": ("DEEPSEEK_API_KEY",),
    },
    "google": {
        "base": DEFAULT_GOOGLE_API_BASE,
        "envs": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    },
    "anthropic": {
        "base": DEFAULT_ANTHROPIC_API_BASE,
        "envs": ("ANTHROPIC_API_KEY",),
    },
    "ollama": {
        "base": DEFAULT_OLLAMA_API_BASE,
        "envs": ("OLLAMA_API_KEY",),
    },
    "lmstudio": {
        "base": DEFAULT_LMSTUDIO_API_BASE,
        "envs": ("OPENAI_API_KEY",),
    },
    "compatible": {
        "base": "",
        "envs": ("OPENAI_API_KEY",),
    },
}


def provider_default_api_bases(provider: Any) -> set[str]:
    """Return all canonical/current default API bases for one provider."""
    prov = normalize_http_provider(provider)
    out: set[str] = set()
    for candidate in (
        default_api_base_for_provider(prov),
        (_KNOWN_PROVIDER_DEFAULTS.get(prov) or {}).get("base", ""),
    ):
        base = str(candidate or "").strip().rstrip("/").lower()
        if base:
            out.add(base)
    return out


def _all_known_provider_default_bases() -> set[str]:
    out: set[str] = set()
    for prov in _KNOWN_PROVIDER_DEFAULTS:
        out.update(provider_default_api_bases(prov))
    return out


def is_foreign_provider_default_base(provider: Any, api_base: Any) -> bool:
    """True when ``api_base`` is another provider's known default (stale after provider switch)."""
    base = str(api_base or "").strip().rstrip("/").lower()
    if not base:
        return False
    return base in (_all_known_provider_default_bases() - provider_default_api_bases(provider))


def provider_default_api_key_envs(provider: Any) -> set[str]:
    """Return all default API-key environment variable names for one provider."""
    prov = normalize_http_provider(provider)
    envs = (_KNOWN_PROVIDER_DEFAULTS.get(prov) or {}).get("envs")
    if envs:
        return {str(name).strip().upper() for name in envs if str(name).strip()}
    return {default_api_key_env_for_provider(prov).strip().upper()}


def _all_known_provider_default_envs() -> set[str]:
    out: set[str] = set()
    for prov in _KNOWN_PROVIDER_DEFAULTS:
        out.update(provider_default_api_key_envs(prov))
    return out


def is_foreign_provider_default_env(provider: Any, api_key_env: Any) -> bool:
    """True when ``api_key_env`` is another provider's default env (e.g. MAGPIE_API_KEY after switch)."""
    env_name = str(api_key_env or "").strip().upper()
    if not env_name:
        return False
    return env_name in (_all_known_provider_default_envs() - provider_default_api_key_envs(provider))


_STREAM_OPTIONS_CAPS_LOCK = threading.Lock()
_STREAM_OPTIONS_UNSUPPORTED: Dict[Tuple[str, str, str], bool] = {}


def _stream_options_cap_key(provider: Any, api_base: Any, model: Any) -> Tuple[str, str, str]:
    return (
        normalize_http_provider(provider),
        str(api_base or "").strip().rstrip("/").lower(),
        str(model or "").strip().lower(),
    )


def stream_options_supported(provider: Any, api_base: Any = "", model: Any = "") -> bool:
    """Whether ``stream_options.include_usage`` has not been rejected for this endpoint."""
    key = _stream_options_cap_key(provider, api_base, model)
    with _STREAM_OPTIONS_CAPS_LOCK:
        return not bool(_STREAM_OPTIONS_UNSUPPORTED.get(key))


def mark_stream_options_unsupported(provider: Any, api_base: Any = "", model: Any = "") -> None:
    """Cache that an endpoint rejected ``stream_options`` with HTTP 400 (retry without it)."""
    key = _stream_options_cap_key(provider, api_base, model)
    with _STREAM_OPTIONS_CAPS_LOCK:
        _STREAM_OPTIONS_UNSUPPORTED[key] = True


def reset_stream_options_caps() -> None:
    """Clear cached stream_options capability (primarily for tests)."""
    with _STREAM_OPTIONS_CAPS_LOCK:
        _STREAM_OPTIONS_UNSUPPORTED.clear()


class SseStreamError(RuntimeError):
    """Raised when an upstream gateway returns a structured error (SSE chunk or JSON body)."""

    def __init__(self, message: str, payload: Any = None) -> None:
        super().__init__(message)
        self.payload = payload


def _error_message_from_upstream(error_obj: Any) -> str:
    if isinstance(error_obj, dict):
        for key in ("message", "detail", "msg", "error_description", "type", "code"):
            value = error_obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        try:
            return json.dumps(error_obj, ensure_ascii=False)
        except Exception:
            return str(error_obj)
    return str(error_obj or "").strip()


def _preserve_error_tail(text: str, limit: int = 1200) -> str:
    """Collapse whitespace and keep both head and tail of a long upstream error body."""
    raw = " ".join(str(text or "").split())
    if len(raw) <= limit:
        return raw
    head = max(1, limit // 3)
    tail = max(1, limit - head - 1)
    return raw[:head] + "…" + raw[-tail:]


_LOCAL_GATEWAY_LOCK = threading.Lock()
_LOCAL_GATEWAY_SEMS: Dict[Tuple[str, str, int], Tuple[int, threading.Semaphore]] = {}
MAX_PARAM_REBUILDS = 5


def is_loopback_url(url: str) -> bool:
    """Return True if URL points to a local loopback host (bypass system proxy + rate-limit)."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _local_gateway_limit() -> int:
    raw = (
        os.environ.get("SE_LOCAL_GATEWAY_MAX_CONCURRENCY")
        or os.environ.get("MAGPIE_MAX_CONCURRENCY")
        or "2"
    ).strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 2


def _local_gateway_key(url: str) -> Tuple[str, str, int]:
    try:
        parsed = urllib.parse.urlparse(url or "")
    except Exception:
        return ("http", "127.0.0.1", 80)
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "127.0.0.1").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, int(port))


def get_local_gateway_semaphore(url: str = "") -> threading.Semaphore:
    """Concurrency semaphore scoped per local ``(scheme, host, port)`` gateway.

    Defaults to 2 via ``SE_LOCAL_GATEWAY_MAX_CONCURRENCY`` (falling back to
    ``MAGPIE_MAX_CONCURRENCY``).  Calling without ``url`` uses a shared default
    bucket for backwards compatibility.
    """
    limit = _local_gateway_limit()
    key = _local_gateway_key(url) if url else ("default", "default", 0)
    with _LOCAL_GATEWAY_LOCK:
        cached = _LOCAL_GATEWAY_SEMS.get(key)
        if cached is None or cached[0] != limit:
            sem = threading.Semaphore(limit)
            _LOCAL_GATEWAY_SEMS[key] = (limit, sem)
            return sem
        return cached[1]


def parse_max_tokens_limit_from_error(detail: str) -> Optional[int]:
    """Extract a provider-reported upper bound for ``max_tokens`` from an HTTP 400 body."""
    text = str(detail or "")
    if not text:
        return None
    patterns = (
        r"valid\s+range[^\[\n]{0,40}\[\s*\d+\s*,\s*(\d+)\s*\]",
        r"range[^\[\n]{0,40}\[\s*\d+\s*,\s*(\d+)\s*\]",
        r"between\s+\d+\s+and\s+(\d+)",
        r"max(?:[_-]?completion|[_-]?output)?[_-]?tokens?[^0-9]{0,40}(?:<=|less than or equal to|must not exceed|exceeds?|at most|up to)\D{0,12}(\d+)",
        r"max(?:completion|output)tokens?[^0-9]{0,40}(?:<=|less than or equal to|must not exceed|exceeds?|at most|up to)\D{0,12}(\d+)",
        r"(?:maximum|max)(?:\s+(?:value|allowed|supported|limit|output|tokens?)){0,3}\s*(?:is|of|:|=)?\s*(\d+)",
        r"(?:at most|up to|not exceed)\s+(\d+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            try:
                value = int(match.group(1))
            except (TypeError, ValueError):
                continue
            if 64 <= value <= 1_000_000:
                return value
    return None


def _is_local_free_endpoint(provider: str, api_base: str) -> bool:
    """Return True for local self-hosted inference providers with zero marginal API cost."""
    prov = normalize_http_provider(provider)
    if prov in ("ollama", "lmstudio"):
        return True
    if prov == "magpie" or not api_base or not is_loopback_url(api_base):
        return False
    try:
        port = urllib.parse.urlparse(api_base).port
    except Exception:
        return False
    return port in (11434, 1234)


def _read_sse_or_json_dict(resp: Any, timeout_sec: float) -> Dict[str, Any]:
    """Read an OpenAI-compat response body as either SSE stream or plain JSON."""
    max_bytes = 8 * 1024 * 1024
    deadline = time.monotonic() + max(0.1, float(timeout_sec or 90.0))
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    plain_parts: list[bytes] = []
    is_plain: Optional[bool] = None
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    model_name = ""
    total_bytes = 0
    if hasattr(resp, "readline"):
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("读取流式响应超时")
            line = resp.readline(max_bytes + 1)
            if not line:
                break
            total_bytes += len(line)
            if total_bytes > max_bytes:
                raise ConnectionError("响应体超过读取上限")
            item = line.decode("utf-8", errors="replace").strip()
            if not item:
                continue
            if is_plain is None:
                is_plain = not item.startswith(("data:", "event:", "id:", ":"))
            if is_plain:
                plain_parts.append(line)
                continue
            if not item.startswith("data:"):
                continue
            data = item[5:].strip()
            if not data:
                continue
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("error"):
                err_obj = chunk.get("error")
                message = _error_message_from_upstream(err_obj)
                raise SseStreamError(f"SSE stream error: {message or err_obj}", err_obj)
            if chunk.get("model"):
                model_name = str(chunk["model"])
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            choices = chunk.get("choices") or []
            if choices and isinstance(choices[0], dict):
                choice = choices[0]
                delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else choice.get("message")
                if isinstance(delta, dict):
                    content = delta.get("content")
                    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                    if isinstance(content, str) and content:
                        content_parts.append(content)
                    if isinstance(reasoning, str) and reasoning:
                        reasoning_parts.append(reasoning)
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
        if is_plain:
            parsed = json.loads(b"".join(plain_parts).decode("utf-8", errors="replace"))
            if not isinstance(parsed, dict):
                raise ValueError("expected JSON object")
            if parsed.get("error") and not parsed.get("choices"):
                err_obj = parsed.get("error")
                message = _error_message_from_upstream(err_obj)
                raise SseStreamError(f"上游网关返回错误响应：{message or err_obj}", parsed)
            return parsed
        return {
            "model": model_name,
            "choices": [
                {
                    "finish_reason": finish_reason or "stop",
                    "message": {
                        "content": "".join(content_parts),
                        "reasoning_content": "".join(reasoning_parts),
                    },
                }
            ],
            "usage": usage or {},
        }
    raw_bytes = read_body(resp, timeout_sec)
    parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    if not isinstance(parsed, dict):
        raise ValueError("expected JSON object")
    if parsed.get("error") and not parsed.get("choices"):
        err_obj = parsed.get("error")
        message = _error_message_from_upstream(err_obj)
        raise SseStreamError(f"上游网关返回错误响应：{message or err_obj}", parsed)
    return parsed


def open_http_request(req: urllib.request.Request, *, timeout: float) -> Any:
    """Bypass system proxy on loopback URLs so local Windows proxy tools never hijack 127.0.0.1."""
    if is_loopback_url(req.full_url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def is_retryable_http_error(exc: BaseException) -> bool:
    """429 / 5xx / transport failures are safe to retry with exponential backoff."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def clamp_http_timeout(
    value: Any,
    default: float = 90.0,
    minimum: float = 5.0,
    maximum: float = 180.0,
) -> float:
    """Coerce a caller-supplied HTTP timeout into a sane, bounded float.

    Unparseable / missing / non-positive / non-finite values fall back to ``default``;
    everything else is clamped into ``[minimum, maximum]``. ``minimum``/``maximum`` are
    normalised so an inverted pair can never widen the caller's intent.
    """
    try:
        low = float(minimum)
        high = float(maximum)
    except (TypeError, ValueError):
        low, high = 5.0, 180.0
    if not math.isfinite(low):
        low = 5.0
    if not math.isfinite(high):
        high = 180.0
    if low > high:
        low, high = high, low
    try:
        fallback = float(default)
    except (TypeError, ValueError):
        fallback = 90.0
    if not math.isfinite(fallback) or fallback <= 0:
        fallback = 90.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(parsed) or parsed <= 0:
        return fallback
    if parsed < low:
        return low
    if parsed > high:
        return high
    return parsed


MODEL_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
    "hy4flash-free": (0.0, 0.0),
    "hy4flash": (0.15, 0.60),
    "hy4std": (0.60, 2.40),
    "deepseek-v4.1-flash": (0.15, 0.60),
    "deepseek-v4-pro": (0.55, 2.20),
    "glm-5.3-flash": (0.12, 0.42),
    "glm-5.4": (0.60, 2.40),
    "kimi-k3.1-pro": (0.60, 2.50),
    "minimax-m4": (0.30, 1.20),
    "gpt-4o": (2.5, 10.0),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.0, 8.0),
    "gpt-4.1-mini": (0.4, 1.6),
    "o3": (2.0, 8.0),
    "claude-3-5-sonnet": (3.0, 15.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-opus-4": (15.0, 75.0),
    "gemini-2.5-pro": (1.25, 10.0),
    "gemini-2.5-flash": (0.15, 0.60),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}


def extract_usage_and_cost(
    raw_resp: Dict[str, Any],
    protocol: str,
    model: str,
    *,
    provider: str = "",
    api_base: str = "",
    request_text: str = "",
    response_text: str = "",
) -> Tuple[int, int, float]:
    """Extract prompt/completion tokens and compute estimated USD cost across providers."""
    raw_resp = raw_resp if isinstance(raw_resp, dict) else {}
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0

    if protocol == "google_native":
        meta = raw_resp.get("usageMetadata") or {}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0)
        cached_tokens = int(meta.get("cachedContentTokenCount") or 0)
    elif protocol == "anthropic_native":
        usage = raw_resp.get("usage") or {}
        prompt_tokens = int(usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("output_tokens") or 0)
        cached_tokens = int(usage.get("cache_read_input_tokens") or 0)
    else:
        usage = raw_resp.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        if isinstance(details, dict):
            cached_tokens = int(details.get("cached_tokens") or 0)

    if prompt_tokens <= 0 and completion_tokens <= 0:
        # 网关未返回 usage（常见于未请求 stream_options.include_usage 的流式响应）：
        # 严禁伪造固定 $0.01 假计费；有文本时按 ~4 chars/token 估算，无文本则明确记 0。
        est_prompt = 0
        if str(request_text or "").strip():
            est_prompt = max(1, (len(str(request_text)) + 3) // 4)
        resp_text = str(response_text or "")
        if not resp_text:
            try:
                resp_text = extract_llm_content(raw_resp or {}, protocol) or ""
            except Exception:
                resp_text = ""
            if not resp_text:
                try:
                    choices = (raw_resp or {}).get("choices") or []
                    choice0 = choices[0] if choices and isinstance(choices[0], dict) else {}
                    msg = choice0.get("message") or choice0.get("delta") or {}
                    if isinstance(msg, dict):
                        resp_text = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
                except Exception:
                    resp_text = ""
        est_completion = max(1, (len(resp_text) + 3) // 4) if resp_text else 0
        if est_prompt or est_completion:
            logger.warning(
                "LLM 响应缺少 usage，已按文本长度估算 token（prompt≈%s, completion≈%s, provider=%s, model=%s）",
                est_prompt,
                est_completion,
                provider or "unknown",
                model,
            )
            prompt_tokens, completion_tokens = est_prompt, est_completion
        else:
            logger.warning(
                "LLM 响应缺少 usage 且无文本可估算，成本按 0 记录（provider=%s, model=%s）",
                provider or "unknown",
                model,
            )
            return 0, 0, 0.0

    if _is_local_free_endpoint(provider, api_base):
        return prompt_tokens, completion_tokens, 0.0

    in_rate, out_rate = (2.0, 8.0)
    low_m = (model or "").lower()
    for prefix, rates in MODEL_PRICING_PER_1M.items():
        if prefix in low_m:
            in_rate, out_rate = rates
            break

    billable_in = max(0, prompt_tokens - cached_tokens)
    cost = (
        (billable_in * in_rate / 1_000_000.0)
        + (cached_tokens * in_rate * 0.25 / 1_000_000.0)
        + (completion_tokens * out_rate / 1_000_000.0)
    )
    return prompt_tokens, completion_tokens, round(cost, 6)


def resolve_provider_api_key(
    provider: str,
    *,
    api_key: str = "",
    api_key_env: str = "",
    api_base: str = "",
) -> str:
    prov = normalize_http_provider(provider)
    if api_key.strip():
        return api_key.strip()
    explicit_env = (api_key_env or "").strip()
    own_envs: Tuple[str, ...]
    if prov == "google":
        own_envs = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    elif prov == "magpie":
        own_envs = ("MAGPIE_API_KEY",)
    elif prov == "anthropic":
        own_envs = ("ANTHROPIC_API_KEY",)
    elif prov == "deepseek":
        own_envs = ("DEEPSEEK_API_KEY",)
    elif prov == "ollama":
        own_envs = ("OLLAMA_API_KEY",)
    elif prov in ("openai", "lmstudio", "compatible"):
        own_envs = ("OPENAI_API_KEY",)
    else:
        own_envs = (default_api_key_env_for_provider(prov),)
    all_default_envs = _all_known_provider_default_envs()
    explicit_env_upper = explicit_env.upper()
    explicit_is_foreign_default = (
        bool(explicit_env)
        and explicit_env_upper in all_default_envs
        and explicit_env_upper not in {name.upper() for name in own_envs}
    )
    candidates: list[str] = []
    if explicit_env and not explicit_is_foreign_default:
        candidates.append(explicit_env)
    for env_name in own_envs:
        if env_name not in candidates:
            candidates.append(env_name)
    if explicit_env and explicit_env not in candidates:
        # 显式指定了其它 provider 的默认变量名：优先当前 provider 默认 env；
        # 若当前默认 env 全部未配置，仍按显式环境变量名取值（保留合法自定义网关用法）。
        candidates.append(explicit_env)
    for env_name in candidates:
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    if prov == "magpie":
        return "magpie"
    if is_loopback_url(api_base):
        return "local"
    if prov in ("ollama", "lmstudio") and not api_base:
        return "local"
    return ""


def _parse_data_url_image(url: str) -> Optional[Tuple[str, str]]:
    """Parse ``data:<mime>;base64,<payload>`` into ``(mime_type, base64_data)``."""
    raw = str(url or "").strip()
    if not raw.startswith("data:") or ";base64," not in raw:
        return None
    header, b64 = raw[5:].split(";base64,", 1)
    mime = header.strip() or "image/png"
    data = b64.strip()
    if not data:
        return None
    return mime, data


def _extract_system_and_conversation(
    messages: Any,
) -> Tuple[str, list[Tuple[str, Any]]]:
    system_parts: list[str] = []
    conv: list[Tuple[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        if role == "system":
            if isinstance(content, list):
                text = "\n".join(
                    str(p.get("text") or "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text" and p.get("text")
                )
            else:
                text = str(content or "")
            if text.strip():
                system_parts.append(text.strip())
        else:
            norm_role = "assistant" if role in ("assistant", "model") else "user"
            conv.append((norm_role, content))
    return "\n\n".join(system_parts), conv


def _to_google_parts(content: Any) -> list[Dict[str, Any]]:
    if isinstance(content, list):
        parts: list[Dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").strip().lower()
            if itype == "text":
                text = str(item.get("text") or "")
                if text:
                    parts.append({"text": text})
            elif itype == "image_url":
                img_obj = item.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else img_obj
                parsed = _parse_data_url_image(str(url or ""))
                if parsed is not None:
                    mime, b64 = parsed
                    parts.append({"inline_data": {"mime_type": mime, "data": b64}})
        return parts or [{"text": ""}]
    return [{"text": "" if content is None else str(content)}]


def _to_anthropic_content(content: Any) -> Any:
    if isinstance(content, list):
        blocks: list[Dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "").strip().lower()
            if itype == "text":
                text = str(item.get("text") or "")
                if text:
                    blocks.append({"type": "text", "text": text})
            elif itype == "image_url":
                img_obj = item.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else img_obj
                parsed = _parse_data_url_image(str(url or ""))
                if parsed is not None:
                    mime, b64 = parsed
                    blocks.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": mime, "data": b64},
                        }
                    )
        return blocks or [{"type": "text", "text": ""}]
    return "" if content is None else str(content)


def _merge_anthropic_content(first: Any, second: Any) -> Any:
    if isinstance(first, str) and isinstance(second, str):
        return f"{first}\n\n{second}" if first and second else (first or second)
    left = [{"type": "text", "text": first}] if isinstance(first, str) else list(first)
    right = [{"type": "text", "text": second}] if isinstance(second, str) else list(second)
    return left + right


def _is_native_google(prov: str, raw_base: str) -> bool:
    if normalize_http_provider(prov) != "google":
        return False
    base = (raw_base or "").strip().rstrip("/")
    low = base.lower()
    return not base or ("openai" not in low and not low.endswith("/chat/completions"))


def _is_native_anthropic(prov: str, raw_base: str) -> bool:
    if normalize_http_provider(prov) != "anthropic":
        return False
    base = (raw_base or "").strip().rstrip("/")
    low = base.lower()
    return not base or ("openai" not in low and not low.endswith("/chat/completions"))


def build_messages_http_request(
    *,
    provider: str,
    model: str,
    api_key: str,
    messages: list[Dict[str, Any]],
    api_base: str = "",
    include_response_format: bool = True,
    include_temperature: bool = True,
    reasoning_effort: Optional[str] = None,
    temperature: float = 0.2,
    max_tokens: Optional[int] = None,
    use_max_completion_tokens: bool = False,
    stream: bool = False,
    include_stream_options: bool = True,
) -> Tuple[urllib.request.Request, str]:
    """Build a provider-native or OpenAI-compatible HTTP request from OpenAI-shaped messages.

    Supports multi-turn conversations and ``image_url`` base64 data URI vision blocks
    across Google Gemini native (``:generateContent``), Anthropic native (``/v1/messages``),
    and OpenAI-compatible endpoints (OpenAI / DeepSeek / Magpie / Ollama / LM Studio / custom).
    """
    prov = normalize_http_provider(provider)
    raw_base = (api_base or "").strip().rstrip("/")

    if _is_native_google(prov, raw_base):
        base = raw_base or DEFAULT_GOOGLE_API_BASE
        clean_model = model[7:] if str(model).startswith("models/") else str(model)
        url = base if base.endswith(":generateContent") else f"{base}/models/{clean_model}:generateContent"
        prompt_sys, conv = _extract_system_and_conversation(messages)
        contents: list[Dict[str, Any]] = []
        for role, content in conv:
            g_role = "model" if role == "assistant" else "user"
            parts = _to_google_parts(content)
            if contents and contents[-1]["role"] == g_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": g_role, "parts": parts})
        if not contents:
            contents = [{"role": "user", "parts": [{"text": ""}]}]
        gen_cfg: Dict[str, Any] = {}
        if include_temperature:
            gen_cfg["temperature"] = temperature
        if include_response_format:
            gen_cfg["responseMimeType"] = "application/json"
        if max_tokens:
            gen_cfg["maxOutputTokens"] = max_tokens
        payload_obj: Dict[str, Any] = {"contents": contents}
        if prompt_sys:
            payload_obj["systemInstruction"] = {"parts": [{"text": prompt_sys}]}
        if gen_cfg:
            payload_obj["generationConfig"] = gen_cfg
        body = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        return (
            urllib.request.Request(
                url,
                data=body,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                method="POST",
            ),
            "google_native",
        )

    if _is_native_anthropic(prov, raw_base):
        if not raw_base:
            url = f"{DEFAULT_ANTHROPIC_API_BASE}/messages"
        elif raw_base.endswith("/messages"):
            url = raw_base
        elif raw_base.endswith("/v1"):
            url = f"{raw_base}/messages"
        else:
            url = f"{raw_base}/v1/messages"
        prompt_sys, conv = _extract_system_and_conversation(messages)
        anth_messages: list[Dict[str, Any]] = []
        for role, content in conv:
            a_role = "assistant" if role == "assistant" else "user"
            a_content = _to_anthropic_content(content)
            if anth_messages and anth_messages[-1]["role"] == a_role:
                anth_messages[-1]["content"] = _merge_anthropic_content(anth_messages[-1]["content"], a_content)
            else:
                anth_messages.append({"role": a_role, "content": a_content})
        if not anth_messages:
            anth_messages = [{"role": "user", "content": ""}]
        elif anth_messages[0]["role"] != "user":
            anth_messages.insert(0, {"role": "user", "content": "请继续。"})
        system_text = prompt_sys
        if include_response_format:
            json_hint = "严格只输出合法 JSON 对象。"
            if json_hint not in system_text:
                system_text = f"{system_text}\n{json_hint}" if system_text else json_hint
        payload_obj = {
            "model": model,
            "max_tokens": max_tokens or 16384,
            "messages": anth_messages,
        }
        if include_temperature:
            payload_obj["temperature"] = temperature
        if system_text:
            payload_obj["system"] = system_text
        body = json.dumps(payload_obj, ensure_ascii=False).encode("utf-8")
        return (
            urllib.request.Request(
                url,
                data=body,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                method="POST",
            ),
            "anthropic_native",
        )

    base = raw_base or default_api_base_for_provider(prov) or DEFAULT_OPENAI_API_BASE
    base = base.rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    req_payload: Dict[str, Any] = {
        "model": model,
        "messages": list(messages),
    }
    if reasoning_effort:
        req_payload["reasoning_effort"] = reasoning_effort
    if include_temperature:
        req_payload["temperature"] = temperature
    if max_tokens:
        if use_max_completion_tokens:
            req_payload["max_completion_tokens"] = max_tokens
        else:
            req_payload["max_tokens"] = max_tokens
    if include_response_format:
        req_payload["response_format"] = {"type": "json_object"}
    if stream:
        req_payload["stream"] = True
        if include_stream_options and stream_options_supported(prov, base, model):
            req_payload["stream_options"] = {"include_usage": True}
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    return (
        urllib.request.Request(
            url,
            data=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        ),
        "openai_compat",
    )


def build_llm_http_request(
    *,
    provider: str,
    model: str,
    api_key: str,
    prompt_sys: str,
    prompt_user: str,
    api_base: str = "",
    include_response_format: bool = True,
    include_temperature: bool = True,
    reasoning_effort: Optional[str] = None,
    temperature: float = 0.2,
    max_tokens: Optional[int] = None,
    use_max_completion_tokens: bool = False,
    stream: bool = False,
    include_stream_options: bool = True,
) -> Tuple[urllib.request.Request, str]:
    return build_messages_http_request(
        provider=provider,
        model=model,
        api_key=api_key,
        messages=[
            {"role": "system", "content": prompt_sys},
            {"role": "user", "content": prompt_user},
        ],
        api_base=api_base,
        include_response_format=include_response_format,
        include_temperature=include_temperature,
        reasoning_effort=reasoning_effort,
        temperature=temperature,
        max_tokens=max_tokens,
        use_max_completion_tokens=use_max_completion_tokens,
        stream=stream,
        include_stream_options=include_stream_options,
    )


def extract_llm_content(raw: Dict[str, Any], protocol: str) -> str:
    if protocol == "google_native":
        cands = raw.get("candidates") or []
        cand = cands[0] if cands and isinstance(cands[0], dict) else {}
        parts = (cand.get("content") or {}).get("parts") or []
        return "".join(
            str(p.get("text", ""))
            for p in parts
            if isinstance(p, dict) and p.get("thought") is not True
        )
    if protocol == "anthropic_native":
        blocks = raw.get("content") or []
        return "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    choices = raw.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    msg = choice.get("message") or {}
    content = msg.get("content")
    return "" if content is None else str(content)


def extract_llm_reasoning_length(raw: Dict[str, Any], protocol: str) -> int:
    if protocol == "google_native":
        cands = raw.get("candidates") or []
        cand = cands[0] if cands and isinstance(cands[0], dict) else {}
        parts = (cand.get("content") or {}).get("parts") or []
        return sum(
            len(str(p.get("text", "")))
            for p in parts
            if isinstance(p, dict) and p.get("thought") is True
        )
    if protocol == "anthropic_native":
        blocks = raw.get("content") or []
        return sum(
            len(str(b.get("thinking") or b.get("text") or ""))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "thinking"
        )
    choices = raw.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    msg = choice.get("message") or {}
    return len(str(msg.get("reasoning_content") or msg.get("reasoning") or ""))


def extract_llm_finish_reason(raw: Dict[str, Any], protocol: str) -> Optional[str]:
    if protocol == "google_native":
        cands = raw.get("candidates") or []
        cand = cands[0] if cands and isinstance(cands[0], dict) else None
        return cand.get("finishReason") if isinstance(cand, dict) else None
    if protocol == "anthropic_native":
        return raw.get("stop_reason")
    choices = raw.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else None
    return choice.get("finish_reason") if isinstance(choice, dict) else None


def is_truncated_finish_reason(finish_reason: Any) -> bool:
    return str(finish_reason or "").strip().lower() in {"length", "max_tokens"}


def normalize_llm_response_to_choices(raw: Dict[str, Any], protocol: str) -> Dict[str, Any]:
    """Normalize Google/Anthropic native JSON responses into OpenAI ``choices`` shape."""
    if protocol == "openai_compat":
        return raw
    content = extract_llm_content(raw, protocol)
    raw_finish = extract_llm_finish_reason(raw, protocol)
    if is_truncated_finish_reason(raw_finish):
        finish_reason = "length"
    elif raw_finish is None or str(raw_finish).strip().lower() in ("stop", "end_turn"):
        finish_reason = "stop"
    else:
        finish_reason = str(raw_finish).strip().lower()
    choice: Dict[str, Any] = {
        "message": {"content": content},
        "finish_reason": finish_reason,
    }
    reasoning_len = extract_llm_reasoning_length(raw, protocol)
    if reasoning_len:
        choice["reasoning_len"] = reasoning_len
    out: Dict[str, Any] = {"choices": [choice]}
    if raw.get("model") or raw.get("modelVersion"):
        out["model"] = str(raw.get("model") or raw.get("modelVersion"))
    if isinstance(raw.get("usage"), dict):
        out["usage"] = raw["usage"]
    elif isinstance(raw.get("usageMetadata"), dict):
        out["usageMetadata"] = raw["usageMetadata"]
    return out


def _parse_complete_json_object(raw_text: str) -> Dict[str, Any]:
    """Parse a complete top-level JSON object (optional outer code fence), never an inner fragment."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("返回内容为空")
    candidates = [text]
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[-1].strip().startswith("```"):
            inner = "\n".join(lines[1:-1]).strip()
            if inner:
                candidates.append(inner)
    for candidate in candidates:
        for strict_mode in (True, False):
            try:
                parsed = json.loads(candidate, strict=strict_mode)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue
    raise ValueError("输出被截断且无法作为完整 JSON 对象解析")


class ModelJsonError(ValueError):
    def __init__(self, content, finish_reason):
        super().__init__("模型输出无法解析为 JSON")
        self.content = content[:4000]
        self.finish_reason = finish_reason


class HttpLlmClient:
    """Stateless structured-JSON HTTP LLM client shared by L1, L2 QA/verifier, and L3 execution."""

    def __init__(
        self,
        *,
        provider: str = "openai",
        model: str = "gpt-4o-mini",
        api_base: Optional[str] = None,
        api_key_env: str = "OPENAI_API_KEY",
        api_key: Optional[str] = None,
        max_retries: int = 0,
        backoff_base_sec: float = 2.0,
        reasoning_effort: Optional[str] = None,
    ) -> None:
        self.provider = normalize_http_provider(provider)
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.raw_api_base = (api_base or "").strip().rstrip("/")
        default_base = default_api_base_for_provider(self.provider) or DEFAULT_OPENAI_API_BASE
        self.api_base = (self.raw_api_base or default_base).rstrip("/")
        self.api_key_env = (api_key_env or "").strip() or default_api_key_env_for_provider(self.provider)
        self._inline_api_key = (api_key or "").strip()
        self.max_retries = min(max(0, int(max_retries)), MAX_HTTP_RETRIES)
        self.backoff_base_sec = max(0.0, float(backoff_base_sec))
        self.last_error: Optional[Dict[str, Any]] = None

    def _record_error(
        self,
        exc: BaseException,
        *,
        attempts: int,
        timeout_sec: float,
        status: Optional[int] = None,
        detail: str = "",
    ) -> None:
        """Remember the last transport failure (never includes credentials)."""
        if isinstance(exc, TimeoutError):
            reason = "timeout"
        elif isinstance(exc, urllib.error.HTTPError):
            reason = "http_error"
        elif isinstance(exc, urllib.error.URLError):
            reason = "timeout" if isinstance(exc.reason, TimeoutError) else "transport"
        elif isinstance(exc, OSError):
            reason = "transport"
        else:
            reason = type(exc).__name__
        entry: Dict[str, Any] = {
            "reason": reason,
            "attempts": int(attempts),
            "timeout_sec": float(timeout_sec),
            "provider": self.provider,
            "model": self.model,
            "error": str(exc)[:240],
        }
        if status is not None:
            entry["status"] = int(status)
        if detail:
            entry["upstream_message"] = _preserve_error_tail(detail)[:500]
        self.last_error = entry

    def resolve_api_key(self) -> str:
        return resolve_provider_api_key(
            self.provider,
            api_key=self._inline_api_key,
            api_key_env=self.api_key_env,
            api_base=self.raw_api_base or self.api_base,
        )

    def build_request(
        self,
        api_key: str,
        prompt_sys: str,
        prompt_user: str,
        *,
        include_response_format: bool = True,
        include_temperature: bool = True,
        include_reasoning: bool = True,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
        use_max_completion_tokens: bool = False,
        stream: bool = False,
        include_stream_options: bool = True,
    ) -> Tuple[urllib.request.Request, str]:
        return build_llm_http_request(
            provider=self.provider,
            model=self.model,
            api_key=api_key,
            prompt_sys=prompt_sys,
            prompt_user=prompt_user,
            api_base=self.raw_api_base or (self.api_base if self.provider == "magpie" else ""),
            include_response_format=include_response_format,
            include_temperature=include_temperature,
            reasoning_effort=self.reasoning_effort if include_reasoning else None,
            temperature=temperature,
            max_tokens=max_tokens,
            use_max_completion_tokens=use_max_completion_tokens,
            stream=stream,
            include_stream_options=include_stream_options,
        )

    def extract_content(self, raw: Dict[str, Any], protocol: str) -> str:
        return extract_llm_content(raw, protocol)

    def call_json(
        self,
        prompt_sys: str,
        prompt_user: str,
        *,
        timeout_sec: float = 90.0,
        temperature: float = 0.2,
        max_tokens: Optional[int] = None,
        max_attempts: int = 1,
        stream: bool = False,
    ) -> Tuple[Dict[str, Any], int, int, float]:
        """Call the model and return ``(parsed_json, prompt_tokens, completion_tokens, cost)``.

        ``timeout_sec`` is clamped by :func:`clamp_http_timeout` and ``max_attempts`` is
        capped at ``MAX_HTTP_RETRIES + 1`` so retry amplification can never stack with the
        caller's own retry loop.
        """
        self.last_error = None
        bounded_timeout = clamp_http_timeout(timeout_sec)
        try:
            bounded_attempts = int(max_attempts)
        except (TypeError, ValueError):
            bounded_attempts = 1
        bounded_attempts = max(1, min(bounded_attempts, MAX_HTTP_RETRIES + 1))
        api_key = self.resolve_api_key()
        if not api_key:
            raise ValueError(f"未配置 API 密钥（环境变量 {self.api_key_env} 为空）。")
        include_rf = True
        include_temp = True
        include_reasoning = bool(self.reasoning_effort)
        include_stream = bool(stream)
        include_stream_options = bool(include_stream)
        use_max_completion_tokens = False
        effective_max_tokens = max_tokens
        rebuilds = 0
        attempt = 0
        while True:
            req, protocol = self.build_request(
                api_key,
                prompt_sys,
                prompt_user,
                include_response_format=include_rf,
                include_temperature=include_temp,
                include_reasoning=include_reasoning,
                temperature=temperature,
                max_tokens=effective_max_tokens,
                use_max_completion_tokens=use_max_completion_tokens,
                stream=(include_stream and self.provider not in ("google", "anthropic")),
                include_stream_options=include_stream_options,
            )
            use_local_sem = is_loopback_url(req.full_url)
            try:
                guard = (
                    gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), bounded_timeout)
                    if use_local_sem
                    else nullcontext()
                )
                with guard:
                    with open_http_request(req, timeout=bounded_timeout) as resp:
                        if include_stream and protocol == "openai_compat":
                            raw = _read_sse_or_json_dict(resp, bounded_timeout)
                        else:
                            raw = json.loads(read_body(resp, bounded_timeout).decode("utf-8"))
                content = self.extract_content(raw, protocol)
                finish_reason = extract_llm_finish_reason(raw, protocol)
                try:
                    if is_truncated_finish_reason(finish_reason):
                        parsed = _parse_complete_json_object(content)
                    else:
                        parsed = extract_json_object(content)
                except ValueError as exc:
                    raise ModelJsonError(content, finish_reason) from exc
                pt, ct, cost = extract_usage_and_cost(
                    raw,
                    protocol,
                    self.model,
                    provider=self.provider,
                    api_base=self.api_base,
                    request_text=f"{prompt_sys}\n{prompt_user}",
                )
                return parsed, pt, ct, cost
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:8192]
                except Exception:
                    pass
                if detail:
                    try:
                        setattr(exc, "_se_upstream_detail", detail)
                    except Exception:
                        pass
                try:
                    exc.close()
                except Exception:
                    pass
                low = detail.lower()
                rebuilt = False
                if exc.code == 400 and protocol == "openai_compat" and rebuilds < MAX_PARAM_REBUILDS:
                    mentions_temp = "temperature" in low
                    mentions_effort = "reasoning_effort" in low or ("reasoning" in low and "effort" in low)
                    mentions_max_completion = "max_completion_tokens" in low
                    mentions_max = "max_tokens" in low or mentions_max_completion or "max_output_tokens" in low
                    mentions_rf = any(k in low for k in ("response_format", "json_object", "structured"))
                    mentions_stream_options = any(
                        k in low
                        for k in ("stream_options", "streamoptions", "stream options", "include_usage", "include usage")
                    )
                    mentions_stream = "stream" in low
                    if mentions_max_completion and effective_max_tokens and not use_max_completion_tokens:
                        use_max_completion_tokens = True
                        rebuilt = True
                    elif mentions_max and effective_max_tokens:
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < effective_max_tokens:
                            effective_max_tokens = parsed_limit
                            rebuilt = True
                        else:
                            # 400 指明 max_tokens/max_output_tokens 但无可解析上限：移除该字段重建
                            effective_max_tokens = None
                            rebuilt = True
                    if include_reasoning and mentions_effort:
                        include_reasoning = False
                        rebuilt = True
                    if include_temp and mentions_temp:
                        include_temp = False
                        rebuilt = True
                    if include_rf and mentions_rf:
                        include_rf = False
                        rebuilt = True
                    if include_stream_options and mentions_stream_options:
                        include_stream_options = False
                        mark_stream_options_unsupported(self.provider, self.api_base, self.model)
                        rebuilt = True
                    if include_stream and mentions_stream and not mentions_stream_options:
                        include_stream = False
                        rebuilt = True
                elif exc.code == 400 and protocol == "google_native" and rebuilds < MAX_PARAM_REBUILDS:
                    if include_temp and "temperature" in low:
                        include_temp = False
                        rebuilt = True
                    if include_rf and any(k in low for k in ("responsemimetype", "response_mime_type", "json")):
                        include_rf = False
                        rebuilt = True
                    if effective_max_tokens and any(
                        k in low for k in ("maxoutputtokens", "max_output_tokens", "max_tokens")
                    ):
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < effective_max_tokens:
                            effective_max_tokens = parsed_limit
                        else:
                            effective_max_tokens = None
                        rebuilt = True
                elif exc.code == 400 and protocol == "anthropic_native" and rebuilds < MAX_PARAM_REBUILDS:
                    if include_temp and "temperature" in low:
                        include_temp = False
                        rebuilt = True
                    if "max_tokens" in low:
                        base_limit = effective_max_tokens or 16384
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < base_limit:
                            effective_max_tokens = parsed_limit
                            rebuilt = True
                if rebuilt:
                    rebuilds += 1
                    continue
                if is_retryable_http_error(exc) and attempt + 1 < bounded_attempts:
                    logger.warning(
                        "LLM HTTP %s (attempt %s/%s, timeout=%ss, model=%s)，准备重试",
                        exc.code,
                        attempt + 1,
                        bounded_attempts,
                        bounded_timeout,
                        self.model,
                    )
                    time.sleep(self.backoff_base_sec * (2**attempt))
                    attempt += 1
                    continue
                self._record_error(
                    exc,
                    attempts=attempt + 1,
                    timeout_sec=bounded_timeout,
                    status=exc.code,
                    detail=detail,
                )
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if is_retryable_http_error(exc) and attempt + 1 < bounded_attempts:
                    logger.warning(
                        "LLM 传输失败 %s (attempt %s/%s, timeout=%ss, model=%s)，准备重试",
                        type(exc).__name__,
                        attempt + 1,
                        bounded_attempts,
                        bounded_timeout,
                        self.model,
                    )
                    time.sleep(self.backoff_base_sec * (2**attempt))
                    attempt += 1
                    continue
                self._record_error(exc, attempts=attempt + 1, timeout_sec=bounded_timeout)
                raise
        raise ValueError("模型网关未返回有效响应。")

    def ping(self, *, timeout_sec: float = 35.0) -> Dict[str, Any]:
        """Single-shot, bounded connection test (never retried, never > 60s)."""
        started = time.perf_counter()
        api_key = self.resolve_api_key()
        if not api_key:
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"未配置 API 密钥（环境变量 {self.api_key_env} 为空），请在模型配置中填入密钥或切换本地 CLI / Mock。",
            }
        try:
            parsed, _, _, _ = self.call_json(
                '你是连接测试助手。严格只输出 JSON：{"ping":"ok"}。',
                '{"ping":"hello"}',
                timeout_sec=clamp_http_timeout(timeout_sec, default=35.0, maximum=60.0),
                max_attempts=1,
            )
            return {
                "ok": True,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": json.dumps(parsed, ensure_ascii=False)[:120],
                "error_message": "",
            }
        except urllib.error.HTTPError as exc:
            full_detail = str(getattr(exc, "_se_upstream_detail", "") or "")[:8192]
            if not full_detail:
                try:
                    full_detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:8192]
                except Exception:
                    pass
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"HTTP {exc.code}: {_preserve_error_tail(full_detail) or exc.reason}",
                "upstream_status": int(exc.code),
                "error_detail": full_detail,
            }
        except Exception as exc:
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": str(exc),
            }

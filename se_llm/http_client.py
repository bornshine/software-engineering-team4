"""Shared stateless HTTP LLM transport (OpenAI-compat, DeepSeek, Google Gemini, Anthropic, Magpie)."""

from __future__ import annotations

from se_llm.http_limits import gateway_slot, read_body
import json
import logging
import math
import os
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
# Hard ceiling on retry amplification so a mis-configured caller cannot multiply
# attempts across layers (shared transport must stay bounded).
MAX_HTTP_RETRIES = 4
_LOCAL_GATEWAY_LOCK = threading.Lock()
_LOCAL_GATEWAY_SEM: Optional[threading.Semaphore] = None
_LOCAL_GATEWAY_SEM_LIMIT: int = 0


def is_loopback_url(url: str) -> bool:
    """Return True if URL points to a local loopback host (bypass system proxy + rate-limit)."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def get_local_gateway_semaphore() -> threading.Semaphore:
    """Concurrency semaphore for local reverse proxies (e.g. Magpie), default 2."""
    global _LOCAL_GATEWAY_SEM, _LOCAL_GATEWAY_SEM_LIMIT
    raw = os.environ.get("MAGPIE_MAX_CONCURRENCY", "2").strip()
    try:
        limit = max(1, int(raw))
    except ValueError:
        limit = 2
    with _LOCAL_GATEWAY_LOCK:
        if _LOCAL_GATEWAY_SEM is None or _LOCAL_GATEWAY_SEM_LIMIT != limit:
            _LOCAL_GATEWAY_SEM = threading.Semaphore(limit)
            _LOCAL_GATEWAY_SEM_LIMIT = limit
        return _LOCAL_GATEWAY_SEM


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


def extract_usage_and_cost(raw_resp: Dict[str, Any], protocol: str, model: str) -> Tuple[int, int, float]:
    """Extract prompt/completion tokens and compute estimated USD cost across providers."""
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

    in_rate, out_rate = (2.0, 8.0)
    low_m = (model or "").lower()
    for prefix, rates in MODEL_PRICING_PER_1M.items():
        if prefix in low_m:
            in_rate, out_rate = rates
            break

    if prompt_tokens == 0 and completion_tokens == 0:
        return 0, 0, 0.01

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
    if api_key.strip():
        return api_key.strip()
    if api_key_env and os.environ.get(api_key_env, "").strip():
        return os.environ.get(api_key_env, "").strip()
    fallback = {
        "magpie": ("MAGPIE_API_KEY", "OPENAI_API_KEY"),
        "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "anthropic": ("ANTHROPIC_API_KEY",),
        "deepseek": ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
        "openai": ("OPENAI_API_KEY",),
    }
    for k in fallback.get(provider, ("OPENAI_API_KEY",)):
        v = os.environ.get(k, "").strip()
        if v:
            return v
    if provider == "magpie" or is_loopback_url(api_base):
        return "magpie"
    return ""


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
) -> Tuple[urllib.request.Request, str]:
    prov = (provider or "openai").strip().lower()
    raw_base = (api_base or "").strip().rstrip("/")

    if prov == "google" and (not raw_base or "openai" not in raw_base.lower()):
        base = raw_base or "https://generativelanguage.googleapis.com/v1beta"
        url = f"{base}/models/{model}:generateContent"
        gen_cfg: Dict[str, Any] = {"temperature": temperature, "responseMimeType": "application/json"}
        if max_tokens:
            gen_cfg["maxOutputTokens"] = max_tokens
        body = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": prompt_sys}]},
                "contents": [{"role": "user", "parts": [{"text": prompt_user}]}],
                "generationConfig": gen_cfg,
            }
        ).encode("utf-8")
        return (
            urllib.request.Request(
                url,
                data=body,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                method="POST",
            ),
            "google_native",
        )

    if prov == "anthropic" and not raw_base:
        body = json.dumps(
            {
                "model": model,
                "max_tokens": max_tokens or 4096,
                "temperature": temperature,
                "system": f"{prompt_sys}\n严格只输出合法 JSON 对象。",
                "messages": [{"role": "user", "content": prompt_user}],
            }
        ).encode("utf-8")
        return (
            urllib.request.Request(
                "https://api.anthropic.com/v1/messages",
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

    if prov == "magpie":
        base = raw_base or (os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE).rstrip("/")
    elif prov == "deepseek":
        base = raw_base or "https://api.deepseek.com/v1"
    else:
        base = raw_base or (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")

    req_payload: Dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompt_sys},
            {"role": "user", "content": prompt_user},
        ],
    }
    if reasoning_effort:
        req_payload["reasoning_effort"] = reasoning_effort
    if include_temperature:
        req_payload["temperature"] = temperature
    if max_tokens:
        req_payload["max_tokens"] = max_tokens
    if include_response_format:
        req_payload["response_format"] = {"type": "json_object"}
    body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    return (
        urllib.request.Request(
            f"{base}/chat/completions",
            data=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        ),
        "openai_compat",
    )


def extract_llm_content(raw: Dict[str, Any], protocol: str) -> str:
    if protocol == "google_native":
        parts = raw.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        return "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
    if protocol == "anthropic_native":
        blocks = raw.get("content", [])
        return "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
    msg = raw.get("choices", [{}])[0].get("message", {}) or {}
    content = msg.get("content")
    return "" if content is None else str(content)


def extract_llm_finish_reason(raw: Dict[str, Any], protocol: str) -> Optional[str]:
    if protocol == "google_native":
        cand = (raw.get("candidates") or [{}])[0]
        return cand.get("finishReason") if isinstance(cand, dict) else None
    if protocol == "anthropic_native":
        return raw.get("stop_reason")
    choice = (raw.get("choices") or [{}])[0]
    return choice.get("finish_reason") if isinstance(choice, dict) else None


def is_truncated_finish_reason(finish_reason: Any) -> bool:
    return str(finish_reason or "").strip().lower() in {"length", "max_tokens"}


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
        self.provider = (provider or "openai").strip().lower()
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.raw_api_base = (api_base or "").strip().rstrip("/")
        if self.provider == "magpie":
            default_base = os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE
            self.api_base = (self.raw_api_base or default_base).rstrip("/")
        else:
            self.api_base = (self.raw_api_base or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.api_key_env = api_key_env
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
                max_tokens=max_tokens,
            )
            use_local_sem = is_loopback_url(req.full_url)
            try:
                guard = gateway_slot(get_local_gateway_semaphore, bounded_timeout) if use_local_sem else nullcontext()
                with guard:
                    with open_http_request(req, timeout=bounded_timeout) as resp:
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
                pt, ct, cost = extract_usage_and_cost(raw, protocol, self.model)
                return parsed, pt, ct, cost
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:240]
                except Exception:
                    pass
                try:
                    exc.close()
                except Exception:
                    pass
                low = detail.lower()
                if exc.code == 400 and protocol == "openai_compat":
                    if include_reasoning and "reasoning_effort" in low:
                        include_reasoning = False
                        continue
                    rebuilt = False
                    if include_temp and "temperature" in low:
                        include_temp = False
                        rebuilt = True
                    if include_rf and any(k in low for k in ("response_format", "json_object", "unsupported", "invalid")):
                        if "temperature" not in low or "response_format" in low or "json_object" in low:
                            include_rf = False
                            rebuilt = True
                    if rebuilt:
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
                    exc, attempts=attempt + 1, timeout_sec=bounded_timeout, status=exc.code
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
            detail = ""
            try:
                detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:240]
            except Exception:
                pass
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"HTTP {exc.code}: {detail or exc.reason}",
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

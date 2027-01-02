from __future__ import annotations

from se_llm.http_limits import gateway_slot, read_body
import base64
import hashlib
import inspect
import json
import logging
import mimetypes
import os
import posixpath
import re
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .context import (
    BOOTSTRAP_SKELETON_REVIEW_NOTE,
    BOOTSTRAP_SKELETON_REVIEW_SCOPE,
    skeleton_review_context,
)
from .hashing import compute_file_sha256
from . import limits as _limits
from .limits import (
    L2_QA_FINAL_EXCERPT_TOTAL_CHARS,
    L2_QA_FINAL_TIER1_RESERVE_CHARS,
    L2_QA_MANAGED_FILE_MAX_READ_BYTES,
    L2_QA_RUNTIME_ENTRY_READ_CHARS,
    L2_QA_SVG_MAX_READ_BYTES,
    L2_QA_SVG_MAX_TEXT_LABELS,
    L2_QA_SVG_SUMMARY_SNIPPET_CHARS,
)
from .visual_review import (
    VisualReviewResult,
    build_visual_review_messages,
    normalize_image_attachment_to_block,
    parse_visual_review_response,
    prepare_visual_frame_attachments,
)
from .contract_checks import (
    apply_contract_strength,
    collect_contract_evidence,
    contract_strength_summary,
    evaluate_contract_items,
)
from . import integ_runtime_contract as _integ_contract
from .model_pool import normalize_model_bare_name
from .state_owner import safe_temp_dir
from .schemas import (
    FAILURE_CATEGORY_VALUES,
    HandoffBundle,
    Level1Report,
    Level2Report,
    OrchestratorError,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)
from .write_scope import is_path_allowed as _is_path_allowed
from se_llm import (
    DEFAULT_MAGPIE_API_BASE,
    clamp_http_timeout,
    extract_json_object,
    get_local_gateway_semaphore,
    is_retryable_http_error,
    is_loopback_url,
    open_http_request,
)
from se_llm.http_client import (
    DEFAULT_OPENAI_API_BASE,
    _ENDPOINT_PARAM_CAPS,
    _ENDPOINT_PARAM_CAPS_LOCK,
    build_messages_http_request,
    compute_retry_delay,
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    default_reasoning_guard_chars,
    get_endpoint_param_caps,
    is_vision_marked_unsupported,
    is_vision_unsupported_error,
    mark_stream_options_unsupported,
    mark_vision_capability,
    normalize_http_provider,
    normalize_llm_response_to_choices,
    parse_max_tokens_limit_from_error,
    read_openai_stream,
    resolve_provider_api_key,
    update_endpoint_param_caps,
)

# Logger name kept as the legacy "orchestrator.level2_qa" after the sink into
# se_contracts so existing log capture/assertions keep matching.
logger = logging.getLogger("orchestrator.level2_qa")


class L2QaUpstreamError(OSError):
    """Retryable transport-level failure carrying the real upstream error message.

    Subclasses ``OSError`` so the shared ``is_retryable_http_error`` check treats it
    as a transport failure (retry with backoff) instead of a non-retryable
    ``ValueError`` that silently swallowed the upstream error into empty content.
    """

    def __init__(
        self,
        message: str,
        *,
        upstream_message: str = "",
        reason: str = "transport_error",
        upstream_status: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.upstream_message = upstream_message or message
        self.reason = reason
        self.upstream_status = upstream_status
        self.retryable = True


def _clip_error_detail(value: Any, limit: int = 1200, *, tail_ratio: float = 0.7) -> str:
    """Keep both the head and (preferentially) the tail of long upstream errors."""
    text = str(value if value is not None else "").replace("\r\n", "\n").strip()
    if limit <= 0 or len(text) <= limit:
        return text
    marker = " …(截断)… "
    keep = max(0, limit - len(marker))
    if keep <= 0:
        return text[-limit:]
    head_len = int(keep * (1.0 - tail_ratio))
    tail_len = keep - head_len
    head = text[:head_len]
    tail = text[-tail_len:] if tail_len > 0 else ""
    return f"{head}{marker}{tail}"


def extract_upstream_error_message(error_obj: Any) -> str:
    """Pull a human-readable error message from common provider error shapes."""
    if error_obj is None:
        return ""
    if isinstance(error_obj, str):
        return error_obj.strip()
    if isinstance(error_obj, dict):
        for key in ("message", "error", "detail", "msg", "reason"):
            value = error_obj.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, (dict, list)):
                nested = extract_upstream_error_message(value)
                if nested:
                    return nested
        try:
            return json.dumps(error_obj, ensure_ascii=False)
        except Exception:
            return str(error_obj)
    if isinstance(error_obj, list):
        parts = [extract_upstream_error_message(item) for item in error_obj]
        return "; ".join(part for part in parts if part)
    return str(error_obj)


def _raise_if_upstream_error(data: Any) -> None:
    if not isinstance(data, dict):
        return
    error_obj = data.get("error")
    if not error_obj:
        return
    message = extract_upstream_error_message(error_obj) or _clip_error_detail(error_obj, 1000)
    status: Optional[int] = None
    if isinstance(error_obj, dict):
        for key in ("code", "status", "status_code"):
            value = error_obj.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                status = value
                break
            if isinstance(value, str) and value.strip().isdigit():
                status = int(value.strip())
                break
    raise L2QaUpstreamError(
        f"L2 QA 上游返回错误响应：{_clip_error_detail(message, 1200)}",
        upstream_message=_clip_error_detail(message, 4000),
        reason="transport_error",
        upstream_status=status,
    )

__all__ = [
    "logger",
    "L2_QA_TIMEOUT_DEFAULT_SEC",
    "L2_QA_TIMEOUT_MIN_SEC",
    "L2_QA_TIMEOUT_MAX_SEC",
    "L2_QA_MAX_ATTEMPTS_DEFAULT",
    "L2_QA_MAX_ATTEMPTS_HARD_CAP",
    "L2_QA_MAX_BACKOFF_SEC",
    "L2_QA_PROMPT_VERSION",
    "L2_QA_RULE_VERSION",
    "L2_QA_CACHE_SCHEMA_VERSION",
    "TEXT_ARTIFACT_SUFFIXES",
    "IMAGE_ARTIFACT_SUFFIXES",
    "get_l2_prompt_version",
    "get_l2_rule_version",
    "get_l2_rule_implementation_digest",
    "sanitize_l2_qa_config",
    "resolve_l2_qa_route",
    "resolve_l2_qa_call_settings",
    "should_require_spot_check",
    "collect_artifact_excerpts",
    "evaluate_l2_contract_grounding",
    "build_l2_review_messages",
    "run_level2_qa",
    "run_visual_vlm_review",
]

L2_QA_TIMEOUT_DEFAULT_SEC = 180.0
L2_QA_TIMEOUT_MIN_SEC = 5.0
L2_QA_TIMEOUT_MAX_SEC = 180.0
L2_QA_MAX_ATTEMPTS_DEFAULT = 2
L2_QA_MAX_ATTEMPTS_HARD_CAP = 4
L2_QA_MAX_BACKOFF_SEC = 10.0

# R-04：L2 复验复用的版本绑定。显式版本用于人工失效/灰度；prompt_digest 与
# rule_impl_digest 由实际构建的提示词、实际参与判定/接地的规则实现计算，避免
# “代码或提示词改了但忘了 bump 版本号”时静默复用旧结论。
L2_QA_PROMPT_VERSION = "l2-qa-prompt-v1"
L2_QA_RULE_VERSION = "l2-qa-rules-v1"
L2_QA_CACHE_SCHEMA_VERSION = "l2-qa-cache-v2"

_L2_QA_RULE_SOURCE_FUNCS = (
    "resolve_l2_qa_call_settings",
    "_call_l2_qa_model",
    "_normalize_qa_shape",
    "_read_l2_qa_response",
    "_validate_requirement_quote",
    "_normalize_findings",
    "_allocate_excerpt_budgets",
    "collect_artifact_excerpts",
    "_build_deterministic_checks",
    "_refute_package_script_claim",
    "_refute_missing_file_claim",
    "_refute_content_mismatch_claim",
    "_split_claim_clauses",
    "_apply_grounding_review",
    "build_l2_review_messages",
    "_coerce_verify_finding",
    "run_level2_qa",
    "evaluate_l2_contract_grounding",
    "_apply_l2_contract_gate",
    "_l2_is_test_file",
    "_l2_excerpt_budget",
    "evaluate_contract_items",
    "apply_contract_strength",
)

_L2_QA_SAFE_CONFIG_KEYS = {
    "api_key_env",
    "key_env",
    "max_tokens",
    "token_budget",
    "prompt_tokens",
    "completion_tokens",
}
_L2_QA_SENSITIVE_CONFIG_KEYS = {
    "api_key",
    "apikey",
    "key",
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "authorization",
    "proxy_authorization",
    "auth",
    "bearer",
    "cookie",
    "cookies",
    "set_cookie",
    "credential",
    "credentials",
    "private_key",
    "access_key",
    "secret_key",
    "signing_key",
    "signature",
    "headers",
}
_L2_QA_SENSITIVE_KEY_SUFFIXES = (
    "_api_key",
    "_apikey",
    "_secret",
    "_password",
    "_passwd",
    "_token",
    "_access_key",
    "_secret_key",
    "_private_key",
    "_credential",
    "_credentials",
    "_auth",
    "_signature",
    "_signing_key",
)
_L2_QA_SECRET_VALUE_PATTERNS = (
    (re.compile(r'(?i)("(?:api[_-]?key|token|secret|password|authorization)"\s*:\s*")[^"]*'), r'\1<redacted>'),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=\-]{6,}"), r"\1<redacted>"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{4,}"), "<redacted>"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{12,})\b"), "<redacted>"),
    (re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;&]+"), r"\1=<redacted>"),
    (re.compile(r"://[^/\s@]+@"), "://<redacted>@"),
)


def _l2_qa_revision_value(value: Any) -> str:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return str(value).strip()
    return ""


def get_l2_prompt_version(qa_config: Optional[Dict[str, Any]] = None) -> str:
    """Return the effective prompt revision: explicit config declaration or built-in."""
    cfg = qa_config if isinstance(qa_config, dict) else {}
    for key in ("qa_prompt_version", "prompt_version"):
        value = _l2_qa_revision_value(cfg.get(key))
        if value:
            return value
    return str(L2_QA_PROMPT_VERSION)


def get_l2_rule_version(qa_config: Optional[Dict[str, Any]] = None) -> str:
    """Return the effective QA decision-rule revision: explicit config or built-in."""
    cfg = qa_config if isinstance(qa_config, dict) else {}
    for key in ("qa_rule_version", "rule_version"):
        value = _l2_qa_revision_value(cfg.get(key))
        if value:
            return value
    return str(L2_QA_RULE_VERSION)


def get_l2_rule_implementation_digest() -> str:
    """Hash the source of the actual prompt/grounding/classification rule functions.

    A version constant alone can be forgotten when someone edits a rule. This
    digest changes automatically whenever the bound implementation changes, so
    an old L2 PASS cannot be silently reused under different decision logic.
    """
    namespace = globals()
    chunks: List[str] = []
    for name in _L2_QA_RULE_SOURCE_FUNCS:
        fn = namespace.get(name)
        try:
            source = inspect.getsource(fn) if fn is not None else f"<missing:{name}>"
        except (OSError, TypeError):
            source = f"<unavailable:{name}>"
        chunks.append(name + "\n" + source.replace("\r\n", "\n").replace("\r", "\n"))
    return hashlib.sha256("\n\n".join(chunks).encode("utf-8")).hexdigest()


def _redact_l2_qa_text(value: str) -> str:
    text = str(value)
    for pattern, replacement in _L2_QA_SECRET_VALUE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _is_sensitive_l2_qa_key(key: Any) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")
    if normalized in _L2_QA_SAFE_CONFIG_KEYS:
        return False
    if normalized in _L2_QA_SENSITIVE_CONFIG_KEYS:
        return True
    return normalized.endswith(_L2_QA_SENSITIVE_KEY_SUFFIXES)


def _sanitize_l2_qa_value(value: Any) -> Any:
    if isinstance(value, dict):
        sanitized: Dict[str, Any] = {}
        for key, item in value.items():
            key_text = _redact_l2_qa_text(str(key))
            if _is_sensitive_l2_qa_key(key):
                sanitized[key_text] = "<redacted>"
            else:
                sanitized[key_text] = _sanitize_l2_qa_value(item)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_l2_qa_value(item) for item in value]
    if isinstance(value, str):
        return _redact_l2_qa_text(value)
    return value


def sanitize_l2_qa_config(qa_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Return a credential-free, JSON-shaped copy of qa_config for hashing/audit.

    Secrets never enter the cache key input or the review audit. The key still
    binds every non-secret setting (model, fallback, endpoint, timeout/retries,
    runtime/deployment declarations), so a config change still invalidates reuse.
    """
    if not isinstance(qa_config, dict):
        return {}
    return _sanitize_l2_qa_value(qa_config)


def resolve_l2_qa_route(
    qa_config: Optional[Dict[str, Any]], *, is_mock_mode: bool = False
) -> Dict[str, Any]:
    """Resolve the effective QA route (provider/base/model/fallback/vision) once.

    Shared by ``run_level2_qa`` and cache-key construction so the route bound in
    the key is the same route the model call actually uses. ``api_base`` returned
    here may contain credentials from the environment; callers storing/auditing
    it must run it through ``_redact_l2_qa_text`` (or ``sanitize_l2_qa_config``).
    """
    cfg = qa_config if isinstance(qa_config, dict) else {}
    raw_model = str(cfg.get("model") or "").strip()
    raw_fallback = cfg.get("fallback_model")
    fallback_model = raw_fallback.strip() if isinstance(raw_fallback, str) else ""
    if is_mock_mode:
        if fallback_model == raw_model:
            fallback_model = ""
        return {
            "provider": "mock",
            "api_base": "",
            "model": raw_model,
            "fallback_model": fallback_model,
            "vision_enabled": False,
        }
    provider = str(cfg.get("provider") or "openai").strip().lower()
    raw_mode = str(cfg.get("mode") or "").strip().lower()
    raw_adapter = str(cfg.get("adapter") or "").strip().lower()
    raw_runtime = str(cfg.get("runtime") or "").strip().lower()
    if (
        raw_mode == "cli"
        or raw_adapter == "cli"
        or provider in _CLI_QA_PROVIDERS
        or raw_runtime in _CLI_QA_PROVIDERS
    ):
        runtime = (
            raw_runtime
            if raw_runtime in _CLI_QA_PROVIDERS
            else (provider if provider in _CLI_QA_PROVIDERS else (raw_runtime or provider))
        )
        if fallback_model == raw_model:
            fallback_model = ""
        return {
            "provider": provider if provider in _CLI_QA_PROVIDERS else runtime,
            "adapter": "cli",
            "runtime": runtime,
            "api_base": "",
            "model": raw_model,
            "fallback_model": fallback_model,
            "vision_enabled": False,
        }
    provider = normalize_http_provider(provider)
    # Magpie keeps its own gateway default; other providers never silently reuse
    # gpt-4o-mini (missing model is surfaced as a clear config error by callers).
    model_name = raw_model or ("auto/qwen4-max" if provider == "magpie" else "")
    if fallback_model == model_name or fallback_model == raw_model:
        fallback_model = ""
    raw_base = str(cfg.get("api_base") or "").strip()
    if raw_base:
        api_base = raw_base.rstrip("/")
    elif provider in ("magpie", "google", "anthropic", "deepseek", "ollama", "lmstudio"):
        api_base = default_api_base_for_provider(provider)
    else:
        api_base = (
            os.environ.get("QA_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or DEFAULT_OPENAI_API_BASE
        ).rstrip("/")
    return {
        "provider": provider,
        "api_base": api_base,
        "model": model_name,
        "fallback_model": fallback_model,
        "vision_enabled": bool(cfg.get("vision", True)),
    }


def resolve_l2_qa_call_settings(qa_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Resolve explicit bounded timeout / attempt / backoff settings for L2 QA model calls.

    Retry attempts are bounded once (no multiplicative layering): total attempts is
    min(api_backoff.max_retries + 1, max_attempts) and hard-capped at 4.
    """
    cfg = qa_config if isinstance(qa_config, dict) else {}
    timeout_sec = clamp_http_timeout(
        cfg.get("timeout_sec", L2_QA_TIMEOUT_DEFAULT_SEC),
        default=L2_QA_TIMEOUT_DEFAULT_SEC,
        minimum=L2_QA_TIMEOUT_MIN_SEC,
        maximum=L2_QA_TIMEOUT_MAX_SEC,
    )
    backoff = cfg.get("api_backoff") if isinstance(cfg.get("api_backoff"), dict) else {}
    try:
        max_retries = max(0, int(backoff.get("max_retries", L2_QA_MAX_ATTEMPTS_DEFAULT - 1)))
    except (TypeError, ValueError):
        max_retries = L2_QA_MAX_ATTEMPTS_DEFAULT - 1
    max_retries = min(max_retries, L2_QA_MAX_ATTEMPTS_HARD_CAP - 1)
    raw_cap = cfg.get("max_attempts", backoff.get("max_attempts", L2_QA_MAX_ATTEMPTS_DEFAULT))
    try:
        attempts_cap = int(raw_cap)
    except (TypeError, ValueError):
        attempts_cap = L2_QA_MAX_ATTEMPTS_DEFAULT
    attempts_cap = max(1, min(attempts_cap, L2_QA_MAX_ATTEMPTS_HARD_CAP))
    attempts = max(1, min(max_retries + 1, attempts_cap))
    try:
        base_sec = max(0.0, float(backoff.get("base_sec", 2.0)))
    except (TypeError, ValueError):
        base_sec = 2.0
    base_sec = min(base_sec, L2_QA_MAX_BACKOFF_SEC)
    raw_max_tokens = cfg.get("max_tokens")
    try:
        tokens = 24576 if raw_max_tokens is None else int(raw_max_tokens)
    except (TypeError, ValueError):
        tokens = 24576
    if tokens <= 0:
        tokens = 24576
    return {
        "max_tokens": min(tokens, 32768),
        "timeout_sec": timeout_sec,
        "attempts": attempts,
        "max_retries": max_retries,
        "base_sec": base_sec,
    }


def _normalize_qa_shape(parsed):
    obj = dict(parsed) if isinstance(parsed, dict) else {"result": parsed}
    list_response = False
    for _ in range(3):
        if any(k in obj for k in ("findings", "items", "results")):
            break
        key = next((k for k in ("result", "review", "data")
                    if isinstance(obj.get(k), (dict, list))), None)
        if not key:
            break
        inner = obj.pop(key)
        if isinstance(inner, list):
            list_response = True
            obj["findings"] = inner
            break
        obj = {**inner, **obj}
    for alias, key in (("verdict", "decision"), ("results", "findings"), ("items", "findings")):
        if alias in obj and key not in obj:
            obj[key] = obj[alias]
    rows = obj.get("findings")
    if isinstance(rows, list) and rows:
        rows = [dict(r, ac_id=r["ac"]) if isinstance(r, dict) and "ac" in r and "ac_id" not in r
                else r for r in rows]
        obj["findings"] = rows
        if list_response and "decision" not in obj and all(
            isinstance(r, dict) and isinstance(r.get("ac_id"), str) and r["ac_id"].strip()
            and str(r.get("result")).strip().upper() in ("PASS", "FAIL") for r in rows
        ):
            obj["decision"] = "FAIL" if any(
                r["result"].strip().upper() == "FAIL" for r in rows) else "PASS"
    return obj


def _qa_response_details(data, parsed):
    choice = (data.get("choices") or [{}])[0] or {}
    msg = choice.get("message") or {}
    content = msg.get("content") if isinstance(msg.get("content"), str) else ""
    return {"content_len": len(content), "finish_reason": choice.get("finish_reason"),
            "reasoning_len": choice.get("reasoning_len", len(msg.get("reasoning_content") or "")),
            "parsed_keys": [_redact_l2_qa_text(k) for k in parsed],
            "content_head": _redact_l2_qa_text(content)[:180]}


def _read_l2_qa_response(resp: Any, *, stream: bool, timeout: float = 180) -> Dict[str, Any]:
    """将 OpenAI SSE 增量还原为下游审阅、纠正流程使用的 message。

    流式路径委托共享 ``read_openai_stream``（按 chunk 刷新空闲超时、含推理失控/停滞护栏、
    严格中间行 JSON/choices 校验及普通 JSON 自动回退）；非流式路径直接整包读取。
    """
    if stream:
        idle_sec = max(0.1, float(timeout or 180.0))
        outcome = read_openai_stream(
            resp,
            idle_timeout_sec=idle_sec,
            reasoning_guard_seconds=min(idle_sec, 180.0),
            reasoning_guard_chars=default_reasoning_guard_chars(),
            reasoning_stall_seconds=45.0,
            strict_mid_stream_json=True,
            strict_choices_schema=True,
            allow_incomplete_read=True,
            plain_json_fallback=True,
        )
        if outcome.timed_out:
            raise TimeoutError("L2 QA 流式响应读取超时")
        if outcome.reasoning_runaway:
            raise TimeoutError("L2 QA 模型推理失控/停滞，未在限定窗口内产出内容")
        if outcome.too_large:
            raise ConnectionError("HTTP response exceeds byte limit")
        if isinstance(outcome.raw, dict):
            _raise_if_upstream_error(outcome.raw)
        if outcome.error_message:
            raise L2QaUpstreamError(
                f"L2 QA SSE 返回错误事件：{_clip_error_detail(outcome.error_message, 1200)}",
                upstream_message=_clip_error_detail(outcome.error_message, 4000),
                reason="transport_error",
            )
        if not isinstance(outcome.raw, dict):
            raise ValueError("L2 QA 模型响应不是 JSON 对象")
        parsed = outcome.raw
        choices = parsed.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            choice = dict(choices[0])
            choice["finish_reason"] = outcome.finish_reason
            if outcome.reasoning_chars and "reasoning_len" not in choice:
                choice["reasoning_len"] = outcome.reasoning_chars
            out: Dict[str, Any] = dict(parsed)
            out["choices"] = [choice, *choices[1:]]
            return out
        return parsed

    try:
        body = read_body(resp, timeout)
    except IncompleteRead as exc:
        if not exc.partial:
            raise
        body = exc.partial

    parsed = json.loads(body.decode("utf-8"))
    _raise_if_upstream_error(parsed)
    return parsed


_CLI_QA_PROVIDERS = ("agy-cli", "gemini-cli", "claude-cli", "codex-cli")


def _messages_to_cli_prompt(messages: List[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    system_parts: List[str] = []
    conv_messages: List[Dict[str, Any]] = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().lower()
        content = msg.get("content")
        if isinstance(content, list):
            text_parts = [
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            content_text = "\n".join(p for p in text_parts if p)
        else:
            content_text = str(content or "")
        if role == "system":
            if content_text.strip():
                system_parts.append(content_text.strip())
        else:
            conv_messages.append({"role": role, "content": content_text})
    system_prompt = "\n\n".join(system_parts) or "你是独立 QA 审阅员，请严格按要求返回合法 JSON 对象。"
    return system_prompt, {"messages": conv_messages}


def _call_l2_qa_cli_model(
    model_name: str,
    *,
    runtime: str,
    key_env: str,
    api_key: str,
    messages: List[Dict[str, Any]],
    timeout_sec: float,
    attempts: int,
    base_sec: float,
) -> Tuple[Dict[str, Any], int]:
    """Bounded headless CLI call loop returning an OpenAI-compatible choices payload."""
    import se_llm.cli_client as _cli_client_mod

    system_prompt, user_payload = _messages_to_cli_prompt(messages)
    client = _cli_client_mod.CliLlmClient(
        runtime=runtime,
        model=model_name,
        api_key_env=key_env,
        api_key=api_key or None,
    )
    total_attempts = max(1, int(attempts))
    requests_made = 0
    last_error = ""
    for attempt_index in range(total_attempts):
        requests_made += 1
        with safe_temp_dir(prefix="se-l2-qa-cli-") as cli_cwd:
            res = client.invoke(
                "l2_qa",
                system_prompt,
                user_payload,
                timeout_sec=max(15, int(timeout_sec)),
                cwd=cli_cwd,
            )
        if res.ok:
            if isinstance(res.payload, dict):
                content_text = json.dumps(res.payload, ensure_ascii=False)
            else:
                content_text = str(res.raw_text or "")
            return {
                "choices": [
                    {
                        "message": {"content": content_text},
                        "finish_reason": "stop",
                    }
                ]
            }, requests_made
        last_error = str(res.error_message or f"{runtime} 调用失败")
        if attempt_index + 1 < total_attempts:
            time.sleep(min(max(0.0, float(base_sec)) * (2 ** attempt_index), L2_QA_MAX_BACKOFF_SEC))
            continue
    reason = "timeout" if "超时" in last_error else "cli_error"
    raise OrchestratorError(
        "ERR_L2_QA_MODEL_FAILED",
        f"L2 QA CLI ({runtime}) 调用失败（{model_name}）：{last_error}",
        {
            "provider": runtime,
            "adapter": "cli",
            "model": model_name,
            "attempts": requests_made,
            "timeout_sec": timeout_sec,
            "error_type": "qa_transport_error",
            "verdict": "NO_VERDICT",
            "reason": reason,
        },
    )


_L2_QA_MAX_FORMAT_REBUILDS = 4


def _get_endpoint_caps(provider: str, api_base: str, model_name: str) -> Dict[str, Any]:
    return get_endpoint_param_caps(provider, api_base, model_name)


def _update_endpoint_caps(provider: str, api_base: str, model_name: str, **updates: Any) -> None:
    update_endpoint_param_caps(provider, api_base, model_name, **updates)


def _extract_max_tokens_cap(error_text: str) -> Optional[int]:
    return parse_max_tokens_limit_from_error(error_text)


def _swap_max_tokens_key(req: urllib.request.Request) -> urllib.request.Request:
    payload = json.loads((req.data or b"{}").decode("utf-8"))
    if isinstance(payload, dict) and "max_tokens" in payload:
        payload["max_completion_tokens"] = payload.pop("max_tokens")
    return urllib.request.Request(
        req.full_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=dict(req.header_items()),
        method=req.get_method(),
    )


def _messages_contain_images(messages: Sequence[Dict[str, Any]]) -> bool:
    for msg in messages or ():
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and str(item.get("type") or "").strip().lower() == "image_url":
                    return True
    return False


def _call_l2_qa_model(
    model_name: str,
    *,
    api_base: str,
    api_key: str,
    messages: List[Dict[str, Any]],
    timeout_sec: float,
    attempts: int,
    base_sec: float,
    stream: bool = False,
    max_tokens: int = 24576,
    provider: str = "openai",
    temperature: float = 0.1,
) -> Tuple[Dict[str, Any], int]:
    """Single bounded L2 QA HTTP call loop. Every loop iteration is one real request.

    Supports OpenAI-compatible gateways (OpenAI / DeepSeek / Magpie / Ollama / LM Studio / custom),
    native Google Gemini REST (``:generateContent``), and native Anthropic Messages REST (``/v1/messages``).
    Native Google/Anthropic calls gracefully fall back to non-stream JSON responses.
    """
    prov = normalize_http_provider(provider)
    caps = _get_endpoint_caps(prov, api_base, model_name)
    with_rf = not bool(caps.get("no_rf"))
    with_temp = not bool(caps.get("no_temp"))
    with_reasoning = not bool(caps.get("no_reasoning"))
    use_stream = bool(stream) and not bool(caps.get("no_stream"))
    with_stream_options = not bool(caps.get("no_stream_options"))
    use_max_completion_tokens = bool(caps.get("use_max_completion_tokens"))
    effective_max_tokens = int(max_tokens)
    cached_cap = caps.get("max_tokens_cap")
    if isinstance(cached_cap, int) and cached_cap > 0 and effective_max_tokens > cached_cap:
        effective_max_tokens = cached_cap

    total_attempts = max(1, int(attempts))
    attempt_index = 0
    format_rebuilds = 0
    last_failure: Dict[str, Any] = {}
    requests_made = 0
    is_glm = normalize_model_bare_name(model_name).startswith("glm")
    while attempt_index < total_attempts:
        requests_made += 1
        # max_tokens 必须显式给足：服务端默认上限会截断长 findings JSON
        # （Unterminated string），QA 结论整包作废（2026-12-20 真跑实证）。
        reasoning_effort: Optional[str] = None
        if with_reasoning:
            # glm 系只认 low/high/max 且默认推理易超时：直接 low；
            # 其余模型 none。400 不兼容时下方去参重建兜底。
            reasoning_effort = "low" if is_glm else "none"
        req, protocol = build_messages_http_request(
            provider=prov,
            model=model_name,
            api_key=api_key,
            messages=messages,
            api_base=api_base,
            include_response_format=with_rf,
            include_temperature=with_temp,
            reasoning_effort=reasoning_effort,
            temperature=float(temperature),
            max_tokens=effective_max_tokens,
            stream=use_stream,
            include_stream_options=with_stream_options,
        )
        if protocol == "openai_compat" and use_max_completion_tokens:
            req = _swap_max_tokens_key(req)
        use_local_sem = is_loopback_url(req.full_url)
        try:
            guard = (
                gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), timeout_sec)
                if use_local_sem
                else nullcontext()
            )
            with guard:
                with open_http_request(req, timeout=timeout_sec) as resp:
                    if protocol == "openai_compat":
                        raw = _read_l2_qa_response(resp, stream=use_stream, timeout=timeout_sec)
                    else:
                        raw = json.loads(read_body(resp, timeout_sec).decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("L2 QA 模型响应不是 JSON 对象")
            _raise_if_upstream_error(raw)
            if protocol != "openai_compat":
                raw = normalize_llm_response_to_choices(raw, protocol)
            return raw, requests_made
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")
            except Exception as read_exc:
                logger.debug("L2 QA HTTPError body read failed: %s", read_exc)
            try:
                exc.close()
            except Exception as close_exc:
                logger.debug("L2 QA HTTPError close failed: %s", close_exc)
            low = detail.lower()
            if _messages_contain_images(messages) and is_vision_unsupported_error(exc.code, detail or str(exc.reason)):
                mark_vision_capability(prov, api_base, model_name, supported=False)
                raise OrchestratorError(
                    "ERR_L2_QA_VISION_UNSUPPORTED",
                    f"L2 QA 模型 {model_name} 不支持多模态图像输入（HTTP {exc.code}）",
                    {
                        "reason": "vision_unsupported",
                        "provider": prov,
                        "model": model_name,
                        "api_base": _redact_l2_qa_text(api_base),
                        "upstream_status": int(exc.code),
                        "attempts": requests_made,
                        "upstream_detail": _clip_error_detail(
                            detail or str(exc.reason),
                            int(_limits.L2_QA_ERROR_DETAIL_CHARS),
                        ),
                    },
                ) from None
            rebuilt = False
            cap_updates: Dict[str, Any] = {}
            if exc.code == 400:
                if protocol == "openai_compat":
                    if with_reasoning and ("reasoning_effort" in low or ("reasoning" in low and ("effort" in low or "unsupported" in low or "unknown" in low))):
                        # glm 等模型不接受 reasoning_effort=none（只认
                        # low/high/max）：去掉该参数重建请求，不降判卷标准。
                        with_reasoning = False
                        cap_updates["no_reasoning"] = True
                        rebuilt = True
                    if with_temp and "temperature" in low:
                        with_temp = False
                        cap_updates["no_temp"] = True
                        rebuilt = True
                    if with_rf and any(k in low for k in ("response_format", "json_object", "structured_output", "structured output", "json_schema")):
                        with_rf = False
                        cap_updates["no_rf"] = True
                        rebuilt = True
                    stream_options_mentioned = (
                        "stream_options" in low
                        or "include_usage" in low
                        or "include usage" in low
                    )
                    if use_stream and stream_options_mentioned:
                        mark_stream_options_unsupported(prov, api_base, model_name)
                        with_stream_options = False
                        cap_updates["no_stream_options"] = True
                        rebuilt = True
                    if (
                        use_stream
                        and not stream_options_mentioned
                        and re.search(r"\bstream(?:ing)?\b", low)
                    ):
                        use_stream = False
                        cap_updates["no_stream"] = True
                        rebuilt = True
                    if not use_max_completion_tokens and "max_completion_tokens" in low:
                        use_max_completion_tokens = True
                        cap_updates["use_max_completion_tokens"] = True
                        rebuilt = True
                    elif ("max_tokens" in low or "max_completion_tokens" in low) and effective_max_tokens > 1024:
                        parsed_cap = _extract_max_tokens_cap(low)
                        new_limit = parsed_cap if (parsed_cap is not None and parsed_cap < effective_max_tokens) else max(1024, effective_max_tokens // 2)
                        if new_limit < effective_max_tokens:
                            effective_max_tokens = new_limit
                            cap_updates["max_tokens_cap"] = new_limit
                            rebuilt = True
                elif protocol == "google_native":
                    if with_temp and "temperature" in low:
                        with_temp = False
                        cap_updates["no_temp"] = True
                        rebuilt = True
                    if with_rf and any(k in low for k in ("responsemimetype", "response_mime_type", "json_mode")):
                        with_rf = False
                        cap_updates["no_rf"] = True
                        rebuilt = True
                elif protocol == "anthropic_native":
                    if with_temp and "temperature" in low:
                        with_temp = False
                        cap_updates["no_temp"] = True
                        rebuilt = True
                    if "max_tokens" in low and effective_max_tokens > 1024:
                        parsed_cap = _extract_max_tokens_cap(low)
                        new_limit = parsed_cap if (parsed_cap is not None and parsed_cap < effective_max_tokens) else max(1024, effective_max_tokens // 2)
                        if new_limit < effective_max_tokens:
                            effective_max_tokens = new_limit
                            cap_updates["max_tokens_cap"] = new_limit
                            rebuilt = True
            last_failure = {
                "reason": "http_error",
                "upstream_status": exc.code,
                "error_type": "HTTPError",
                "message": f"HTTP {exc.code}: {_clip_error_detail(detail or str(exc.reason), 1200)}",
            }
            if detail:
                last_failure["upstream_detail"] = _clip_error_detail(detail, 4000)
            if rebuilt and format_rebuilds < _L2_QA_MAX_FORMAT_REBUILDS:
                if cap_updates:
                    _update_endpoint_caps(prov, api_base, model_name, **cap_updates)
                format_rebuilds += 1
                logger.warning(
                    "L2 QA HTTP 400 参数不兼容重建 %s/%s（provider=%s, model=%s, caps=%s, %s）。",
                    format_rebuilds,
                    _L2_QA_MAX_FORMAT_REBUILDS,
                    prov,
                    model_name,
                    sorted(cap_updates.keys()),
                    _clip_error_detail(last_failure["message"], 600),
                )
                continue
            retryable = is_retryable_http_error(exc)
            if retryable and attempt_index + 1 < total_attempts:
                logger.warning(
                    "L2 QA 模型请求第 %s/%s 次失败（provider=%s, model=%s, %s），将重试。",
                    attempt_index + 1,
                    total_attempts,
                    prov,
                    model_name,
                    _clip_error_detail(last_failure["message"], 600),
                )
                time.sleep(
                    compute_retry_delay(
                        attempt_index, exc, base_sec=base_sec, max_sec=L2_QA_MAX_BACKOFF_SEC
                    )
                )
                attempt_index += 1
                continue
            break
        except (urllib.error.URLError, TimeoutError, HTTPException, OSError, ValueError) as exc:
            if isinstance(exc, L2QaUpstreamError):
                reason = exc.reason or "transport_error"
            elif isinstance(exc, urllib.error.URLError) and isinstance(getattr(exc, "reason", None), TimeoutError):
                reason = "timeout"
            elif isinstance(exc, TimeoutError):
                reason = "timeout"
            elif isinstance(exc, ValueError):
                reason = "response_error"
            elif isinstance(exc, urllib.error.URLError):
                reason = "connection_error"
            else:
                reason = "transport_error"
            last_failure = {
                "reason": reason,
                "error_type": type(exc).__name__,
                "message": (
                    "请求超时" if reason == "timeout" else _clip_error_detail(str(exc), 1200)
                ),
            }
            if isinstance(exc, L2QaUpstreamError):
                last_failure["upstream_detail"] = _clip_error_detail(exc.upstream_message, 4000)
                if exc.upstream_status is not None:
                    last_failure["upstream_status"] = exc.upstream_status
            retryable = bool(getattr(exc, "retryable", True)) and is_retryable_http_error(exc)
            if retryable and attempt_index + 1 < total_attempts:
                logger.warning(
                    "L2 QA 模型请求第 %s/%s 次失败（provider=%s, model=%s, %s），将重试。",
                    attempt_index + 1,
                    total_attempts,
                    prov,
                    model_name,
                    _clip_error_detail(last_failure["message"], 600),
                )
                time.sleep(
                    compute_retry_delay(
                        attempt_index, exc, base_sec=base_sec, max_sec=L2_QA_MAX_BACKOFF_SEC
                    )
                )
                attempt_index += 1
                continue
            break
    failure = last_failure or {"reason": "unknown", "error_type": "Error", "message": "模型调用失败"}
    details: Dict[str, Any] = {
        "provider": "l2_qa",
        "upstream_provider": prov,
        "model": model_name,
        "attempts": requests_made,
        "verdict": "NO_VERDICT",
        "timeout_sec": timeout_sec,
        "reason": failure.get("reason"),
        "error_type": failure.get("error_type"),
        "upstream_message": failure.get("message"),
    }
    if failure.get("upstream_status") is not None:
        details["upstream_status"] = failure["upstream_status"]
    if failure.get("upstream_detail") is not None:
        details["upstream_detail"] = failure["upstream_detail"]
    message = (
        f"L2 QA 模型 {model_name} 调用失败（{failure.get('reason')}，已尝试 {requests_made} 次，"
        f"单次超时 {timeout_sec:g}s）：{failure.get('message')}"
    )
    raise OrchestratorError("ERR_L2_QA_MODEL_FAILED", message, details)

TEXT_ARTIFACT_SUFFIXES = {
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".py",
    ".json",
    ".yaml",
    ".yml",
    ".svg",
    ".md",
    ".txt",
    ".css",
    ".html",
    ".gd",
    ".godot",
    ".tscn",
    ".cs",
}
IMAGE_ARTIFACT_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def should_require_spot_check(
    kind: TaskKind,
    config: Dict[str, Any],
    *,
    artifact_paths: Optional[Sequence[str]] = None,
    image_blocks: Optional[Sequence[Any]] = None,
) -> bool:
    """§8.4：默认 AUD 开启人工抽检；未配置视觉模型或 ART 仅含 SVG 且未附光栅预览图时自动加入人工抽检。"""
    spot_list = list(config.get("policy", {}).get("human_spot_check", ["AUD"]))
    if kind.value in spot_list:
        return True
    if kind == TaskKind.ART:
        # 真实配置位于 qa_verifier；兼容旧键 workers.ROLE_QA_INTEG。
        qa_cfg = config.get("qa_verifier")
        if not isinstance(qa_cfg, dict):
            qa_cfg = (config.get("workers") or {}).get("ROLE_QA_INTEG", {}) or {}
        # 未显式配置视觉模型（vision=true）时 ART 自动加入人工抽检。
        has_vision = bool(qa_cfg.get("vision", False))
        if not has_vision:
            return True
        # 即使配置了 vision=true，IMAGE_ARTIFACT_SUFFIXES 不含 .svg：
        # 当调用方提供产物路径或视觉附件且产物仅含 SVG（无任何实际光栅预览图送入视觉模型）时，
        # 不得误判“已由视觉模型审图”而静默跳过抽检。
        if artifact_paths is not None or image_blocks is not None:
            has_attached_images = bool(image_blocks)
            if not has_attached_images:
                if artifact_paths is None:
                    return True
                suffixes = {Path(str(p)).suffix.lower() for p in artifact_paths if str(p).strip()}
                has_raster = bool(suffixes & IMAGE_ARTIFACT_SUFFIXES)
                has_svg = ".svg" in suffixes
                if has_svg and not has_raster:
                    return True
    return False


def _validate_requirement_quote(quote: str | None, bundle: HandoffBundle) -> bool:
    """§8.3：判定 REQUIREMENT_DEFECT 的引用原文必须逐字出现在交接包原文中（代码校验）。"""
    if not quote or not quote.strip():
        return False
    norm_q = quote.strip().replace("\r\n", "\n")
    return any(norm_q in txt for txt in bundle.raw_searchable_texts)


def _normalize_findings(
    findings: List[VerifyFinding],
    bundle: HandoffBundle,
    *,
    allowed_upstream_ids: Optional[set[str]] = None,
) -> Tuple[List[VerifyFinding], str]:
    normalized: List[VerifyFinding] = []
    extra_notes: List[str] = []
    for f in findings:
        suspect = f.suspect_upstream_task_id
        if suspect and allowed_upstream_ids is not None and suspect not in allowed_upstream_ids:
            extra_notes.append(f"{f.ac_id}: 忽略非上游依赖的 suspect_upstream_task_id={suspect}。")
            suspect = None

        if f.result == "FAIL" and f.defect_type == "REQUIREMENT_DEFECT":
            if not _validate_requirement_quote(f.requirement_quote, bundle):
                f = VerifyFinding(
                    ac_id=f.ac_id,
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence=f.evidence,
                    requirement_quote=f.requirement_quote,
                    fix_hint=f.fix_hint or "QA 未能给出有效原文引用，按实现缺陷打回重做。",
                    suspect_upstream_task_id=suspect,
                    failure_category=f.failure_category,
                    failing_symbol_or_path=f.failing_symbol_or_path,
                )
                extra_notes.append(f"{f.ac_id}: REQUIREMENT_DEFECT 缺少有效原文逐字引用，系统强制降级为 IMPLEMENTATION。")
            elif suspect != f.suspect_upstream_task_id:
                f = f.model_copy(update={"suspect_upstream_task_id": suspect})
        elif suspect != f.suspect_upstream_task_id:
            f = f.model_copy(update={"suspect_upstream_task_id": suspect})
        normalized.append(f)
    return normalized, " ".join(extra_notes)


# ---------------------------------------------------------------------------
# 单包/单组合流 L2 QA 跨写域归责确定性护栏（通用，无项目特判）
# ---------------------------------------------------------------------------


_L2_FAILING_PATH_LINE_RE = re.compile(r"(?::\d+){1,2}$")


def _l2_failing_path_candidates(value: Any) -> List[str]:
    """Normalize a failing_symbol_or_path into repo-relative path candidates.

    Supports ``res://`` prefix removal, ``\\`` -> ``/``, ``:line``/``:line:col``
    and ``::symbol`` suffix stripping. Free-form prose / non-path symbols return
    an empty list so callers never treat a vague symbol as a repo file.
    """
    if not isinstance(value, str):
        return []
    raw = value.strip().strip("`'\"")
    if not raw or any(ch.isspace() for ch in raw):
        return []
    text = raw
    res_scheme = text.lower().startswith("res://")
    if res_scheme:
        text = text[6:]
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if "::" in text:
        text = text.split("::", 1)[0]
    text = _L2_FAILING_PATH_LINE_RE.sub("", text)
    text = text.strip().rstrip(".,;")
    if not text or text.startswith("../") or "/../" in text or text.endswith("/.."):
        return []
    if ":" in text:
        return []
    candidates: List[str] = []
    if res_scheme and not text.startswith("game/"):
        candidates.append("game/" + text)
    candidates.append(text)
    seen: List[str] = []
    for item in candidates:
        if item not in seen:
            seen.append(item)
    return seen


def normalize_l2_failing_path(value: Any, workdir: Optional[Path] = None) -> Optional[str]:
    """Resolve a finding's failing_symbol_or_path to a real repo file path.

    When ``workdir`` is provided the returned path MUST exist as a file in the
    candidate worktree (fail-closed: hallucinated paths stay blocking).
    """
    candidates = _l2_failing_path_candidates(value)
    if not candidates:
        return None
    if workdir is None:
        return candidates[0]
    root = Path(workdir)
    for candidate in candidates:
        try:
            if (root / candidate).is_file():
                return candidate
        except OSError:
            continue
    return None


def _l2_path_in_scope(
    path: str,
    write_scope: Optional[List[str]],
    changed_paths: Optional[List[str]],
) -> bool:
    normalized = str(path or "").replace("\\", "/")
    if not normalized:
        return False
    changed = {
        str(item).replace("\\", "/").strip().casefold()
        for item in (changed_paths or [])
        if str(item or "").strip()
    }
    if normalized.casefold() in changed:
        return True
    scopes = [str(item) for item in (write_scope or []) if str(item or "").strip()]
    if _is_path_allowed(normalized, scopes):
        return True
    lowered = normalized.casefold()
    lowered_scopes = [item.replace("\\", "/").casefold() for item in scopes]
    return bool(lowered_scopes) and _is_path_allowed(lowered, lowered_scopes)


def _l2_published_groups(published_plan: Any) -> Dict[str, Any]:
    if not isinstance(published_plan, dict):
        return {}
    groups = published_plan.get("groups")
    if isinstance(groups, dict):
        return groups
    if published_plan and all(isinstance(v, dict) for v in published_plan.values()):
        if any(
            isinstance(v, dict)
            and any(key in v for key in ("group_id", "task_ids", "item_policies"))
            for v in published_plan.values()
        ):
            return published_plan
    return {}


_L2_SKELETON_GROUP_KINDS = ("bootstrap", "tech", "scaffold", "foundation")


def _l2_is_skeleton_group(group_id: str, entry: Any) -> bool:
    """True for bootstrap/tech skeleton groups that carry broad ``game/`` scope."""
    if isinstance(entry, dict):
        kind = str(entry.get("group_kind") or "").strip().lower()
        if kind in _L2_SKELETON_GROUP_KINDS:
            return True
    gid = str(group_id or "").strip().upper()
    if not gid:
        return False
    return gid == "TG-BOOTSTRAP-TECH" or "BOOTSTRAP" in gid


def _l2_owner_group_for_finding(
    failing_path: str,
    suspect_upstream_task_id: Optional[str],
    *,
    current_group_id: Optional[str],
    published_plan: Any,
) -> Optional[str]:
    groups = _l2_published_groups(published_plan)
    if not groups:
        return None
    current = str(current_group_id or "")
    suspect = str(suspect_upstream_task_id or "").strip()
    if suspect:
        for gid, entry in groups.items():
            if not isinstance(entry, dict):
                continue
            group_id = str(entry.get("group_id") or gid)
            if current and group_id == current:
                continue
            task_ids = {str(t) for t in (entry.get("task_ids") or []) if str(t)}
            policy_ids = {
                str(key) for key in (entry.get("item_policies") or {})
                if isinstance(entry.get("item_policies"), dict)
            }
            if suspect in task_ids or suspect in policy_ids:
                return group_id
    normalized_path = (
        normalize_l2_failing_path(failing_path)
        or _norm_rel_path(failing_path)
    )
    if not normalized_path:
        return None
    group_scores: Dict[str, int] = {}
    skeleton_flags: Dict[str, bool] = {}

    def _scope_score(scope: str) -> int:
        scope_text = str(scope or "").strip()
        if not scope_text:
            return 0
        if not _l2_path_in_scope(normalized_path, [scope_text], []):
            return 0
        norm_scope = scope_text.replace("\\", "/").strip()
        while norm_scope.startswith("./"):
            norm_scope = norm_scope[2:]
        norm_scope = norm_scope.lstrip("/")
        body = norm_scope.rstrip("/")
        if not body:
            return 0
        if normalized_path == body and not norm_scope.endswith("/"):
            # Exact file match outranks any directory prefix.
            return 1_000_000 + len(body)
        return len(body)

    for gid, entry in groups.items():
        if not isinstance(entry, dict):
            continue
        group_id = str(entry.get("group_id") or gid)
        if current and group_id == current:
            continue
        skeleton_flags[group_id] = _l2_is_skeleton_group(group_id, entry)
        scopes: List[str] = []
        raw_entry_scope = entry.get("write_scope") or entry.get("writable_paths")
        if isinstance(raw_entry_scope, (list, tuple)):
            scopes.extend(str(item) for item in raw_entry_scope if str(item or "").strip())
        policies = entry.get("item_policies")
        if isinstance(policies, dict):
            for policy in policies.values():
                if not isinstance(policy, dict):
                    continue
                raw_scope = policy.get("write_scope") or policy.get("writable_paths")
                if isinstance(raw_scope, (list, tuple)):
                    scopes.extend(str(item) for item in raw_scope if str(item or "").strip())
        best = max((_scope_score(scope) for scope in scopes), default=0)
        if best > 0:
            group_scores[group_id] = max(best, group_scores.get(group_id, 0))
    if not group_scores:
        return None
    non_skeleton = {
        gid: score for gid, score in group_scores.items()
        if not skeleton_flags.get(gid)
    }
    # Skeleton/bootstrap groups hold broad scopes (e.g. ``game/``): when a
    # real business group also matches, always attribute to the business group.
    candidates = non_skeleton or group_scores
    top_score = max(candidates.values())
    winners = [gid for gid, score in candidates.items() if score == top_score]
    if len(winners) == 1:
        return winners[0]
    return None


def classify_single_package_l2_finding(
    finding: Any,
    *,
    workdir: Optional[Path],
    group_write_scope: Optional[List[str]],
    package_changed_paths: Optional[List[str]],
    group_task_ids: Any = (),
    current_group_id: Optional[str] = None,
    published_plan: Any = None,
) -> Dict[str, Any]:
    """Deterministically classify one single-package L2 QA finding.

    Only a FAIL finding whose ``failing_symbol_or_path`` resolves to a real
    repository file OUTSIDE this group's write scope and OUTSIDE the package's
    declared changed paths is diverted as a cross-scope upstream observation.
    Everything ambiguous (no path, non-repo path, in-scope/changed path,
    REQUIREMENT_DEFECT, suspect owned by this group) stays blocking.
    """
    if isinstance(finding, dict):
        def _get(key: str, default: Any = None) -> Any:
            return finding.get(key, default)
    else:
        def _get(key: str, default: Any = None) -> Any:
            return getattr(finding, key, default)

    defect_type = str(_get("defect_type") or "").strip().upper()
    failure_category = str(
        _get("failure_category") or _get("category") or ""
    ).strip().upper()
    suspect = str(_get("suspect_upstream_task_id") or "").strip() or None
    raw_path = _get("failing_symbol_or_path")
    result: Dict[str, Any] = {
        "cross_scope_upstream": False,
        "reason": "",
        "failing_path": None,
        "suspect_upstream_task_id": suspect,
        "owner_group_id": None,
        "record": None,
    }
    if defect_type == "REQUIREMENT_DEFECT" or failure_category == "REQUIREMENT_DEFECT":
        result["reason"] = "requirement_defect"
        return result
    if workdir is None:
        result["reason"] = "workdir_missing"
        return result
    if not isinstance(raw_path, str) or not raw_path.strip():
        result["reason"] = "missing_failing_path"
        return result
    normalized = normalize_l2_failing_path(raw_path, workdir=workdir)
    if not normalized:
        result["reason"] = "not_repo_file"
        return result
    result["failing_path"] = normalized
    current_tasks = {str(t) for t in (group_task_ids or []) if str(t)}
    if suspect and suspect in current_tasks:
        result["reason"] = "suspect_in_current_group"
        return result
    if _l2_path_in_scope(normalized, group_write_scope, package_changed_paths):
        result["reason"] = "in_current_group_scope"
        return result
    scopes = [str(item) for item in (group_write_scope or []) if str(item or "").strip()]
    if not scopes and not (suspect and suspect not in current_tasks):
        result["reason"] = "scope_unknown"
        return result
    owner_group = _l2_owner_group_for_finding(
        normalized,
        suspect,
        current_group_id=current_group_id,
        published_plan=published_plan,
    )
    result.update(
        cross_scope_upstream=True,
        reason="cross_scope_upstream",
        owner_group_id=owner_group,
    )
    result["record"] = {
        "ac_id": str(_get("ac_id") or ""),
        "failing_symbol_or_path": str(raw_path),
        "failing_path": normalized,
        "suspect_upstream_task_id": suspect,
        "owner_group_id": owner_group,
        "evidence": str(_get("evidence") or ""),
        "fix_hint": str(_get("fix_hint") or ""),
        "defect_type": defect_type or None,
        "failure_category": failure_category or None,
    }
    return result


def l2_group_write_scope(session: Any, group_entry: Dict[str, Any]) -> List[str]:
    """Authoritative single-package write-scope union shared by L2/L3."""
    entry = group_entry if isinstance(group_entry, dict) else {}
    task_ids = [str(t) for t in (entry.get("task_ids") or [])]
    policies = entry.get("item_policies")
    policies = policies if isinstance(policies, dict) else {}
    engine = getattr(getattr(session, "tech_profile", None), "engine_plugin_id", None)
    tasks = getattr(session, "tasks", None)
    tasks = tasks if isinstance(tasks, dict) else {}
    scopes: List[str] = []

    def _add(raw: Any) -> None:
        if isinstance(raw, str):
            text = raw.strip()
            if text:
                scopes.append(text)
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    scopes.append(item.strip())

    for tid in task_ids:
        policy = policies.get(tid) if isinstance(policies.get(tid), dict) else {}
        if str(policy.get("landing") or "none").lower() == "required":
            _add(f"game/data/landings/{tid.lower()}/")
        if _integ_contract.is_integ_task(tid):
            _add(_integ_contract.runtime_write_scope(engine))
            continue
        task = tasks.get(tid)
        if task is not None:
            raw_scope = policy.get("write_scope") or getattr(task, "writable_paths", None)
            _add(raw_scope)
        elif policy:
            _add(policy.get("write_scope") or policy.get("writable_paths"))
    return list(dict.fromkeys(scopes))


def l2_package_changed_paths(artifacts: Dict[str, Dict[str, Any]]) -> List[str]:
    """Paths declared by one package's own artifacts (excludes managed outputs)."""
    changed: List[str] = []
    seen: set = set()
    for artifact in (artifacts or {}).values():
        if not isinstance(artifact, dict):
            continue
        for entry in artifact.get("files") or []:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            path = str(entry["path"]).replace("\\", "/").strip()
            while path.startswith("./"):
                path = path[2:]
            path = path.lstrip("/")
            if path and path not in seen:
                seen.add(path)
                changed.append(path)
    return sorted(changed)


def mark_report_finding_cross_scope(
    report_entry: Dict[str, Any], finding: Any, record: Dict[str, Any]
) -> None:
    """Annotate the serialized QA finding as non-blocking cross-scope audit."""
    findings = report_entry.get("findings")
    if not isinstance(findings, list):
        return
    target_ac = str(getattr(finding, "ac_id", "") or "")
    target_ev = str(getattr(finding, "evidence", "") or "")
    target_path = str(getattr(finding, "failing_symbol_or_path", "") or "")
    matched = False
    for fd in findings:
        if not isinstance(fd, dict) or fd.get("cross_scope_upstream"):
            continue
        if str(fd.get("result") or "").upper() != "FAIL":
            continue
        if (
            str(fd.get("ac_id") or "") == target_ac
            and str(fd.get("evidence") or "") == target_ev
            and str(fd.get("failing_symbol_or_path") or "") == target_path
        ):
            matched = True
        if not matched:
            continue
        fd["cross_scope_upstream"] = True
        fd["non_blocking_cross_scope"] = True
        fd["owner_group_id"] = record.get("owner_group_id")
        fd["failing_path"] = record.get("failing_path")
        if record.get("suspect_upstream_task_id"):
            fd["suspect_upstream_task_id"] = record["suspect_upstream_task_id"]
        return
    # Fallback: match by ac_id + failing path, then first unmarked FAIL AC.
    for fd in findings:
        if not isinstance(fd, dict) or fd.get("cross_scope_upstream"):
            continue
        if str(fd.get("result") or "").upper() != "FAIL":
            continue
        if (
            str(fd.get("ac_id") or "") == target_ac
            and str(fd.get("failing_symbol_or_path") or "") == target_path
        ):
            matched = True
            break
    if not matched:
        for fd in findings:
            if not isinstance(fd, dict) or fd.get("cross_scope_upstream"):
                continue
            if str(fd.get("result") or "").upper() != "FAIL":
                continue
            if str(fd.get("ac_id") or "") == target_ac:
                break
        else:
            return
    fd["cross_scope_upstream"] = True
    fd["non_blocking_cross_scope"] = True
    fd["owner_group_id"] = record.get("owner_group_id")
    fd["failing_path"] = record.get("failing_path")
    if record.get("suspect_upstream_task_id"):
        fd["suspect_upstream_task_id"] = record["suspect_upstream_task_id"]


def _allocate_excerpt_budgets(
    lengths: List[int], *, per_file_limit: int, total_budget: int
) -> List[int]:
    """非关键文件均分剩余预算（水位填充：小文件用不完的份额让给大文件）。

    ``lengths`` 是各文件大小（字节，作为字符数上限的代理）；返回值是每个
    文件的摘录字符上限，总和不超过 ``total_budget``，单个不超过
    ``per_file_limit``。无关键文件时全部文件走这里，即 O1b 的均分口径，
    只是未用份额不再浪费。
    """
    per_file_limit = max(0, int(per_file_limit))
    total_budget = max(0, int(total_budget))
    caps = [min(max(0, int(length)), per_file_limit) for length in lengths]
    if sum(caps) <= total_budget:
        return caps
    alloc = [0] * len(caps)
    remaining = total_budget
    active = {index for index, cap in enumerate(caps) if cap > 0}
    while active and remaining > 0:
        share = remaining // len(active)
        if share <= 0:
            for index in sorted(active):
                if remaining <= 0:
                    break
                alloc[index] += 1
                remaining -= 1
            break
        for index in sorted(active):
            if remaining <= 0:
                break
            give = min(share, caps[index] - alloc[index])
            if give > 0:
                alloc[index] += give
                remaining -= give
        active = {index for index in active if alloc[index] < caps[index]}
    return alloc


# ---------------------------------------------------------------------------
# Item44 TrackC：L2 QA / QA-FINAL 摘录优先级与预算常量（通用机制）
# ---------------------------------------------------------------------------
# 默认（非契约绑定）摘录预算与关键文件预算同样命名化，避免裸魔数散落。
_L2_DEFAULT_EXCERPT_MAX_CHARS_PER_FILE = 12000
_L2_DEFAULT_EXCERPT_MAX_TOTAL_CHARS = 60000
# 核心模块保底：预算溢出时核心源码/声明/冻结场景优先于文档、生成物与资产索引，
# 避免核心模块被均分压低到几千字符。
_L2_CORE_MODULE_MIN_EXCERPT_CHARS = 12000
_L2_DOC_SUFFIXES = {".md", ".txt", ".rst", ".adoc"}
_L2_SOURCE_CODE_SUFFIXES = {
    ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".gd", ".cs", ".py", ".lua",
}
_L2_HTML_SCRIPT_SRC_RE = re.compile(
    r"""<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", re.I
)
_L2_JS_IMPORT_RE = re.compile(
    r"""(?:import\s+(?:[^'"]*?\sfrom\s+)?|export\s+[^'"]*?\sfrom\s+|require\s*\(\s*)["']([^"']+)["']""",
    re.I,
)
_L2_GODOT_PRELOAD_RE = re.compile(
    r"""(?:preload|load)\s*\(\s*["']([^"']+)["']\s*\)""", re.I
)


def _l2_join_relative_ref(base_rel: str, ref: str) -> str:
    """把入口文件内的相对/绝对引用解析为仓库相对 POSIX 路径；越界或外链返回空串。"""
    raw = str(ref or "").strip()
    if not raw:
        return ""
    raw = raw.split("#", 1)[0].split("?", 1)[0].strip()
    if not raw or raw.startswith(("http://", "https://", "//", "data:", "blob:")):
        return ""
    if raw.startswith("res://"):
        raw = raw[len("res://"):]
    raw = raw.replace("\\", "/")
    if raw.startswith("/"):
        joined = posixpath.normpath(raw.lstrip("/"))
    else:
        base_dir = posixpath.dirname(_norm_rel_path(base_rel))
        joined = posixpath.normpath(posixpath.join(base_dir, raw))
    if not joined or joined == "." or joined == ".." or joined.startswith("../"):
        return ""
    return joined.lstrip("/")


def _l2_referenced_scripts_in_html(html_text: str, html_rel: str) -> List[str]:
    out: List[str] = []
    for match in _L2_HTML_SCRIPT_SRC_RE.finditer(str(html_text or "")):
        rel = _l2_join_relative_ref(html_rel, match.group(1))
        if rel and rel not in out:
            out.append(rel)
    return out


def _l2_entry_dependency_paths(
    workdir: Optional[Path], paths: List[str]
) -> List[str]:
    """读取真实入口文件，解析其直接依赖（html script / js import / godot preload）。"""
    if workdir is None:
        return []
    root = Path(workdir)
    normalized = _l2_normalize_candidate_files(paths)
    known = set(normalized)
    deps: List[str] = []

    def _add(rel: str) -> None:
        if rel and rel in known and rel not in deps:
            deps.append(rel)

    for rel in normalized:
        base = rel.rsplit("/", 1)[-1].lower()
        suffix = "." + base.rsplit(".", 1)[-1] if "." in base else ""
        is_html = suffix in (".html", ".htm")
        is_code = suffix in _L2_SOURCE_CODE_SUFFIXES
        if not (is_html or is_code):
            continue
        if not (base in _L2_RUNTIME_ENTRY_NAMES or rel.startswith(("game/src/", "src/"))):
            continue
        try:
            fpath = (root / rel).resolve()
            if not fpath.is_relative_to(root.resolve()) or not fpath.is_file():
                continue
            text = fpath.read_text(encoding="utf-8", errors="replace")[:L2_QA_RUNTIME_ENTRY_READ_CHARS]
        except Exception:
            continue
        if is_html:
            for ref in _l2_referenced_scripts_in_html(text, rel):
                _add(ref)
        else:
            for pattern in (_L2_JS_IMPORT_RE, _L2_GODOT_PRELOAD_RE):
                for match in pattern.finditer(text):
                    _add(_l2_join_relative_ref(rel, match.group(1)))
    return deps


def _l2_resolve_html_runtime_entries(
    workdir: Optional[Path],
    paths: List[str],
    excerpts_by_path: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    """以 index.html 实际引用的脚本作为运行时入口；返回 [] 时调用方回退旧口径。

    构建产物/历史遗留入口（如 web-canvas-ts 的旧 src/main.ts）不会被
    index.html 引用，因此不再被误列为运行入口。
    """
    normalized = _l2_normalize_candidate_files(paths)
    html_candidates = [
        rel for rel in normalized
        if rel.rsplit("/", 1)[-1].lower() in ("index.html", "index.htm")
        and not _l2_is_test_file(rel)
    ]
    if not html_candidates:
        html_candidates = [
            rel for rel in normalized
            if rel.lower().endswith((".html", ".htm")) and not _l2_is_test_file(rel)
        ]
    if not html_candidates:
        return []
    workdir_root = Path(workdir) if workdir is not None else None
    resolved: List[str] = []
    for html_rel in html_candidates:
        html_text = ""
        if excerpts_by_path and isinstance(excerpts_by_path.get(html_rel), dict):
            html_text = str((excerpts_by_path.get(html_rel) or {}).get("content") or "")
        if not html_text and workdir_root is not None:
            try:
                fpath = (workdir_root / html_rel).resolve()
                if fpath.is_relative_to(workdir_root.resolve()) and fpath.is_file():
                    html_text = fpath.read_text(encoding="utf-8", errors="replace")[
                        :L2_QA_RUNTIME_ENTRY_READ_CHARS
                    ]
            except Exception:
                html_text = ""
        script_refs = _l2_referenced_scripts_in_html(html_text, html_rel)
        if not script_refs:
            continue
        if html_rel not in resolved:
            resolved.append(html_rel)
        for ref in script_refs:
            if _l2_is_test_file(ref):
                continue
            if ref not in resolved:
                resolved.append(ref)
    return resolved


def _l2_artifact_tier(norm_rel: str, *, qa_final_mode: bool = False) -> int:
    """摘录优先级分层：0=核心源码/入口/SYS 声明/冻结场景/契约，1=其它（QA-FINAL 含叙事/生成索引），2=文档/资产。"""
    rel = _norm_rel_path(norm_rel).lower()
    if not rel:
        return 1
    name = rel.rsplit("/", 1)[-1]
    suffix = "." + name.rsplit(".", 1)[-1] if "." in name else ""
    # 冻结场景与 SYS 声明/契约属于核心轨迹证据，优先于文档与索引。
    if "/tests/scenarios/" in "/" + rel or rel.startswith("tests/scenarios/"):
        if suffix in (".yaml", ".yml", ".json"):
            return 0
    if name.endswith("_system.json"):
        return 0
    if "/contracts/" in "/" + rel and suffix in (".json", ".yaml", ".yml"):
        return 0
    if suffix in _L2_DOC_SUFFIXES:
        return 2
    if "/generated/" in "/" + rel or name.endswith("_index.json"):
        return 1 if qa_final_mode else 2
    if "/assets/" in "/" + rel:
        return 2
    if suffix in _L2_SOURCE_CODE_SUFFIXES and (
        "/src/" in "/" + rel or rel.startswith("src/")
        or "/scripts/" in "/" + rel or name in _L2_RUNTIME_ENTRY_NAMES
    ):
        return 0
    if name in _L2_RUNTIME_ENTRY_NAMES:
        return 0
    if suffix in (".html", ".htm"):
        return 0
    return 1


_MANAGED_PLATFORM_HASH_CACHE: Optional[Dict[str, frozenset]] = None
_SVG_ATTR_RE = re.compile(r"""\b(width|height|viewBox)\s*=\s*["']([^"']{1,80})["']""", re.I)
_SVG_TAG_RE = re.compile(r"<\s*([A-Za-z][A-Za-z0-9:_-]*)\b")
_SVG_TEXT_CONTENT_RE = re.compile(r"<\s*(?:text|tspan)\b[^>]*>([\s\S]*?)</\s*(?:text|tspan)\s*>", re.I)
_XML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_SVG_SHAPE_TAGS = frozenset({"rect", "circle", "ellipse", "polygon", "polyline", "line"})


def _managed_platform_template_hashes() -> Dict[str, frozenset]:
    """Build LF-normalized SHA-256 whitelist for unmodified platform-managed read-only files."""
    global _MANAGED_PLATFORM_HASH_CACHE
    if _MANAGED_PLATFORM_HASH_CACHE is not None:
        return _MANAGED_PLATFORM_HASH_CACHE

    from . import tech_scaffold

    tpl_dir = Path(__file__).resolve().parent / "templates"
    table: Dict[str, set] = {}

    def _add_hash(rel: str, h: str) -> None:
        norm = _norm_rel_path(rel)
        clean = str(h or "").strip().lower()
        if norm and clean:
            table.setdefault(norm, set()).add(clean)

    def _add_text(rel: str, text: str) -> None:
        if text:
            _add_hash(rel, tech_scaffold.template_text_sha256(text))

    def _add_file(rel: str, path: Path) -> None:
        try:
            if path.is_file():
                _add_text(rel, path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass

    _add_file("game/tools/rule_runtime.mjs", tpl_dir / "rule_runtime.mjs")
    _add_file("game/src/platform/rule_runtime.mjs", tpl_dir / "rule_runtime.mjs")
    _add_file("game/src/platform/html5_media_runtime.mjs", tpl_dir / "html5_media_runtime.mjs")
    _add_file("game/tools/scenario_replay.mjs", tpl_dir / "scenario_replay.mjs")
    _add_file("game/tools/run_tests.mjs", tpl_dir / "web_canvas_ts_run_tests.mjs")
    _add_file("game/tools/run_smoke_tests.mjs", tpl_dir / "run_smoke_tests.mjs")
    _add_file("game/tools/perf_probe.mjs", tpl_dir / "web_canvas_ts_perf_probe.mjs")
    _add_file("game/tools/save_load_check.mjs", tpl_dir / "web_canvas_ts_save_load_check.mjs")
    _add_file("game/tools/render_preview.mjs", tpl_dir / "web_canvas_ts_render_preview.mjs")

    try:
        _add_text("game/tools/build.mjs", tech_scaffold._render_build_mjs())
        _add_text("game/tools/build_check.mjs", tech_scaffold._render_html5_build_check_mjs())
    except Exception:
        pass
    for h in getattr(tech_scaffold, "LEGACY_RUN_TESTS_TEMPLATE_SHA256", ()):
        _add_hash("game/tools/run_tests.mjs", h)
    for h in getattr(tech_scaffold, "LEGACY_RUN_SMOKE_TESTS_TEMPLATE_SHA256", ()):
        _add_hash("game/tools/run_smoke_tests.mjs", h)
    for h in getattr(tech_scaffold, "LEGACY_BUILD_MJS_TEMPLATE_SHA256", ()):
        _add_hash("game/tools/build.mjs", h)
    for h in getattr(tech_scaffold, "LEGACY_HTML5_MEDIA_RUNTIME_TEMPLATE_SHA256", ()):
        _add_hash("game/src/platform/html5_media_runtime.mjs", h)

    # Optional html5-web / godot4-2d plugin templates (best-effort, zero hard coupling).
    repo_root = Path(__file__).resolve().parent.parent
    try:
        html_plugin_path = repo_root / "plugins" / "engines" / "html5-web" / "plugin.py"
        if html_plugin_path.is_file():
            import importlib.util

            spec = importlib.util.spec_from_file_location("_se_qa_html5_tpl", html_plugin_path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)  # type: ignore[union-attr]
                for rel, content in (getattr(mod, "TOOL_FILES", None) or {}).items():
                    if isinstance(content, str):
                        _add_text(str(rel), content)
    except Exception:
        pass
    try:
        godot_plugin_path = repo_root / "plugins" / "engines" / "godot4-2d" / "plugin.py"
        if godot_plugin_path.is_file():
            import importlib.util

            spec = importlib.util.spec_from_file_location("_se_qa_godot_tpl", godot_plugin_path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)  # type: ignore[union-attr]
                for rel, attr in (
                    ("game/tools/rule_runtime.gd", "RULE_RUNTIME_GD_TEMPLATE"),
                    ("game/tools/scenario_replay.gd", "SCENARIO_REPLAY_TEMPLATE"),
                    ("game/tools/run_unit_tests.gd", "UNIT_TEST_TEMPLATE"),
                    ("game/tools/perf_probe.gd", "PERF_PROBE_TEMPLATE"),
                    ("game/tools/save_load_check.gd", "SAVE_LOAD_CHECK_TEMPLATE"),
                ):
                    val = getattr(mod, attr, None)
                    if isinstance(val, str):
                        _add_text(rel, val)
    except Exception:
        pass

    _MANAGED_PLATFORM_HASH_CACHE = {k: frozenset(v) for k, v in table.items()}
    return _MANAGED_PLATFORM_HASH_CACHE


def _try_managed_platform_excerpt(
    fpath: Path, norm_rel: str, size_bytes: int
) -> Optional[Dict[str, Any]]:
    """Return structured metadata summary ONLY when content SHA-256 matches managed template."""
    allowed = _managed_platform_template_hashes().get(norm_rel)
    if not allowed or size_bytes > L2_QA_MANAGED_FILE_MAX_READ_BYTES:
        return None
    try:
        raw_text = fpath.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    from .tech_scaffold import template_text_sha256

    digest = template_text_sha256(raw_text)
    if digest not in allowed:
        # Hash mismatch => modified/tampered file; MUST fall back to full text review.
        return None
    return {
        "path": norm_rel,
        "kind": "managed_platform_file",
        "managed_platform_file": True,
        "verified_sha256": digest,
        "bytes": size_bytes,
        "size_bytes": size_bytes,
        "truncated": False,
        "excerpt_chars": 0,
    }


def _is_svg_asset_path(norm_rel: str) -> bool:
    low = _norm_rel_path(norm_rel).lower()
    return low.endswith(".svg") and ("/assets/" in "/" + low or low.startswith("assets/"))


def _summarize_svg_asset(
    fpath: Path, norm_rel: str, size_bytes: int
) -> Dict[str, Any]:
    """Produce a compact structural summary for an SVG art asset instead of raw path XML."""
    try:
        raw_bytes = fpath.read_bytes()
    except OSError:
        raw_bytes = b""
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes[:L2_QA_SVG_MAX_READ_BYTES].decode("utf-8", errors="replace")
    root_match = re.search(r"<\s*svg\b([^>]*)>", text, re.I)
    root_attrs: Dict[str, str] = {}
    if root_match:
        for attr_m in _SVG_ATTR_RE.finditer(root_match.group(1)):
            k = attr_m.group(1).lower()
            root_attrs["viewBox" if k == "viewbox" else k] = attr_m.group(2).strip()
    path_count = 0
    shape_count = 0
    text_count = 0
    group_count = 0
    total_elements = 0
    for tag_m in _SVG_TAG_RE.finditer(text):
        tag = tag_m.group(1).split(":")[-1].lower()
        total_elements += 1
        if tag == "path":
            path_count += 1
        elif tag in _SVG_SHAPE_TAGS:
            shape_count += 1
        elif tag == "text":
            text_count += 1
        elif tag == "g":
            group_count += 1
    labels: List[str] = []
    for txt_m in _SVG_TEXT_CONTENT_RE.finditer(text):
        clean = re.sub(r"\s+", " ", _XML_TAG_STRIP_RE.sub("", txt_m.group(1))).strip()
        if clean and clean not in labels:
            labels.append(clean)
            if len(labels) >= L2_QA_SVG_MAX_TEXT_LABELS:
                break
    snippet_text = " | ".join(labels)[:L2_QA_SVG_SUMMARY_SNIPPET_CHARS]
    return {
        "path": norm_rel,
        "kind": "svg_summary",
        "svg_summary": True,
        "bytes": size_bytes,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "width": root_attrs.get("width", ""),
        "height": root_attrs.get("height", ""),
        "viewBox": root_attrs.get("viewBox", ""),
        "element_counts": {
            "root": 1 if root_match else 0,
            "path": path_count,
            "shape": shape_count,
            "text": text_count,
            "group": group_count,
            "total": total_elements,
        },
        "text_labels": labels,
        "snippet": snippet_text,
        "truncated": False,
        "excerpt_chars": len(snippet_text),
    }


def collect_artifact_excerpts(
    workdir: Path,
    changed_files: List[str],
    *,
    include_images: bool = False,
    max_chars_per_file: int = _L2_DEFAULT_EXCERPT_MAX_CHARS_PER_FILE,
    max_total_chars: int = _L2_DEFAULT_EXCERPT_MAX_TOTAL_CHARS,
    max_image_bytes: int = 2 * 1024 * 1024,
    priority_paths: Optional[Any] = None,
    bind_source: bool = False,
    qa_final_mode: bool = False,
    tier1_reserve_chars: int = 0,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    从尝试工作区真实读取 Worker 产出的文本/代码/SVG 正文及可选视觉预览图，
    终结 L2 独立 QA 仅凭 L1 报告“盲审”的缺陷。

    预算分配（2026-12-22 opt_wave7-15 实证修复）：``priority_paths`` 是关键
    文件（契约必备/运行时入口/声明测试，见 ``_l2_excerpt_budget``），按
    ``priority_paths`` 顺序优先全量摘录，单文件硬上限为
    ``max_chars_per_file``（契约口径 64K）；
    关键文件之后按「核心源码/入口/SYS 声明/冻结场景/契约 → 普通文件 →
    文档/生成物/资产索引」分层分配剩余预算，核心模块先于文档与生成物占满
    预算，预算溢出时不会把核心模块压到几千字符。总预算 ``max_total_chars`` 不变。
    此前 O1b 把总预算按文件数均分，关键入口 game/src/main.gd（9166–9354
    字节）被均分上限截断、L2 QA 连续两波以无法核验拒绝 INTEG。
    关键文件超过硬上限（或总预算先被更靠前的关键文件耗尽）时仍如实标
    ``truncated=True``，绝不因优先分配而误放行。
    """
    root_res = workdir.resolve()
    image_blocks: List[Dict[str, Any]] = []
    total_budget = max(0, int(max_total_chars))
    per_file_cap = max(0, int(max_chars_per_file))

    # priority_paths 可为有序 list（顺序即优先级）或 set（按路径排序，旧口径）。
    priority_list: List[str] = []
    if priority_paths:
        ordered = (
            sorted(priority_paths)
            if isinstance(priority_paths, (set, frozenset))
            else list(priority_paths)
        )
        for raw in ordered:
            norm = _norm_rel_path(raw)
            if norm and norm not in priority_list:
                priority_list.append(norm)

    def _priority_rank(norm_rel: str) -> Optional[int]:
        for index, priority in enumerate(priority_list):
            # 后缀匹配与 contract_grounding 的 _find_excerpt 同口径：
            # 契约里写 src/main.gd、候选清单里是 game/src/main.gd 也算关键。
            if (
                norm_rel == priority
                or norm_rel.endswith("/" + priority)
                or priority.endswith("/" + norm_rel)
            ):
                return index
        return None

    def _sort_key(path: str) -> Tuple[bool, int, str]:
        rank = _priority_rank(_norm_rel_path(path))
        return (rank is None, rank if rank is not None else 0, path)

    entries: List[Dict[str, Any]] = []
    for rel in sorted(set(changed_files), key=_sort_key):
        norm_rel = str(rel).replace("\\", "/").lstrip("/")
        fpath = (root_res / norm_rel).resolve()
        entry: Dict[str, Any] = {
            "norm_rel": norm_rel,
            "fpath": fpath,
            "rank": _priority_rank(_norm_rel_path(rel)),
            "excerpt": None,
        }
        if not fpath.is_relative_to(root_res) or not fpath.exists() or not fpath.is_file():
            entry["kind"] = "missing"
            entry["size_bytes"] = 0
        else:
            suffix = fpath.suffix.lower()
            entry["size_bytes"] = fpath.stat().st_size
            if suffix in TEXT_ARTIFACT_SUFFIXES:
                entry["kind"] = "text"
            elif suffix in IMAGE_ARTIFACT_SUFFIXES:
                entry["kind"] = "image"
            else:
                entry["kind"] = "binary"
        entries.append(entry)

    entry_name_set = {_norm_rel_path(e["norm_rel"]) for e in entries}
    direct_deps = set(_l2_entry_dependency_paths(root_res, list(entry_name_set)))

    def _core_sort_key(entry: Dict[str, Any]) -> Tuple[int, str]:
        rel = _norm_rel_path(entry["norm_rel"])
        return (0 if rel in direct_deps else 1, entry["norm_rel"])

    def _read_text(entry: Dict[str, Any], limit: int) -> int:
        """按 limit 读取并写入 excerpt，返回实际占用字符数。

        truncated 只由实际读取判定：多读 1 字符探知是否还有正文，
        与 key_file_excerpt_status 的判定同源，不按字节数猜。
        """
        limit = max(0, int(limit))
        fpath = entry["fpath"]
        with fpath.open(encoding="utf-8", errors="replace") as source:
            raw_text = source.read(limit + 1)
        snippet = raw_text[:limit]  # truncated 字段单独标记，正文严格限幅。
        entry["excerpt"] = {
            "path": entry["norm_rel"],
            "kind": "text",
            "size_bytes": entry["size_bytes"],
            "truncated": len(raw_text) > limit,
            "content": snippet,
            "excerpt_chars": len(snippet),
            "excerpt_limit": limit,
            **({"file_sha256": compute_file_sha256(fpath)} if bind_source else {}),
        }
        return len(snippet)

    # QA-FINAL 受管平台只读文件摘要化 + SVG 资产结构化摘要（不占正文预算；
    # 受管文件若内容哈希不匹配白名单，自动回退普通文本审查绝不跳过）。
    if qa_final_mode:
        for entry in entries:
            if entry["kind"] != "text":
                continue
            managed_ex = _try_managed_platform_excerpt(
                entry["fpath"], entry["norm_rel"], entry["size_bytes"]
            )
            if managed_ex is not None:
                entry["kind"] = "managed_platform_file"
                entry["excerpt"] = managed_ex
                continue
            if entry["norm_rel"] in _managed_platform_template_hashes():
                # 平台受管文件哈希不匹配（疑似被篡改）：提升至关键文件优先级，确保完整原文入审不被大模块挤占截断。
                if entry["rank"] is None:
                    entry["rank"] = -1
            if _is_svg_asset_path(entry["norm_rel"]):
                entry["kind"] = "svg_summary"
                entry["excerpt"] = _summarize_svg_asset(
                    entry["fpath"], entry["norm_rel"], entry["size_bytes"]
                )

    # 关键文件先行：每个取 min(单文件硬上限, 剩余总预算)，小关键文件
    # 只占实际字符数，省下的预算留给后面的关键/非关键文件。
    used_chars = 0
    for entry in entries:
        if entry["kind"] == "text" and entry["rank"] is not None:
            limit = min(per_file_cap, max(0, total_budget - used_chars))
            used_chars += _read_text(entry, limit)

    # 非关键文本文件按层级分配剩余预算：
    #   核心模块（含真实入口直接依赖）→ 普通文件（QA-FINAL 含叙事/生成索引）→ 文档/资产。
    # 每层内部仍用 _allocate_excerpt_budgets 水位填充；当配置 tier1_reserve_chars
    # 时为 Tier 1 保留保底池，防止 Tier 0 吃光总预算导致叙事与索引饿死成 0 字符。
    non_key_text = [
        entry for entry in entries if entry["kind"] == "text" and entry["rank"] is None
    ]
    core_text: List[Dict[str, Any]] = []
    middle_text: List[Dict[str, Any]] = []
    low_text: List[Dict[str, Any]] = []
    for entry in non_key_text:
        tier = _l2_artifact_tier(entry["norm_rel"], qa_final_mode=qa_final_mode)
        if tier == 0:
            core_text.append(entry)
        elif tier == 2:
            low_text.append(entry)
        else:
            middle_text.append(entry)
    core_text.sort(key=_core_sort_key)
    tier1_need = sum(min(int(e["size_bytes"]), per_file_cap) for e in middle_text)
    effective_tier1_reserve = (
        min(max(0, int(tier1_reserve_chars)), total_budget // 3, tier1_need)
        if middle_text and tier1_reserve_chars > 0
        else 0
    )
    for tier_idx, tier_entries in enumerate((core_text, middle_text, low_text)):
        if not tier_entries:
            continue
        remaining = max(0, total_budget - used_chars)
        if tier_idx == 0 and effective_tier1_reserve > 0:
            remaining = max(0, remaining - effective_tier1_reserve)
        if remaining <= 0:
            allocations = [0] * len(tier_entries)
        else:
            allocations = _allocate_excerpt_budgets(
                [entry["size_bytes"] for entry in tier_entries],
                per_file_limit=per_file_cap,
                total_budget=remaining,
            )
        for entry, limit in zip(tier_entries, allocations):
            used_chars += _read_text(entry, limit)

    excerpts: List[Dict[str, Any]] = []
    for entry in entries:
        if entry["excerpt"] is not None:
            excerpts.append(entry["excerpt"])
        elif entry["kind"] == "missing":
            excerpts.append({"path": entry["norm_rel"], "kind": "missing"})
        elif entry["kind"] == "image":
            image_entry: Dict[str, Any] = {
                "path": entry["norm_rel"],
                "kind": "image",
                "size_bytes": entry["size_bytes"],
            }
            fpath = entry["fpath"]
            if include_images and entry["size_bytes"] <= max_image_bytes:
                mime, _ = mimetypes.guess_type(fpath.name)
                b64 = base64.b64encode(fpath.read_bytes()).decode("ascii")
                image_blocks.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime or 'image/png'};base64,{b64}"},
                    }
                )
                image_entry["attached_to_vision"] = True
            excerpts.append(image_entry)
        else:
            excerpts.append(
                {"path": entry["norm_rel"], "kind": "binary", "size_bytes": entry["size_bytes"]}
            )

    return excerpts, image_blocks


_PATH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_.-]+\.(?:mjs|cjs|js|jsx|ts|tsx|json|yaml|yml|md|txt|css|html|svg|py|gd|cs|sh|bat|ps1))"
    r"(?![A-Za-z0-9_./\\-])"
)
_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,40}$")
_SCRIPT_NAME_STOPWORDS = {
    "package",
    "json",
    "scripts",
    "script",
    "node",
    "npm",
    "run",
    "mjs",
    "cjs",
    "js",
    "ts",
    "and",
    "or",
    "the",
    "of",
    "in",
    "on",
    "to",
    "not",
    "missing",
    "exists",
    "changed_files",
    "artifact_excerpts",
    "l1_report",
    "tools",
    "src",
    "build_check",
    "game",
    "true",
    "false",
    "null",
    "none",
}
_MISMATCH_KEYWORD_RE = re.compile(
    r"(?:不符|不一致|不匹配|矛盾|脱节|mismatch|inconsistent|contradict|wrong|incorrect|differs)",
    re.I,
)
# 文件缺失类指控必须匹配显式缺失措辞，且路径必须被该措辞明确指向。
# 区分“文件不存在 / 未包含在 changed_files 清单”与“字段值不在契约枚举内”等内容类表述。
_MISSING_PREDICATE_STRONG_RE = re.compile(
    r"(?:不存在|缺失|缺少|悬空|"
    r"missing|not\s+found|not\s+present|does\s+not\s+exist|no\s+such|absent|dangling)",
    re.I,
)
_MISSING_PREDICATE_CONTEXT_RE = re.compile(
    r"(?:未提供|未包含|未在|不在|没有|无此|未出现|未列入|未纳入|"
    r"not\s+in|not\s+listed|not\s+included|is\s+not\s+in|isn't\s+in)",
    re.I,
)
_FILE_LIST_CONTEXT_RE = re.compile(
    r"(?:changed_files|artifact_excerpts|文件清单|清单|文件列表|产出文件|产出|"
    r"excerpts|l1_report|工作区|workspace|仓库|repo|交付物)",
    re.I,
)
_CLAIM_CONNECTORS = r"(?:在|于|也|均|都|并|则|仍|既|且|还|不|出现|包含|列入|纳入|提供|被)"
_AFTER_MISSING_MID = (
    r"[\s`'\"“”‘’()\[\]{}<>，、,:：]*(?:(?:" + _CLAIM_CONNECTORS + r")\s*)*"
)
_SAFE_CLAIM_GAP_TOKEN = (
    r"(?:[\s`'\"“”‘’()\[\]{}<>，、,:：]|"
    r"文件|脚本|目标|路径|清单|文件清单|文件列表|产出文件|产出|交付物|"
    r"changed_files|artifact_excerpts|excerpts|l1_report|工作区|workspace|仓库|repo|"
    r"与|和|及|或|并|也|均|都|既|且|但|而|的|中|里|内|该|这些|上述|以下|等|本身|分别|以及|"
    r"包含|提供|出现|列入|纳入|在|于)"
)
_BEFORE_MISSING_CLAIM_RE = re.compile(
    r"(?:" + _MISSING_PREDICATE_STRONG_RE.pattern + r"|" + _MISSING_PREDICATE_CONTEXT_RE.pattern + r")"
    + _SAFE_CLAIM_GAP_TOKEN
    + r"*$",
    re.I,
)
_AFTER_MISSING_MODIFIER = (
    r"(?:[\s，、,:：;；。`'\"“”‘’()\[\]{}<>]|"
    r"该|这|此|上述|这些|文件|脚本|目标|路径|本身|也|均|都|并|则|仍|既|且|但|而|与|和|及|或|还|却|不)*"
)
_AFTER_MISSING_CLAIM_RE = re.compile(
    r"^"
    + _AFTER_MISSING_MODIFIER
    + r"(?:"
    + _MISSING_PREDICATE_STRONG_RE.pattern
    + r"|"
    + _MISSING_PREDICATE_CONTEXT_RE.pattern
    + _AFTER_MISSING_MID
    + _FILE_LIST_CONTEXT_RE.pattern
    + r")",
    re.I,
)
_FILE_LIST_ABSENCE_PHRASE_RE = re.compile(
    r"(?:"
    + _MISSING_PREDICATE_CONTEXT_RE.pattern
    + _AFTER_MISSING_MID
    + _FILE_LIST_CONTEXT_RE.pattern
    + r")",
    re.I,
)
_AFTER_PREDICATE_CONTENT_START_RE = re.compile(
    r"^(?:字段|属性|逻辑|校验|验证|枚举|值|函数|方法|实现|分支|处理|检查|测试|代码|注释|类型|接口|配置|约束|边界|异常|"
    r"validation|check|logic|field|value|enum|handling|branch|implementation)",
    re.I,
)
_ENUM_OR_LOGIC_CLAIM_RE = re.compile(
    r"(?:枚举|enum|值域|取值范围|合法值|非法值|允许值|白名单|whitelist|"
    r"未校验|未验证|未比对|未检查|只读取|仅读取|未读取|逻辑|边界|分支|"
    r"should\s+validate|not\s+validated|logic|allowed\s+values)",
    re.I,
)


def _norm_rel_path(value: Any) -> str:
    s = str(value or "").strip().strip("`'\"“”‘’()[]{}<>，。；：、,;:")
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _extract_paths(text: str) -> List[str]:
    paths: List[str] = []
    for match in _PATH_TOKEN_RE.finditer(str(text or "")):
        path = _norm_rel_path(match.group(1))
        if path and path not in paths:
            paths.append(path)
    return paths


_L2_AC_NON_MANDATORY_PREFIX_RE = re.compile(
    r"(?:兼容|参考|例如|比如|示例|如)\s*[（(]?\s*[`'\"]?\s*$"
)


def _extract_ac_declared_test_paths(text: str) -> List[str]:
    """验收条款里真正以必交付/点名方式出现的测试文件路径。

    仅作为兼容性说明出现的路径（如「兼容 game/tests/replay.test.mjs」）
    不是本组交付义务，不得被当成声明测试文件误拒。
    """
    out: List[str] = []
    raw = str(text or "")
    for match in _PATH_TOKEN_RE.finditer(raw):
        path = _norm_rel_path(match.group(1))
        if not path or not _l2_is_test_file(path) or path in out:
            continue
        before = raw[max(0, match.start() - 32):match.start()]
        if _L2_AC_NON_MANDATORY_PREFIX_RE.search(before):
            continue
        out.append(path)
    return out


def _path_in_known_files(candidate: str, known_paths: set[str]) -> bool:
    cand = _norm_rel_path(candidate)
    if not cand:
        return False
    if cand in known_paths:
        return True
    return any(known.endswith("/" + cand) for known in known_paths)


def _package_relative_candidates(pkg_path: str, token: str) -> List[str]:
    tok = _norm_rel_path(token)
    if not tok:
        return []
    candidates = [tok]
    pkg_dir = pkg_path.rsplit("/", 1)[0] if "/" in pkg_path else ""
    if pkg_dir:
        combined = _norm_rel_path(pkg_dir + "/" + tok)
        if combined not in candidates:
            candidates.insert(0, combined)
    return candidates


def _package_json_entries(excerpts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    for item in excerpts or []:
        if not isinstance(item, dict) or item.get("kind") != "text":
            continue
        path = _norm_rel_path(item.get("path"))
        if path.rsplit("/", 1)[-1].lower() != "package.json":
            continue
        content = str(item.get("content") or "")
        scripts: Optional[Dict[str, str]] = None
        try:
            obj = json.loads(content)
            if isinstance(obj, dict):
                raw_scripts = obj.get("scripts")
                if raw_scripts is None:
                    scripts = {}
                elif isinstance(raw_scripts, dict):
                    scripts = {str(k): str(v) for k, v in raw_scripts.items() if str(k).strip()}
        except Exception:
            scripts = None
        entries.append(
            {
                "path": path,
                "content": content,
                "scripts": scripts,
                "truncated": bool(item.get("truncated")),
            }
        )
    return entries


def _script_command_targets(command: str) -> List[str]:
    return _extract_paths(command)


def _script_references_target(scripts: Dict[str, str], pkg_path: str, target: str) -> bool:
    target_norm = _norm_rel_path(target)
    if not target_norm:
        return False
    target_base = target_norm.rsplit("/", 1)[-1]
    candidates = _package_relative_candidates(pkg_path, target_norm)
    for command in scripts.values():
        cmd_norm = str(command).replace("\\", "/")
        if any(cand and cand in cmd_norm for cand in candidates):
            return True
        if target_base and re.search(
            r"(?<![A-Za-z0-9_.-])" + re.escape(target_base) + r"(?![A-Za-z0-9_.-])", cmd_norm
        ):
            return True
    return False


def _build_deterministic_checks(
    excerpts: List[Dict[str, Any]], changed_files: List[str]
) -> List[Dict[str, Any]]:
    """确定性核验 package.json scripts 目标文件是否真实存在于文件清单/摘录中。"""
    known_paths = {_norm_rel_path(p) for p in changed_files if _norm_rel_path(p)}
    for item in excerpts or []:
        if isinstance(item, dict):
            path = _norm_rel_path(item.get("path"))
            if path:
                known_paths.add(path)
    checks: List[Dict[str, Any]] = []
    for pkg in _package_json_entries(excerpts):
        scripts = pkg.get("scripts")
        if not isinstance(scripts, dict):
            continue
        for name, command in sorted(scripts.items()):
            for target in _script_command_targets(command):
                candidates = _package_relative_candidates(pkg["path"], target)
                resolved = next((c for c in candidates if _path_in_known_files(c, known_paths)), candidates[0])
                checks.append(
                    {
                        "package_json": pkg["path"],
                        "script": name,
                        "target": target,
                        "resolved_path": resolved,
                        "target_exists": _path_in_known_files(target, known_paths)
                        or any(_path_in_known_files(c, known_paths) for c in candidates),
                    }
                )
    return checks


def _extract_claimed_script_names(clause: str) -> List[str]:
    names: List[str] = []

    def _add(token: str) -> None:
        tok = str(token or "").strip().strip("`'\"“”‘’()[]{}<>，。；：、,;:")
        if (
            _SCRIPT_NAME_RE.fullmatch(tok)
            and tok.lower() not in _SCRIPT_NAME_STOPWORDS
            and tok not in names
        ):
            names.append(tok)

    def _add_backticked(segment: str) -> None:
        for match in re.finditer(r"`([^`\n]{1,60})`", segment):
            token = match.group(1).strip()
            if "/" not in token and "\\" not in token and "." not in token:
                _add(token)

    # 只在 package.json/scripts 声明语境中提取反引号脚本名，避免把同一子句里
    # 无关的真实缺陷标识符误当成虚构脚本名。
    for match in re.finditer(r"(?:package\.json|scripts?|脚本)([^。；;\n]{0,200})", clause, re.I):
        segment = re.split(
            r"但|然而|不过|；|;|。|\bhowever\b|\bbut\b|\bwhile\b",
            match.group(1),
            maxsplit=1,
            flags=re.I,
        )[0]
        _add_backticked(segment)
    for match in re.finditer(r"(?:scripts?|脚本)\s*[:：]?\s*([^。；;\n]{0,160})", clause, re.I):
        segment = re.split(
            r"(?:分别)?指向|指向|referenc|point|对应|分别|，但|但|然而|不过|和|与|以及",
            match.group(1),
            maxsplit=1,
            flags=re.I,
        )[0]
        for token in re.split(r"[、,，/\s]+", segment):
            _add(token)
    for match in re.finditer(r"npm\s+run\s+([A-Za-z][A-Za-z0-9_-]*)", clause):
        _add(match.group(1))
    return names


def _extract_claimed_script_targets(clause: str) -> List[str]:
    targets: List[str] = []
    for match in re.finditer(
        r"(?:指向|referenc\w*|point\w*\s+to|targets?\s+to|对应)\s*([^。；;\n]{0,200})",
        clause,
        re.I,
    ):
        for path in _extract_paths(match.group(1)):
            if path not in targets:
                targets.append(path)
    return targets


def _has_positive_script_assertion(clause: str) -> bool:
    if not re.search(r"package\.json|\bscripts?\b|脚本", clause, re.I):
        return False
    if not re.search(
        r"(?<!未)(?<!不)(?<!没)(?:声明|包含|含有|定义|配置|写死|硬编码)|"
        r"(?<![a-z])(?:declare[sd]?|contain[s]?|include[s]?|define[sd]?)",
        clause,
        re.I,
    ):
        return False
    if re.search(
        r"(?:package\.json|scripts?|脚本)[^。\n]{0,40}?"
        r"(?:未声明|未包含|未定义|未配置|没有|缺少|缺失|不含|不包含|未出现|不存在|无此|"
        r"does\s+not|doesn't|missing|no\s+scripts)",
        clause,
        re.I,
    ) and not re.search(
        r"(?:声明了|包含了|含有|定义了|配置了|declares?|contains?|includes?|defines?)",
        clause,
        re.I,
    ):
        return False
    if re.search(r"(?:scripts?|脚本)\s*[:：]", clause, re.I):
        return True
    return bool(
        re.search(
            r"(?<!未)(?<!不)(?<!没)(?:声明|包含|含有|定义了|配置了|declare[sd]?|contain[s]?|include[s]?|define[sd]?)"
            r"[^。\n]{0,100}?(?:`|'|\"|[A-Za-z])",
            clause,
            re.I,
        )
    )


def _package_claim_candidates(
    clause: str, package_entries: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    explicit_paths = [
        p for p in _extract_paths(clause) if p.rsplit("/", 1)[-1].lower() == "package.json"
    ]
    candidates = list(package_entries)
    if explicit_paths:
        candidates = [
            pkg
            for pkg in candidates
            if any(
                pkg.get("path") == p
                or str(pkg.get("path") or "").endswith("/" + p)
                or p.endswith("/" + str(pkg.get("path") or ""))
                for p in explicit_paths
            )
        ]
    # 截断的摘录无法可靠证伪“脚本不存在”，宁可保留 FAIL。
    return [pkg for pkg in candidates if not pkg.get("truncated")]


def _package_entry_has_script_name(pkg: Dict[str, Any], name: str) -> bool:
    scripts = pkg.get("scripts")
    if isinstance(scripts, dict):
        return name in scripts
    content = str(pkg.get("content") or "")
    return bool(
        re.search(r"(?<![A-Za-z0-9_-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", content)
    )


def _package_entry_references_target(pkg: Dict[str, Any], target: str) -> bool:
    scripts = pkg.get("scripts")
    if isinstance(scripts, dict):
        return _script_references_target(scripts, str(pkg.get("path") or ""), target)
    content = str(pkg.get("content") or "")
    return target in content or target.rsplit("/", 1)[-1] in content


def _refute_package_script_claim(
    clause: str,
    package_entries: List[Dict[str, Any]],
    known_paths: set[str],
) -> Optional[str]:
    if not package_entries or not re.search(r"package\.json", clause, re.I):
        return None
    if not _has_positive_script_assertion(clause):
        return None
    candidates = _package_claim_candidates(clause, package_entries)
    if not candidates:
        return None
    claimed_names = _extract_claimed_script_names(clause)
    claimed_targets = _extract_claimed_script_targets(clause)
    # 仅当所有匹配到的 package.json 摘录都确实缺少该脚本/目标时才证伪，
    # 避免多 package.json 或截断摘录场景误删真实指控。
    fabricated_names = [
        name
        for name in claimed_names
        if all(not _package_entry_has_script_name(pkg, name) for pkg in candidates)
    ]
    fabricated_targets = [
        target
        for target in claimed_targets
        if all(not _package_entry_references_target(pkg, target) for pkg in candidates)
    ]
    reasons: List[str] = []
    if fabricated_names:
        scripts_union: List[str] = []
        has_scripts_dict = False
        for pkg in candidates:
            scripts = pkg.get("scripts")
            if isinstance(scripts, dict):
                has_scripts_dict = True
                for name in sorted(scripts):
                    if name not in scripts_union:
                        scripts_union.append(name)
        if has_scripts_dict:
            reasons.append(
                f"声称 package.json 声明脚本 {fabricated_names}，但实际摘录 scripts 仅为 {sorted(scripts_union)}"
            )
        else:
            reasons.append(
                f"声称 package.json 声明脚本 {fabricated_names}，但摘录内容中未出现这些脚本名"
            )
    if fabricated_targets:
        reasons.append(
            f"声称 scripts 指向 {fabricated_targets}，但实际摘录 scripts 未引用这些目标"
        )
    return "；".join(reasons) if reasons else None


def _match_after_missing_claim(after: str) -> Optional[re.Match]:
    match = _AFTER_MISSING_CLAIM_RE.match(str(after or ""))
    if not match:
        return None
    rest = str(after or "")[match.end() :].lstrip()
    if _AFTER_PREDICATE_CONTENT_START_RE.match(rest):
        # 例如 “state_reducer.js 缺失字段校验 / 不存在枚举校验” 是在描述文件内容，
        # 不是指控文件本身缺失。
        return None
    return match


def _after_path_supports_file_absence(after: str) -> bool:
    s = str(after or "").strip().lstrip("`'\"“”‘’()[]{}<>")
    if not s:
        return True
    if s.startswith(("中", "里", "内", "的", "所", "上", "下")):
        return False
    rest = re.sub(
        r"^[\s，、,:：;；。`'\"“”‘’()\[\]{}<>]*(?:也|均|都|并|则|仍|既|且|但|而|与|和|及|或|以及)*[\s，、,:：]*",
        "",
        s,
    )
    if not rest:
        return True
    if re.match(r"^(?:文件|脚本|目标|路径|等|清单|产出|交付物)", rest):
        return True
    return bool(_match_after_missing_claim(rest))


def _refute_missing_file_claim(
    clause: str,
    package_entries: List[Dict[str, Any]],
    known_paths: set[str],
) -> Optional[str]:
    if not (
        _MISSING_PREDICATE_STRONG_RE.search(clause)
        or _MISSING_PREDICATE_CONTEXT_RE.search(clause)
    ):
        return None
    accused: List[str] = []

    def _add_accused(path: str) -> None:
        path = _norm_rel_path(path)
        if path and path not in accused:
            accused.append(path)

    for match in _PATH_TOKEN_RE.finditer(clause):
        path = _norm_rel_path(match.group(1))
        sent_start = (
            max(
                clause.rfind("。", 0, match.start()),
                clause.rfind("；", 0, match.start()),
                clause.rfind(";", 0, match.start()),
                clause.rfind("\n", 0, match.start()),
            )
            + 1
        )
        before = clause[sent_start : match.start()]
        sent_end_positions = [
            pos
            for pos in (
                clause.find("。", match.end()),
                clause.find("；", match.end()),
                clause.find(";", match.end()),
                clause.find("\n", match.end()),
            )
            if pos != -1
        ]
        sent_end = min(sent_end_positions) if sent_end_positions else len(clause)
        after = clause[match.end() : sent_end]
        after_trim = after.strip().lstrip("`'\"“”‘’()[]{}<>")
        if after_trim.startswith(("中", "里", "内", "的", "所", "上", "下")):
            # 路径后紧跟“中/里/内/的…”是在描述该文件内容，不是指控文件缺失。
            continue
        if _match_after_missing_claim(after):
            _add_accused(path)
            continue
        if _BEFORE_MISSING_CLAIM_RE.search(before) and _after_path_supports_file_absence(after):
            _add_accused(path)
    # “既不在 changed_files 也不在 artifact_excerpts 中”常回指 package.json scripts 目标。
    if (
        package_entries
        and re.search(r"package\.json|scripts?|脚本", clause, re.I)
        and _FILE_LIST_ABSENCE_PHRASE_RE.search(clause)
        and re.search(r"(?:这些|这(?:几|四)?个|该|上述|所列|指向的?)(?:文件|脚本|目标)", clause)
    ):
        for target in _extract_claimed_script_targets(clause):
            _add_accused(target)

    if not accused:
        return None
    present: List[str] = []
    absent: List[str] = []
    for path in accused:
        candidates = [path]
        for pkg in package_entries:
            candidates.extend(_package_relative_candidates(pkg["path"], path))
        if any(_path_in_known_files(cand, known_paths) for cand in candidates):
            present.append(path)
        else:
            absent.append(path)
    if present and not absent:
        return f"指控文件缺失 {present}，但该路径实际存在于 changed_files/artifact_excerpts 文件清单中"
    return None


def _refute_content_mismatch_claim(
    clause: str,
    text_excerpts: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    if not _MISMATCH_KEYWORD_RE.search(clause):
        return None
    if _ENUM_OR_LOGIC_CLAIM_RE.search(clause):
        # 枚举/值域/逻辑类指控无法从摘录直接证伪，保留为 FAIL。
        return None
    path_matches = list(_PATH_TOKEN_RE.finditer(clause))
    matched_excerpts: List[Tuple[str, Dict[str, Any]]] = []
    for path_match in path_matches:
        path = _norm_rel_path(path_match.group(1))
        for excerpt_path, excerpt in text_excerpts.items():
            if (
                excerpt_path == path
                or excerpt_path.endswith("/" + path)
                or path.endswith("/" + excerpt_path)
            ) and (excerpt_path, excerpt) not in matched_excerpts:
                matched_excerpts.append((excerpt_path, excerpt))
    if not matched_excerpts:
        return None
    literal_patterns = (
        r"(?:包含|含有|写死|硬编码|定义了|配置了)\s*(?:了)?\s*(?:字面量|字符串|片段|值)?\s*"
        r"[`'\"“「]([^`'\"”」\n]{2,80})[`'\"”」]",
        r"(?:字段|属性|变量|常量|配置项|初始值|值|内容)[^，。；\n]{0,24}?(?:为|是|=|:)\s*"
        r"[`'\"“「]([^`'\"”」\n]{2,80})[`'\"”」]",
        r"(?:contains?|declares?|hardcodes?|defines?)\s+[`'\"“「]([^`'\"”」\n]{2,80})[`'\"”」]",
    )
    literals: List[Tuple[str, int]] = []
    for pattern in literal_patterns:
        for match in re.finditer(pattern, clause, re.I):
            literal = match.group(1).strip()
            if literal and all(literal != existing for existing, _ in literals):
                literals.append((literal, match.start(1)))
    if not literals:
        return None
    refuted_literals: List[str] = []
    for literal, pos in literals:
        if not re.fullmatch(r"[A-Za-z0-9_./:=\-\[\]{}()'\" ,]+", literal):
            # 非字面量/无法确定归属的内容，宁可保留 FAIL。
            return None
        preceding_paths = [pm for pm in path_matches if pm.end() <= pos]
        if preceding_paths:
            target_path = _norm_rel_path(preceding_paths[-1].group(1))
            targets = [
                excerpt
                for excerpt_path, excerpt in matched_excerpts
                if excerpt_path == target_path
                or excerpt_path.endswith("/" + target_path)
                or target_path.endswith("/" + excerpt_path)
            ]
        else:
            targets = [excerpt for _, excerpt in matched_excerpts]
        if not targets or any(excerpt.get("truncated") for excerpt in targets):
            return None
        if any(literal in str(excerpt.get("content") or "") for excerpt in targets):
            # 摘录确实包含该字面片段，不能证伪此指控（宁可保留 FAIL）。
            return None
        refuted_literals.append(literal)
    if not refuted_literals:
        return None
    return f"声称文件内容包含 {refuted_literals!r}，但提供的摘录中未出现该片段"


#: 通用 SYS QA 口径：数值/阈值一律以编译验收契约与 requirement 为准。
SYS_QA_GUIDANCE_GENERIC = (
    "SYS 声明式系统验收口径（通用，契约驱动）："
    "system.json 的 transitions 是声明式规则，回放器不提供真实时刻/时长，"
    "分支判断由 on_input 的 mode 承载（mode 匹配语义见场景与验收契约）；"
    "数值、阈值、状态名与事件名一律以本任务 acceptance_items（含 TARGET range）与 requirement/state_event_contract 为准，"
    "验收契约明确约定的常量赋值不是硬编码作弊；"
    "按批准场景回放行为与契约状态/事件是否正确判定，不得以未维护真实时长/历史序列判 FAIL。"
    "注意：steps[].actions[].inject_event 仅是测试框架注入的外部刺激事件，"
    "不是本系统发射的输出事件；严禁把 inject_event 误判为本系统产出。"
)


def _split_claim_clauses(evidence: str) -> List[str]:
    text = str(evidence or "").strip()
    if not text:
        return []
    # 编号标记：1) / 1、/ 1. 均可，但小数（0.5 / 0.25）不是编号，
    # 点号后跟数字时不切分，否则数值 clause 会被切碎无法复核。
    markers = list(
        re.finditer(r"(?:^|(?<=[\s。；;]))(\d+(?:[)、]|\.(?!\d))\s*)", text, re.M)
    )
    if len(markers) >= 2:
        clauses: List[str] = []
        for idx, marker in enumerate(markers):
            start = marker.start()
            end = markers[idx + 1].start() if idx + 1 < len(markers) else len(text)
            segment = text[start:end].strip()
            if segment:
                clauses.append(segment)
        return clauses
    parts = [part.strip() for part in re.split(r"(?<=[。；;!?！？])\s*|\n+", text) if part.strip()]
    return parts or [text]


def _apply_grounding_review(
    findings: List[VerifyFinding],
    *,
    excerpts: List[Dict[str, Any]],
    changed_files: List[str],
) -> Tuple[List[VerifyFinding], List[Dict[str, Any]], List[str]]:
    """程序化复核 L2 QA 确定性指控，剔除无根据的 FAIL 依据，保留有根据的 FAIL。"""
    known_paths = {_norm_rel_path(p) for p in changed_files if _norm_rel_path(p)}
    text_excerpts: Dict[str, Dict[str, Any]] = {}
    for item in excerpts or []:
        if not isinstance(item, dict):
            continue
        path = _norm_rel_path(item.get("path"))
        if path:
            known_paths.add(path)
        if path and item.get("kind") == "text":
            text_excerpts[path] = {
                "content": str(item.get("content") or ""),
                "truncated": bool(item.get("truncated")),
            }
    package_entries = _package_json_entries(excerpts)
    reviewed: List[VerifyFinding] = []
    discarded: List[Dict[str, Any]] = []
    notes: List[str] = []

    for finding in findings:
        if finding.result != "FAIL":
            reviewed.append(finding)
            continue
        clauses = _split_claim_clauses(finding.evidence)
        if not clauses:
            reviewed.append(finding)
            continue
        evaluated: List[List[Any]] = []
        refuted_package_any = False
        package_tokens: List[str] = []
        for clause in clauses:
            pkg_reason = _refute_package_script_claim(clause, package_entries, known_paths)
            reason = (
                pkg_reason
                or _refute_missing_file_claim(clause, package_entries, known_paths)
                or _refute_content_mismatch_claim(clause, text_excerpts)
            )
            if pkg_reason:
                refuted_package_any = True
                for token in _extract_claimed_script_names(clause) + _extract_claimed_script_targets(clause):
                    if token not in package_tokens:
                        package_tokens.append(token)
            evaluated.append([clause, reason])
        if refuted_package_any:
            for item in evaluated:
                if item[1]:
                    continue
                clause = item[0]
                if re.search(r"package\.json|\bscripts?\b|脚本|悬空|dangling", clause, re.I) or any(
                    token and token in clause for token in package_tokens
                ):
                    item[1] = "与已被证伪的 package.json scripts 指控存在依赖关系"
        kept: List[str] = []
        dropped: List[Tuple[str, str]] = []
        for clause, reason in evaluated:
            if reason:
                dropped.append((clause, str(reason)))
            else:
                kept.append(clause)
        if not dropped:
            reviewed.append(finding)
            continue
        reason_summary = "；".join(reason for _, reason in dropped)
        record = {
            "ac_id": finding.ac_id,
            "reason": reason_summary[:400],
            "clauses": [clause[:200] for clause, _ in dropped][:4],
        }
        discarded.append(record)
        if not kept:
            reviewed.append(
                VerifyFinding(
                    ac_id=finding.ac_id,
                    result="PASS",
                    defect_type=None,
                    evidence=(
                        "原 FAIL finding 经程序化复核判定为 ungrounded，已从 FAIL 依据中剔除："
                        + reason_summary[:600]
                    ),
                    requirement_quote=None,
                    fix_hint="",
                    suspect_upstream_task_id=None,
                )
            )
            notes.append(
                f"[grounding] 剔除整条 ungrounded finding（ac_id={finding.ac_id}）：{reason_summary[:300]}"
            )
        else:
            reviewed.append(finding.model_copy(update={"evidence": " ".join(kept).strip()}))
            notes.append(
                f"[grounding] 从 finding（ac_id={finding.ac_id}）中剔除 ungrounded 子句：{reason_summary[:300]}"
            )
    if discarded:
        notes.append("[grounding] discarded_findings=" + json.dumps(discarded, ensure_ascii=False))
    return reviewed, discarded, notes


L2_PLACEHOLDER_SEMANTICS_GUIDANCE = (
    "占位符语义辨别（通用规则）：严禁将元数据注释/说明字段（note/comment/"
    "description 等非运行时渲染文本）中用于解释用途或禁止事项的“占位”字眼"
    "机械误判为未实现占位符；真正的未实现占位符是指 TODO/FIXME/空桩逻辑/"
    "演示假数据或玩家可见的占位文案。"
)
L2_SINGLE_PACKAGE_SCOPE_GUIDANCE = (
    "单包写域边界约束：当处于单组/单包合流验收（payload 中 "
    "single_package_scope.review_mode='single_package'，并提供本组 write_scope "
    "与 changed_paths）时，只应针对本组写域或本次变更文件内的缺陷判本组 FAIL；"
    "对上游只读已合入文件发现的疑似问题必须准确填写 failing_symbol_or_path 与 "
    "suspect_upstream_task_id，不得把无权修改的上游文件缺陷算作当前组实现失职。"
    "全工程终检（QA-FINAL）审阅范围是全库，不适用单包写域分流约束。"
)


def build_l2_review_messages(
    task: TaskRecord,
    ctx: Dict[str, Any],
    l1_report: Level1Report,
    workdir: Path,
    changed_files: List[str],
    *,
    vision_enabled: bool = False,
    candidate_files: Optional[List[str]] = None,
    bundle: Any = None,
    review_scope: Optional[Dict[str, Any]] = None,
    extra_image_attachments: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """构造带真实产出文件正文（及可选视觉预览图）的 L2 审阅消息体。

    L2-4: payload 同时附带完整候选文件清单 candidate_files 与契约落地确定性
    预检 contract_grounding（必备产物/声明测试文件/运行时入口/关键代码可见性），
    使 QA 不再只凭旧骨架或声明判断需求是否落地。
    """
    # bootstrap/TECH 骨架口径：剥掉 SYS 业务规则注入（SYS/INTEG/QA-FINAL 不变）。
    is_bootstrap_tech = task.kind == TaskKind.TECH
    if is_bootstrap_tech:
        ctx = skeleton_review_context(ctx)
    acs = ctx.get("acceptance_criteria", [])
    manifest_files = _l2_normalize_candidate_files(
        candidate_files if candidate_files is not None else changed_files
    )
    excerpts, image_blocks = collect_artifact_excerpts(
        workdir,
        changed_files,
        include_images=vision_enabled,
        **_l2_excerpt_budget(ctx, workdir, changed_files),
    )
    runtime_frame_meta: List[Dict[str, Any]] = []
    if extra_image_attachments:
        for att in extra_image_attachments:
            block = normalize_image_attachment_to_block(att)
            if block is None:
                continue
            image_blocks.append(block)
            runtime_frame_meta.append(
                {
                    "label": str(att.get("label") or att.get("state") or f"frame_{len(runtime_frame_meta) + 1}"),
                    "state": str(att.get("state") or ""),
                    "width": int(att.get("width") or 0),
                    "height": int(att.get("height") or 0),
                    "canvas_stats": att.get("canvas_stats") or {},
                }
            )
    contract_grounding = evaluate_l2_contract_grounding(
        task, ctx, workdir, manifest_files, excerpts=excerpts, bundle=bundle
    )
    payload_obj: Dict[str, Any] = {
        "task_id": task.task_id,
        "task_kind": task.kind.value,
        "depends_on": list(task.depends_on),
        "requirement": ctx.get("requirement", {}),
        "acceptance_criteria": acs,
        **{key: ctx[key] for key in ("acceptance_items", "acceptance_contract_version",
                                    "acceptance_contract_sha256", "acceptance_basis_sha256",
                                    "numeric_grounding_mode", "acceptance_contract_compile_warnings") if key in ctx},
        "l1_report": l1_report.model_dump(mode="json"),
        "canon_entries": ctx.get("canon_entries", []),
        "adr_entries": ctx.get("adr_entries", []),
        "candidate_files": manifest_files,
        "contract_grounding": contract_grounding,
        "artifact_excerpts": excerpts,
        "deterministic_checks": _build_deterministic_checks(excerpts, changed_files),
        **({"review_scope": BOOTSTRAP_SKELETON_REVIEW_SCOPE} if is_bootstrap_tech else {}),
        **({"single_package_scope": review_scope} if review_scope else {}),
        **({"runtime_visual_frames": runtime_frame_meta} if runtime_frame_meta else {}),
    }
    qa_final_checklist = ctx.get("qa_final_rework_checklist")
    qa_final_checklist_guidance = ""
    if qa_final_checklist:
        payload_obj["qa_final_rework_checklist"] = qa_final_checklist
        qa_final_checklist_guidance = (
            "本包携带 QA-FINAL 打回返工整改清单（payload 字段 qa_final_rework_checklist）："
            "必须逐条核验清单中的每一项终检问题是否已彻底修复，"
            "任意一条未彻底修复必须判 decision='FAIL'，并在 findings/notes 中明确指出未修复的清单项及证据；"
            "严禁放行仍有清单遗留缺陷的候选包。"
        )
    items = payload_obj.get("acceptance_items")
    if isinstance(items, list) and items:
        evaluation = evaluate_contract_items(items, collect_contract_evidence(ctx, l1_report.details))
        verified = {v["ac_id"] for v in evaluation["verdicts"]
                    if v["deterministic"] and v["status"] == "PASS"}
        payload_obj["deterministic_verified_acs"] = sorted(verified)
        annotated = []
        for item in items:
            entry = dict(item)
            entry.pop("qa_marker", None)
            entry["deterministic_verified"] = entry.get("ac_id") in verified
            if entry["deterministic_verified"]:
                entry["qa_marker"] = "[已由确定性门验真 PASS，禁止就实现方式/口径再判 FAIL，仅允许举证明确作弊或与契约直接矛盾]"
            annotated.append(entry)
        payload_obj["acceptance_items"] = annotated
    tech_guidance = BOOTSTRAP_SKELETON_REVIEW_NOTE if is_bootstrap_tech else ""
    if is_bootstrap_tech and "game/project.godot" in manifest_files:
        tech_guidance += (
            "请引用 project.godot 的启动路径、main.tscn 的根节点脚本绑定、main.gd 的实际处理语句。"
            "沿 _ready 和 se_drive 跟踪到被调用函数，检查场景装配、空处理器和硬编码结果，"
            "不能仅凭函数名、注释或验收条款判通过。"
        )
    art_aud_guidance = ""
    if task.kind == TaskKind.ART:
        art_aud_guidance = (
            "ART 只按以下客观项验收：文件存在、格式、尺寸、与 index.yaml 一致、req 覆盖、状态变体齐全，"
            "以及同物理对象多状态变体的主体形状/轮廓连续性（例如开关灯 on/off 必须保持相同主体形体，"
            "若关灯是圆形而开灯变成光束等完全无关物体属于客观状态一致缺陷，必须判 FAIL，严禁按主观审美放过）。"
            "即使 AC 或契约提及极简风格统一性、负空间、视觉节奏等纯主观审美，也只在 notes 写 "
            "REVIEW_REQUIRED 交人工/终验审阅，不阻塞交付，不得据此否决 contract_checks。"
            "纯审美 AC 的 finding 填 PASS，客观项全部通过则 decision 为 PASS。"
            "每个客观缺陷单列 FAIL，写明文件、预期与实测差异。"
        )
    elif task.kind == TaskKind.AUD:
        art_aud_guidance = (
            "对于 ART/AUD 自动化管线任务，二进制 SVG/WAV 由确定性资产合成器根据 index.yaml 的 items 自动落盘为几何矢量代理/可循环 PCM 切片；"
            "你应严格核查：1) index.yaml 是否完整覆盖全部 AC、状态/事件绑定与全局约束（无自相矛盾）；"
            "2) items 中引用的每个资产文件是否均已真实落盘且尺寸/色板/时长/无削波均与 L1 报告一致；"
            "不要仅因自动化合成资产并非人工精绘位图或数分钟录音室母带而判 FAIL。"
        )
    contract_schema = ""
    contract_guidance = ""
    if contract_grounding.get("gate_active"):
        contract_schema = (
            "contract_checks: {requirement_landed: bool, runtime_entry_wired: bool, "
            "declared_tests_present: bool, key_code_visible: bool, evidence: str}, "
        )
        contract_guidance = (
            "本任务已绑定产物契约（contract_grounding.gate_active=true）。candidate_files 是本组交付的完整候选文件清单；"
            "artifact_excerpts 只是候选文件的正文摘录；contract_grounding.key_file_excerpt_status 标出每个关键文件是否在候选清单、"
            "是否缺失、是否被截断（truncated=true）。除既有 findings 外，你必须在 JSON 顶层输出 contract_checks 对象，逐项给出布尔值与 evidence："
            "{requirement_landed: 本轮 requirement/acceptance_criteria 描述的需求与接口是否已在候选产物中真实落地（而不是仅有旧骨架、占位、声明或旧实现）；"
            "runtime_entry_wired: contract_grounding.runtime_entry_files 列出的运行时入口是否真实加载/调用本轮需求相关的模块、数据与接口，"
            "而不是保留旧骨架或未接线的旧入口（该列表为空表示本任务不独立交付运行入口，此字段填 true）；"
            "declared_tests_present: contract_grounding.declared_test_files 列出的每个声明测试文件是否既出现在 candidate_files 中又存在于候选工作区；"
            "key_code_visible: contract_grounding.key_file_excerpt_status 中全部关键代码是否完整可见（无缺失、无截断）；evidence: str}。"
            "contract_grounding.violations 是确定性预检已确认的违规，可直接采信。"
            "只要任一核查为 false，或属于无法从候选清单/摘录证实的项，必须判 decision='FAIL' 并给出对应 FAIL finding；"
            "不得因为 l1_report 声明通过、产物由旧版本/旧骨架声明而来、或旧骨架仍可运行就判 PASS。"
            "contract_checks 缺失、字段缺失或非布尔值将被系统按未证实强制判 FAIL。"
        )
        if isinstance(ctx.get("acceptance_items"), list) and ctx["acceptance_items"]:
            contract_guidance += (
                "acceptance_items 是编译后的可执行契约条款（含 strength/check_id/thresholds/measurement/uncompiled）："
                "HARD 未通过必须判 FAIL；TARGET 按 range 数值实测判定（超范围 FAIL、范围内 PASS），不凭语义印象；"
                "ADVISORY 未通过只记 advisory finding，不阻塞通过；uncompiled=true 的条款为语义评审项。"
                "确定性检查/回放/数值证据优先于 QA 自述，冲突时以确定性证据为准。"
            )
        if task.kind == TaskKind.SYS:
            contract_guidance += (
                "SYS 声明式系统允许在 *_system.json 的 initial_state 中声明非契约命名空间"
                "（不以 ST_/EVT_/IN_ 开头）的内部记忆键，并在 transitions 的 when_state/set_state 中引用，"
                "以表达跨动作锁定/历史语义；这些内部键不写入 states 暴露数组，属于合法实现，"
                "不得仅因 initial_state 或规则引用此类内部键而判契约外状态或接口不合契约。"
            )
    if task.kind == TaskKind.SYS:
        sys_guidance = SYS_QA_GUIDANCE_GENERIC
    else:
        sys_guidance = ""
    if payload_obj.get("deterministic_verified_acs"):
        contract_guidance += "已由确定性门验真 PASS 的条款须遵守 qa_marker，仍须审查明确作弊和契约矛盾。"
    sys_prompt = (
        "你是独立 QA 验收专家，必须严守作者与评者分离。"
        + sys_guidance
        + "必须仔细审查 artifact_excerpts 中的真实产出代码/文本/资源。"
        + ("" if task.kind == TaskKind.ART else "检查是否存在针对测试场景写死作弊、遗漏边界分支或风格违背。")
        + "artifact_excerpts 中 truncated=true 仅表示展示片段截断，不代表产物文件不完整，不得据此判缺件。"
        + tech_guidance
        + art_aud_guidance
        + contract_guidance
        + qa_final_checklist_guidance
        + L2_PLACEHOLDER_SEMANTICS_GUIDANCE
        + L2_SINGLE_PACKAGE_SCOPE_GUIDANCE
        + "若当前为 INTEG / QA_FINAL 联调任务且缺陷根因在上游已合并任务（必须在 depends_on 内），请在 finding 中填写 suspect_upstream_task_id。"
        "若判 REQUIREMENT_DEFECT，必须逐字引用需求原文填入 requirement_quote。"
        "强制证据接地规则：任何关于文件缺失、脚本悬空、字段内容不符的 FAIL 指控，"
        "必须逐字引用 artifact_excerpts 或文件清单中的对应片段作为证据；"
        "无法在提供的摘录中直接看到的，只能写入 notes，不得作为 FAIL 依据。"
        "只依据提供的摘录与确定性检查结果审阅，不得臆测未提供的文件内容；"
        "deterministic_checks 给出 package.json scripts 目标文件存在性的确定性核验结果，可直接采信。"
        "严格返回 JSON: {decision: 'PASS'|'FAIL', findings: [{ac_id: str, result: 'PASS'|'FAIL', "
        "defect_type: 'IMPLEMENTATION'|'REQUIREMENT_DEFECT'|null, evidence: str, "
        "requirement_quote: str|null, fix_hint: str, suspect_upstream_task_id: str|null, "
        "failure_category: 'SCENARIO_ASSERT'|'CONTRACT_SYMBOL'|'WRITE_SCOPE'|'BUILD_OR_IMPORT'|'ENTRY_CONTRACT'|'UI_OCCLUSION'|'STATE_INDISTINCT'|'AUDIO_TIMING_OR_CLIP'|'NARRATIVE_TONE'|'OTHER'|null, "
        "failing_symbol_or_path: str|null}], "
        + contract_schema
        + "notes: '...'}。每个 AC 都必须有 finding，通过时也要列出 PASS。"
        "注意：defect_type 只能为 'IMPLEMENTATION'、'REQUIREMENT_DEFECT' 或 null（PASS 时填 null），严禁自造其他枚举值。"
    )
    text_body = json.dumps(payload_obj, ensure_ascii=False)
    if image_blocks:
        user_content: Any = [{"type": "text", "text": text_body}, *image_blocks]
    else:
        user_content = text_body
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_content},
    ]


# 兼容仍将审美意见写成 FAIL 的评者。混合证据保留给原有缺陷和契约检查。
_ART_AESTHETIC = re.compile(
    r"REVIEW_REQUIRED|审美|风格|负空间|留白|视觉节奏|美感|构图|视觉层次|美术统一性|"
    r"aesthetic|negative space|visual rhythm|style consistency", re.I
)
_ART_OBJECTIVE_DEFECT = re.compile(
    r"未提供|未交付|未落盘|不存在|漏项|不完整|不齐|未覆盖|不全|少了|"
    r"(?:尺寸|宽度|高度|分辨率|viewBox|格式)(?!正确|符合|一致|无误|合规)|解析失败|路径错误|损坏|空文件|"
    r"(?:index(?:\.yaml)?|索引|req(?:_id)?|状态|变体|路径|文件名|文件|资产|条目|绑定|引用|覆盖)(?:声明|记录|内容|数量|与实物|与实际)?(?:不一致|不符|错误|遗漏|不匹配|缺失|缺少|不足)|"
    r"(?:主体|两态|多态|状态间|开关态|on/off|开关灯).{0,16}(?:形状|轮廓|形体|几何)(?:不一致|割裂|断裂|突变|完全不同|不符|不连续)|"
    r"(?:形状|轮廓|形体|几何)(?:不一致|割裂|断裂|突变|完全不同)|"
    r"(?:圆形|主体).{0,10}(?:变成|变为).{0,10}(?:光束|完全不同|无关物体)|"
    r"STATE_INCONSISTENT|silhouette\s*(?:drift|mismatch|broken|rupture)|shape\s*(?:mismatch|inconsistent|rupture)|"
    r"缺少(?!负空间|留白|视觉节奏|风格|美感)|缺失(?!负空间|留白|视觉节奏|风格|美感)|missing|mismatch|invalid|wrong size|incomplete", re.I
)


def _defer_art_aesthetics(findings: List[VerifyFinding]) -> List[str]:
    reviews = []
    for i, finding in enumerate(findings):
        if finding.result != "FAIL" or not _ART_AESTHETIC.search(finding.evidence):
            continue
        if _ART_OBJECTIVE_DEFECT.search(finding.evidence):
            continue
        reviews.append(f"REVIEW_REQUIRED 人工/终验审阅 [{finding.ac_id}] {finding.evidence} {finding.fix_hint}")
        findings[i] = VerifyFinding(ac_id=finding.ac_id, result="PASS", evidence="审美意见转人工/终验审阅。")
    return reviews


def _plan_evidence_shards(
    effective_files: List[str],
    truncated_key_files: Sequence[str],
    *,
    max_shards: int = 4,
) -> Optional[List[List[str]]]:
    """Split ``effective_files`` into bounded shards so truncated key files get dedicated budgets."""
    if len(effective_files) <= 1 or not truncated_key_files:
        return None
    truncated_set = {_norm_rel_path(p) for p in truncated_key_files if p}
    primary: List[str] = [p for p in effective_files if _norm_rel_path(p) in truncated_set]
    others: List[str] = [p for p in effective_files if _norm_rel_path(p) not in truncated_set]
    if not primary:
        return None
    if len(primary) > max_shards:
        return None
    shards: List[List[str]] = [[p] for p in primary]
    if others:
        if len(shards) < max_shards:
            shards.append(list(others))
        else:
            for idx, path in enumerate(others):
                shards[idx % len(shards)].append(path)
    return [s for s in shards if s]


def _merge_sharded_reports(reports: Sequence[Level2Report], acs: Sequence[Dict[str, Any]]) -> Level2Report:
    """Conservatively merge shard QA reports: any FAIL wins; PASS requires every shard PASS."""
    by_ac: Dict[str, List[VerifyFinding]] = {}
    for rep in reports:
        for finding in rep.findings:
            by_ac.setdefault(finding.ac_id, []).append(finding)
    merged_findings: List[VerifyFinding] = []
    ordered_ac_ids: List[str] = []
    for ac in acs:
        aid = str(ac.get("ac_id") or "").strip() if isinstance(ac, dict) else ""
        if aid and aid not in ordered_ac_ids:
            ordered_ac_ids.append(aid)
    for aid in by_ac:
        if aid not in ordered_ac_ids:
            ordered_ac_ids.append(aid)
    for aid in ordered_ac_ids:
        items = by_ac.get(aid) or []
        if not items:
            continue
        fails = [f for f in items if f.result == "FAIL"]
        if fails:
            merged_findings.append(fails[0])
        else:
            merged_findings.append(max(items, key=lambda f: len(f.evidence or "")))
    decision = "FAIL" if (
        any(r.decision == "FAIL" for r in reports)
        or any(f.result == "FAIL" for f in merged_findings)
    ) else "PASS"
    reviewers = list(dict.fromkeys(r.reviewer_model for r in reports if r.reviewer_model))
    notes = (
        f"[L2-4 evidence_sharded: {len(reports)} shards] "
        + " | ".join(r.notes[:180] for r in reports if r.notes)
    )
    return Level2Report(
        decision=decision,  # type: ignore[arg-type]
        reviewer_model=reviewers[0] if reviewers else "l2-qa",
        findings=merged_findings,
        notes=notes[:1500],
    )


def run_level2_qa(
    task: TaskRecord,
    ctx: Dict[str, Any],
    l1_report: Level1Report,
    bundle: HandoffBundle,
    workdir: Path,
    *,
    changed_files: Optional[List[str]] = None,
    candidate_files: Optional[List[str]] = None,
    is_mock_mode: bool = True,
    raise_on_invalid_checks: bool = False,
    qa_config: Dict[str, Any] | None = None,
    approved_scenarios_frozen: bool = False,
    review_scope: Optional[Dict[str, Any]] = None,
    extra_image_attachments: Optional[Sequence[Dict[str, Any]]] = None,
    _shard_depth: int = 0,
) -> Level2Report:
    """
    §8.3 独立 QA L2 审阅（与作者不同实例、全新会话）：
    - mock 模式：默认严谨核对产出摘要并支持故障注入（fail_once / fail_always / req_defect_bad_quote / req_defect_valid / integ_suspect_upstream）；
    - api 模式：将 workdir 真实产出文件内容与可选视觉图发给独立异构 LLM 审阅，杜绝盲审。
    """
    if task.kind == TaskKind.TECH:
        # bootstrap 骨架口径（仅 TECH）：验收标准与 requirement 同步收窄，
        # build_l2_review_messages 内还会再收窄一次（幂等）。
        ctx = skeleton_review_context(ctx)
    faults: List[str] = list(ctx.get("injected_faults", []))
    attempt = int(ctx.get("attempt", 1))
    raw_acs = ctx.get("acceptance_criteria", [])
    acs = (
        [
            ac
            for ac in raw_acs
            if isinstance(ac, dict) and str(ac.get("ac_id") or "").strip()
        ]
        if isinstance(raw_acs, list)
        else []
    )
    first_ac = str(acs[0]["ac_id"]) if acs else f"{task.task_id}-AC1"
    allowed_up = set(task.depends_on)
    effective_files = list(changed_files) if changed_files is not None else list(l1_report.details.get("changed_files", []))
    manifest_files = _l2_normalize_candidate_files(
        candidate_files if candidate_files is not None else effective_files
    )

    # 空 AC 确定性硬失败（mock 与 API 分支皆然）：没有验收条款就无从审阅，禁止空 findings 默认 PASS。
    if not acs:
        reviewer = "mock-heterogeneous-qa" if is_mock_mode else str((qa_config or {}).get("model") or "l2-qa")
        return Level2Report(
            decision="FAIL",
            reviewer_model=reviewer,
            findings=[
                VerifyFinding(
                    ac_id=first_ac,
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence=(
                        "L2 QA 缺少有效的 acceptance_criteria（为空或缺少 ac_id），"
                        "无法逐条验收，判定 FAIL（insufficient_criteria，禁止空 AC 默认 PASS）。"
                    ),
                    fix_hint="请先在任务上下文提供非空且带 ac_id 的 acceptance_criteria 后再提交 L2 审阅。",
                )
            ],
            notes="insufficient_criteria: acceptance_criteria 为空或缺少 ac_id，禁止默认 PASS。",
        )

    # 故障注入分支（供测试 O8/O9/O10/O12、联调反打上游及前端演练）
    if "integ_suspect_upstream" in faults:
        suspect = next((d for d in task.depends_on if d.startswith("SYS-")), task.depends_on[0] if task.depends_on else None)
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=f"[联调 QA 归因] 联调失败根因位于上游零件 {suspect} 接口与表现资源不匹配，建议在 G2 反打上游返工。",
                fix_hint=f"请退回 {suspect} 补齐状态/事件导出接口后重新联调。",
                suspect_upstream_task_id=suspect,
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if "fail_always" in faults or (f"fail_attempt_{attempt}" in faults) or ("fail_once" in faults and attempt == 1):
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=f"[QA 审阅第 {attempt} 次] 产出未满足 {first_ac} 验收细节，请按指引返工。",
                fix_hint="补齐边界分支处理与样式梯度后重交。",
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if "req_defect_bad_quote" in faults:
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="REQUIREMENT_DEFECT",
                evidence="QA 主观认为需求边界不清，但伪造了一句原文引用。",
                requirement_quote="一段完全不存在于交接包原文中的伪造需求文字",
                fix_hint="需退回重做",
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if "req_defect_valid" in faults:
        real_quote = ""
        if task.kind == TaskKind.NAR and getattr(bundle.narrative_requirements, "stage_deliverables", None):
            real_quote = str(bundle.narrative_requirements.stage_deliverables[0].deliverable_spec or "")[:24]
        elif task.kind == TaskKind.SYS and getattr(bundle.system_requirements, "stage_deliverables", None):
            rules = bundle.system_requirements.stage_deliverables[0].business_rules or []
            if rules:
                real_quote = str(rules[0] or "")[:24]
        elif task.kind == TaskKind.ART and getattr(bundle.art_requirements, "stage_deliverables", None):
            real_quote = str(bundle.art_requirements.stage_deliverables[0].deliverable_spec or "")[:24]
        elif task.kind == TaskKind.AUD and getattr(bundle.audio_requirements, "stage_deliverables", None):
            real_quote = str(bundle.audio_requirements.stage_deliverables[0].deliverable_spec or "")[:24]
        if not real_quote:
            for candidate_txt in getattr(bundle, "raw_searchable_texts", None) or ():
                cleaned = str(candidate_txt or "").strip()
                if cleaned:
                    real_quote = cleaned[:24]
                    break
        if not real_quote:
            real_quote = str(getattr(task, "title", "") or "").strip()[:24] or "需求原文"
        findings = [
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="REQUIREMENT_DEFECT",
                evidence="验收发现需求指标在当前体量或试玩体验下需要调整。",
                requirement_quote=real_quote,
                fix_hint="建议经 G3 导出 change_request.yaml 回流第一层。",
            )
        ]
        norm_findings, extra = _normalize_findings(findings, bundle, allowed_upstream_ids=allowed_up)
        return Level2Report(decision="FAIL", reviewer_model="mock-qa", findings=norm_findings, notes=extra)

    if is_mock_mode:
        excerpts, _ = collect_artifact_excerpts(workdir, effective_files, include_images=False)
        real_count = sum(1 for item in excerpts if item.get("kind") != "missing")
        missing_paths = [item.get("path") for item in excerpts if item.get("kind") == "missing"]
        if real_count == 0 or missing_paths or not effective_files:
            finding = VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=(
                    f"L2 Mock 审阅未读取到完整真实产出文件（changed_files={len(effective_files)}，"
                    f"可读={real_count}，缺失={missing_paths[:3]}），禁止判为通过。"
                ),
                fix_hint="请先交付真实产出文件并传入 changed_files 后再提交 L2 审阅。",
            )
            return Level2Report(
                decision="FAIL",
                reviewer_model="mock-heterogeneous-qa",
                findings=[finding],
                notes="L2 审阅缺少真实产出文件或存在缺失路径，拒绝通过（禁止 0 文件/缺文件盲审假绿）。",
            )
        findings = [
            VerifyFinding(
                ac_id=ac["ac_id"],
                result="PASS",
                evidence=f"L1 脚本已验证，L2 审阅 {real_count} 份真实产出文件并核对 {ac['ac_id']} 与 Canon/ADR 一致。",
            )
            for ac in acs
        ]
        notes = f"通过独立 L2 审阅（核查产出文件 {real_count} 份）。"
        decision = "PASS"
        contract_items = ctx.get("acceptance_items") if isinstance(ctx.get("acceptance_items"), list) else []
        if contract_items:
            evidence = collect_contract_evidence(
                ctx, l1_report.details if isinstance(l1_report.details, dict) else None)
            strength_result = apply_contract_strength(
                contract_items, findings, decision, evidence, finding_cls=VerifyFinding)
            findings, decision = strength_result["findings"], strength_result["decision"]
            notes += " [L2-4 contract strength] " + json.dumps(
                contract_strength_summary(strength_result), ensure_ascii=False)
        return Level2Report(
            decision=decision,  # type: ignore[arg-type]
            reviewer_model="mock-heterogeneous-qa",
            findings=findings,
            notes=notes,
        )

    # 真实 API 独立审阅（附真实产出文件内容与可选视觉预览图；支持 Magpie 本地反代网关）
    cfg = qa_config or {}
    route = resolve_l2_qa_route(cfg, is_mock_mode=False)
    provider = route["provider"]
    api_base = route["api_base"]
    model_name = route["model"]
    fallback_model = route["fallback_model"]
    vision_enabled = route["vision_enabled"]

    is_cli = route.get("adapter") == "cli"
    if not is_cli and not str(model_name or "").strip():
        logger.error("L2 QA 配置错误：provider=%s 未指定 model。", provider)
        raise OrchestratorError(
            "ERR_CONFIG_INVALID",
            (
                f"L2 QA 配置错误：provider={provider} 未指定 model，"
                "拒绝兜底使用 gpt-4o-mini / auto/qwen4-max 等默认模型。"
            ),
            {
                "provider": provider,
                "model": "",
                "reason": "missing_model",
                "config_key": "qa_verifier.model",
                "verdict": "NO_VERDICT",
            },
        )
    cli_runtime = str(route.get("runtime") or provider) if is_cli else ""
    key_env = str(cfg.get("api_key_env") or "").strip()
    if is_cli:
        api_key = str(cfg.get("api_key") or "").strip() or (os.environ.get(key_env, "").strip() if key_env else "")
    else:
        api_key = (
            str(cfg.get("api_key") or "").strip()
            or (os.environ.get(key_env, "").strip() if key_env else "")
            or os.environ.get("QA_API_KEY", "").strip()
            or resolve_provider_api_key(provider, api_key="", api_key_env="", api_base=api_base)
        )
        if not api_key:
            expected_env = key_env or default_api_key_env_for_provider(provider)
            logger.error("L2 QA 模型调用失败：未配置 API 密钥（provider=%s, model=%s）。", provider, model_name)
            raise OrchestratorError(
                "ERR_L2_QA_MODEL_FAILED",
                f"未配置 QA_API_KEY / {expected_env}，无法执行真实 L2 QA 审阅",
                {"provider": "l2_qa", "upstream_provider": provider, "model": model_name, "attempts": 0, "reason": "missing_api_key"},
            )

    # 真实 API 路径同样先做确定性文件存在性校验：不得把缺失/空交付交给模型"自由裁量"。
    api_excerpts, _ = collect_artifact_excerpts(
        workdir,
        effective_files,
        include_images=False,
        **_l2_excerpt_budget(ctx, workdir, effective_files),
    )
    api_missing = [item.get("path") for item in api_excerpts if item.get("kind") == "missing"]
    api_real_count = sum(1 for item in api_excerpts if item.get("kind") != "missing")
    if api_real_count == 0 or api_missing or not effective_files:
        first_ac = acs[0]["ac_id"] if acs else f"{task.task_id}-AC1"
        return Level2Report(
            decision="FAIL",
            reviewer_model=str((qa_config or {}).get("model") or "l2-qa"),
            findings=[
                VerifyFinding(
                    ac_id=first_ac,
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence=(
                        f"L2 API 审阅未读取到完整真实产出文件（changed_files={len(effective_files)}，"
                        f"可读={api_real_count}，缺失={api_missing[:3]}），禁止判为通过。"
                    ),
                    fix_hint="请先交付真实产出文件并传入有效 changed_files 后再提交 L2 审阅。",
                )
            ],
            notes="L2 审阅缺少真实产出文件或存在缺失路径，确定性拒绝通过。",
        )

    gate = evaluate_l2_contract_grounding(
        task, ctx, workdir, manifest_files, excerpts=api_excerpts, bundle=bundle
    )
    if ctx.get("acceptance_contract_sha256") and gate.get("truncated_key_files"):
        incomplete = set(gate["truncated_key_files"])
        if _shard_depth == 0 and len(effective_files) > 1:
            shards = _plan_evidence_shards(effective_files, list(gate["truncated_key_files"]))
            if shards and len(shards) > 1:
                shards_fit = True
                for shard in shards:
                    shard_excerpts, _ = collect_artifact_excerpts(
                        workdir,
                        shard,
                        include_images=False,
                        **_l2_excerpt_budget(ctx, workdir, shard),
                    )
                    shard_gate = evaluate_l2_contract_grounding(
                        task, ctx, workdir, manifest_files, excerpts=shard_excerpts, bundle=bundle
                    )
                    if shard_gate.get("truncated_key_files"):
                        shards_fit = False
                        break
                if shards_fit:
                    logger.info(
                        "L2 QA 证据自动分片审阅 [task=%s shards=%s truncated=%s]",
                        task.task_id,
                        len(shards),
                        sorted(incomplete),
                    )
                    shard_reports = [
                        run_level2_qa(
                            task,
                            ctx,
                            l1_report,
                            bundle,
                            workdir,
                            changed_files=shard,
                            candidate_files=manifest_files,
                            is_mock_mode=False,
                            raise_on_invalid_checks=raise_on_invalid_checks,
                            qa_config=qa_config,
                            approved_scenarios_frozen=approved_scenarios_frozen,
                            review_scope=review_scope,
                            extra_image_attachments=extra_image_attachments,
                            _shard_depth=_shard_depth + 1,
                        )
                        for shard in shards
                    ]
                    return _merge_sharded_reports(shard_reports, acs)
        # 单文件本身超过硬上限或分片上限不足：降级为可重试的「证据不全」NO_VERDICT（不产生语义判卷）。
        raise OrchestratorError(
            "ERR_L2_QA_EVIDENCE_INCOMPLETE",
            "独立审阅所需关键文件超出证据预算，证据不全（NO_VERDICT），可扩充预算或分片续读后重试。",
            {"reason": "evidence_incomplete", "verdict": "NO_VERDICT",
             "attempts": 0, "retryable": True,
             "retry_after_evidence_expansion": True,
             "files": [{k: v for k, v in item.items() if k != "content"}
                       for item in api_excerpts if item.get("path") in incomplete]},
        )
    messages = build_l2_review_messages(
        task,
        ctx,
        l1_report,
        workdir,
        effective_files,
        vision_enabled=vision_enabled,
        candidate_files=manifest_files,
        bundle=bundle,
        review_scope=review_scope,
        extra_image_attachments=extra_image_attachments,
    )

    raw_stream = cfg.get("stream")
    if raw_stream is None:
        stream = (not is_cli) and provider not in ("google", "anthropic")
    else:
        stream = raw_stream is True
    settings = resolve_l2_qa_call_settings(cfg)
    timeout_sec = float(settings["timeout_sec"])
    attempts = int(settings["attempts"])
    base_sec = float(settings["base_sec"])
    used_fallback = False
    logger.info(
        "L2 QA 调用配置 [task=%s model=%s timeout=%ss attempts=%s max_retries=%s fallback=%s]",
        task.task_id,
        model_name,
        timeout_sec,
        attempts,
        settings["max_retries"],
        fallback_model or "-",
    )
    def checked_call(model, **kwargs):
        if is_cli:
            response, count = _call_l2_qa_cli_model(
                model,
                runtime=cli_runtime,
                key_env=key_env,
                api_key=api_key,
                messages=kwargs["messages"],
                timeout_sec=kwargs["timeout_sec"],
                attempts=kwargs["attempts"],
                base_sec=kwargs["base_sec"],
            )
        else:
            response, count = _call_l2_qa_model(model, provider=provider, **kwargs)
        choice = (response.get("choices") or [{}])[0] or {}
        content = (choice.get("message") or {}).get("content")
        if choice.get("finish_reason") == "length" or not isinstance(content, str) or not content.strip():
            try:
                partial = json.loads(content) if isinstance(content, str) else {}
            except ValueError:
                partial = {}
            raise OrchestratorError("ERR_L2_QA_MODEL_FAILED", "L2 QA 内容为空或被截断",
                {"model": model, "attempts": count, "timeout_sec": timeout_sec,
                 "provider": "l2_qa", "error_type": "qa_transport_error", "verdict": "NO_VERDICT",
                 "reason": "length" if choice.get("finish_reason") == "length" else "empty_content",
                 **_qa_response_details(response, partial if isinstance(partial, dict) else {})})
        return response, count

    actual_attempts = 0
    try:
        data, actual_attempts = checked_call(
            model_name,
            api_base=api_base,
            api_key=api_key,
            messages=messages,
            timeout_sec=timeout_sec,
            attempts=attempts,
            base_sec=base_sec, stream=stream, max_tokens=settings["max_tokens"],
        )
    except OrchestratorError as primary_exc:
        logger.warning("L2 QA 主模型调用失败 [task=%s model=%s]: %s", task.task_id, model_name, primary_exc.message)
        if not fallback_model:
            raise
        logger.warning(
            "L2 QA 主模型失败，降级同角色备用模型 [task=%s primary=%s fallback=%s]",
            task.task_id,
            model_name,
            fallback_model,
        )
        try:
            data, fallback_attempts = checked_call(
                fallback_model,
                api_base=api_base,
                api_key=api_key,
                messages=messages,
                timeout_sec=timeout_sec,
                # 至少 2 次：400 参数不兼容（reasoning_effort 等）
                # 去参重建需要第二次请求才能真正发出。
                attempts=2,
                base_sec=base_sec, stream=stream, max_tokens=settings["max_tokens"],
            )
            used_fallback = True
            actual_attempts = int(primary_exc.details.get("attempts", attempts)) + fallback_attempts
        except OrchestratorError as fallback_exc:
            logger.error(
                "L2 QA 备用模型调用也失败 [task=%s fallback=%s]: %s",
                task.task_id,
                fallback_model,
                fallback_exc.message,
            )
            merged_details = {
                **primary_exc.details,
                "fallback_model": fallback_model,
                "fallback_attempted": True,
                "fallback_error": fallback_exc.details,
                "total_attempts": int(primary_exc.details.get("attempts", attempts))
                + int(fallback_exc.details.get("attempts", 1)),
            }
            raise OrchestratorError(
                "ERR_L2_QA_MODEL_FAILED",
                f"{primary_exc.message}；备用模型 {fallback_model} 也失败：{fallback_exc.message}",
                merged_details,
            ) from None
    effective_model = fallback_model if used_fallback else model_name
    expected = sorted({str(ac["ac_id"]) for ac in acs if isinstance(ac, dict) and ac.get("ac_id")})
    # 独立于 HTTP 重试预算，纠正轮各只发一次请求。
    prior_failure = False
    for repair in range(3):
        try:
            parsed = extract_json_object(data["choices"][0]["message"]["content"])
            if not isinstance(parsed, dict):
                raise ValueError("expected JSON object")
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, OrchestratorError):
            parsed = {}
        original = parsed
        parsed = _normalize_qa_shape(parsed)
        decision_values = str(parsed.get("decision") or "").strip().upper()
        raw_items = parsed.get("findings")
        problems = []
        if decision_values not in ("PASS", "FAIL"):
            problems.append("JSON 非法或缺少合法 decision")
        if not isinstance(raw_items, list) or not raw_items:
            problems.append("findings 为空或格式非法")
            raw_items = []
        covered = set()
        for item in raw_items:
            if (not isinstance(item, dict) or not isinstance(item.get("ac_id"), str)
                    or not item["ac_id"].strip()
                    or str(item.get("result")).strip().upper() not in ("PASS", "FAIL")):
                problems.append("finding 缺少合法 ac_id 或 result")
                continue
            covered.add(item["ac_id"])
        missing = sorted(set(expected) - covered)
        if missing:
            problems.append("findings 未覆盖 AC")
        # 仅纠正格式，不重试真实否决或把 false 改成 true。
        if gate["gate_active"] and not gate["violations"] and decision_values == "PASS" and not any(
            isinstance(item, dict) and str(item.get("result")).strip().upper() == "FAIL"
            for item in raw_items
        ):
            _, checks, _, malformed = _contract_response_fields(parsed, gate)
            if malformed and False not in checks.values():
                problems.extend(malformed)
        if prior_failure and decision_values == "PASS":
            problems.append("不得将原否决改为通过")
        contract_checks = parsed.get("contract_checks")
        if isinstance(contract_checks, dict) and False in contract_checks.values():
            prior_failure = True
        prior_failure |= decision_values == "FAIL" or any(
            isinstance(x, dict) and str(x.get("result")).strip().upper() == "FAIL" for x in raw_items)
        if not problems:
            break
        issue = "；".join(dict.fromkeys(problems))
        diagnostics = _qa_response_details(data, original)
        if repair == 2:
            raise OrchestratorError(
                "ERR_L2_QA_MODEL_FAILED",
                f"L2 QA 响应两次纠正后仍不完整：{issue}",
                {"provider": "l2_qa", "model": effective_model, "attempts": actual_attempts,
                 "timeout_sec": timeout_sec, "error_type": "qa_transport_error",
                 "reason": "invalid_model_json" if not parsed else "invalid_findings",
                 "verdict": "NO_VERDICT", "missing_ac_ids": missing, "format_retries": repair, **diagnostics},
            )
        logger.warning("L2 QA 格式纠正 %s/2 [task=%s content_len=%s parsed_keys=%s]: %s",
                       repair + 1, task.task_id, diagnostics["content_len"], diagnostics["parsed_keys"], issue)
        summary = [{"ac_id": x["ac_id"], "result": x["result"],
                    "evidence": _redact_l2_qa_text(str(x.get("evidence", "")))[:160]}
                   for x in raw_items if isinstance(x, dict) and isinstance(x.get("ac_id"), str)
                   and x["ac_id"] in covered and "result" in x]
        correction = (
            f"上次响应不合规：{issue}。仅纠正格式，返回完整 JSON，不得臆造证据或推翻否决。缺失 AC：{missing}。"
            f"decision 必须为 PASS 或 FAIL。完整返回 findings。上轮已覆盖摘要：{json.dumps(summary, ensure_ascii=False)}。"
            "每条包含原始 ac_id、result（PASS 或 FAIL）和 evidence。"
        )
        if gate["gate_active"]:
            correction += (
                "顶层必须同时包含 decision、findings、contract_checks、notes。"
                "contract_checks 内 requirement_landed、runtime_entry_wired、declared_tests_present、"
                "key_code_visible 均用 JSON 布尔值，evidence 用字符串。按真实证据填写，未证实判 FAIL。"
            )
        skeleton = {"decision": "FAIL", "findings": [{"ac_id": (missing or expected or [first_ac])[0],
                    "result": "FAIL", "evidence": "填写实测依据"}],
                    "contract_checks": {"requirement_landed": False, "runtime_entry_wired": False,
                    "declared_tests_present": False, "key_code_visible": False, "evidence": "填写依据"},
                    "notes": ""}
        correction += "示例仅占位，按证据填写并覆盖所有 AC：" + json.dumps(skeleton, ensure_ascii=False)
        repair_messages = messages + [
            {"role": "assistant", "content": data["choices"][0]["message"]["content"][:4000]},
            {"role": "user", "content": correction}]
        try:
            data, count = checked_call(
                effective_model, api_base=api_base, api_key=api_key, messages=repair_messages,
                timeout_sec=timeout_sec, attempts=1, base_sec=base_sec, stream=stream, max_tokens=settings["max_tokens"])
        except OrchestratorError as exc:
            if used_fallback or not fallback_model or exc.details.get("reason") not in ("length", "empty_content"):
                raise
            actual_attempts += exc.details["attempts"]
            used_fallback, effective_model = True, fallback_model
            data, count = checked_call(
                effective_model, api_base=api_base, api_key=api_key, messages=repair_messages,
                timeout_sec=timeout_sec, attempts=2, base_sec=base_sec, stream=stream, max_tokens=settings["max_tokens"])
        actual_attempts += count
    raw_findings = [_coerce_verify_finding(x, first_ac) for x in raw_items if isinstance(x, dict)]
    reviews = _defer_art_aesthetics(raw_findings) if task.kind == TaskKind.ART else []
    if reviews and not any(f.result == "FAIL" for f in raw_findings):
        decision_values = "PASS"
    norm_findings, extra = _normalize_findings(raw_findings, bundle, allowed_upstream_ids=allowed_up)
    # 以 QA 实际收到的摘录/文件清单（workdir 快照）程序化复核确定性指控，
    # 仅剔除与摘录事实相矛盾的 ungrounded FAIL 依据，真实缺陷继续 FAIL。
    # SYS 契约口径反驳的确定性依据：数值接地模式与场景回放结果取 L1 报告
    # （与 level1 同一配置解析；L1 未记录模式时按环境默认 warn），场景是否
    # 批准冻结由调用方显式断言（默认 False，不凭空放行覆盖类指控）。
    l1_details = l1_report.details if isinstance(l1_report.details, dict) else {}
    contract_items = ctx.get("acceptance_items") if isinstance(ctx.get("acceptance_items"), list) else []
    contract_evidence = collect_contract_evidence(ctx, l1_details) if contract_items else {}
    contract_eval = evaluate_contract_items(contract_items, contract_evidence) if contract_items else None
    norm_findings, grounding_discarded, grounding_notes = _apply_grounding_review(
        norm_findings,
        excerpts=api_excerpts,
        changed_files=effective_files,
    )
    remaining_fail = any(f.result == "FAIL" for f in norm_findings)
    decision = "FAIL" if remaining_fail else decision_values
    grounding_override = False
    if decision_values == "FAIL" and grounding_discarded and not remaining_fail:
        decision = "PASS"
        grounding_override = True
    # L2-4：确定性契约预检 + 结构化 contract_checks 校验（仅真实 API 审阅；无
    # output_contract 的旧手写上下文 gate_active=False，保持旧行为）。
    decision, norm_findings, gate_notes, _contract_gate = _apply_l2_contract_gate(
        task=task,
        ctx=ctx,
        workdir=workdir,
        candidate_files=manifest_files,
        excerpts=api_excerpts,
        parsed=parsed if isinstance(parsed, dict) else {},
        findings=norm_findings,
        decision=decision,
        acs=acs,
        contract_evaluation=contract_eval,
        bundle=bundle,
    )
    strength_notes = ""
    if contract_items:
        strength_result = apply_contract_strength(
            contract_items, norm_findings, decision, contract_evidence, finding_cls=VerifyFinding)
        decision, norm_findings = strength_result["decision"], strength_result["findings"]
        strength_notes = (
            "[L2-4 contract strength] "
            + json.dumps(contract_strength_summary(strength_result), ensure_ascii=False)
        )
    notes = (str(parsed.get("notes", "") if isinstance(parsed, dict) else "") + " " + extra).strip()
    if reviews:
        notes = " ".join([notes, *reviews]).strip()
    if grounding_notes:
        notes = (notes + " " + " ".join(grounding_notes)).strip()
    if gate_notes:
        notes = (notes + " " + gate_notes).strip()
    if strength_notes:
        notes = (notes + " " + strength_notes).strip()
    if grounding_override and decision == "PASS":
        notes = (notes + " [grounding] 原 decision=FAIL 仅基于 ungrounded findings，程序化复核后改判 PASS。").strip()
    elif grounding_override:
        notes = (
            notes
            + " [grounding] 原 decision=FAIL 仅基于 ungrounded findings，程序化复核曾改判 PASS，"
            "但被 L2-4 产物契约门/结构化核查否决，最终 FAIL。"
        ).strip()
    if used_fallback:
        notes = (notes + f"（主模型 {model_name} 调用失败，已降级到备用模型 {fallback_model}）").strip()
    return Level2Report(
        decision=decision,  # type: ignore[arg-type]
        reviewer_model=effective_model,
        findings=norm_findings,
        notes=notes,
    )


def _coerce_verify_finding(raw: Dict[str, Any], default_ac: str) -> VerifyFinding:
    """容错清洗外部 LLM 返回的 finding 字典，防止自造 defect_type/result 枚举触发 Pydantic 崩溃。"""
    ac_id = str(raw.get("ac_id") or default_ac).strip() or default_ac
    raw_res = str(raw.get("result") or "").strip().upper()
    raw_dt_orig = raw.get("defect_type")
    raw_dt = str(raw_dt_orig or "").strip().upper()

    result_missing = False
    if raw_res in ("PASS", "OK", "PASSED"):
        result = "PASS"
    elif raw_res in ("FAIL", "FAILED", "ERROR", "BLOCKING"):
        result = "FAIL"
    else:
        # 缺失/非法 result 一律不得默认 PASS：按 FAIL 处理并记录原因（空对象 {} 同样 FAIL）。
        result = "FAIL"
        result_missing = True

    evidence = str(raw.get("evidence") or "").strip()
    if result_missing:
        note = f"QA finding 缺少合法 result 字段（得到 {raw_res or '空'}），禁止默认 PASS，按未通过处理。"
        evidence = f"{note} {evidence}".strip()
    defect_type: Optional[str] = None
    if result == "FAIL":
        if raw_dt in ("IMPLEMENTATION", "REQUIREMENT_DEFECT"):
            defect_type = raw_dt
        elif "REQUIREMENT" in raw_dt:
            defect_type = "REQUIREMENT_DEFECT"
        else:
            defect_type = "IMPLEMENTATION"
            if raw_dt and raw_dt not in ("NONE", "NULL", "N/A"):
                tag = f"[{raw_dt}] "
                if not evidence.startswith(tag):
                    evidence = tag + evidence

    req_quote = raw.get("requirement_quote")
    req_quote_str = str(req_quote).strip() if req_quote not in (None, "") else None
    fix_hint = str(raw.get("fix_hint") or "").strip()
    suspect = raw.get("suspect_upstream_task_id")
    suspect_str = str(suspect).strip() if suspect not in (None, "") else None

    # Stage B1 (R4-1 / R5-3): never guess failure_category from free-text evidence.
    raw_fc = str(raw.get("failure_category") or "").strip().upper()
    failure_category = raw_fc if raw_fc in FAILURE_CATEGORY_VALUES else None

    raw_sym = raw.get("failing_symbol_or_path")
    failing_symbol_or_path: Optional[str] = None
    if isinstance(raw_sym, str):
        sym_clean = raw_sym.strip().replace("\\", "/")
        if sym_clean and not re.search(r"\s", sym_clean) and len(sym_clean) <= 180:
            failing_symbol_or_path = sym_clean

    return VerifyFinding(
        ac_id=ac_id,
        result=result,  # type: ignore[arg-type]
        defect_type=defect_type,  # type: ignore[arg-type]
        evidence=evidence or ("QA 审阅通过。" if result == "PASS" else "QA 审阅未通过。"),
        requirement_quote=req_quote_str,
        fix_hint=fix_hint,
        suspect_upstream_task_id=suspect_str,
        failure_category=failure_category,  # type: ignore[arg-type]
        failing_symbol_or_path=failing_symbol_or_path,
    )


# ---------------------------------------------------------------------------
# L2-4：组级 L2 QA「需求→产物落地」确定性预检 + 结构化核查结果校验
# ---------------------------------------------------------------------------
# 背景：组级 L2 QA 仅凭 L1 报告/旧骨架/声明即可判 PASS，放行了没有把本轮需求与
# 接口真正接线落地的产物。本段防线全部是确定性代码，不依赖模型自觉：
#   1) 输入完整：给 QA 的 payload 附带完整 candidate_files 候选清单与契约
#      grounding 摘要（必备产物/声明测试文件/运行时入口/关键文件摘录可见性）；
#   2) 确定性预检：必备产物、声明测试文件是否在候选清单且真实落盘非空，关键
#      文件是否仍被截断，INTEG-RUNTIME 复用 execution_plane 的静态门，SYS 规则
#      是否覆盖本任务负责的输入/状态/事件且不引用契约外 ID；任一不满足直接 FAIL；
#   3) 结构化校验：契约绑定的 API 审阅必须返回布尔 contract_checks（需求落地、
#      运行时入口接线、声明测试存在、关键代码完整可见）；缺失/非布尔/false 均按
#      未证实强制 FAIL，禁止默认放行。
# 仅对真实 API 审阅（非 mock）生效：mock 产物显式标记 MOCK PRODUCED 不可发布，
# 且 mock 夹具不承担契约落地语义；无 output_contract 的手写上下文保持旧行为。

L2_CONTRACT_GATE_VERSION = "l2-contract-gate-v1"
# 2026-12-21 真跑实证：旧值 10000/30000 名为放大实则小于默认 12000/60000，
# 联调集成测试 10115 字节被截断，L2 QA 以无法核验连续两版打回 INTEG。
# Item 36：面向任意 2D 游戏，常见 25~60 KB 主入口脚本（main.gd/main.js/main.tscn/
# index.html）必须完整呈现给 L2 QA 与 QA-FINAL；关键文件超出 64K 仍按既有规则标截断阻断。
_L2_CONTRACT_EXCERPT_MAX_CHARS_PER_FILE = 64000
_L2_CONTRACT_EXCERPT_MAX_TOTAL_CHARS = 160000
# 运行时入口文件名（与 evaluate_l2_contract_grounding 的 runtime_entry_files
# 推导同口径）：摘录预算与关键文件状态必须认同一批关键文件，否则入口
# 没被优先摘录却被按截断拒绝（2026-12-22 main.gd 实证）。
_L2_RUNTIME_ENTRY_NAMES = {
    "main.js", "main.ts", "main.tsx", "main.jsx",
    "main.gd", "project.godot", "main.tscn", "index.html",
}
_L2_RUNTIME_INTEG_TASK_ID = "INTEG-RUNTIME"
_L2_TEST_FILE_NAME_RE = re.compile(
    r"(?:^test_.+\.py$|(?:_test|_tests|\.test|\.spec)\.[A-Za-z0-9]+$)", re.I
)
_L2_TEST_CODE_SUFFIXES = {
    "py", "js", "mjs", "cjs", "ts", "tsx", "jsx", "gd", "cs", "sh", "bat", "ps1",
}
_L2_CONTRACT_CHECK_KEYS = (
    "requirement_landed",
    "runtime_entry_wired",
    "declared_tests_present",
    "key_code_visible",
)


def _l2_excerpt_budget(ctx: Dict[str, Any], workdir=None, paths=()) -> Dict[str, Any]:
    """契约绑定的审阅放大摘录预算，避免真实大型入口/核心文件被 12k/60k 截断；
    非契约绑定的历史调用保持 collect_artifact_excerpts 默认值。

    关键文件（priority_paths，有序）与 contract_grounding 的 key_paths
    同口径：契约必备文件 → 候选清单里的运行时入口 → 声明测试文件 →
    AC 点名路径。所有契约路径都带优先级（此前只有验收绑定分支带，
    其余契约审阅的关键入口会被均分预算截断）；验收绑定分支绑定源文件摘要，
    并使用同一套 64K 单文件 / 160K 总预算（关键入口按最高优先级先分配完整
    摘录，不被次要辅助文件挤占）。
    """
    if isinstance(ctx, dict) and isinstance(ctx.get("output_contract"), dict):
        output = ctx["output_contract"]
        is_qa_final = (
            str(ctx.get("task_id") or "").strip().upper() == "QA-FINAL"
            or str(ctx.get("kind") or "").strip().upper() == "QA_FINAL"
        )
        budget: Dict[str, Any] = {
            "max_chars_per_file": _L2_CONTRACT_EXCERPT_MAX_CHARS_PER_FILE,
            "max_total_chars": (
                L2_QA_FINAL_EXCERPT_TOTAL_CHARS
                if is_qa_final
                else _L2_CONTRACT_EXCERPT_MAX_TOTAL_CHARS
            ),
        }
        if is_qa_final:
            budget["qa_final_mode"] = True
            budget["tier1_reserve_chars"] = L2_QA_FINAL_TIER1_RESERVE_CHARS
        priorities: List[str] = []
        managed_keys = set(_managed_platform_template_hashes()) if is_qa_final else set()

        def _add_priorities(candidates: Any) -> None:
            for rel in _l2_normalize_candidate_files(candidates or []):
                if is_qa_final and rel in managed_keys:
                    continue
                if rel not in priorities:
                    priorities.append(rel)

        integ_params = ctx.get("integ_params") if isinstance(ctx.get("integ_params"), dict) else {}
        _add_priorities(output.get("required_files"))
        _add_priorities(integ_params.get("required_files"))
        _candidate_paths = _l2_normalize_candidate_files(list(paths or []))
        _runtime_entries = _l2_resolve_html_runtime_entries(workdir, _candidate_paths)
        if not _runtime_entries:
            _runtime_entries = [
                rel for rel in _candidate_paths
                if rel.rsplit("/", 1)[-1].lower() in _L2_RUNTIME_ENTRY_NAMES
                and not _l2_is_test_file(rel)
            ]
        _add_priorities(_runtime_entries)
        _add_priorities(output.get("required_test_files"))
        _add_priorities(output.get("test_files"))
        _add_priorities(integ_params.get("required_test_files"))
        _add_priorities([
            rel for rel in _l2_normalize_candidate_files(list(paths or []))
            if _l2_is_test_file(rel)
        ])
        for ac in ctx.get("acceptance_criteria") or []:
            if isinstance(ac, dict):
                _add_priorities(_extract_paths(ac.get("text") or ""))
        budget["priority_paths"] = priorities
        if ctx.get("acceptance_contract_sha256") and workdir is not None:
            budget.update(
                max_chars_per_file=_L2_CONTRACT_EXCERPT_MAX_CHARS_PER_FILE,
                max_total_chars=_L2_CONTRACT_EXCERPT_MAX_TOTAL_CHARS,
                bind_source=True,
            )
        return budget
    return {}


def _l2_is_test_file(path: str) -> bool:
    norm = _norm_rel_path(path).lower()
    if not norm:
        return False
    name = norm.rsplit("/", 1)[-1]
    if _L2_TEST_FILE_NAME_RE.search(name):
        return True
    suffix = name.rsplit(".", 1)[-1] if "." in name else ""
    return ("/tests/" in "/" + norm) and suffix in _L2_TEST_CODE_SUFFIXES


def _l2_normalize_candidate_files(candidate_files: Any) -> List[str]:
    out: List[str] = []
    if not isinstance(candidate_files, (list, tuple, set)):
        return out
    for raw in candidate_files:
        norm = _norm_rel_path(raw)
        if norm and norm not in out:
            out.append(norm)
    return out


def _l2_merge_paths(existing: List[str], extra: List[str]) -> List[str]:
    """合并路径并去掉同义后缀（如 tests/x.test.mjs 与 game/tests/x.test.mjs）。"""
    merged = list(existing)
    for raw in extra:
        norm = _norm_rel_path(raw)
        if not norm:
            continue
        if any(
            norm == old or old.endswith("/" + norm) or norm.endswith("/" + old)
            for old in merged
        ):
            continue
        merged.append(norm)
    return merged


def _l2_manifest_has(path: str, manifest_set: set[str]) -> bool:
    norm = _norm_rel_path(path)
    if not norm:
        return False
    if norm in manifest_set:
        return True
    return any(item.endswith("/" + norm) for item in manifest_set)


def _l2_rule_runtime_assembly_violations(
    static_files: List[Dict[str, Any]],
    declarations: List[str],
    *,
    godot: bool,
) -> List[str]:
    """INTEG runtime core must assemble the platform shared rule_runtime when SYS exists."""
    if not declarations:
        return []
    core: List[tuple] = []
    for entry in static_files:
        path = str(entry.get("path") or "")
        text = entry.get("text")
        if not isinstance(text, str):
            continue
        if "/tests/" in f"/{path}":
            continue
        if godot:
            if path == "game/src/main.gd" or (
                path.startswith("game/scripts/") and path.endswith(".gd")
            ):
                core.append((path, text))
        else:
            if path == "game/src/main.js" or (
                path.startswith("game/src/modules/")
                and path.endswith((".js", ".mjs", ".ts", ".tsx"))
            ):
                core.append((path, text))
    if not core:
        return []
    combined = "\n".join(text for _, text in core)
    if godot:
        combined = re.sub(r"(?m)#.*$", "", combined)
        shared_import = r"""\bpreload\s*\(\s*['"]res://tools/rule_runtime\.gd['"]\s*\)"""
        shared_desc = "res://tools/rule_runtime.gd（preload 后 create_runtime/step）"
    else:
        combined = re.sub(r"(?m)//.*$|/\*[\s\S]*?\*/", "", combined)
        shared_import = (
            r"""\bimport\s*(?:\(\s*|[^;'"]*?\bfrom\s*)"""
            r"""['"](?:\.\.?/)+platform/rule_runtime\.mjs['"]"""
        )
        shared_desc = "game/src/platform/rule_runtime.mjs（import createRuntime 后 init/step）"
    if re.search(shared_import, combined):
        return []
    return [
        "联调运行时代码缺少平台共享规则运行时装配 rule_runtime（必需 import/preload "
        + shared_desc
        + "；涉及 "
        + "、".join(path for path, _ in core)
        + "）"
    ]


def evaluate_l2_contract_grounding(
    task: TaskRecord,
    ctx: Dict[str, Any],
    workdir: Path,
    candidate_files: Any,
    *,
    excerpts: Optional[List[Dict[str, Any]]] = None,
    bundle: Any = None,
    system_req_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """L2-4 确定性契约落地预检（纯函数，无模型调用）。

    返回可 JSON 序列化的 dict；``gate_active=False`` 表示该任务未绑定
    output_contract（旧手写上下文），调用方保持旧行为。``violations`` 是确定性
    的拒绝理由（非空即必须判 FAIL，与 QA 模型结论无关）。
    """
    manifest = _l2_normalize_candidate_files(candidate_files)
    manifest_set = set(manifest)
    result: Dict[str, Any] = {
        "gate_version": L2_CONTRACT_GATE_VERSION,
        "gate_active": False,
        "task_id": str(getattr(task, "task_id", "") or ""),
        "is_runtime_integration": False,
        "candidate_files": manifest,
        "required_files": [],
        "declared_test_files": [],
        "runtime_entry_files": [],
        "key_file_excerpt_status": [],
        "violations": [],
        "precheck": {},
    }
    oc = ctx.get("output_contract") if isinstance(ctx, dict) else None
    if not isinstance(oc, dict):
        return result
    result["gate_active"] = True

    tid = str(getattr(task, "task_id", "") or "")
    is_runtime = tid == _L2_RUNTIME_INTEG_TASK_ID
    result["is_runtime_integration"] = is_runtime
    runtime_mod = None
    if is_runtime:
        try:
            from execution_plane import integ_runtime as runtime_mod  # type: ignore
        except Exception:
            runtime_mod = None

    required: List[str] = []
    declared: List[str] = []
    if is_runtime and runtime_mod is not None:
        # pack_task_context 对 req_id=None 的 SYS 只生成占位 SYS 契约（不存在的
        # integ-runtime_system.json）。INTEG-RUNTIME 的权威契约是 execution_plane
        # 的运行时联调包定义，L2 以它为准，避免按假路径误杀真实交付。
        _engine = ((ctx.get("output_contract") or {}).get("engine_plugin_id")
                   or (ctx.get("tech_profile_excerpt") or {}).get("engine_plugin_id")
                   or ("godot4-2d" if "game/project.godot" in manifest_set else None))
        required = _l2_normalize_candidate_files(runtime_mod.required_files_for(_engine))
        declared = _l2_normalize_candidate_files(runtime_mod.required_test_files_for(_engine))
    else:
        required = _l2_normalize_candidate_files(oc.get("required_files") or [])
    declared = _l2_merge_paths(declared, [p for p in required if _l2_is_test_file(p)])
    for key in ("required_test_files", "test_files"):
        extra = oc.get(key)
        if isinstance(extra, (list, tuple)):
            declared = _l2_merge_paths(declared, [str(x) for x in extra if isinstance(x, str)])
    # 验收条款里显式点名「必交付/必须带」的测试文件同样属于声明测试文件。
    for ac in ctx.get("acceptance_criteria") or []:
        if not isinstance(ac, dict):
            continue
        text = str(ac.get("text") or "")
        if text:
            declared = _l2_merge_paths(
                declared, _extract_ac_declared_test_paths(text)
            )

    ex = excerpts
    if ex is None:
        try:
            ex, _ = collect_artifact_excerpts(
                workdir, manifest, include_images=False, **_l2_excerpt_budget(ctx, workdir, manifest)
            )
        except Exception:
            ex = []
    ex_by: Dict[str, Dict[str, Any]] = {}
    for item in ex or []:
        if isinstance(item, dict):
            p = _norm_rel_path(item.get("path"))
            if p:
                ex_by[p] = item

    if is_runtime and runtime_mod is not None:
        runtime_entry_files = [p for p in required if not _l2_is_test_file(p)]
    else:
        resolved_runtime_entries = _l2_resolve_html_runtime_entries(
            workdir, manifest, ex_by
        )
        required_entry_files = [
            p for p in required
            if p.rsplit("/", 1)[-1].lower() in _L2_RUNTIME_ENTRY_NAMES
            and not _l2_is_test_file(p)
        ]
        if resolved_runtime_entries:
            runtime_entry_files = _l2_merge_paths(
                required_entry_files, resolved_runtime_entries
            )
        else:
            runtime_entry_files = [
                p
                for p in _l2_merge_paths(required, manifest)
                if p.rsplit("/", 1)[-1].lower() in _L2_RUNTIME_ENTRY_NAMES and not _l2_is_test_file(p)
            ]

    def _find_excerpt(path: str) -> Optional[Dict[str, Any]]:
        if path in ex_by:
            return ex_by[path]
        for key, item in ex_by.items():
            if key.endswith("/" + path) or path.endswith("/" + key):
                return item
        return None

    violations: List[str] = []
    missing_required: List[str] = []
    missing_declared: List[str] = []
    truncated_key: List[str] = []

    if is_runtime and runtime_mod is None:
        violations.append("INTEG-RUNTIME 契约常量无法加载，无法证实声明测试文件/运行时入口，按未证实拒绝")

    for rel in required:
        if not _l2_manifest_has(rel, manifest_set):
            missing_required.append(rel)
            violations.append(f"必备产物 {rel} 不在候选文件清单 candidate_files 中")
            continue
        entry = _find_excerpt(rel)
        if entry is None or entry.get("kind") == "missing":
            missing_required.append(rel)
            violations.append(f"候选清单声明的必备产物 {rel} 在候选工作区缺失，无法证实落地")
        elif int(entry.get("size_bytes") or 0) <= 0:
            missing_required.append(rel)
            violations.append(f"必备产物 {rel} 为空文件，无法证实需求落地")

    for rel in declared:
        if not _l2_manifest_has(rel, manifest_set):
            missing_declared.append(rel)
            violations.append(
                f"声明测试文件 {rel} 未出现在候选文件清单 candidate_files 中（不得仅凭 L1 报告或旧声明视为已交付）"
            )
            continue
        entry = _find_excerpt(rel)
        if entry is None or entry.get("kind") == "missing":
            missing_declared.append(rel)
            violations.append(f"声明测试文件 {rel} 在候选工作区缺失，无法证实测试已随本轮交付")
        elif int(entry.get("size_bytes") or 0) <= 0:
            missing_declared.append(rel)
            violations.append(f"声明测试文件 {rel} 为空文件，无法证实测试已随本轮交付")

    key_paths = _l2_merge_paths(required, declared + runtime_entry_files)
    key_status: List[Dict[str, Any]] = []
    for rel in key_paths:
        entry = _find_excerpt(rel)
        kind = str(entry.get("kind")) if isinstance(entry, dict) else "absent"
        # truncated 与实际摘录同源：直接取 collect_artifact_excerpts 读取时
        # 探知的标记，并附实际摘录字符数/上限供核对，不按 size_bytes 猜
        # （多字节文本字节数大于字符数，按字节判会误报截断）。
        truncated = bool(entry.get("truncated")) if isinstance(entry, dict) else False
        excerpt_chars = 0
        excerpt_limit = None
        if isinstance(entry, dict) and kind == "text":
            raw_chars = entry.get("excerpt_chars")
            excerpt_chars = (
                int(raw_chars) if isinstance(raw_chars, int)
                else len(str(entry.get("content") or ""))
            )
            raw_limit = entry.get("excerpt_limit")
            excerpt_limit = int(raw_limit) if isinstance(raw_limit, int) else None
        key_status.append(
            {
                "path": rel,
                "in_candidate_files": _l2_manifest_has(rel, manifest_set),
                "excerpt_kind": kind,
                "truncated": truncated,
                "size_bytes": int(entry.get("size_bytes") or 0) if isinstance(entry, dict) else 0,
                "excerpt_chars": excerpt_chars,
                "excerpt_limit": excerpt_limit,
            }
        )
        if kind == "text" and truncated:
            actual = _norm_rel_path(entry.get("path")) if isinstance(entry, dict) else rel
            truncated_key.append(actual or rel)
            violations.append(
                f"关键文件 {actual or rel} 的代码摘录被截断（{int(entry.get('size_bytes') or 0) if isinstance(entry, dict) else 0} 字节超出单文件/总预算），"
                "无法核验关键接线与需求落地，按未证实拒绝"
            )

    runtime_static_violations: List[str] = []
    runtime_static_warnings: List[str] = []
    if is_runtime and runtime_mod is not None:
        try:
            from se_contracts.write_scope import is_path_allowed as _l2_path_in_scope
        except Exception:
            _l2_path_in_scope = None  # type: ignore[assignment]
        static_files: List[Dict[str, Any]] = []
        for rel in manifest:
            try:
                in_scope = bool(_l2_path_in_scope(rel, runtime_mod.runtime_write_scope(_engine))) if _l2_path_in_scope else True
            except Exception:
                in_scope = True
            if not in_scope:
                # 非本任务写域的受管/外部文件（E8 注入）不归 L2-4 运行时接线门判定。
                continue
            entry = ex_by.get(rel)
            if entry and entry.get("kind") == "text" and not entry.get("truncated"):
                static_files.append({"path": rel, "text": str(entry.get("content") or "")})
            else:
                static_files.append({"path": rel})
        # 声明加载门只要求真实存在的声明：推导清单取 ctx 注入的
        # system_req_ids（缺失时尝试从 bundle.system_requirements 推导；
        # 仍缺失时传 []，静态门不再回退任何固定项目默认声明），
        # 存在清单取候选工作区（总工程+候选合流树）实际 *_system.json 与
        # manifest 中声明路径的并集。handoff 有 SYS 需求但声明未生产/合流
        # 时豁免加载并以 warnings 留痕，否则 INTEG 永远无法通过
        # （2026-12-22 batch2 SYS-002 实证）；存在但未加载仍整包拒绝。
        _sys_req_ids: Optional[List[str]] = None
        if system_req_ids is not None:
            _sys_req_ids = [str(x).strip() for x in system_req_ids if str(x).strip()]
        if _sys_req_ids is None:
            _bundle_obj = bundle if bundle is not None else ctx.get("bundle")
            if _bundle_obj is not None:
                _sys_req_ids = _integ_contract.system_req_ids_from_bundle(_bundle_obj)
        if _sys_req_ids is None:
            for _src in ((ctx.get("integ_params") or {}), (ctx.get("requirement") or {}), ctx):
                if isinstance(_src, dict) and isinstance(_src.get("system_req_ids"), list):
                    _sys_req_ids = [str(x) for x in _src["system_req_ids"] if str(x).strip()]
                    break
        _declarations = _integ_contract.declaration_paths_for(sorted(set(_sys_req_ids or [])))
        _existing = runtime_mod.existing_system_declarations(workdir)
        if _existing is not None:
            _existing = sorted(set(_existing) | {
                rel for rel in manifest if rel.endswith("_system.json")})
        _existing_decl_texts = runtime_mod.existing_system_declaration_texts(workdir)
        for rel in manifest:
            if rel.endswith("_system.json") and rel not in _existing_decl_texts:
                entry = ex_by.get(rel)
                if entry and entry.get("kind") == "text" and not entry.get("truncated"):
                    _existing_decl_texts[rel] = str(entry.get("content") or "")
        try:
            runtime_static_violations = [str(v) for v in runtime_mod.static_violations(
                static_files, engine=_engine,
                system_declarations=_declarations,
                existing_paths=_existing,
                existing_declaration_texts=_existing_decl_texts,
                warnings=runtime_static_warnings)]
            if runtime_static_violations and any(
                "rule_runtime" in v or "规则运行时" in v for v in runtime_static_violations
            ):
                pass
            else:
                _kept_decls = list(_declarations)
                if _existing is not None:
                    _existing_set = {_norm_rel_path(x) for x in _existing if _norm_rel_path(x)}
                    _kept_decls = [
                        d for d in _declarations if _norm_rel_path(d) in _existing_set
                    ]
                _godot_engine = False
                try:
                    _godot_engine = runtime_mod.engine_family(_engine) == "godot"
                except Exception:
                    _godot_engine = "godot" in str(_engine or "").lower()
                runtime_static_violations.extend(
                    _l2_rule_runtime_assembly_violations(
                        static_files, _kept_decls, godot=_godot_engine
                    )
                )
        except Exception as exc:  # fail closed：静态门本身故障不能放行
            runtime_static_violations = [
                f"INTEG-RUNTIME 确定性静态门执行失败（{type(exc).__name__}: {exc}），按未证实拒绝"
            ]

    sys_contract: Optional[Dict[str, Any]] = None
    sys_issues: List[str] = []
    allowed = oc.get("allowed_contract_ids", ctx.get("allowed_contract_ids"))
    if (
        getattr(task, "kind", None) == TaskKind.SYS
        and getattr(task, "req_id", None)
        and isinstance(allowed, dict)
    ):
        req_id = str(task.req_id)
        se = ctx.get("state_event_contract") or {}
        owned_states = [
            str(s.get("id"))
            for s in se.get("states") or []
            if isinstance(s, dict) and str(s.get("owner_req") or "") == req_id and s.get("id")
        ]
        owned_events = [
            str(e.get("id"))
            for e in se.get("events") or []
            if isinstance(e, dict) and str(e.get("owner_req") or "") == req_id and e.get("id")
        ]
        owned_inputs = [
            str(i.get("id"))
            for i in se.get("inputs") or []
            if isinstance(i, dict) and str(i.get("req_id") or "") == req_id and i.get("id")
        ]
        allowed_states = {str(x) for x in (allowed.get("states") or []) if x}
        allowed_events = {str(x) for x in (allowed.get("events") or []) if x}
        allowed_inputs = {str(x) for x in (allowed.get("inputs") or []) if x}
        artifact_rel = required[0] if required else ""
        entry = _find_excerpt(artifact_rel) if artifact_rel else None
        data: Any = None
        artifact_seen = bool(entry and entry.get("kind") == "text" and not entry.get("truncated"))
        if artifact_seen:
            try:
                data = json.loads(str(entry.get("content") or ""))
            except Exception:
                sys_issues.append(f"系统产物 {artifact_rel} 不是合法 JSON，无法证实需求已落地为可执行规则")
        if data is not None and not isinstance(data, dict):
            sys_issues.append(f"系统产物 {artifact_rel} 顶层不是对象，无法核实 transitions 规则表")
            data = None
        used_inputs: set[str] = set()
        used_events: set[str] = set()
        emitted_events: set[str] = set()
        touched_states: set[str] = set()
        internal_states: set[str] = set()
        rule_count = 0
        if isinstance(data, dict):
            transitions = data.get("transitions")
            if not isinstance(transitions, list) or not transitions:
                sys_issues.append(
                    f"系统产物 {artifact_rel} 缺少非空 transitions 规则表，需求未落地为可执行状态迁移"
                )
                transitions = []
            raw_initial = data.get("initial_state")
            if isinstance(raw_initial, dict):
                for sid_raw in raw_initial:
                    sid_internal = str(sid_raw)
                    if (sid_internal not in allowed_states
                            and not sid_internal.startswith(("ST_", "EVT_", "IN_"))):
                        # SYS 声明式系统无法只用暴露状态表达跨动作锁定/历史记忆时，
                        # 允许 initial_state 声明非契约命名空间（非 ST_/EVT_/IN_）的
                        # 内部记忆键并在规则中引用；states 暴露数组仍只允许契约 ID。
                        internal_states.add(sid_internal)
            rule_count = len(transitions)
            for rule in transitions:
                if not isinstance(rule, dict):
                    sys_issues.append(f"系统产物 {artifact_rel} 的 transitions 含非对象规则")
                    continue
                v = rule.get("on_input")
                if isinstance(v, str) and v:
                    used_inputs.add(v)
                    if allowed_inputs and v not in allowed_inputs:
                        sys_issues.append(f"规则 on_input 引用契约外输入 {v}")
                v = rule.get("on_event")
                if isinstance(v, str) and v:
                    used_events.add(v)
                    if allowed_events and v not in allowed_events:
                        sys_issues.append(f"规则 on_event 引用契约外事件 {v}")
                for e in rule.get("emit_events") or []:
                    if isinstance(e, str) and e:
                        emitted_events.add(e)
                        if allowed_events and e not in allowed_events:
                            sys_issues.append(f"规则 emit_events 引用契约外事件 {e}")
                for key in ("set_state", "when_state", "clamp"):
                    mapping = rule.get(key)
                    if isinstance(mapping, dict):
                        for sid in mapping:
                            touched_states.add(str(sid))
                            if (allowed_states and str(sid) not in allowed_states
                                    and str(sid) not in internal_states):
                                sys_issues.append(f"规则 {key} 引用契约外状态 {sid}")
            for inp in owned_inputs:
                if inp not in used_inputs:
                    sys_issues.append(f"本任务负责的输入 {inp} 未被任何 transitions 规则处理（需求→产物未落地）")
            for st in owned_states:
                if st not in touched_states:
                    sys_issues.append(f"本任务负责的状态 {st} 未被任何 transitions 规则读写（需求→产物未落地）")
            for ev in owned_events:
                if ev not in emitted_events:
                    sys_issues.append(f"本任务负责的事件 {ev} 未被任何 transitions 规则 emit（需求→产物未落地）")
        sys_contract = {
            "artifact": artifact_rel,
            "artifact_readable": bool(artifact_seen and isinstance(data, dict)),
            "owned_inputs": owned_inputs,
            "owned_states": owned_states,
            "owned_events": owned_events,
            "internal_states": sorted(internal_states),
            "rule_count": rule_count,
            "issues": list(dict.fromkeys(sys_issues)),
        }

    all_violations = list(
        dict.fromkeys(
            [v for v in violations if v]
            + runtime_static_violations
            + list(sys_contract["issues"] if sys_contract else sys_issues)
        )
    )
    precheck = {
        "required_files": required,
        "declared_test_files": declared,
        "runtime_entry_files": runtime_entry_files,
        "missing_required_files": missing_required,
        "missing_declared_test_files": missing_declared,
        "truncated_key_files": truncated_key,
        "runtime_static_violations": runtime_static_violations,
        "runtime_static_warnings": runtime_static_warnings,
        "sys_contract": sys_contract,
        "violations": all_violations,
    }
    result.update(
        {
            "required_files": required,
            "declared_test_files": declared,
            "runtime_entry_files": runtime_entry_files,
            "key_file_excerpt_status": key_status,
            "violations": all_violations,
            "precheck": precheck,
        }
    )
    return result


def _contract_response_fields(parsed: dict, gate: dict):
    required_keys = ["requirement_landed", "declared_tests_present", "key_code_visible"]
    if gate.get("runtime_entry_files"):
        required_keys.insert(1, "runtime_entry_wired")
    raw_checks = parsed.get("contract_checks") if isinstance(parsed, dict) else None
    problems: List[str] = []
    checks: Dict[str, bool] = {}
    if not isinstance(raw_checks, dict):
        problems.append("缺少 contract_checks 对象，无法证实需求落地/声明测试存在/运行时入口接线/关键代码完整可见")
        raw_checks = {}
    for key in required_keys:
        val = raw_checks.get(key)
        if isinstance(val, bool):
            checks[key] = val
        else:
            got = "缺失" if key not in raw_checks or raw_checks.get(key) is None else type(val).__name__
            problems.append(f"contract_checks.{key} 缺失或非布尔值（{got}）")
    evidence_text = raw_checks.get("evidence")
    if evidence_text is not None and not isinstance(evidence_text, str):
        problems.append("contract_checks.evidence 非字符串")
    return required_keys, checks, evidence_text, problems


def _deterministic_contract_check_facts(
    gate: Dict[str, Any], contract_evaluation: Optional[Dict[str, Any]]
) -> Dict[str, bool]:
    """Derive contract_checks facts that deterministic gates can prove."""
    facts: Dict[str, bool] = {}
    precheck = gate.get("precheck") if isinstance(gate.get("precheck"), dict) else {}
    violations = [str(v) for v in gate.get("violations") or []]
    missing_declared = precheck.get("missing_declared_test_files") or []
    declared = gate.get("declared_test_files") or []
    if missing_declared:
        facts["declared_tests_present"] = False
    elif declared:
        facts["declared_tests_present"] = True

    truncated = precheck.get("truncated_key_files") or []
    key_status = gate.get("key_file_excerpt_status") or []
    if truncated:
        facts["key_code_visible"] = False
    elif key_status:
        visible = all(
            bool(entry.get("in_candidate_files"))
            and bool(entry.get("in_candidate_files"))
            and not bool(entry.get("truncated"))
            and str(entry.get("excerpt_kind") or "") in (
                "text", "binary", "managed_platform_file", "svg_summary"
            )
            and int(entry.get("size_bytes") or 0) > 0
            for entry in key_status if isinstance(entry, dict)
        )
        if key_status and all(isinstance(entry, dict) for entry in key_status):
            facts["key_code_visible"] = visible

    if violations:
        facts["requirement_landed"] = False
    elif contract_evaluation and contract_evaluation.get("blocking_failures"):
        facts["requirement_landed"] = False
    elif contract_evaluation and contract_evaluation.get("deterministic_requirement_landed"):
        facts["requirement_landed"] = True

    runtime_entries = gate.get("runtime_entry_files") or []
    runtime_violations = precheck.get("runtime_static_violations") or []
    entry_violations = [v for v in violations
                        if ("运行时入口" in v or "main.js" in v or "index.html" in v
                            or "main.gd" in v or "project.godot" in v or "main.tscn" in v)]
    if not runtime_entries:
        facts["runtime_entry_wired"] = True
    elif runtime_violations or entry_violations:
        facts["runtime_entry_wired"] = False
    return facts


_GATE_VIOLATION_PATH_RE = re.compile(
    r"(?:game|contracts)/[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*"
)


def _contract_gate_violation_path(gate: Dict[str, Any]) -> str:
    """Best-effort extraction of the primary affected path from a deterministic gate."""
    precheck = gate.get("precheck") if isinstance(gate.get("precheck"), dict) else {}
    for key in ("missing_required_files", "missing_declared_test_files", "truncated_key_files"):
        values = precheck.get(key) or []
        if isinstance(values, (list, tuple)):
            for value in values:
                if isinstance(value, str) and value.strip():
                    return value.strip().replace("\\", "/")
    for violation in gate.get("violations") or []:
        match = _GATE_VIOLATION_PATH_RE.search(str(violation or ""))
        if match:
            return match.group(0)
    return ""


def _dedupe_token(value: Any) -> str:
    return str(value or "").strip().replace("\\", "/").lower()


def _finding_dedupe_key(finding: VerifyFinding) -> tuple:
    return (
        _dedupe_token(finding.ac_id),
        _dedupe_token(finding.failure_category or finding.defect_type),
        _dedupe_token(finding.failing_symbol_or_path),
    )


def _merge_or_append_gate_finding(
    findings: List[VerifyFinding],
    candidate: VerifyFinding,
) -> List[VerifyFinding]:
    """Deduplicate deterministic-gate findings by normalized (ac_id, category, path).

    When the LLM already reported a FAIL finding for the same AC/path, append the
    deterministic evidence/fix hint to that finding instead of adding a second
    duplicate ``INTEG-RUNTIME-AC1`` entry.
    """
    cand_ac, cand_cat, cand_path = _finding_dedupe_key(candidate)
    if not cand_ac:
        findings.append(candidate)
        return findings
    for idx, existing in enumerate(findings):
        if existing.result != "FAIL":
            continue
        ex_ac, ex_cat, ex_path = _finding_dedupe_key(existing)
        if ex_ac != cand_ac:
            continue
        same_path = bool(cand_path and ex_path and cand_path == ex_path)
        same_category = bool(cand_cat and ex_cat and cand_cat == ex_cat)
        if cand_path and ex_path and not same_path:
            continue
        if cand_cat and ex_cat and not same_category and not same_path:
            continue
        merged_evidence = existing.evidence
        if candidate.evidence and candidate.evidence not in merged_evidence:
            merged_evidence = (
                f"{merged_evidence}\n{candidate.evidence}".strip()
                if merged_evidence else candidate.evidence
            )
        merged_fix = existing.fix_hint
        if candidate.fix_hint and candidate.fix_hint not in merged_fix:
            merged_fix = (
                f"{merged_fix}\n{candidate.fix_hint}".strip()
                if merged_fix else candidate.fix_hint
            )
        update: Dict[str, Any] = {"evidence": merged_evidence, "fix_hint": merged_fix}
        if not existing.failing_symbol_or_path and candidate.failing_symbol_or_path:
            update["failing_symbol_or_path"] = candidate.failing_symbol_or_path
        if not existing.failure_category and candidate.failure_category:
            update["failure_category"] = candidate.failure_category
        findings[idx] = existing.model_copy(update=update)
        return findings
    findings.append(candidate)
    return findings


def _apply_l2_contract_gate(
    *,
    task: TaskRecord,
    ctx: Dict[str, Any],
    workdir: Path,
    candidate_files: List[str],
    excerpts: List[Dict[str, Any]],
    parsed: Dict[str, Any],
    findings: List[VerifyFinding],
    decision: str,
    acs: List[Dict[str, Any]],
    contract_evaluation: Optional[Dict[str, Any]] = None,
    bundle: Any = None,
) -> Tuple[str, List[VerifyFinding], str, Dict[str, Any]]:
    """L2-4：确定性契约预检 + contract_checks 结构化校验；确定性证据优先。"""
    gate = evaluate_l2_contract_grounding(
        task, ctx, workdir, candidate_files, excerpts=excerpts, bundle=bundle
    )
    if not gate.get("gate_active"):
        return decision, findings, "", gate
    first_ac = str(acs[0].get("ac_id")) if acs else f"{getattr(task, 'task_id', 'TASK')}-AC1"
    new_findings = list(findings)
    deterministic = [str(v) for v in (gate.get("violations") or [])]
    required_keys, checks, evidence_text, problems = _contract_response_fields(parsed, gate)
    evidence_str = str(evidence_text or "").strip()[:800]
    # 确定性证据优先于 QA 自述：能由检查器/回放/产物事实判定的项直接覆盖自述。
    deterministic_facts = _deterministic_contract_check_facts(gate, contract_evaluation)
    self_report_overrides: Dict[str, Dict[str, Any]] = {}
    for key, det_value in deterministic_facts.items():
        if key in checks and checks[key] != det_value:
            self_report_overrides[key] = {
                "qa_self_report": checks[key], "deterministic": det_value,
                "overridden_by": "deterministic_evidence",
            }
            checks[key] = det_value
    false_keys = [k for k, v in checks.items() if v is False]
    if false_keys:
        problems.append("QA 自述 contract_checks 未通过项: " + ", ".join(false_keys))

    notes_parts: List[str] = []
    decision_out = decision
    if deterministic:
        decision_out = "FAIL"
        evidence = "L2-4 产物契约确定性门拒绝通过：" + "；".join(deterministic)[:1400]
        if evidence_str:
            evidence += f"（QA 自述证据：{evidence_str}）"
        det_path = _contract_gate_violation_path(gate)
        new_findings = _merge_or_append_gate_finding(
            new_findings,
            VerifyFinding(
                ac_id=first_ac,
                result="FAIL",
                defect_type="IMPLEMENTATION",
                evidence=evidence,
                fix_hint=(
                    "补交真实落地产物：必备/声明测试文件进入候选清单并真实落盘，运行时入口真实接线、"
                    "状态迁移覆盖本任务负责的输入/状态/事件，关键文件不得被截断；修复后重新提交 L2 审阅。"
                ),
                failing_symbol_or_path=det_path or None,
            )
        )
        notes_parts.append(
            "[L2-4 contract gate] deterministic_violations="
            + json.dumps(deterministic, ensure_ascii=False)[:900]
        )
    if problems:
        decision_out = "FAIL"
        if decision != "FAIL":
            evidence = "L2 QA 结构化产物落地核查不完整或未通过，按未证实处理判 FAIL：" + "；".join(problems)
            if evidence_str:
                evidence += f"（QA 自述证据：{evidence_str}）"
            prob_path = _contract_gate_violation_path(gate)
            new_findings = _merge_or_append_gate_finding(
                new_findings,
                VerifyFinding(
                    ac_id=first_ac,
                    result="FAIL",
                    defect_type="IMPLEMENTATION",
                    evidence=evidence,
                    fix_hint=(
                        "请按契约核对候选清单与摘录，在 JSON 顶层输出 contract_checks"
                        "（requirement_landed/runtime_entry_wired/declared_tests_present/key_code_visible/evidence）；"
                        "任一未通过或无法证实必须判 FAIL。"
                    ),
                    failing_symbol_or_path=prob_path or None,
                )
            )
        notes_parts.append(
            "[L2-4 contract gate] contract_checks_problems="
            + json.dumps(problems, ensure_ascii=False)[:900]
        )
    notes_parts.append(
        "[L2-4 contract gate] "
        + json.dumps(
            {
                "gate_version": gate.get("gate_version"),
                "required_keys": required_keys,
                "checks": checks,
                "deterministic_facts": deterministic_facts,
                "qa_self_report_overrides": self_report_overrides,
                "deterministic_violations": len(deterministic),
                "declared_test_files": gate.get("declared_test_files"),
                "runtime_entry_files": gate.get("runtime_entry_files"),
            },
            ensure_ascii=False,
        )[:1200]
    )
    return decision_out, new_findings, " ".join(notes_parts), gate


def _resolve_visual_candidate_api_key(cand: Dict[str, Any], *, primary_api_key: str = "") -> str:
    prov = normalize_http_provider(cand.get("provider") or "openai")
    api_base = str(cand.get("api_base") or "").strip().rstrip("/")
    key_env = str(cand.get("api_key_env") or "").strip()
    explicit = str(cand.get("api_key") or "").strip()
    if explicit:
        return explicit
    if key_env:
        env_val = os.environ.get(key_env, "").strip()
        if env_val:
            return env_val
    resolved = resolve_provider_api_key(prov, api_key="", api_key_env="", api_base=api_base)
    if resolved:
        return resolved
    if cand.get("_inherit_primary_key") and primary_api_key:
        return primary_api_key
    return ""


def _build_visual_vlm_candidates(
    qa_config: Optional[Dict[str, Any]],
    fallback_candidates: Optional[Sequence[Dict[str, Any]]],
) -> Tuple[List[Dict[str, Any]], str]:
    cfg = qa_config if isinstance(qa_config, dict) else {}
    route = resolve_l2_qa_route(cfg, is_mock_mode=False)
    candidates: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str, str]] = set()

    primary_key = ""
    if route.get("adapter") != "cli" and route.get("provider") != "mock":
        prov = normalize_http_provider(route.get("provider") or "openai")
        api_base = str(route.get("api_base") or "").strip().rstrip("/")
        key_env = str(cfg.get("api_key_env") or "").strip()
        primary_key = (
            str(cfg.get("api_key") or "").strip()
            or (os.environ.get(key_env, "").strip() if key_env else "")
            or os.environ.get("QA_API_KEY", "").strip()
            or resolve_provider_api_key(prov, api_key="", api_key_env="", api_base=api_base)
        )
        for model_name in (route.get("model"), route.get("fallback_model")):
            m = str(model_name or "").strip()
            if not m:
                continue
            key = (prov, api_base.lower(), m.lower())
            if key in seen:
                continue
            seen.add(key)
            candidates.append(
                {
                    "provider": prov,
                    "api_base": api_base,
                    "model": m,
                    "api_key": primary_key,
                    "api_key_env": key_env,
                    "_inherit_primary_key": True,
                }
            )

    for raw in fallback_candidates or ():
        if not isinstance(raw, dict):
            continue
        adapter = str(raw.get("adapter") or "api").strip().lower()
        if adapter in ("cli", "mock"):
            continue
        prov = normalize_http_provider(raw.get("provider") or "openai")
        model_name = str(raw.get("model") or "").strip()
        if not model_name:
            continue
        api_base = str(raw.get("api_base") or "").strip().rstrip("/") or (
            default_api_base_for_provider(prov) or ""
        )
        key = (prov, api_base.lower(), model_name.lower())
        if key in seen:
            continue
        seen.add(key)
        candidates.append(
            {
                "provider": prov,
                "api_base": api_base,
                "model": model_name,
                "api_key": str(raw.get("api_key") or "").strip(),
                "api_key_env": str(raw.get("api_key_env") or "").strip(),
                "_inherit_primary_key": False,
            }
        )
    return candidates, primary_key


def run_visual_vlm_review(
    capture_bundle: Any,
    *,
    visual_style_contract: Optional[Dict[str, Any]] = None,
    l1_report: Optional[Any] = None,
    qa_config: Optional[Dict[str, Any]] = None,
    fallback_candidates: Optional[Sequence[Dict[str, Any]]] = None,
    is_mock_mode: bool = False,
    game_context: Optional[Dict[str, Any]] = None,
    model_caller: Optional[Any] = None,
) -> VisualReviewResult:
    """Run multimodal VLM visual review over captured runtime keyframe PNGs.

    Guardrail 5 (no-vision / transport resilience):
    - Skips endpoints already cached as ``no_vision=True`` in ``_ENDPOINT_PARAM_CAPS``;
    - On HTTP 400 image/vision rejection, immediately caches ``no_vision=True`` and falls
      back to the next candidate in ``qa_config.fallback_model`` / ``fallback_candidates``;
    - When no vision-capable model is available, honestly returns
      ``visual_vlm_status="NO_VERDICT_UNAVAILABLE"`` with ``human_spot_check_recommended=True``
      (never fake-PASS, never infinite loop).
    """
    if is_mock_mode:
        return VisualReviewResult(
            visual_vlm_status="SKIPPED_MOCK",
            verdict="NO_VERDICT",
            summary="mock 模式跳过多模态视觉评审。",
        )

    attachments = prepare_visual_frame_attachments(capture_bundle)
    if not attachments:
        return VisualReviewResult(
            visual_vlm_status="NO_VERDICT_UNAVAILABLE",
            verdict="NO_VERDICT",
            summary="未获取到可供多模态评审的关键帧截图，保留 L1 视觉检查结论并建议人工目视抽检。",
            human_spot_check_recommended=True,
        )

    screenshot_refs = [
        {
            "label": str(att.get("label") or ""),
            "state": str(att.get("state") or ""),
            "path": str(att.get("path") or ""),
            "width": int(att.get("width") or 0),
            "height": int(att.get("height") or 0),
        }
        for att in attachments
    ]
    valid_frames = [
        tok
        for att in attachments
        for tok in (str(att.get("label") or ""), str(att.get("state") or ""))
        if tok
    ]
    messages = build_visual_review_messages(
        attachments,
        visual_style_contract=visual_style_contract,
        l1_report=l1_report,
        game_context=game_context,
    )

    cfg = qa_config if isinstance(qa_config, dict) else {}
    settings = resolve_l2_qa_call_settings(cfg)
    timeout_sec = min(float(settings["timeout_sec"]), float(_limits.VISUAL_VLM_TIMEOUT_SEC))
    max_tokens = min(int(settings["max_tokens"]), int(_limits.VISUAL_VLM_MAX_TOKENS))
    temperature = float(_limits.VISUAL_VLM_TEMPERATURE_MILLIS) / 1000.0
    base_sec = float(settings["base_sec"])

    candidates, primary_key = _build_visual_vlm_candidates(cfg, fallback_candidates)
    tried: List[str] = []
    saw_transport_error = False
    last_error_text = ""

    for cand in candidates:
        prov = str(cand["provider"])
        api_base = str(cand["api_base"])
        model_name = str(cand["model"])
        if is_vision_marked_unsupported(prov, api_base, model_name):
            tried.append(f"{model_name}:cached_no_vision")
            continue
        api_key = _resolve_visual_candidate_api_key(cand, primary_api_key=primary_key)
        if not api_key and model_caller is None:
            tried.append(f"{model_name}:missing_api_key")
            continue
        try:
            if model_caller is not None:
                raw_resp, _reqs = model_caller(
                    model_name,
                    provider=prov,
                    api_base=api_base,
                    api_key=api_key,
                    messages=messages,
                    timeout_sec=timeout_sec,
                    attempts=1,
                    base_sec=base_sec,
                    stream=False,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
            else:
                raw_resp, _reqs = _call_l2_qa_model(
                    model_name,
                    api_base=api_base,
                    api_key=api_key,
                    messages=messages,
                    timeout_sec=timeout_sec,
                    attempts=1,
                    base_sec=base_sec,
                    stream=False,
                    max_tokens=max_tokens,
                    provider=prov,
                    temperature=temperature,
                )
            choice = (raw_resp.get("choices") or [{}])[0] if isinstance(raw_resp, dict) else {}
            msg = choice.get("message") if isinstance(choice, dict) else {}
            content = msg.get("content") if isinstance(msg, dict) else ""
            if not isinstance(content, str) or not content.strip():
                raise ValueError("VLM 返回空内容")
            parsed = extract_json_object(content)
            if not isinstance(parsed, dict):
                raise ValueError("VLM 返回非 JSON 对象")
            mark_vision_capability(prov, api_base, model_name, supported=True)
            tried.append(f"{model_name}:ok")
            return parse_visual_review_response(
                parsed,
                valid_frames=valid_frames,
                reviewer_model=model_name,
                screenshots=attachments,
                fallback_models_tried=tried,
            )
        except OrchestratorError as exc:
            details = exc.details if isinstance(exc.details, dict) else {}
            err_reason = str(details.get("reason") or "").strip().lower()
            upstream_status = details.get("upstream_status")
            upstream_detail = str(details.get("upstream_detail") or exc.message or "")
            if (
                exc.code == "ERR_L2_QA_VISION_UNSUPPORTED"
                or err_reason == "vision_unsupported"
                or is_vision_unsupported_error(upstream_status, upstream_detail)
            ):
                mark_vision_capability(prov, api_base, model_name, supported=False)
                tried.append(f"{model_name}:vision_unsupported")
                last_error_text = _clip_error_detail(
                    exc.message,
                    int(_limits.VISUAL_VLM_SUMMARY_CHARS),
                )
                continue
            saw_transport_error = True
            tried.append(f"{model_name}:{err_reason or 'error'}")
            last_error_text = _clip_error_detail(
                exc.message,
                int(_limits.VISUAL_VLM_SUMMARY_CHARS),
            )
            continue
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")
            except Exception:
                pass
            if is_vision_unsupported_error(exc.code, detail or str(exc.reason)):
                mark_vision_capability(prov, api_base, model_name, supported=False)
                tried.append(f"{model_name}:vision_unsupported")
            else:
                saw_transport_error = True
                tried.append(f"{model_name}:http_{exc.code}")
            last_error_text = _clip_error_detail(
                detail or str(exc),
                int(_limits.VISUAL_VLM_SUMMARY_CHARS),
            )
            continue
        except Exception as exc:
            saw_transport_error = True
            tried.append(f"{model_name}:{type(exc).__name__}")
            last_error_text = _clip_error_detail(
                str(exc),
                int(_limits.VISUAL_VLM_SUMMARY_CHARS),
            )
            continue

    status = "NO_VERDICT_TRANSPORT" if saw_transport_error else "NO_VERDICT_UNAVAILABLE"
    if status == "NO_VERDICT_UNAVAILABLE":
        summary = "模型池无可用多模态视觉模型（均已标记不支持图像或不可用），已保留 L1 视觉硬门结论并建议人工目视抽检。"
    else:
        summary = _limits.clip_head_tail(
            f"多模态视觉评审传输/解析失败（{last_error_text or 'unknown'}），已保留 L1 视觉硬门结论并建议人工目视抽检。",
            int(_limits.VISUAL_VLM_SUMMARY_CHARS),
        )
    return VisualReviewResult(
        visual_vlm_status=status,
        verdict="NO_VERDICT",
        summary=summary,
        screenshots=screenshot_refs,
        human_spot_check_recommended=True,
        fallback_models_tried=tried,
    )

"""L3 Execution AI roster, structured model calls, asset materialization, and AI runner.

This module owns all L3 AI execution responsibilities previously embedded in orchestrator/engine.py
and orchestrator/execution_ai.py, importing exclusively from se_contracts and se_llm.
"""

from __future__ import annotations

from base64 import b64decode
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from graphlib import TopologicalSorter
from http.client import HTTPException
from se_llm.http_limits import (
    gateway_slot,
    read_body,
    stream_effective_max_bytes,
    stream_wire_max_bytes,
)
import hashlib
import json
import logging
import math
import os
import re
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from subprocess import TimeoutExpired
from threading import Event, Lock, Thread
from typing import Literal, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from pydantic import ConfigDict, Field, ValidationError, field_validator, model_validator

from se_contracts.budget import BudgetGuard
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.state_owner import safe_temp_dir as _safe_temp_dir
from se_contracts.model_pool import (
    BANNED_MODELS,
    ERR_MOCK_NOT_EXPLICIT,
    L3_DEFAULT_DISPATCH_MODEL,
    L3_DEFAULT_MERGE_MODEL,
    L3_DEFAULT_PRODUCER_MODELS,
    L3_DEFAULT_REVIEWER_MODELS,
    L3_DEFAULT_TOTAL_QA_MODEL,
    PoolModeError,
    from_l3_roster,
    is_banned_model,
    normalize_mode,
    normalize_model_bare_name,
)
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from se_contracts.write_scope import is_path_allowed
from .artifacts import artifact_file
from se_llm.cli_client import (
    RUNTIME_DEFAULT_ENV_KEYS,
    CliLlmClient,
    extract_json_object,
    resolve_cli_executable,
)
from se_llm.http_client import (
    DEFAULT_MAGPIE_API_BASE,
    DEFAULT_REASONING_GUARD_CHARS,
    HttpLlmClient,
    _reasoning_guard_chars_env_override,
    build_messages_http_request,
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    default_reasoning_guard_chars,
    extract_llm_content,
    extract_llm_finish_reason,
    extract_llm_reasoning_length,
    extract_usage_and_cost,
    get_endpoint_param_caps,
    get_local_gateway_semaphore,
    is_loopback_url,
    is_retryable_http_error,
    is_truncated_finish_reason,
    is_vision_unsupported_error,
    mark_stream_options_unsupported,
    mark_vision_capability,
    normalize_http_provider,
    parse_max_tokens_limit_from_error,
    parse_retry_after,
    read_openai_stream,
    stream_options_supported,
    update_endpoint_param_caps,
)

try:
    from se_llm.http_client import clamp_http_timeout
except ImportError:  # pragma: no cover - 共享模块暂缺时的兼容兜底
    def clamp_http_timeout(value, default: float = 90.0, minimum: float = 5.0, maximum: float = 180.0) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return float(default)
        if parsed <= 0:
            return float(default)
        return max(float(minimum), min(parsed, float(maximum)))

from . import asset_synth as _asset_synth
from .asset_synth import materialize_assets
from .config import Discipline, Identifier, Policy
from .escalation import (
    EscalationDiscipline,
    EscalationPolicy,
    default_escalation_policies,
    is_cli_model_compatible,
    merge_escalation_policies,
    resolve_escalation,
)


def _lean_coord_enabled() -> bool:
    """Return True when lean mode replaces dispatch/merge pseudo-AI with 0-token determinism."""
    lean = str(os.environ.get("SE_EXEC_LEAN_VERIFY") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    require_merge_ai = str(os.environ.get("SE_EXEC_REQUIRE_MERGE_AI") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    return lean and not require_merge_ai

DISCIPLINES = ("system", "narrative", "art", "audio")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CALL_TIMEOUT = 240
MAX_CALL_TIMEOUT = 300
MAX_CALL_ATTEMPTS = 3
#: 单次等待上限：既尊重上游 Retry-After，也避免异常头把执行线程挂死。
MAX_RETRY_AFTER_SECONDS = 120.0


def _parse_retry_after(exc: BaseException) -> float | None:
    """Return ``Retry-After`` delay seconds from an HTTP error, if present.

    Delegates parsing to :func:`se_llm.http_client.parse_retry_after` and preserves
    RFC 9110 ``0.0`` semantics for explicit ``"0"`` and valid past HTTP-dates
    (``retry now``) expected by L3 fault-contract tests.
    """
    if not isinstance(exc, HTTPError):
        return None
    parsed = parse_retry_after(exc)
    if parsed is not None:
        return parsed
    try:
        headers = exc.headers
        raw = str((headers.get("Retry-After") or headers.get("retry-after") or "")).strip() if headers else ""
    except Exception:
        return None
    if not raw:
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        seconds = None
    if seconds is not None:
        return 0.0 if (math.isfinite(seconds) and seconds == 0.0) else None
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        # RFC 9110 HTTP-dates are always GMT; asctime-style dates parse naive.
        target = target.replace(tzinfo=timezone.utc)
    try:
        delta = target.timestamp() - time.time()
    except (OverflowError, OSError, ValueError):
        return None
    if math.isfinite(delta) and delta <= 0.0:
        return 0.0
    return None


def _retry_delay_seconds(spec: Model, attempt: int, exc: BaseException | None = None) -> float:
    """Exponential backoff for the failed attempt (1-based), honoring Retry-After.

    ``attempt`` is the attempt that just failed: after attempt 1 the wait is
    ``retry_backoff_sec``; after attempt 2 it is twice that, capped at
    ``retry_max_backoff_sec``.  When the upstream sends ``Retry-After`` we wait
    at least that long (bounded by ``MAX_RETRY_AFTER_SECONDS`` so a bad header
    cannot pin the worker forever).
    """
    base = max(0.0, float(getattr(spec, "retry_backoff_sec", 0.0) or 0.0))
    cap = max(base, float(getattr(spec, "retry_max_backoff_sec", 0.0) or 0.0))
    delay = min(cap, base * (2 ** max(0, int(attempt) - 1))) if base > 0 else 0.0
    retry_after = _parse_retry_after(exc) if exc is not None else None
    if retry_after is not None:
        delay = max(delay, min(retry_after, MAX_RETRY_AFTER_SECONDS))
    return max(0.0, delay)
#: 便宜推理模型在「不限制推理长度」时会陷入超长 reasoning（实测 300s+ 无 content）。
#: magpie 网关接受 ``reasoning_effort: "none"`` 并关闭推理（reasoning_tokens=0），
#: 这是让 TECH-001 级大 context 在 150s 内返回的关键；可用环境变量覆盖。
DEFAULT_MAGPIE_REASONING_EFFORT = "none"
#: 裁剪后的 context 仍可能触发模型超产（实测 89k 字符），给足上限避免撞 length 截断。
DEFAULT_MAGPIE_MAX_TOKENS = 49152
#: 流式空闲超时：这么久收不到任何 chunk 才按 timeout 处理。
DEFAULT_STREAM_IDLE_TIMEOUT = 120
#: 推理失控中止：首包后若这么久仍只有 reasoning、没有 content，才中止并换成员重试。
#: 强模型（deepseek-v4-pro / qwen3.8-max）在 90s 内只产出 15k~26k 字符 reasoning 属正常，
#: 90s 会大面积误杀并降级到便宜模型；取 240s（< 默认 timeout_sec=300）给足推理预算，
#: 真正卡死仍由 stall 窗口快速触发。可用环境变量覆盖。
DEFAULT_REASONING_GUARD_SECONDS = 240
#: 停滞窗口：这么久内「没有任何 chunk」才判定卡死/空转。
#: 取 45s：慢但正常的推理会持续吐 chunk，20s 会把「稍慢」误判成停滞。
DEFAULT_REASONING_STALL_SECONDS = 45
#: 推理字符失控硬上限（仅当 content_chars == 0 时生效）：正常强模型长推理约 15k~26k 字符，
#: 忽略 reasoning_effort=none 的模型（如 kimi-k3/minimax-m4）会在 240s 内狂吐 56k~103k 字符
#: reasoning 且 content=0；设 36000 字符上限可在 ~50s 提前中止并切健康模型，避免 3×240s 白烧 12 分钟。
#: 环境变量 SE_EXEC_AI_REASONING_GUARD_CHARS=0 可显式关闭。
#: 说明：``DEFAULT_REASONING_GUARD_CHARS`` 已统一收口至 ``se_llm.http_client``（旧 36k 基准口径，
#: 兼容既有调用方/测试）；``Calls._call_api`` 默认使用下方 ``effective_reasoning_guard_chars``
#: （按输出预算缩放、默认不低于 120000），避免高速思考模型（如 deepseek-flash）在 30~90 秒
#: 正常深度推理时被 36k 一刀切误杀。
#: 实际生效的默认推理字符上限下限（覆盖高速思考模型正常 30k~45k 字符深度推理，
#: 又避免纯思考吃光 32K max_tokens 输出预算导致 finish_reason=length 零正文）。
DEFAULT_EFFECTIVE_REASONING_GUARD_CHARS = 48000
MIN_EFFECTIVE_REASONING_GUARD_CHARS = 48000
#: 生效字符上限随 ``max_tokens`` 输出预算按通用比例缩放（每 token 约 2 字符）并封顶，
#: 防止真正失控的推理无限消耗连接；显式环境变量覆盖始终优先。
REASONING_GUARD_CHARS_PER_TOKEN = 2
MAX_EFFECTIVE_REASONING_GUARD_CHARS = 80000
#: 复杂多文件 JSON 产出（如 INTEG-RUNTIME 联调包）的默认输出 token 安全预算。
DEFAULT_COMPLEX_OUTPUT_MAX_TOKENS = 32768
#: 推理触发的重试不再原样重发：在用户载荷追加通用精简推理约束（仅注入一次）。
REASONING_RETRY_HINT_MARKER = "【推理精简重试指令】"
REASONING_RETRY_HINT = (
    "\n\n【推理精简重试指令】你上一轮只产出内部推理、未返回正文，或推理过长被提前中止。"
    "本轮必须严格压缩内部思考：只保留关键判断与结论，不要展开长篇推演、逐条复述需求或反复自检；"
    "尽快结束思考并直接输出完整、合法的 JSON 对象（所有引号与括号成对闭合，不要输出任何额外解释）。"
)
#: 非法模型 JSON 诊断时保留的 content 头部字符数。
CONTENT_HEAD_CHARS = 500
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
API_PROVIDERS = {"openai", "deepseek", "google", "anthropic", "compatible", "magpie", "ollama", "lmstudio"}
CLI_PROVIDERS = {"agy-cli", "codex-cli", "claude-cli", "gemini-cli"}
logger = logging.getLogger("execution_plane.ai")

#: `Calls.note` 保存验收/评审说明的最大字符数（原 2000 会截掉失败原因）。
NOTE_MAX_CHARS = 12000
#: 失败理由超长时优先保留的「失败原因/未能检查内容/修改建议」线索。
_STRONG_FAILURE_HINTS = (
    "未能检查", "失败", "未通过", "不通过", "缺陷", "缺少", "缺失", "不符合", "未满足",
    "未实现", "未覆盖", "未验证", "截断", "不完整", "结论", "建议", "修改", "返工",
    "fail", "failed", "missing", "invalid",
)
_WEAK_FAILURE_HINTS = ("无法", "不能", "问题", "错误", "风险", "error")


def prioritize_failure_text(value, limit: int = NOTE_MAX_CHARS) -> str:
    """Truncate a FAIL review reason while keeping failure findings ahead of positive rationale.

    Reviewers often write a long positive "依据…" section first and put the actual
    failure findings ("未能检查的内容…/缺陷…/结论…") later. When the reason exceeds
    ``limit``, keep failure-bearing sentences first and fill the remaining budget
    with an excerpt of the original text.
    """
    text = str(value or "").strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    segments = [segment.strip() for segment in re.split(r"(?<=[。！？；;\n])", text) if segment.strip()]
    if len(segments) <= 1:
        segments = [segment.strip() for segment in re.split(r"(?<=[，,])", text) if segment.strip()]
    scored = []
    for index, segment in enumerate(segments):
        low = segment.lower()
        if any(hint in low for hint in _STRONG_FAILURE_HINTS):
            scored.append((2, index, segment))
        elif any(hint in low for hint in _WEAK_FAILURE_HINTS):
            scored.append((1, index, segment))
    scored.sort(key=lambda item: (-item[0], item[1]))
    focus_segments = [segment for _, _, segment in scored]
    if not focus_segments:
        return text[:limit]
    header = "【失败原因/未能检查要点（优先保留）】\n"
    focus = "".join(focus_segments)
    if len(header) + len(focus) >= limit:
        return (header + focus)[:limit]
    separator = "\n【原始理由节选】\n"
    remaining = limit - len(header) - len(focus) - len(separator)
    if remaining > 0:
        return header + focus + separator + text[:remaining]
    return header + focus


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)


def default_reasoning_effort() -> str:
    raw = (os.environ.get("SE_EXEC_AI_REASONING_EFFORT") or DEFAULT_MAGPIE_REASONING_EFFORT).strip().lower()
    return raw if raw in REASONING_EFFORTS else DEFAULT_MAGPIE_REASONING_EFFORT


def default_max_tokens() -> int:
    return _env_positive_int("SE_EXEC_AI_MAX_TOKENS", DEFAULT_MAGPIE_MAX_TOKENS)


def default_stream_idle_timeout() -> int:
    value = _env_positive_int("SE_EXEC_AI_STREAM_IDLE_TIMEOUT", DEFAULT_STREAM_IDLE_TIMEOUT)
    return min(value, MAX_CALL_TIMEOUT)


def default_stream_enabled() -> bool:
    raw = os.environ.get("SE_EXEC_AI_STREAM", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def default_reasoning_guard_seconds() -> int:
    value = _env_positive_int("SE_EXEC_AI_REASONING_GUARD_SEC", DEFAULT_REASONING_GUARD_SECONDS)
    return min(value, MAX_CALL_TIMEOUT)


def default_reasoning_stall_seconds() -> int:
    value = _env_positive_int("SE_EXEC_AI_REASONING_STALL_SEC", DEFAULT_REASONING_STALL_SECONDS)
    return min(value, default_reasoning_guard_seconds())


def effective_reasoning_guard_chars(max_tokens: int = 0) -> int:
    """Effective per-call reasoning char guard.

    An explicit ``SE_EXEC_AI_REASONING_GUARD_CHARS`` value (including ``0`` to
    disable) always wins.  Otherwise the default scales with the output token
    budget using the generic ratio ``min(80000, max(48000, max_tokens * 2))``:
    high enough not to falsely kill healthy long reasoning, low enough to stop
    pure reasoning from burning the whole output token budget before any JSON.
    """
    override = _reasoning_guard_chars_env_override()
    if override is not None:
        return override
    try:
        budget = max(0, int(max_tokens or 0))
    except (TypeError, ValueError):
        budget = 0
    if budget <= 0:
        return DEFAULT_EFFECTIVE_REASONING_GUARD_CHARS
    scaled = int(budget * REASONING_GUARD_CHARS_PER_TOKEN)
    return min(
        MAX_EFFECTIVE_REASONING_GUARD_CHARS,
        max(MIN_EFFECTIVE_REASONING_GUARD_CHARS, scaled),
    )


def effective_reasoning_guard_seconds(
    timeout: float,
    explicit_guard_sec: float = 0.0,
    *,
    default_guard_sec: float | None = None,
) -> float:
    """Resolve the pure-reasoning time guard so it trips before the total timeout.

    An explicit ``spec.reasoning_guard_sec`` always wins.  Otherwise, when
    ``timeout >= 60`` the guard is capped at ``max(45, timeout * 0.6)`` so a
    240s call aborts runaway reasoning at 144s and leaves room to retry instead
    of coinciding with the 240s total timeout.
    """
    explicit = float(explicit_guard_sec or 0.0)
    if explicit > 0:
        return explicit
    guard = (
        float(default_guard_sec)
        if default_guard_sec is not None
        else float(default_reasoning_guard_seconds())
    )
    try:
        total_timeout = float(timeout or 0.0)
    except (TypeError, ValueError):
        total_timeout = 0.0
    if total_timeout >= 60.0:
        guard = min(guard, max(45.0, total_timeout * 0.6))
    return max(1.0, guard)


def _default_reasoning_effort_for_spec(spec: "Model") -> str:
    """Pick a safe default ``reasoning_effort`` for OpenAI-compat models.

    Magpie's local gateway accepts ``reasoning_effort: "none"`` (or ``"low"``
    for GLM families) to curb runaway reasoning. Non-magpie providers must NOT
    receive Magpie's private default unless the caller explicitly sets
    ``spec.reasoning_effort``.
    """
    if spec.provider != "magpie":
        return ""
    bare = normalize_model_bare_name(spec.model)
    if bare.startswith("glm") or re.search(r"(?:^|[-_/:])glm", bare):
        return "low"
    return default_reasoning_effort()


def _default_max_tokens_for_spec(spec: "Model") -> int:
    """Provider-aware default output token budget (overridable & auto-clamped on 400)."""
    provider = normalize_http_provider(spec.provider)
    if provider == "magpie":
        return default_max_tokens()
    if provider == "anthropic":
        return 16384
    if provider == "deepseek":
        bare = normalize_model_bare_name(spec.model)
        if any(tok in bare for tok in ("v4", "flash", "reasoner", "r1")):
            return 16384
        return 8192
    if provider in ("openai", "google", "compatible", "ollama", "lmstudio"):
        return 16384
    return 0


def _is_thinking_model_name(model: str) -> bool:
    """Whether a model name belongs to a reasoning/thinking family (generic)."""
    bare = normalize_model_bare_name(model)
    if not bare:
        return False
    if any(
        tok in bare
        for tok in (
            "deepseek-flash",
            "deepseek-v4",
            "deepseek-reasoner",
            "reasoner",
            "reasoning",
            "thinking",
            "qwq",
        )
    ):
        return True
    if re.search(r"(?:^|[-_])r1(?:$|[-_.])", bare):
        return True
    return bool(re.match(r"^(?:o[134](?:[-_]|$)|gpt-5)", bare))


def _safe_complex_output_max_tokens(spec: "Model") -> int:
    """Provider-safe output budget for complex/multi-file JSON production."""
    provider = normalize_http_provider(spec.provider)
    if provider == "magpie":
        return default_max_tokens()
    if provider == "deepseek":
        bare = normalize_model_bare_name(spec.model)
        if any(tok in bare for tok in ("v4", "flash", "reasoner", "r1")):
            return DEFAULT_COMPLEX_OUTPUT_MAX_TOKENS
        if _is_thinking_model_name(spec.model):
            return DEFAULT_COMPLEX_OUTPUT_MAX_TOKENS
        # DeepSeek non-thinking chat models cap max_tokens at 8192; never exceed it.
        return 8192
    return DEFAULT_COMPLEX_OUTPUT_MAX_TOKENS


def _is_complex_output_context(context, instructions: str = "", prompt_user: str = "") -> bool:
    """Whether this call produces multi-file/large JSON that needs extra output budget."""
    if _is_integ_runtime_cli_context(context):
        return True
    if isinstance(context, dict):
        if isinstance(context.get("integ_params"), dict):
            return True
        out_contract = context.get("output_contract")
        if isinstance(out_contract, dict):
            required = out_contract.get("required_files")
            if isinstance(required, list) and len(required) >= 2:
                return True
            try:
                if int(out_contract.get("max_files") or 0) >= 4:
                    return True
            except (TypeError, ValueError):
                pass
    return (len(instructions or "") + len(prompt_user or "")) >= 16000


def _effective_max_tokens_for_spec(
    spec: "Model",
    context=None,
    *,
    instructions: str = "",
    prompt_user: str = "",
) -> int:
    base = _default_max_tokens_for_spec(spec)
    if base <= 0 or not _is_complex_output_context(context, instructions, prompt_user):
        return base
    safe_cap = _safe_complex_output_max_tokens(spec)
    if safe_cap <= 0:
        return base
    return max(base, safe_cap)


def _is_openai_reasoning_model(bare_model: str) -> bool:
    return bool(re.match(r"^(?:o[134](?:[-_]|$)|gpt-5)", bare_model or ""))


def _lowered_reasoning_effort(
    provider: str,
    model: str,
    current_effort: str,
    include_effort: bool,
    caps: dict,
) -> str:
    """Pick a safe lower reasoning_effort for retries, or "" when unsupported.

    Never adds ``reasoning_effort`` to providers that do not natively support
    it: only providers already sending the field, Magpie (accepts none/low),
    and known OpenAI reasoning families are downgraded.
    """
    if caps.get("no_reasoning_effort"):
        return ""
    prov = normalize_http_provider(provider)
    bare = normalize_model_bare_name(model)
    is_glm = bare.startswith("glm") or bool(re.search(r"(?:^|[-_/:])glm", bare))
    current = (current_effort or "").strip().lower()
    if not include_effort:
        if prov == "magpie":
            return "low" if is_glm else "none"
        if prov == "openai" and _is_openai_reasoning_model(bare):
            return "low"
        return ""
    if prov == "magpie":
        if is_glm:
            return "low" if current in ("medium", "high", "xhigh", "max", "minimal") else ""
        return "none" if current != "none" else ""
    if prov == "openai":
        return "low" if current in ("medium", "high", "xhigh", "max") else ""
    if current in ("medium", "high", "xhigh", "max"):
        return "low"
    return ""


#: 经步骤 0 实测验证原生支持思考关闭参数的端点（DeepSeek 官方 API：
#: ``thinking: {"type": "disabled"}`` 返回 HTTP 200、reasoning_content=0、
#: 正常输出 JSON；``reasoning_effort: "none"`` 同样可用）。只对已验证端点
#: 在未显式配置槽位 ``reasoning_effort`` 时首轮默认注入（并在推理重试轮次兜底），
#: 绝不向未验证提供商盲注未知字段。
_VERIFIED_THINKING_DISABLE_PROVIDERS = frozenset({"deepseek"})
_VERIFIED_THINKING_DISABLE_HOSTS = frozenset({"api.deepseek.com"})


def _verified_thinking_disable_param(
    provider: str,
    api_base: str,
    model: str = "",
    caps: dict | None = None,
) -> dict | None:
    """Return a verified thinking-disable payload for verified endpoints, else None."""
    caps = caps if isinstance(caps, dict) else {}
    if caps.get("no_thinking_param") or caps.get("no_thinking"):
        return None
    prov = normalize_http_provider(provider)
    host = ""
    try:
        host = (urlsplit(str(api_base or "")).hostname or "").strip().lower()
    except Exception:
        host = ""
    if host in _VERIFIED_THINKING_DISABLE_HOSTS or host.endswith(".deepseek.com"):
        return {"thinking": {"type": "disabled"}}
    if not host and prov in _VERIFIED_THINKING_DISABLE_PROVIDERS:
        return {"thinking": {"type": "disabled"}}
    return None


def _start_nonstream_heartbeat(callback, interval: float = 15.0):
    """Run ``callback`` periodically while a blocking non-stream HTTP call is in flight."""
    if callback is None:
        return None
    stop_event = Event()

    def _loop() -> None:
        while not stop_event.wait(interval):
            try:
                callback()
            except Exception:  # pragma: no cover - 心跳失败不得中断模型调用
                pass

    thread = Thread(target=_loop, name="exec-ai-heartbeat", daemon=True)
    thread.start()
    return (stop_event, thread)


def _stop_nonstream_heartbeat(handle) -> None:
    if handle is None:
        return
    stop_event, thread = handle
    stop_event.set()
    thread.join(timeout=1.0)


def _is_integ_runtime_cli_context(context: dict) -> bool:
    """Whether ``context`` belongs to the multi-file INTEG-RUNTIME task."""
    if not isinstance(context, dict):
        return False
    return (
        str(context.get("task_id") or "") == "INTEG-RUNTIME"
        or isinstance(context.get("integ_params"), dict)
    )


def _cli_failure_is_timeout(message: str, reason: str = "") -> bool:
    text = str(message or "")
    lowered = text.lower()
    return (
        str(reason or "").lower() == "timeout"
        or "超时" in text
        or "timeout" in lowered
        or "timed out" in lowered
    )


def _dedupe_integ_acceptance_instructions(instructions: str, context: dict) -> str:
    """Drop duplicated full INTEG acceptance criteria from the system prompt.

    The complete criteria already travel in the user payload
    (``context["acceptance_criteria"]``); keeping a short reference in the
    system prompt avoids ~4KB of duplicate prompt text.
    """
    if not isinstance(instructions, str) or not isinstance(context, dict):
        return instructions
    if not _is_integ_runtime_cli_context(context):
        return instructions
    acs = context.get("acceptance_criteria")
    if not isinstance(acs, list) or not acs:
        return instructions
    texts = []
    for item in acs:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if len(text) >= 80:
                texts.append(text)
    if not texts or not any(text in instructions for text in texts):
        return instructions
    kept_lines = []
    removed = 0
    for line in instructions.splitlines():
        if any(text in line for text in texts):
            removed += 1
            continue
        kept_lines.append(line)
    if not removed:
        return instructions
    brief = (
        "【验收契约】以用户载荷 context.acceptance_criteria 中的 "
        f"{len(acs)} 条验收条款为准（系统提示不重复粘贴条款原文）。"
    )
    if brief not in "\n".join(kept_lines):
        kept_lines.append(brief)
    return "\n".join(kept_lines)


def default_call_timeout() -> int:
    return min(_env_positive_int("SE_EXEC_AI_TIMEOUT_SEC", CALL_TIMEOUT), MAX_CALL_TIMEOUT)


def _is_reserved_windows_name(part: str) -> bool:
    if hasattr(os.path, "isreserved"):
        return bool(os.path.isreserved(part))
    return PureWindowsPath(part).is_reserved()


_NON_OPENAI_MODEL_HINTS = (
    "qwen",
    "glm",
    "kimi",
    "deepseek",
    "minimax",
    "doubao",
    "claude",
    "gemini",
)


def _is_official_openai_endpoint(api_base: str) -> bool:
    raw = str(api_base or "").strip()
    if not raw:
        return True
    host = (urlsplit(raw).hostname or "").strip().lower()
    return host == "api.openai.com" or host.endswith(".openai.com")


def _check_openai_model_endpoint_match(spec: "Model") -> None:
    if spec.adapter != "api" or spec.provider != "openai":
        return
    if not _is_official_openai_endpoint(spec.api_base):
        return
    bare = normalize_model_bare_name(spec.model)
    if bare and any(tok in bare for tok in _NON_OPENAI_MODEL_HINTS):
        raise OrchestratorError(
            "ERR_EXEC_AI_CONFIG",
            f"模型 {spec.model} 与默认 OpenAI 官方端点不匹配，请配置正确的 provider/api_base。",
        )


class Model(Policy):
    adapter: Literal["api", "cli", "mock"] = "api"
    provider: Literal[
        "openai",
        "deepseek",
        "google",
        "anthropic",
        "compatible",
        "magpie",
        "ollama",
        "lmstudio",
        "agy-cli",
        "codex-cli",
        "claude-cli",
        "gemini-cli",
        "mock",
    ] = "openai"
    model: str = Field(default="", max_length=128, pattern=r"^[a-zA-Z0-9._/:-]*$")
    api_base: str = Field(default="", max_length=2048)
    api_key_env: str = Field(default="OPENAI_API_KEY", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    fallback_model: str = Field(default="", max_length=128, pattern=r"^[a-zA-Z0-9._/:-]*$")
    timeout_sec: int = Field(default_factory=default_call_timeout, ge=1, le=MAX_CALL_TIMEOUT)
    max_attempts: int = Field(default=1, ge=1, le=MAX_CALL_ATTEMPTS)
    #: Retry budget for retryable HTTP failures (429 / 5xx / transport).  Applies
    #: to actual API attempts, not to CLI calls; 0 disables the wait while still
    #: allowing the retry loop to run (tests / deterministic local gates).
    retry_backoff_sec: float = Field(default=2.0, ge=0, le=300)
    retry_max_backoff_sec: float = Field(default=30.0, ge=0, le=600)
    #: 推理强度（none/minimal/low/...）。留空表示「按 provider 默认」：
    #: magpie 默认发送 ``none``（关闭推理，避免大任务陷入超长 reasoning）；其他 provider 不发送。
    reasoning_effort: str = Field(default="", max_length=16)
    #: 单次响应 token 上限（含 reasoning）。0 表示按 provider 默认：magpie 默认 32768。
    max_tokens: int = Field(default=0, ge=0, le=1_000_000)
    #: 是否使用 SSE 流式请求（首包后按 idle timeout 判定）。None 表示按协议默认
    #: （openai_compat 在 SE_EXEC_AI_STREAM 开启时默认启用流式，400 自动降级非流式）。
    stream: bool | None = None
    #: 流式请求空闲超时（秒）；0 表示使用默认 120s。
    stream_idle_timeout: int = Field(default=0, ge=0, le=600)
    #: 推理失控中止阈值（秒）：只有 reasoning 没有 content 超过该时长才中止重试；0 表示用默认 240s。
    #: 强模型长推理属正常，只有超过该阈值（且仍无 content）才算失控。
    reasoning_guard_sec: int = Field(default=0, ge=0, le=600)
    #: 推理停滞窗口（秒）：这么久内收不到任何 chunk（模型卡死/空转）才中止；0 表示用默认 45s。
    reasoning_stall_sec: int = Field(default=0, ge=0, le=600)

    @model_validator(mode="before")
    @classmethod
    def normalize_provider_and_env(cls, data):
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        raw_provider = payload.get("provider")
        if isinstance(raw_provider, str):
            low = raw_provider.strip().lower()
            if low == "gemini":
                payload["provider"] = "google"
            elif low == "claude":
                payload["provider"] = "anthropic"
            elif low:
                payload["provider"] = low
        if not payload.get("api_key_env") and payload.get("provider"):
            prov = str(payload["provider"]).strip().lower()
            if prov and prov != "mock":
                payload["api_key_env"] = default_api_key_env_for_provider(prov)
        return payload

    @field_validator("reasoning_effort")
    @classmethod
    def normalize_reasoning_effort(cls, value):
        effort = (value or "").strip().lower()
        if effort and effort not in REASONING_EFFORTS:
            raise ValueError("reasoning_effort 仅支持 none/minimal/low/medium/high/xhigh/max 或留空")
        return effort

    @model_validator(mode="after")
    def match_provider(self):
        choices = {"api": API_PROVIDERS, "cli": CLI_PROVIDERS, "mock": {"mock"}}
        if self.provider not in choices[self.adapter]:
            raise ValueError("提供商与接入方式不匹配")
        return self

    @field_validator("api_base")
    @classmethod
    def endpoint(cls, value):
        if not value:
            return value
        url = urlsplit(value)
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or (
                url.scheme != "https"
                and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
            )
            or any(char.isspace() for char in value)
        ):
            raise ValueError("API 地址必须使用 HTTPS，本地服务可使用回环 HTTP")
        _ = url.port
        return value.rstrip("/")

    def check_ready(self):
        if self.adapter == "mock":
            return
        if self.adapter == "cli":
            if not resolve_cli_executable(self.provider):
                raise OrchestratorError("ERR_EXEC_AI_CONFIG", f"本机未找到 {self.provider}。")
            return
        if not self.model:
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", f"请填写模型并在服务端设置 {self.api_key_env}。")
        _check_openai_model_endpoint_match(self)
        if not self.access_key():
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", f"请填写模型并在服务端设置 {self.api_key_env}。")
        if self.provider == "compatible" and not self.api_base:
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", "兼容服务需要填写 API Base URL。")

    def access_key(self):
        found = (self.api_key or "").strip() or os.environ.get(self.api_key_env, "").strip()
        if found:
            return found
        if self.provider == "google" and self.api_key_env in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                val = os.environ.get(env_name, "").strip()
                if val:
                    return val
        if self.provider == "anthropic" and self.api_key_env == "ANTHROPIC_API_KEY":
            val = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            if val:
                return val
        if self.provider == "magpie":
            return os.environ.get("MAGPIE_API_KEY", "").strip() or "magpie"
        if self.provider in ("ollama", "lmstudio") and (not self.api_base or is_loopback_url(self.api_base)):
            return "local"
        if is_loopback_url(self.api_base):
            return "local"
        return ""

    def credential_target(self):
        return self.adapter, self.provider, self.api_base, self.api_key_env

    def public_settings(self):
        return self.model_dump(mode="json", exclude={"api_key"})


class Producer(Model):
    id: Identifier
    discipline: Discipline
    #: Production calls are expensive but a single transient 429/timeout must
    #: not burn a whole task attempt.  Three attempts (two retries) is the
    #: default for newly created rosters; persisted rosters may override it.
    max_attempts: int = Field(default=3, ge=1, le=MAX_CALL_ATTEMPTS)


def default_total_qa() -> Model:
    """Default total-merger independent QA slot (scheme §3.3/§11.2).

    Mock placeholder = "not configured yet", not a usable live fallback:
    in a live roster ``total_qa_config`` flags it ``mock_blocked_in_live``
    and the total merger refuses merge/QA-FINAL until a real adapter is
    configured (mock evidence can never release). The model name is
    prefilled with the recommended live pick so switching live is an
    adapter/provider/base-url change only. ``qwen4-max`` is a different
    family from the recommended merge model (``kimi-k2.7-code``) and is
    the speed-optimised pick for total QA, satisfying the independence
    rule below. The key is referenced by environment-variable name only,
    never stored here.
    """
    return Model(
        adapter="mock",
        provider="mock",
        model=L3_DEFAULT_TOTAL_QA_MODEL,
        api_key_env="QA_API_KEY",
        timeout_sec=180,
        max_attempts=2,
    )


class Roster(Policy):
    #: 前端会把 GET /ai-settings 的 roster 原样回传 POST：允许模型池的只读派生字段
    #: 回传并被丢弃，避免 live/mock 口径字段把合法回传打成 extra_forbidden。
    model_config = ConfigDict(extra="ignore", strict=True, allow_inf_nan=False)

    #: Unified pool mode.  ``live`` is the default: mock must be explicitly requested
    #: (``--mock`` / ``test_mode``), never inferred.  Legacy ``"api"`` inputs are
    #: normalised to ``"live"`` for backwards compatibility.
    mode: Literal["live", "mock"] = "live"
    producers: list[Producer] = Field(min_length=4, max_length=12)
    reviewers: dict[Discipline, Model]
    dispatch: Model
    merge: Model
    #: Independent QA for the total merger (per-package L2 + QA-FINAL).
    #: Defaulted so rosters persisted before this role existed still load.
    total_qa: Model = Field(default_factory=default_total_qa)
    #: Per-discipline producer-model escalation after repeated rework
    #: (see execution_plane/escalation.py).  Independent of the model
    #: table above: defaulted so persisted rosters still load, partial
    #: configs are completed with defaults.  Only ``system`` (program /
    #: SYS-class) is enabled by default (2 reworks -> qwen4-max).
    escalation: dict[EscalationDiscipline, EscalationPolicy] = Field(
        default_factory=default_escalation_policies
    )
    #: Optional advanced VISUAL-POLISH override slot (Phase 3A). Absent = auto-route to
    #: high-aesthetic model library slot (architect/creative); never part of the required
    #: 5-slot / 11-role production roster (``models()`` remains 11 roles).
    visual_craft: Optional[Model] = None

    @field_validator("escalation", mode="after")
    @classmethod
    def complete_escalation_policies(cls, value):
        return merge_escalation_policies(value)

    @field_validator("mode", mode="before")
    @classmethod
    def normalize_pool_mode(cls, value):
        resolved = normalize_mode(value)
        if resolved is None:
            raise ValueError("执行模式必须是 live 或 mock")
        return resolved

    @model_validator(mode="before")
    @classmethod
    def alias_pool_mode(cls, data):
        """Accept the unified ``pool_mode`` alias while keeping legacy ``mode`` working."""
        if not isinstance(data, dict):
            return data
        payload = dict(data)
        pool_mode = payload.pop("pool_mode", None)
        payload.pop("effective_mode", None)
        if pool_mode is not None:
            unified = normalize_mode(pool_mode)
            if unified is None:
                raise ValueError("执行模式必须是 live 或 mock")
            legacy = payload.get("mode")
            if legacy is not None:
                legacy_unified = normalize_mode(legacy)
                if legacy_unified is None:
                    raise ValueError("执行模式必须是 live 或 mock")
                if legacy_unified != unified:
                    raise ValueError("mode 与 pool_mode 冲突，拒绝静默选择")
            else:
                payload["mode"] = unified
        return payload

    @model_validator(mode="after")
    def roles(self):
        present = {agent.discipline for agent in self.producers}
        if not set(DISCIPLINES).issubset(present):
            raise ValueError("程序、叙事、美术和音频各需至少一个执行 AI")
        if len({agent.id for agent in self.producers}) != len(self.producers):
            raise ValueError("执行 AI 的 ID 必须唯一")
        if not set(DISCIPLINES).issubset(set(self.reviewers)):
            raise ValueError("每个工种恰需一个验收 AI")
        if self.visual_craft is not None:
            if self.visual_craft.adapter == "mock":
                raise ValueError(
                    "visual_craft 不允许使用 mock adapter；请配置真实高审美模型或留空自动路由。"
                )
            if not str(self.visual_craft.model or "").strip():
                raise ValueError("visual_craft 必须提供非空 model。")
            if is_banned_model(self.visual_craft.model):
                raise ValueError(f"visual_craft 使用了被禁用的模型: {self.visual_craft.model}")
        # 独立性硬拦截（保存时）：总合流独立 QA 不得与合流 AI 同 provider+model，
        # 否则独立验收名存实亡（方案 §11.2，仿验收 AI 独立性口径）。
        if (
            self.total_qa.model
            and self.total_qa.provider == self.merge.provider
            and self.total_qa.model == self.merge.model
        ):
            raise ValueError(
                "total_qa 不得与 merge 使用相同 provider+model"
                f"（{self.merge.provider}/{self.merge.model}）；独立 QA 须异构。"
            )
        # §8.6 独立性硬拦截：任一生产者与总合流 QA 同 provider + 同 model
        # （规范化比较：去 auto/ 路由前缀、忽略大小写）即拒绝——作者不验自己。
        # 只拦真实调用的硬冲突：mock 占位（未配置/离线演示）不产生真实证据，豁免。
        total_qa_model = normalize_model_identity(self.total_qa.model)
        if total_qa_model and self.total_qa.adapter != "mock":
            for agent in self.producers:
                if agent.adapter == "mock":
                    continue
                if (
                    agent.provider == self.total_qa.provider
                    and normalize_model_identity(agent.model) == total_qa_model
                ):
                    raise ValueError(
                        f"total_qa 不得与 producer:{agent.id} 使用相同 provider+model"
                        f"（{self.total_qa.provider}/{self.total_qa.model}）；"
                        "总合流独立 QA 须与生产者异构。"
                    )
                fb_model = normalize_model_identity(agent.fallback_model)
                if (
                    fb_model
                    and agent.provider == self.total_qa.provider
                    and fb_model == total_qa_model
                ):
                    raise ValueError(
                        f"producer:{agent.id} 的 fallback_model 不得与 total_qa 使用相同 provider+model"
                        f"（{self.total_qa.provider}/{self.total_qa.model}）；"
                        "备用生产模型亦须与总合流独立 QA 异构。"
                    )
        # 生产者 fallback_model 亦不得与同工种验收 AI 同 provider+model，
        # 否则 429/故障降级会退化成同源审校。
        for agent in self.producers:
            if agent.adapter == "mock":
                continue
            fb_model = normalize_model_identity(agent.fallback_model)
            if not fb_model:
                continue
            reviewer = self.reviewer_for(agent.discipline)
            if reviewer is None or reviewer.adapter == "mock":
                continue
            reviewer_model = normalize_model_identity(reviewer.model)
            if reviewer_model and agent.provider == reviewer.provider and fb_model == reviewer_model:
                raise ValueError(
                    f"producer:{agent.id} 的 fallback_model 不得与同工种 reviewer:{agent.discipline} "
                    f"使用相同 provider+model（{reviewer.provider}/{reviewer.model}）；"
                    "备用生产模型须与验收 AI 异构。"
                )
        self.validate_pool()
        return self

    def effective_mode(self) -> str:
        """Unified ``live``/``mock`` mode actually in force for this roster.

        ``total_qa`` is excluded from the *production* pool mode: an
        unconfigured (mock placeholder) QA slot must not flip live
        production to mock. It is not a silent fallback either -- in live
        mode a mock total_qa is flagged ``mock_blocked_in_live`` by
        ``total_qa_config`` and merge/QA-FINAL refuse to run on it, and
        mock QA evidence is labelled via ``verification_mode`` /
        ``release_eligible`` and can never be accepted/released.
        """
        if self.mode == "mock":
            return "mock"
        agents = [agent for role, agent in self.models().items() if role != "total_qa"]
        return "mock" if any(agent.adapter == "mock" for agent in agents) else "live"

    def validate_pool(self):
        """Route whole-roster validation through the unified model-pool contract."""
        try:
            from_l3_roster(self.model_dump(mode="json")).validate()
        except PoolModeError as exc:
            if exc.code == ERR_MOCK_NOT_EXPLICIT and exc.details.get("role"):
                raise ValueError(
                    f"live 模式下 {exc.details['role']} 不得使用 mock adapter；"
                    "如需离线演示请显式切换到 mock 模式。"
                ) from exc
            raise ValueError(exc.message) from exc
        return self

    @classmethod
    def defaults(cls):
        # 11 角色默认模型名预填（速度优化配置，表在 se_contracts.model_pool
        # 的 L3_DEFAULT_*，与 to_l3_roster 缺槽回退共用）。只换 model 名：
        # adapter/provider 占位语义不变（生产/验收/分派/合流仍为未配置的
        # api 占位、total_qa 仍为 mock 占位），不擅自启用付费调用，
        # 切 live 仍须配置 adapter/provider/base-url 与密钥环境变量。
        return cls(
            producers=[
                Producer(id=kind, discipline=kind, model=L3_DEFAULT_PRODUCER_MODELS[kind])
                for kind in DISCIPLINES
            ],
            reviewers={
                kind: Model(model=L3_DEFAULT_REVIEWER_MODELS[kind]) for kind in DISCIPLINES
            },
            dispatch=Model(model=L3_DEFAULT_DISPATCH_MODEL),
            merge=Model(model=L3_DEFAULT_MERGE_MODEL),
            total_qa=default_total_qa(),
        )

    def models(self):
        return {
            **{f"producer:{agent.id}": agent for agent in self.producers},
            **{f"reviewer:{kind}": agent for kind, agent in self.reviewers.items()},
            "dispatch": self.dispatch,
            "merge": self.merge,
            "total_qa": self.total_qa,
        }

    def reviewer_for(self, discipline: str) -> Model:
        if discipline in self.reviewers:
            return self.reviewers[discipline]  # type: ignore[index]
        return self.reviewers["system"]

    def public_settings(self):
        return {
            # Legacy key keeps emitting api|mock for existing UI/consumers; the
            # authoritative unified spelling is pool_mode (live|mock).
            "mode": "mock" if self.mode == "mock" else "api",
            "pool_mode": self.mode,
            "effective_mode": self.effective_mode(),
            "producers": [agent.public_settings() for agent in self.producers],
            "reviewers": {kind: agent.public_settings() for kind, agent in self.reviewers.items()},
            "dispatch": self.dispatch.public_settings(),
            "merge": self.merge.public_settings(),
            "total_qa": self.total_qa.public_settings(),
            "visual_craft": (
                self.visual_craft.public_settings()
                if self.visual_craft is not None
                else None
            ),
            "escalation": {
                kind: policy.model_dump(mode="json")
                for kind, policy in self.escalation.items()
            },
        }

    def total_qa_config(self, *, force_mock: bool = False) -> dict:
        """Build the ``qa_config`` dict ``se_contracts.level2_qa`` consumes.

        Shape mirrors the legacy orchestrator ``QaModelRegistry.get_qa_spec``
        (role/mode/provider/runtime/model/api_base/api_key_env/vision/
        stream/max_tokens/timeout_sec/max_attempts/fallback_model/api_backoff/pool_mode/
        effective_mode) so ``run_level2_qa`` and
        ``resolve_l2_qa_call_settings`` read it unchanged.  The API key is
        referenced by environment-variable name only; no key value is ever
        placed in this dict.
        """
        agent = self.total_qa
        mock = bool(force_mock or self.mode == "mock" or agent.adapter == "mock")
        # Live pool + mock QA slot = unconfigured placeholder, not an
        # implicit downgrade: flag it so the total merger refuses
        # merge/QA-FINAL instead of silently producing mock evidence.
        # Explicit mock (force_mock / roster mode=mock, e.g. unit tests)
        # stays allowed and is labelled mock downstream.
        blocked = bool(not force_mock and self.mode == "live" and agent.adapter == "mock")
        return {
            "role": "total_qa",
            "mode": "mock" if mock else "api",
            "pool_mode": "mock" if (force_mock or self.mode == "mock") else "live",
            "effective_mode": "mock" if mock else "live",
            "mock_blocked_in_live": blocked,
            "blocked_reason": (
                "live 模式下 total_qa 仍为 mock（未配置真实 QA）；"
                "请为 total_qa 配置真实 API adapter/provider/model 后再合流/终检，"
                "mock 证据不可发布。"
            ) if blocked else "",
            "adapter": agent.adapter,
            "provider": agent.provider,
            "runtime": agent.adapter,
            "model": agent.model,
            "api_base": agent.api_base,
            "api_key_env": agent.api_key_env,
            "vision": True,
            "stream": (
                bool(agent.stream)
                if agent.stream is not None
                else (
                    agent.provider in ("magpie", "deepseek", "openai", "compatible", "ollama", "lmstudio")
                    and default_stream_enabled()
                )
            ),
            # Live providers must never receive an explicit max_tokens=0 (the
            # L2 QA consumer treats 0 as a tiny budget / clamp-to-1 trap).
            # Explicit positive roster values win; otherwise fall back to the
            # safe L2 QA default. Only the explicit mock placeholder keeps the
            # legacy 0 sentinel (unit tests assert this historical contract).
            "max_tokens": (
                int(agent.max_tokens)
                if int(agent.max_tokens or 0) > 0
                else (0 if agent.adapter == "mock" else 24576)
            ),
            # 与共享 L2 QA 的 180 秒硬上限一致，显式截断 roster 超时。
            "timeout_sec": min(int(agent.timeout_sec), 180),
            "max_attempts": max(1, min(int(agent.max_attempts), 4)),
            "fallback_model": agent.fallback_model,
            "api_backoff": {"max_retries": 1, "base_sec": 2.0},
        }

    def keep_existing_keys(self, previous):
        previous_models = previous.models()
        for role, agent in self.models().items():
            old = previous_models.get(role)
            if agent.api_key is None and old and old.credential_target() == agent.credential_target():
                agent.api_key = old.api_key
        old_vc = getattr(previous, "visual_craft", None)
        if (
            self.visual_craft is not None
            and self.visual_craft.api_key is None
            and old_vc is not None
            and old_vc.credential_target() == self.visual_craft.credential_target()
        ):
            self.visual_craft.api_key = old_vc.api_key

    def ensure_ready(self):
        # total_qa readiness is checked at merge/QA time (machine-failure
        # path); a misconfigured QA slot must not block production dispatch.
        for role, agent in self.models().items():
            if role != "total_qa":
                agent.check_ready()


def validate_model_settings(schema, payload):
    try:
        return schema.model_validate(payload)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        detail = "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg', '')}" for e in errors)
        raise OrchestratorError(
            "ERR_EXEC_AI_CONFIG", f"执行 AI 配置无效：{detail}", {"fields": errors}) from exc


def validated_roster(payload):
    return validate_model_settings(Roster, payload)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


@dataclass
class _StreamOutcome:
    raw: dict | None = None
    content_chars: int = 0
    reasoning_chars: int = 0
    first_chunk_seconds: float | None = None
    chunks: int = 0
    events: int = 0
    wire_bytes: int = 0
    effective_bytes: int = 0
    timed_out: bool = False
    too_large: bool = False
    limit_reason: str = ""
    #: 流里最后一个 ``finish_reason``（``stop`` / ``length`` / ...），用于区分截断与正常结束。
    finish_reason: str | None = None
    #: 推理失控：已持续产出 reasoning 却迟迟没有 content（``auto`` 路由组命中
    #: 不支持 ``reasoning_effort=none`` 的成员时就会这样，idle timeout 不会触发）。
    reasoning_runaway: bool = False
    reasoning_loop_detected: bool = False
    reasoning_only_seconds: float | None = None
    reasoning_stalled: bool = False
    #: 上游在 SSE chunk 中返回的 ``error`` 摘要（用于可诊断报错）。
    error_message: str = ""


def _monotonic() -> float:
    """可替换的时钟（测试用假时钟推进，避免真的等 150s）。"""
    return time.monotonic()


def _read_stream_response(
    response,
    *,
    deadline: float,
    idle_timeout: float,
    reasoning_guard_seconds: float = 0.0,
    reasoning_guard_chars: int = 0,
    reasoning_stall_seconds: float = 0.0,
    on_heartbeat=None,
) -> _StreamOutcome:
    """读取 SSE 流式响应；委托共享底座 ``se_llm.http_client.read_openai_stream``。"""
    started = _monotonic()
    res = read_openai_stream(
        response,
        idle_timeout_sec=idle_timeout,
        deadline=deadline,
        content_deadline=started + max((deadline - started) * 2.5, 600.0),
        wire_max_bytes=stream_wire_max_bytes(),
        effective_max_bytes=stream_effective_max_bytes(),
        reasoning_guard_seconds=reasoning_guard_seconds,
        reasoning_guard_chars=reasoning_guard_chars,
        reasoning_stall_seconds=reasoning_stall_seconds,
        on_heartbeat=on_heartbeat,
        clock=_monotonic,
    )
    return _StreamOutcome(
        raw=res.raw,
        content_chars=res.content_chars,
        reasoning_chars=res.reasoning_chars,
        first_chunk_seconds=res.first_chunk_seconds,
        chunks=res.chunks,
        events=res.events,
        wire_bytes=res.wire_bytes,
        effective_bytes=res.effective_bytes,
        timed_out=res.timed_out,
        too_large=res.too_large,
        limit_reason=res.limit_reason,
        finish_reason=res.finish_reason,
        reasoning_runaway=res.reasoning_runaway,
        reasoning_loop_detected=res.reasoning_loop_detected,
        reasoning_only_seconds=res.reasoning_only_seconds,
        reasoning_stalled=res.reasoning_stalled,
        error_message=res.error_message,
    )


def _stream_trace_details(outcome: _StreamOutcome | None) -> dict:
    """Standard stream diagnostics persisted in every stream failure detail."""
    if outcome is None:
        return {
            "wire_bytes": 0,
            "effective_bytes": 0,
            "events": 0,
            "finish_reason": None,
            "reasoning_loop_detected": False,
        }
    return {
        "wire_bytes": int(outcome.wire_bytes or 0),
        "effective_bytes": int(outcome.effective_bytes or 0),
        "events": int(outcome.events or 0),
        "finish_reason": outcome.finish_reason,
        "reasoning_loop_detected": bool(outcome.reasoning_loop_detected),
    }


def _message_diagnostics(raw: dict, protocol: str) -> dict:
    """提取 content/reasoning 字符数与 finish_reason，供失败诊断（不泄露内容）。"""
    try:
        if protocol == "openai_compat":
            choice = (raw.get("choices") or [{}])[0] or {}
            message = choice.get("message") or {}
            content = message.get("content")
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
            return {
                "content_chars": len(str(content)) if content else 0,
                "reasoning_chars": len(str(reasoning)) if reasoning else 0,
                "finish_reason": choice.get("finish_reason"),
            }
        if protocol in ("google_native", "anthropic_native"):
            content = extract_llm_content(raw, protocol)
            return {
                "content_chars": len(content),
                "reasoning_chars": extract_llm_reasoning_length(raw, protocol),
                "finish_reason": extract_llm_finish_reason(raw, protocol),
            }
    except Exception:  # pragma: no cover - 诊断字段永不掩盖主错误
        pass
    return {}


def _summarize_upstream_error(detail: str, limit: int = 240) -> str:
    """Extract a concise, single-line upstream error summary from a gateway body."""
    text = str(detail or "").strip()
    if not text:
        return ""
    summary = ""
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        err_obj = parsed.get("error")
        if isinstance(err_obj, dict):
            for key in ("message", "detail", "msg", "type", "code"):
                value = err_obj.get(key)
                if isinstance(value, str) and value.strip():
                    summary = value.strip()
                    break
            if not summary:
                try:
                    summary = json.dumps(err_obj, ensure_ascii=False)
                except Exception:
                    summary = str(err_obj)
        elif isinstance(err_obj, str) and err_obj.strip():
            summary = err_obj.strip()
        else:
            for key in ("message", "detail", "msg", "error_description"):
                value = parsed.get(key)
                if isinstance(value, str) and value.strip():
                    summary = value.strip()
                    break
    if not summary:
        summary = text
    summary = " ".join(summary.split())
    if len(summary) > limit:
        head = limit // 3
        tail = limit - head - 1
        summary = summary[:head] + "…" + summary[-tail:]
    return summary


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return value if value > 0 else float(default)


# ---------------------------------------------------------------- §8.6 任务级模型熔断
#: 同一任务/角色连续失败（超时或其他模型错误）达到该次数后熔断，后续调用切同档替代。
DEFAULT_CIRCUIT_FAILURE_THRESHOLD = 2
#: 熔断冷却时间（秒）：冷却结束允许一次半开试探，成功清零、失败重新计时。
DEFAULT_CIRCUIT_COOLDOWN_SECONDS = 600.0
#: 熔断替代硬禁令（单一事实源见 ``se_contracts.model_pool.BANNED_MODELS``）。
CIRCUIT_BANNED_MODELS = BANNED_MODELS
#: 无 fallback_model 且 roster 同工种 reviewer 不可用时的预置同档映射（按规范化模型名）。
CIRCUIT_PEER_MODELS = {
    "qwen3.8-max": "qwen4-max",
    "qwen4-max": "qwen3.8-max",
    "glm-5.4": "qwen3.8-max",
}
#: 模型输出质量/格式类失败（非服务可用性故障）不计入任务级熔断，
#: 由同任务重试、切模或审校链路处理，避免单一任务内容错误污染共享熔断状态。
_CIRCUIT_NON_TRIPPING_REASONS = frozenset({
    "invalid_model_json",
    "invalid_gateway_json",
    "output_truncated",
    "reasoning_only",
    "empty_content",
    "reasoning_runaway",
})
#: 传输层体积超限属于模型/端点可用性问题（不是生产者语义质量错误），
#: 即使以 ERR_EXEC_AI_RESPONSE 上报也必须计入熔断以支持切模。
_CIRCUIT_TRANSPORT_FAILURE_REASONS = frozenset({
    "body_too_large",
    "wire_limit_exceeded",
    "effective_body_too_large",
})


def _circuit_failure_counts(exc: "OrchestratorError") -> bool:
    reason = str((exc.details or {}).get("reason") or "")
    if reason in _CIRCUIT_TRANSPORT_FAILURE_REASONS:
        return True
    if exc.code == "ERR_EXEC_AI_RESPONSE":
        return False
    return reason not in _CIRCUIT_NON_TRIPPING_REASONS


def normalize_model_identity(value) -> str:
    """模型名规范化比较口径：去池 ID / 渠道 / 路由前缀（含 ``auto/``、``opencode-go/`` 等）、忽略大小写。"""
    return normalize_model_bare_name(value)


def _circuit_key_for(spec: "Model", context: dict) -> tuple | None:
    """熔断键 =（任务或角色键, provider, 规范化模型名）；无模型名（mock 占位）不熔断。"""
    model = normalize_model_identity(spec.model)
    if not model:
        return None
    task = ""
    if isinstance(context, dict):
        task = str(context.get("task_id") or context.get("group_id") or "").strip()
    return (task or "role", str(spec.provider), model)


class ModelCircuitBreaker:
    """任务级模型熔断器（线程安全，进程内共享；测试可注入独立实例与假时钟）。

    同一键连续失败（超时或其他模型调用错误）达 ``threshold`` 次后熔断：
    冷却期内 ``before_call`` 返回 ``open``，调用方应切同档替代模型；冷却结束
    允许一次半开试探（``half_open``，并发下只放一个试探），试探成功清零关闭、
    失败重新计时冷却。阈值与冷却可用 SE_EXEC_AI_CIRCUIT_THRESHOLD /
    SE_EXEC_AI_CIRCUIT_COOLDOWN_SEC 覆盖。
    """

    def __init__(self, threshold: int | None = None, cooldown_sec: float | None = None, clock=None):
        self.threshold = int(threshold) if threshold else _env_positive_int(
            "SE_EXEC_AI_CIRCUIT_THRESHOLD", DEFAULT_CIRCUIT_FAILURE_THRESHOLD)
        self.cooldown_sec = (
            float(cooldown_sec)
            if cooldown_sec is not None
            else _env_positive_float("SE_EXEC_AI_CIRCUIT_COOLDOWN_SEC", DEFAULT_CIRCUIT_COOLDOWN_SECONDS)
        )
        self._clock = clock or _monotonic
        self._states: dict = {}
        self._lock = Lock()

    def before_call(self, key) -> str:
        """返回 closed / open / half_open；half_open 表示本调用是冷却后的唯一试探。"""
        with self._lock:
            state = self._states.get(key)
            if not state or state.get("opened_at") is None:
                return "closed"
            if self._clock() - state["opened_at"] >= self.cooldown_sec:
                if state.get("half_open_probe"):
                    return "open"  # 已有试探在途，其余调用继续走替代
                state["half_open_probe"] = True
                return "half_open"
            return "open"

    def record_success(self, key) -> str | None:
        with self._lock:
            state = self._states.get(key)
            if not state:
                return None
            was_open = state.get("opened_at") is not None
            self._states.pop(key, None)
            return "circuit_closed" if was_open else None

    def record_failure(self, key, *, reason: str = "") -> str | None:
        with self._lock:
            state = self._states.setdefault(
                key, {"failures": 0, "opened_at": None, "half_open_probe": False, "reason": ""})
            state["half_open_probe"] = False
            state["reason"] = str(reason or "")
            if state.get("opened_at") is not None:
                # 半开试探失败：重新计时冷却，不累计试探次数。
                state["opened_at"] = self._clock()
                return "circuit_reopened"
            state["failures"] += 1
            if state["failures"] >= max(1, int(self.threshold)):
                state["opened_at"] = self._clock()
                return "circuit_opened"
            return None

    def snapshot(self) -> dict:
        """当前熔断状态只读快照（可观测）。"""
        with self._lock:
            return {
                "|".join(str(part) for part in key): dict(state)
                for key, state in self._states.items()
            }

    def clear(self) -> None:
        with self._lock:
            self._states.clear()

    def discard_task_keys(self, tags) -> int:
        """清理指定任务/组键对应的熔断状态（项目删除时使用）。"""
        wanted = {str(tag) for tag in (tags or []) if str(tag or "").strip()}
        if not wanted:
            return 0
        with self._lock:
            keys = [
                key
                for key in self._states
                if isinstance(key, tuple) and key and str(key[0]) in wanted
            ]
            for key in keys:
                self._states.pop(key, None)
            return len(keys)


#: 进程内共享的默认熔断器；Calls 可用 circuit_breaker 字段注入独立实例（测试隔离）。
_SHARED_CIRCUIT_BREAKER = ModelCircuitBreaker()


def parse_model_json(text):
    """模型输出 JSON 的有限修复解析（§8.6 护栏）。

    顺序：原样（``extract_json_object`` 已含成对围栏剥离与最大外层对象扫描）
    → 去 markdown 代码围栏（含未闭合围栏）→ 首个完整 JSON 数组（包装为
    ``{"result": [...]}``，对象扫描由 extract_json_object 负责）。全部失败抛
    ``ValueError``，由调用方转成结构化错误（ERR_EXEC_AI_RESPONSE /
    reason=invalid_model_json + content_head 诊断），绝不把非 JSON 当成功产物。
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("模型输出为空")
    candidates = [raw]
    if raw.startswith("```"):
        lines = raw.splitlines()
        inner = lines[1:]
        if inner and inner[-1].strip().startswith("```"):
            inner = inner[:-1]
        stripped = "\n".join(inner).strip()
        if stripped:
            candidates.append(stripped)
    for candidate in candidates:
        try:
            return extract_json_object(candidate)
        except Exception:
            continue
    # 补首个完整 JSON 数组（extract_json_object 只扫描对象；数组包装成对象返回）。
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(raw):
        if ch != "[":
            continue
        try:
            arr, _end = decoder.raw_decode(raw, idx)
        except ValueError:
            continue
        if isinstance(arr, list):
            return {"result": arr}
    raise ValueError(f"未在模型输出中解析到合法 JSON：{raw[:180]}")


@dataclass
class Calls:
    guard: BudgetGuard
    count: int = 0
    cost: float = 0.0
    opener: object | None = None
    last_error: dict | None = None
    last_used_fallback: bool = False
    last_model_used: str = ""
    last_requested_model: str = ""
    last_served_model: str = ""
    last_upstream_status: int | None = None
    non_billable_count: int = 0
    failed_attempts_by_reason: dict[str, int] = field(default_factory=dict)
    #: 长调用期间的心跳回调（L3 用它续租 claim，避免模型还没返回 claim 就过期）。
    heartbeat: object | None = None
    #: §8.6 任务级熔断：None 时使用进程内共享熔断器；测试注入独立 ModelCircuitBreaker。
    circuit_breaker: object | None = None
    #: 熔断替代选型的同工种 reviewer 来源（run_prepared 注入；可选）。
    roster: object | None = None
    #: 本次 Calls 生命周期内的熔断事件（结构化、可观测，随返回值/日志留痕）。
    circuit_events: list = field(default_factory=list)
    #: 本次调用因熔断实际切换到的替代模型名（空 = 未切换）。
    last_circuit_fallback: str = ""

    @property
    def billable_calls(self) -> int:
        """L3-10 公平计费口径：纯 429/连接失败/零内容超时/参数兼容重建不扣任务调用配额。"""
        return max(0, int(self.count) - int(self.non_billable_count))

    def _record_non_billable(self, reason: str) -> None:
        self.non_billable_count += 1
        key = str(reason or "unknown")
        self.failed_attempts_by_reason[key] = self.failed_attempts_by_reason.get(key, 0) + 1

    def _resolve_opener(self, url: str):
        if self.opener is not None:
            return self.opener
        if is_loopback_url(url):
            return build_opener(ProxyHandler({}), NoRedirect())
        return build_opener(NoRedirect())

    def call(
        self,
        spec: Model,
        instructions: str,
        context: dict,
        *,
        call_role: str = "",
        discipline: str = "",
        image_attachments: list[dict] | None = None,
    ) -> dict:
        spec.check_ready()
        requested_model = spec.model or spec.provider
        instructions = _dedupe_integ_acceptance_instructions(instructions, context)
        if isinstance(context, dict):
            # pack_task_context 写入 tech_profile_excerpt；兼容旧键 tech_profile。
            tp_raw = context.get("tech_profile") or context.get("tech_profile_excerpt")
            if isinstance(tp_raw, dict) and tp_raw.get("engine_plugin_id"):
                try:
                    from engine_plugins.registry import get_engine_plugin_registry
                    from se_contracts.schemas import TechProfile

                    plugin = get_engine_plugin_registry().resolve(str(tp_raw["engine_plugin_id"]))
                    addon = plugin.get_execution_prompt_addon(
                        str(context.get("kind") or "TASK"),
                        TechProfile.model_validate(tp_raw),
                    )
                    if addon and addon not in instructions:
                        instructions = f"{instructions}\n\n[引擎插件规范] {addon}"
                except Exception as exc:
                    # 不再静默吞错：记录到错误字段与日志，便于审计提示词规范注入失败。
                    self.last_engine_addon_error = f"{type(exc).__name__}: {exc}"
                    logger.warning("引擎插件提示词规范注入失败 [plugin=%s]: %s", tp_raw.get("engine_plugin_id"), exc)
        self.last_error = None
        self.last_used_fallback = False
        self.last_circuit_fallback = ""
        self.last_model_used = requested_model
        self.last_requested_model = requested_model
        self.last_served_model = ""
        self.last_upstream_status = None
        # ---- §8.6 任务级模型熔断：同一任务/角色连续失败达阈值后切同档替代 ----
        breaker = self.circuit_breaker if self.circuit_breaker is not None else _SHARED_CIRCUIT_BREAKER
        circuit_key = _circuit_key_for(spec, context)
        orig_spec = spec
        orig_circuit_key = circuit_key
        used_circuit_alternate = False
        if breaker is not None and circuit_key is not None:
            circuit_mode = breaker.before_call(circuit_key)
            if circuit_mode == "open":
                alternate = self._circuit_alternate(spec, breaker=breaker, context=context)
                if alternate is not None:
                    self._record_circuit_event(
                        "circuit_open_fallback", circuit_key, spec, alternate_model=alternate.model)
                    logger.warning(
                        "任务级熔断生效 [task=%s model=%s]：连续失败达阈值且冷却未结束，"
                        "本次调用切到同档替代模型 %s。",
                        circuit_key[0], spec.model, alternate.model,
                    )
                    spec = alternate
                    used_circuit_alternate = True
                    self.last_circuit_fallback = alternate.model
                    self.last_model_used = alternate.model or alternate.provider
                    self.last_requested_model = alternate.model or alternate.provider
                    # 替代模型的成功/失败记在它自己的熔断键上：替代成功不得关闭
                    # 原模型的熔断（否则冷却被提前结束，半开试探永远不会发生）。
                    circuit_key = _circuit_key_for(alternate, context)
                else:
                    self._record_circuit_event("circuit_open_no_alternate", circuit_key, spec)
                    logger.error(
                        "任务级熔断生效但无可用同档替代 [task=%s model=%s]，快速停机等待人工处置。",
                        circuit_key[0], spec.model,
                    )
                    raise OrchestratorError(
                        "ERR_EXEC_AI_PROVIDER",
                        f"模型 {spec.model} 连续失败已触发任务级熔断，且当前无可用异构替代模型，"
                        "已停止自动重试等待人工处置。",
                        {
                            "reason": "circuit_open_no_alternate",
                            "model": spec.model,
                            "retryable": False,
                            "circuit_open": True,
                        },
                    )
            elif circuit_mode == "half_open":
                self._record_circuit_event("circuit_half_open_probe", circuit_key, spec)
        try:
            result = self._call_with_configured_fallback(
                spec,
                instructions,
                context,
                image_attachments=image_attachments,
            )
        except OrchestratorError as exc:
            self._annotate_call_failure(
                exc,
                spec,
                requested_model=requested_model,
                call_role=call_role,
                discipline=discipline,
            )
            # 响应格式/截断类错误属于模型输出质量问题，由同任务重试与审校处理；
            # 不计入服务可用性熔断，避免把单个任务的内容错误污染共享熔断状态。
            if (
                breaker is not None
                and circuit_key is not None
                and _circuit_failure_counts(exc)
            ):
                reason = str((exc.details or {}).get("reason") or exc.code or "")
                event = breaker.record_failure(circuit_key, reason=reason)
                if event:
                    self._record_circuit_event(event, circuit_key, spec)
                    logger.warning(
                        "模型熔断事件 %s [task=%s model=%s reason=%s]",
                        event, circuit_key[0], spec.model, reason,
                    )
            if used_circuit_alternate and orig_circuit_key is not None:
                self._record_circuit_event(
                    "circuit_alternate_failed_fallback_original",
                    circuit_key or orig_circuit_key,
                    spec,
                    alternate_model=orig_spec.model,
                )
                logger.warning(
                    "熔断替代模型 %s 调用失败（%s）[task=%s]，本轮回退尝试原模型 %s 一次。",
                    spec.model, exc.message, orig_circuit_key[0], orig_spec.model,
                )
                self.last_circuit_fallback = ""
                self.last_model_used = orig_spec.model or orig_spec.provider
                self.last_requested_model = orig_spec.model or orig_spec.provider
                self.last_served_model = ""
                try:
                    result = self._call_with_configured_fallback(orig_spec, instructions, context)
                except OrchestratorError as orig_exc:
                    self._annotate_call_failure(
                        orig_exc,
                        orig_spec,
                        requested_model=requested_model,
                        call_role=call_role,
                        discipline=discipline,
                    )
                    if breaker is not None and _circuit_failure_counts(orig_exc):
                        orig_reason = str((orig_exc.details or {}).get("reason") or orig_exc.code or "")
                        orig_event = breaker.record_failure(orig_circuit_key, reason=orig_reason)
                        if orig_event:
                            self._record_circuit_event(orig_event, orig_circuit_key, orig_spec)
                            logger.warning(
                                "模型熔断事件 %s [task=%s model=%s reason=%s]",
                                orig_event, orig_circuit_key[0], orig_spec.model, orig_reason,
                            )
                    raise
                if breaker is not None:
                    orig_event = breaker.record_success(orig_circuit_key)
                    if orig_event:
                        self._record_circuit_event(orig_event, orig_circuit_key, orig_spec)
                        logger.warning(
                            "模型熔断事件 %s [task=%s model=%s]：回退试探成功，熔断关闭。",
                            orig_event, orig_circuit_key[0], orig_spec.model,
                        )
                return result
            raise
        if breaker is not None and circuit_key is not None:
            event = breaker.record_success(circuit_key)
            if event:
                self._record_circuit_event(event, circuit_key, spec)
                logger.warning(
                    "模型熔断事件 %s [task=%s model=%s]：半开试探成功，熔断关闭。",
                    event, circuit_key[0], spec.model,
                )
        return result

    def _annotate_call_failure(
        self,
        exc: OrchestratorError,
        spec: Model,
        *,
        requested_model: str,
        call_role: str,
        discipline: str,
    ) -> None:
        """Record actual failing model/role/provider on the exception and ``last_error``.

        生产/审校/分派共用 ``Calls``：失败事件必须能区分「哪个槽位、实际请求/失败模型、
        上游 provider」，否则审校失败会被误读成已切换后的生产者失败。
        """
        if not isinstance(exc, OrchestratorError):
            return
        if not isinstance(exc.details, dict):
            exc.details = {}
        details = exc.details
        actual_model = str(details.get("model") or getattr(spec, "model", "") or "").strip()
        provider = str(details.get("provider") or getattr(spec, "provider", "") or "").strip()
        role = str(call_role or "").strip()
        disc = str(discipline or "").strip()
        req_model = str(requested_model or "").strip()
        if role:
            details.setdefault("call_role", role)
        if disc:
            details.setdefault("discipline", disc)
        if actual_model:
            details.setdefault("model", actual_model)
        if req_model:
            details.setdefault("requested_model", req_model)
        if provider:
            details.setdefault("provider", provider)
        last = self.last_error if isinstance(self.last_error, dict) else None
        if last is None:
            return
        if role:
            last.setdefault("call_role", role)
        if disc:
            last.setdefault("discipline", disc)
        if actual_model:
            last["model"] = actual_model
        if req_model:
            last.setdefault("requested_model", req_model)
        if provider:
            last.setdefault("provider", provider)
        last_details = last.get("details")
        if isinstance(last_details, dict):
            if role:
                last_details.setdefault("call_role", role)
            if disc:
                last_details.setdefault("discipline", disc)
            if actual_model:
                last_details.setdefault("model", actual_model)
            if req_model:
                last_details.setdefault("requested_model", req_model)
            if provider:
                last_details.setdefault("provider", provider)

    def _record_circuit_event(self, event: str, key: tuple, spec: Model, *, alternate_model: str = "") -> None:
        self.circuit_events.append({
            "event": str(event),
            "task": key[0],
            "provider": key[1],
            "model": key[2],
            "requested_model": spec.model,
            "alternate_model": alternate_model,
            "at": time.time(),
        })

    def _circuit_alternate(self, spec: Model, *, breaker=None, context: dict | None = None) -> "Model | None":
        """同档替代选型：fallback_model → roster 同工种 reviewer → 预置同档映射。

        替代不得是熔断禁令模型（CIRCUIT_BANNED_MODELS），也不得是当前模型；
        reviewer 候选只接受同 provider（替代沿用 spec 的网关与密钥环境变量）；
        传入 ``breaker`` 与 ``context`` 时，若候选自身熔断状态为 ``open`` 则跳过。
        """
        current = normalize_model_identity(spec.model)
        if not current:
            return None

        def _is_candidate_open(alt: Model) -> bool:
            if breaker is None or context is None:
                return False
            alt_key = _circuit_key_for(alt, context)
            if alt_key is None:
                return False
            return breaker.before_call(alt_key) == "open"

        prefixed = str(spec.model or "").strip().lower().startswith("auto/")
        candidates: list[str] = []
        fallback_name = (spec.fallback_model or "").strip()
        if fallback_name:
            candidates.append(fallback_name)
        roster = self.roster
        if roster is not None:
            discipline = None
            for agent in getattr(roster, "producers", None) or []:
                if agent is spec or (
                    getattr(agent, "provider", None) == spec.provider
                    and normalize_model_identity(getattr(agent, "model", "")) == current
                ):
                    discipline = getattr(agent, "discipline", None)
                    break
            if discipline:
                try:
                    reviewer = roster.reviewer_for(discipline)
                except Exception:
                    reviewer = None
                if reviewer is not None and getattr(reviewer, "provider", None) == spec.provider:
                    candidates.append(str(getattr(reviewer, "model", "") or "").strip())
        if spec.provider == "magpie":
            peer = CIRCUIT_PEER_MODELS.get(current)
            if peer:
                candidates.append(peer)
        for name in candidates:
            normalized = normalize_model_identity(name)
            if not normalized or normalized == current or is_banned_model(name) or normalized in CIRCUIT_BANNED_MODELS:
                continue
            if spec.adapter == "cli" and not is_cli_model_compatible(spec.provider, name):
                continue
            model_name = str(name).strip()
            if prefixed and not model_name.lower().startswith("auto/"):
                model_name = f"auto/{model_name}"
            try:
                candidate_spec = spec.model_copy(update={"model": model_name})
            except Exception:
                continue
            if _is_candidate_open(candidate_spec):
                logger.warning(
                    "跳过已熔断的替代模型 [task=%s model=%s alternate=%s]。",
                    (context or {}).get("task_id") or (context or {}).get("group_id") or "role",
                    spec.model,
                    candidate_spec.model,
                )
                continue
            return candidate_spec
        if spec.adapter == "cli" and roster is not None:
            # CLI 连续熔断且无同 provider 替代时，从同 Roster 内健康的 live API 槽位接管，
            # 仍严守禁令与「执行 vs 验收」不碰撞。
            avoid: set[tuple[str, str]] = set()
            is_producer = False
            role_discipline = None
            for agent in getattr(roster, "producers", None) or []:
                if agent is spec or (
                    getattr(agent, "provider", None) == spec.provider
                    and normalize_model_identity(getattr(agent, "model", "")) == current
                ):
                    is_producer = True
                    role_discipline = getattr(agent, "discipline", None)
                    break
            if is_producer and role_discipline:
                try:
                    rev = roster.reviewer_for(role_discipline)
                    if rev is not None:
                        avoid.add((str(rev.provider), normalize_model_identity(rev.model)))
                except Exception:
                    pass
                pool_peers = list(getattr(roster, "producers", None) or [])
            else:
                reviewers_map = getattr(roster, "reviewers", None) or {}
                for disc, rev in reviewers_map.items():
                    if rev is spec or (
                        getattr(rev, "provider", None) == spec.provider
                        and normalize_model_identity(getattr(rev, "model", "")) == current
                    ):
                        role_discipline = disc
                        break
                if role_discipline:
                    for agent in getattr(roster, "producers", None) or []:
                        if getattr(agent, "discipline", None) == role_discipline:
                            avoid.add((str(agent.provider), normalize_model_identity(agent.model)))
                pool_peers = list(reviewers_map.values())
                total_qa = getattr(roster, "total_qa", None)
                if total_qa is not None:
                    pool_peers.append(total_qa)
            for peer in pool_peers:
                if getattr(peer, "adapter", None) != "api":
                    continue
                peer_norm = normalize_model_identity(getattr(peer, "model", ""))
                if not peer_norm or is_banned_model(peer.model) or peer_norm in CIRCUIT_BANNED_MODELS:
                    continue
                if (str(peer.provider), peer_norm) in avoid:
                    continue
                try:
                    candidate_spec = spec.model_copy(
                        update={
                            "adapter": peer.adapter,
                            "provider": peer.provider,
                            "model": peer.model,
                            "api_base": peer.api_base,
                            "api_key_env": peer.api_key_env,
                            "api_key": peer.api_key,
                            "fallback_model": peer.fallback_model,
                            "timeout_sec": peer.timeout_sec,
                            "max_attempts": peer.max_attempts,
                            "reasoning_effort": peer.reasoning_effort,
                            "max_tokens": peer.max_tokens,
                            "stream": peer.stream,
                            "stream_idle_timeout": peer.stream_idle_timeout,
                            "reasoning_guard_sec": peer.reasoning_guard_sec,
                            "reasoning_stall_sec": peer.reasoning_stall_sec,
                        }
                    )
                except Exception:
                    continue
                if _is_candidate_open(candidate_spec):
                    logger.warning(
                        "跳过已熔断的跨槽位替代模型 [task=%s model=%s alternate=%s]。",
                        (context or {}).get("task_id") or (context or {}).get("group_id") or "role",
                        spec.model,
                        candidate_spec.model,
                    )
                    continue
                return candidate_spec
        return None

    def _call_with_configured_fallback(
        self,
        spec: Model,
        instructions: str,
        context: dict,
        *,
        image_attachments: list[dict] | None = None,
    ) -> dict:
        fallback = None
        fallback_name = (spec.fallback_model or "").strip()
        if fallback_name and fallback_name != spec.model:
            if is_banned_model(fallback_name):
                logger.warning("跳过禁用备用模型 [primary=%s fallback=%s]。", spec.model, fallback_name)
            elif spec.adapter == "cli" and not is_cli_model_compatible(spec.provider, fallback_name):
                logger.warning(
                    "跳过跨协议不兼容备用模型 [provider=%s primary=%s fallback=%s]。",
                    spec.provider,
                    spec.model,
                    fallback_name,
                )
            else:
                try:
                    fallback = spec.model_copy(update={"model": fallback_name})
                except Exception:
                    fallback = None
        try:
            return self._call_primary(
                spec,
                instructions,
                context,
                attempts=spec.max_attempts,
                image_attachments=image_attachments,
            )
        except OrchestratorError as primary_exc:
            actual_attempts = self._actual_attempts(primary_exc, spec.max_attempts)
            if fallback is None:
                self.last_error = self._error_entry(
                    primary_exc, spec, attempts=actual_attempts, fallback_attempted=False
                )
                logger.warning(
                    "模型调用失败 [model=%s attempts=%s timeout=%ss]: %s",
                    spec.model,
                    actual_attempts,
                    spec.timeout_sec,
                    primary_exc.message,
                )
                raise
            logger.warning(
                "模型 %s 调用失败（%s），降级同角色备用模型 %s 重试。",
                spec.model,
                primary_exc.message,
                fallback_name,
            )
            self.last_used_fallback = True
            self.last_model_used = fallback_name
            self.last_requested_model = fallback_name
            self.last_served_model = ""
            try:
                return self._call_primary(
                    fallback,
                    instructions,
                    context,
                    attempts=1,
                    image_attachments=image_attachments,
                )
            except OrchestratorError as fallback_exc:
                self.last_used_fallback = False
                details = dict(fallback_exc.details or {})
                details.update(
                    primary_error=primary_exc.to_dict(),
                    fallback_model=fallback_name,
                    fallback_attempted=True,
                    model=fallback_name,
                )
                merged = OrchestratorError(
                    fallback_exc.code,
                    f"{primary_exc.message}；备用模型 {fallback_name} 也失败：{fallback_exc.message}",
                    details,
                )
                self.last_error = self._error_entry(
                    merged,
                    fallback,
                    attempts=self._actual_attempts(merged, 1),
                    fallback_attempted=True,
                )
                logger.error(
                    "模型 %s 与备用模型 %s 均调用失败: %s",
                    spec.model,
                    fallback_name,
                    merged.message,
                )
                raise merged from None

    def _call_primary(
        self,
        spec: Model,
        instructions: str,
        context: dict,
        *,
        attempts: int,
        image_attachments: list[dict] | None = None,
    ) -> dict:
        if spec.adapter == "cli":
            return self._call_cli(spec, instructions, context, attempts=attempts)
        if spec.adapter != "api":
            raise ValueError("Mock roles use the execution workflow's deterministic results")
        return self._call_api(
            spec,
            instructions,
            context,
            attempts=attempts,
            image_attachments=image_attachments,
        )

    def _error_entry(self, exc: BaseException, spec: Model, *, attempts: int, fallback_attempted: bool) -> dict:
        message = exc.message if isinstance(exc, OrchestratorError) else str(exc)
        details = exc.details if isinstance(exc, OrchestratorError) else {}
        actual = self._actual_attempts(exc, attempts)
        return {
            "error_code": exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__,
            "message": self.guard.redact_text(message)[:500],
            "details": self.guard.redact_obj(details) if isinstance(exc, OrchestratorError) else {},
            "model": spec.model,
            "attempts": actual,
            "timeout_seconds": getattr(spec, "timeout_sec", CALL_TIMEOUT),
            "fallback_attempted": fallback_attempted,
        }

    @staticmethod
    def _actual_attempts(exc: BaseException, default: int) -> int:
        """Prefer the exception's recorded real attempt count over spec.max_attempts."""
        if isinstance(exc, OrchestratorError):
            details = exc.details if isinstance(exc.details, dict) else {}
            try:
                value = int(details.get("attempts") or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
        try:
            fallback_value = int(default)
        except (TypeError, ValueError):
            fallback_value = 1
        return max(1, fallback_value)

    def _build_api_request(
        self,
        client: HttpLlmClient,
        secret: str,
        instructions: str,
        prompt_user: str,
        *,
        include_response_format: bool,
        include_temperature: bool,
        max_tokens: int | None,
        image_attachments: list[dict] | None = None,
    ):
        """Build pure-text or multimodal HTTP request (100% backwards-compatible without images)."""
        image_blocks: list[dict] = []
        for item in image_attachments or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "image_url":
                img_obj = item.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else img_obj
                if isinstance(url, str) and url.strip():
                    image_blocks.append({"type": "image_url", "image_url": {"url": url.strip()}})
                continue
            url = str(item.get("data_url") or item.get("url") or "").strip()
            if not url and item.get("base64"):
                mime = str(item.get("mime_type") or "image/png").strip() or "image/png"
                url = f"data:{mime};base64,{str(item['base64']).strip()}"
            if url:
                image_blocks.append({"type": "image_url", "image_url": {"url": url}})
        if not image_blocks:
            return client.build_request(
                secret,
                instructions,
                prompt_user,
                include_response_format=include_response_format,
                include_temperature=include_temperature,
                max_tokens=max_tokens,
            )
        api_base = client.raw_api_base or (client.api_base if client.provider == "magpie" else "")
        return build_messages_http_request(
            provider=client.provider,
            model=client.model,
            api_key=secret,
            messages=[
                {"role": "system", "content": instructions},
                {"role": "user", "content": [{"type": "text", "text": prompt_user}, *image_blocks]},
            ],
            api_base=api_base,
            include_response_format=include_response_format,
            include_temperature=include_temperature,
            max_tokens=max_tokens,
        )

    def _api_once(
        self,
        client,
        spec: Model,
        secret: str,
        instructions: str,
        prompt_user: str,
        *,
        timeout: float,
        effort: str,
        max_tokens: int,
        include_temp: bool,
        include_rf: bool,
        stream: bool,
        thinking_disable_param: dict | None = None,
        image_attachments: list[dict] | None = None,
    ) -> dict | None:
        """单次整包（非流式）请求，仅用于流式响应 JSON 损坏时的回退。失败返回 None。"""
        native_provider = spec.provider in ("google", "anthropic")
        try:
            request, protocol = self._build_api_request(
                client,
                secret,
                instructions,
                prompt_user,
                include_response_format=include_rf,
                include_temperature=include_temp,
                max_tokens=(max_tokens if max_tokens > 0 and native_provider else None),
                image_attachments=image_attachments,
            )
            if protocol == "openai_compat" and (
                effort or max_tokens > 0 or stream or thinking_disable_param
            ):
                payload = json.loads(request.data)
                if effort:
                    payload["reasoning_effort"] = effort
                if thinking_disable_param:
                    payload.update(thinking_disable_param)
                if max_tokens > 0:
                    payload["max_tokens"] = max_tokens
                if stream:
                    payload["stream"] = True
                    probe_provider = normalize_http_provider(spec.provider)
                    probe_base = (
                        spec.api_base
                        or default_api_base_for_provider(probe_provider)
                        or ""
                    ).strip().rstrip("/")
                    if stream_options_supported(probe_provider, probe_base, spec.model):
                        payload["stream_options"] = {"include_usage": True}
                request.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            guard = (
                gateway_slot(lambda: get_local_gateway_semaphore(request.full_url), timeout)
                if is_loopback_url(request.full_url)
                else nullcontext()
            )
            with guard:
                with self._resolve_opener(request.full_url).open(request, timeout=timeout) as response:
                    body = read_body(response, timeout, MAX_RESPONSE_BYTES)
            if len(body) > MAX_RESPONSE_BYTES:
                return None
            raw = json.loads(body)
            return raw if isinstance(raw, dict) else None
        except Exception:  # pragma: no cover - 回退路径失败时保留原始诊断
            return None

    def _call_api(
        self,
        spec: Model,
        instructions: str,
        context: dict,
        *,
        attempts: int,
        image_attachments: list[dict] | None = None,
    ) -> dict:
        _check_openai_model_endpoint_match(spec)
        secret = spec.access_key()
        provider = normalize_http_provider(spec.provider)
        base = spec.api_base or (
            default_api_base_for_provider(provider)
            if provider in ("magpie", "openai", "deepseek", "ollama", "lmstudio")
            else None
        )
        client = HttpLlmClient(provider=provider, model=spec.model, api_base=base)
        stream_options_base = (
            spec.api_base
            or base
            or default_api_base_for_provider(provider)
            or ""
        ).strip().rstrip("/")
        caps = get_endpoint_param_caps(provider, stream_options_base, spec.model)
        include_temp = not bool(caps.get("no_temperature"))
        include_rf = not bool(caps.get("no_response_format"))
        include_thinking = True
        use_max_completion_tokens = bool(caps.get("use_max_completion_tokens"))
        native_provider = spec.provider in ("google", "anthropic")
        # 请求侧收敛推理长度与输出预算：所有 openai_compat 发送合理 max_tokens / stream，
        # 仅 magpie 默认发送 reasoning_effort（其他 provider 仅在显式指定时发送；400 无损自适应）。
        explicit_effort = (spec.reasoning_effort or "").strip().lower()
        effort = explicit_effort
        if not effort and not native_provider:
            effort = _default_reasoning_effort_for_spec(spec)
        prompt_user = json.dumps(context, ensure_ascii=False)
        max_tokens = int(spec.max_tokens or 0)
        if max_tokens <= 0:
            max_tokens = _effective_max_tokens_for_spec(
                spec,
                context,
                instructions=instructions,
                prompt_user=prompt_user,
            )
        include_effort = bool(effort) and (bool(explicit_effort) or not bool(caps.get("no_reasoning_effort")))
        include_max_tokens = max_tokens > 0 and not bool(caps.get("no_max_tokens"))
        if include_max_tokens and caps.get("max_tokens_cap") is not None:
            try:
                cached_cap = int(caps["max_tokens_cap"])
            except (TypeError, ValueError):
                cached_cap = 0
            if cached_cap > 0 and cached_cap < max_tokens:
                max_tokens = cached_cap
        if spec.stream is None:
            use_stream = bool(
                not native_provider
                and spec.provider in ("magpie", "deepseek", "openai", "compatible", "ollama", "lmstudio")
                and default_stream_enabled()
                and not bool(caps.get("no_stream"))
            )
        else:
            use_stream = bool(spec.stream)
        idle_timeout = float(spec.stream_idle_timeout or 0) or float(default_stream_idle_timeout())
        guard_seconds = effective_reasoning_guard_seconds(
            clamp_http_timeout(
                spec.timeout_sec, default=CALL_TIMEOUT, minimum=1.0, maximum=MAX_CALL_TIMEOUT
            ),
            float(spec.reasoning_guard_sec or 0),
        )
        guard_chars = effective_reasoning_guard_chars(max_tokens)
        stall_seconds = float(spec.reasoning_stall_sec or 0) or float(default_reasoning_stall_seconds())
        raw_bytes = b""
        raw = None
        protocol = "openai_compat"
        timeout = clamp_http_timeout(
            spec.timeout_sec, default=CALL_TIMEOUT, minimum=1.0, maximum=MAX_CALL_TIMEOUT
        )
        total_attempts = max(1, min(int(attempts), MAX_CALL_ATTEMPTS))
        attempt = 0
        rebuilds = 0
        stream_fallback_done = False
        #: ``reasoning_only`` / ``reasoning_runaway`` / 纯 reasoning 超时最多额外重试一次，
        #: 避免把 3 次重试全烧在忽略 reasoning_effort=none 的同一模型上。
        reasoning_only_retried = False
        reasoning_runaway_retried = False
        reasoning_timeout_retried = False
        truncated_retried = False
        used_stream = False
        cached_max_tokens_cap: int | None = None
        #: 已验证端点（DeepSeek 官方）的思考关闭参数：槽位未显式配置 reasoning_effort 时
        #: 首轮即注入（修复首轮仅推理触发 reasoning_runaway）；显式槽位配置由配置接管；
        #: 400 拒绝时剥离并缓存负能力；重试轮仍可在缺失时补注以打破推理失控。
        thinking_disable_param: dict | None = None
        thinking_param_rejected = False
        attempt_thinking_applied = False
        if not explicit_effort:
            thinking_disable_param = _verified_thinking_disable_param(
                provider, stream_options_base or base or "", spec.model, caps
            )

        def _apply_reasoning_retry_mitigation(reason: str) -> None:
            """Break identical reasoning-only/runaway retries (prompt + safe effort/budget)."""
            nonlocal prompt_user, effort, include_effort, max_tokens, guard_chars
            nonlocal thinking_disable_param
            if REASONING_RETRY_HINT_MARKER not in prompt_user:
                prompt_user = prompt_user + REASONING_RETRY_HINT
            lowered = _lowered_reasoning_effort(
                provider, spec.model, effort, include_effort, caps
            )
            if lowered:
                effort = lowered
                include_effort = True
            if (
                thinking_disable_param is None
                and not thinking_param_rejected
                and not bool(caps.get("no_thinking_param"))
                and not bool(caps.get("no_thinking"))
            ):
                verified_thinking = _verified_thinking_disable_param(
                    provider, stream_options_base or base or "", spec.model, caps
                )
                if verified_thinking:
                    thinking_disable_param = verified_thinking
            if include_max_tokens:
                target = _safe_complex_output_max_tokens(spec)
                if cached_max_tokens_cap is not None:
                    target = min(target, cached_max_tokens_cap)
                if target > max_tokens:
                    max_tokens = target
            guard_chars = effective_reasoning_guard_chars(max_tokens)
            logger.warning(
                "执行 AI 推理重试采取精简约束 [model=%s reason=%s effort=%s max_tokens=%s chars_guard=%s thinking_disable=%s]。",
                spec.model,
                reason,
                effort or "-",
                max_tokens,
                guard_chars,
                bool(thinking_disable_param),
            )

        if caps.get("max_tokens_cap") is not None:
            try:
                _parsed_cap = int(caps["max_tokens_cap"])
                if _parsed_cap > 0:
                    cached_max_tokens_cap = _parsed_cap
            except (TypeError, ValueError):
                cached_max_tokens_cap = None
        while attempt < total_attempts:
            attempt += 1
            raw_bytes = b""
            raw = None
            request, protocol = self._build_api_request(
                client,
                secret,
                instructions,
                prompt_user,
                include_response_format=include_rf,
                include_temperature=include_temp,
                max_tokens=(max_tokens if include_max_tokens and native_provider else None),
                image_attachments=image_attachments,
            )
            target = urlsplit(request.full_url)
            aliyun_qwen = (
                spec.model == "qwen3.8-flash"
                and (target.hostname or "").endswith(".maas.aliyuncs.com")
                and target.path == "/compatible-mode/v1/chat/completions"
            )
            if protocol == "openai_compat":
                if (
                    include_effort
                    or include_max_tokens
                    or use_stream
                    or thinking_disable_param is not None
                    or (aliyun_qwen and include_thinking)
                ):
                    payload = json.loads(request.data)
                    if include_effort:
                        payload["reasoning_effort"] = effort
                    if thinking_disable_param:
                        payload.update(thinking_disable_param)
                    if include_max_tokens:
                        if use_max_completion_tokens:
                            payload["max_completion_tokens"] = max_tokens
                        else:
                            payload["max_tokens"] = max_tokens
                    if use_stream:
                        payload["stream"] = True
                        if stream_options_supported(provider, stream_options_base, spec.model):
                            payload["stream_options"] = {"include_usage": True}
                    if aliyun_qwen and include_thinking:
                        payload["enable_thinking"] = False
                    request.data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            attempt_thinking_applied = bool(
                protocol == "openai_compat" and thinking_disable_param is not None
            )
            self.count += 1
            deadline = _monotonic() + timeout
            used_stream = bool(use_stream and protocol == "openai_compat")
            hb_handle = None
            try:
                if not used_stream and self.heartbeat is not None:
                    hb_handle = _start_nonstream_heartbeat(self.heartbeat)
                guard = (
                    gateway_slot(lambda: get_local_gateway_semaphore(request.full_url), timeout)
                    if is_loopback_url(request.full_url)
                    else nullcontext()
                )
                with guard:
                    with self._resolve_opener(request.full_url).open(request, timeout=timeout) as response:
                        if used_stream:
                            outcome = _read_stream_response(
                                response,
                                deadline=deadline,
                                idle_timeout=idle_timeout,
                                reasoning_guard_seconds=guard_seconds,
                                reasoning_guard_chars=guard_chars,
                                reasoning_stall_seconds=stall_seconds,
                                on_heartbeat=self.heartbeat,
                            )
                            if outcome.error_message:
                                safe_err = self.guard.redact_text(outcome.error_message)[:500]
                                raise OrchestratorError(
                                    "ERR_EXEC_AI_PROVIDER",
                                    f"模型 {spec.model} 的流式响应返回错误：{safe_err[:200]}",
                                    {
                                        "reason": "upstream_stream_error",
                                        "upstream_message": safe_err,
                                        "attempts": attempt,
                                        "timeout_seconds": timeout,
                                        "model": spec.model,
                                        "billable_calls": self.billable_calls,
                                        "non_billable_calls": self.non_billable_count,
                                        "failed_attempts_by_reason": dict(self.failed_attempts_by_reason),
                                        **_stream_trace_details(outcome),
                                    },
                                ) from None
                            if outcome.reasoning_runaway:
                                detail = {
                                    "reason": "reasoning_runaway",
                                    "timeout_seconds": timeout,
                                    "attempts": attempt,
                                    "model": spec.model,
                                    "received_chars": outcome.reasoning_chars,
                                    "content_chars": 0,
                                    "reasoning_chars": outcome.reasoning_chars,
                                    "reasoning_only_seconds": outcome.reasoning_only_seconds,
                                    "reasoning_guard_seconds": guard_seconds,
                                    "reasoning_guard_chars": guard_chars,
                                    "reasoning_stall_seconds": stall_seconds,
                                    "reasoning_stalled": outcome.reasoning_stalled,
                                    "reasoning_loop_detected": outcome.reasoning_loop_detected,
                                    "reasoning_effort": effort or None,
                                    "thinking_disable_applied": bool(attempt_thinking_applied),
                                    "max_tokens": max_tokens or None,
                                    **_stream_trace_details(outcome),
                                }
                                if attempt < total_attempts and not reasoning_runaway_retried:
                                    reasoning_runaway_retried = True
                                    _apply_reasoning_retry_mitigation(
                                        "reasoning_loop_detected"
                                        if outcome.reasoning_loop_detected
                                        else "reasoning_runaway"
                                    )
                                    if outcome.reasoning_stalled:
                                        logger.warning(
                                            "执行 AI 推理停滞中止 [model=%s attempt=%s/%s]: %ss 内没有任何 chunk"
                                            "（已收 reasoning %s 字符、content=0），判定卡死并重试一次。",
                                            spec.model,
                                            attempt,
                                            total_attempts,
                                            f"{stall_seconds:g}",
                                            outcome.reasoning_chars,
                                        )
                                    else:
                                        logger.warning(
                                            "执行 AI 推理失控中止 [model=%s attempt=%s/%s]: %.1fs 内只有 reasoning"
                                            "（%s 字符）无 content，超过阈值（%.0fs / %s 字符），重试一次。",
                                            spec.model,
                                            attempt,
                                            total_attempts,
                                            outcome.reasoning_only_seconds or 0.0,
                                            outcome.reasoning_chars,
                                            guard_seconds,
                                            guard_chars,
                                        )
                                    continue
                                raise OrchestratorError(
                                    "ERR_EXEC_AI_PROVIDER",
                                    f"模型 {spec.model} 只输出推理、未在 "
                                    f"{outcome.reasoning_only_seconds or guard_seconds:g} 秒内产出内容。",
                                    detail,
                                ) from None
                            if outcome.timed_out:
                                if outcome.content_chars == 0 and outcome.reasoning_chars == 0:
                                    self._record_non_billable("timeout")
                                is_pure_reasoning_timeout = (
                                    outcome.content_chars == 0 and outcome.reasoning_chars > 0
                                )
                                can_retry_timeout = attempt < total_attempts and (
                                    not is_pure_reasoning_timeout or not reasoning_timeout_retried
                                )
                                if can_retry_timeout:
                                    if is_pure_reasoning_timeout:
                                        reasoning_timeout_retried = True
                                    logger.warning(
                                        "执行 AI 流式请求第 %s/%s 次超时 [model=%s]: 已收 content=%s reasoning=%s 字符，将重试。",
                                        attempt,
                                        total_attempts,
                                        spec.model,
                                        outcome.content_chars,
                                        outcome.reasoning_chars,
                                    )
                                    continue
                                raise OrchestratorError(
                                    "ERR_EXEC_AI_PROVIDER",
                                    f"模型 {spec.model} 在 {timeout:g} 秒内未响应。",
                                    {
                                        "reason": "timeout",
                                        "timeout_seconds": timeout,
                                        "attempts": attempt,
                                        "model": spec.model,
                                        "received_chars": outcome.content_chars + outcome.reasoning_chars,
                                        "content_chars": outcome.content_chars,
                                        "reasoning_chars": outcome.reasoning_chars,
                                        "first_chunk_seconds": outcome.first_chunk_seconds,
                                        "stream_idle_timeout": idle_timeout,
                                        **_stream_trace_details(outcome),
                                    },
                                ) from None
                            if outcome.too_large:
                                limit_reason = outcome.limit_reason or "body_too_large"
                                if (
                                    outcome.reasoning_chars > 0
                                    and outcome.content_chars == 0
                                    and attempt < total_attempts
                                    and not reasoning_runaway_retried
                                ):
                                    reasoning_runaway_retried = True
                                    _apply_reasoning_retry_mitigation(
                                        "body_too_large"
                                        if limit_reason == "body_too_large"
                                        else limit_reason
                                    )
                                    logger.warning(
                                        "执行 AI 流式响应超限中止 [model=%s attempt=%s/%s]: limit=%s "
                                        "wire=%sB effective=%sB events=%s reasoning=%s 字符 content=0，"
                                        "按推理精简/关闭思考重试一次。",
                                        spec.model,
                                        attempt,
                                        total_attempts,
                                        limit_reason,
                                        outcome.wire_bytes,
                                        outcome.effective_bytes,
                                        outcome.events,
                                        outcome.reasoning_chars,
                                    )
                                    continue
                                reason = (
                                    "wire_limit_exceeded"
                                    if limit_reason == "wire_limit_exceeded"
                                    else "body_too_large"
                                )
                                raise OrchestratorError(
                                    "ERR_EXEC_AI_PROVIDER",
                                    f"模型 {spec.model} 的响应超过读取上限。",
                                    {
                                        "reason": reason,
                                        "limit_reason": limit_reason,
                                        "max_bytes": MAX_RESPONSE_BYTES,
                                        "wire_max_bytes": stream_wire_max_bytes(),
                                        "effective_max_bytes": stream_effective_max_bytes(),
                                        "attempts": attempt,
                                        "timeout_seconds": timeout,
                                        "model": spec.model,
                                        "content_chars": outcome.content_chars,
                                        "reasoning_chars": outcome.reasoning_chars,
                                        **_stream_trace_details(outcome),
                                    },
                                ) from None
                            if outcome.chunks > 0 and outcome.content_chars == 0 and outcome.reasoning_chars > 0:
                                # 流正常结束却只有 reasoning：先看 finish_reason 再决定，
                                # 不把「被 max_tokens 截断」误报成推理失控。
                                # 流未显式给 finish_reason 时按 ``stop``（正常结束）处理。
                                finish = (outcome.finish_reason or "stop").strip().lower()
                                base_detail = {
                                    "timeout_seconds": timeout,
                                    "attempts": attempt,
                                    "model": spec.model,
                                    "received_chars": outcome.reasoning_chars,
                                    "content_chars": 0,
                                    "reasoning_chars": outcome.reasoning_chars,
                                    "reasoning_guard_seconds": guard_seconds,
                                    "reasoning_guard_chars": guard_chars,
                                    "reasoning_stall_seconds": stall_seconds,
                                    "reasoning_only_seconds": outcome.reasoning_only_seconds,
                                    **_stream_trace_details(outcome),
                                    "finish_reason": finish or None,
                                    "reasoning_effort": effort or None,
                                    "thinking_disable_applied": bool(attempt_thinking_applied),
                                    "max_tokens": max_tokens or None,
                                }
                                if finish == "length":
                                    # 输出被 max_tokens 截断：同参数原地重试会重复撞上限，
                                    # 与非流式路径一致立即按 output_truncated 抛出以便上层换模型/缩包。
                                    detail = {**base_detail, "reason": "output_truncated"}
                                    logger.warning(
                                        "执行 AI 输出被长度截断 [model=%s attempt=%s/%s]: finish_reason=length、"
                                        "content=0、reasoning=%s 字符，立即结束以便降级换模型。",
                                        spec.model,
                                        attempt,
                                        total_attempts,
                                        outcome.reasoning_chars,
                                    )
                                    raise OrchestratorError(
                                        "ERR_EXEC_AI_RESPONSE",
                                        f"模型 {spec.model} 的输出达到长度上限，结果不完整。",
                                        detail,
                                    ) from None
                                detail = {**base_detail, "reason": "reasoning_only"}
                                if attempt < total_attempts and not reasoning_only_retried:
                                    # reasoning_only 只额外重试一次，避免无意义地烧满 attempts。
                                    reasoning_only_retried = True
                                    _apply_reasoning_retry_mitigation("reasoning_only")
                                    logger.warning(
                                        "执行 AI 只有推理无内容 [model=%s attempt=%s/%s]: 流已结束仍只有 "
                                        "reasoning（%s 字符）、finish_reason=%s，重试一次。",
                                        spec.model,
                                        attempt,
                                        total_attempts,
                                        outcome.reasoning_chars,
                                        finish or "stop",
                                    )
                                    continue
                                raise OrchestratorError(
                                    "ERR_EXEC_AI_PROVIDER",
                                    f"模型 {spec.model} 只输出推理、未返回任何内容。",
                                    detail,
                                ) from None
                            raw = outcome.raw
                            if raw is None:
                                raise OrchestratorError(
                                    "ERR_EXEC_AI_RESPONSE",
                                    f"模型 {spec.model} 的网关响应 JSON 结构无效。",
                                    {
                                        "reason": "invalid_gateway_json",
                                        "attempts": attempt,
                                        "timeout_seconds": timeout,
                                        "model": spec.model,
                                        "content_chars": outcome.content_chars,
                                        "reasoning_chars": outcome.reasoning_chars,
                                        "chunks": outcome.chunks,
                                        **_stream_trace_details(outcome),
                                    },
                                ) from None
                        else:
                            raw_bytes = read_body(response, timeout, MAX_RESPONSE_BYTES)
                            # 非流式响应同样不把「只有 reasoning」直接判死：先看 finish_reason，
                            # 只有 reasoning 时允许补一次重试（截断交给后面的 output_truncated）。
                            if not reasoning_only_retried and attempt < total_attempts:
                                try:
                                    probe = json.loads(raw_bytes)
                                except (ValueError, TypeError, AttributeError, OverflowError):
                                    probe = None
                                if isinstance(probe, dict):
                                    probe_diag = _message_diagnostics(probe, protocol)
                                    if (
                                        probe_diag.get("content_chars") == 0
                                        and probe_diag.get("reasoning_chars")
                                        # 被 max_tokens 截断交给 output_truncated，不当作 reasoning_only。
                                        and str(probe_diag.get("finish_reason") or "").lower() != "length"
                                    ):
                                        reasoning_only_retried = True
                                        _apply_reasoning_retry_mitigation("reasoning_only")
                                        logger.warning(
                                            "执行 AI 只有推理无内容 [model=%s attempt=%s/%s]: 整包响应 content 为空、"
                                            "reasoning=%s 字符、finish_reason=%s，重试一次。",
                                            spec.model,
                                            attempt,
                                            total_attempts,
                                            probe_diag.get("reasoning_chars"),
                                            probe_diag.get("finish_reason") or "stop",
                                        )
                                        continue
                # 检查带正文的 length/max_tokens 截断：首次在循环内按需阶梯升预算至 32768
                # 并追加紧凑恢复指令重试 1 次；纯 reasoning（content=0）与二次仍截断立即外抛走切模。
                trunc_probe = raw
                if trunc_probe is None and raw_bytes and len(raw_bytes) <= MAX_RESPONSE_BYTES:
                    try:
                        _parsed_probe = json.loads(raw_bytes)
                        if isinstance(_parsed_probe, dict):
                            trunc_probe = _parsed_probe
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        trunc_probe = None
                if isinstance(trunc_probe, dict) and is_truncated_finish_reason(
                    extract_llm_finish_reason(trunc_probe, protocol)
                ):
                    trunc_diag = _message_diagnostics(trunc_probe, protocol)
                    if (
                        not truncated_retried
                        and attempt < total_attempts
                        and int(trunc_diag.get("content_chars") or 0) > 0
                    ):
                        truncated_retried = True
                        target_tokens = min(32768, cached_max_tokens_cap or 32768)
                        if include_max_tokens and max_tokens < target_tokens:
                            max_tokens = target_tokens
                        elif not include_max_tokens and not bool(caps.get("no_max_tokens")):
                            max_tokens = target_tokens
                            include_max_tokens = True
                        compact_recovery_hint = (
                            "\n\n【输出截断紧凑恢复指令】你上一次输出在 "
                            f"{trunc_diag.get('content_chars')} 字符处因 finish_reason="
                            f"{trunc_diag.get('finish_reason') or 'length'} 被截断导致 JSON 未闭合。"
                            "请立即精简输出并确保完整闭合 JSON："
                            "1) 精简代码注释与空白，禁止输出冗长说明文字或重复测试样板；"
                            "2) *_system.json 使用通用 when_state 条件算子与增量表达式（'+1'/'-1'），"
                            "严禁穷举状态阶梯或膨胀内联大数据；"
                            "3) 仅交付必要文件并确保全部引号与括号严格闭合。"
                        )
                        if "【输出截断紧凑恢复指令】" not in prompt_user:
                            prompt_user = prompt_user + compact_recovery_hint
                        try:
                            _, _, trunc_cost = extract_usage_and_cost(
                                trunc_probe,
                                protocol,
                                spec.model,
                                provider=spec.provider,
                                api_base=base or "",
                                request_text=f"{instructions}\n{prompt_user}",
                            )
                            self.cost += trunc_cost
                        except (ValueError, TypeError, AttributeError, OverflowError):
                            pass
                        logger.warning(
                            "执行 AI 输出截断触发单次升预算紧凑恢复 [model=%s attempt=%s/%s content=%s chars max_tokens=%s]。",
                            spec.model,
                            attempt,
                            total_attempts,
                            trunc_diag.get("content_chars"),
                            max_tokens,
                        )
                        continue
                break
            except HTTPError as exc:
                self.last_upstream_status = int(exc.code)
                detail = ""
                try:
                    detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")
                except Exception:
                    pass
                try:
                    exc.close()
                except Exception:
                    pass
                low = detail.lower()
                if image_attachments and is_vision_unsupported_error(exc.code, detail):
                    mark_vision_capability(provider, stream_options_base, spec.model, supported=False)
                    raise OrchestratorError(
                        "ERR_EXEC_AI_PROVIDER",
                        f"模型 {spec.model} 不支持图像/多模态输入（HTTP {exc.code}）。",
                        {
                            "reason": "vision_unsupported",
                            "upstream_status": int(exc.code),
                            "attempts": attempt,
                            "model": spec.model,
                            "provider": provider,
                            "retryable": False,
                            "upstream_message": self.guard.redact_text(detail)[:240],
                        },
                    ) from None
                rebuilt = False
                cap_updates: dict = {}
                if exc.code == 400 and protocol == "openai_compat":
                    mentions_temp = "temperature" in low
                    mentions_effort = "reasoning_effort" in low or ("reasoning" in low and "effort" in low)
                    mentions_max_completion = "max_completion_tokens" in low
                    mentions_max = "max_tokens" in low or mentions_max_completion or "max_output_tokens" in low
                    mentions_rf = any(k in low for k in ("response_format", "json_object", "structured"))
                    mentions_stream_options = (
                        any(
                            k in low
                            for k in (
                                "stream_options",
                                "streamoptions",
                                "stream options",
                                "include_usage",
                                "include usage",
                            )
                        )
                    )
                    mentions_stream = "stream" in low
                    mentions_thinking = "enable_thinking" in low or (
                        "thinking" in low and not mentions_effort
                    )
                    specific_hit = (
                        mentions_temp
                        or mentions_effort
                        or mentions_max
                        or mentions_rf
                        or mentions_stream_options
                        or mentions_stream
                        or mentions_thinking
                    )
                    generic = any(k in low for k in ("unsupported", "invalid", "unknown", "unrecognized"))
                    if include_max_tokens and mentions_max_completion and not use_max_completion_tokens and max_tokens > 0:
                        use_max_completion_tokens = True
                        cap_updates["use_max_completion_tokens"] = True
                        rebuilt = True
                    elif include_max_tokens and mentions_max:
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < max_tokens:
                            max_tokens = parsed_limit
                            cap_updates["max_tokens_cap"] = parsed_limit
                            rebuilt = True
                        else:
                            include_max_tokens = False
                            cap_updates["no_max_tokens"] = True
                            rebuilt = True
                    if include_temp and mentions_temp:
                        include_temp = False
                        cap_updates["no_temperature"] = True
                        rebuilt = True
                    if include_effort and mentions_effort:
                        include_effort = False
                        cap_updates["no_reasoning_effort"] = True
                        rebuilt = True
                    if thinking_disable_param is not None and "thinking" in low:
                        # 重试轮次注入的思考关闭参数被 400 拒绝：立即剥离并缓存端点不支持。
                        thinking_disable_param = None
                        thinking_param_rejected = True
                        cap_updates["no_thinking_param"] = True
                        rebuilt = True
                    if include_rf and mentions_rf:
                        include_rf = False
                        cap_updates["no_response_format"] = True
                        rebuilt = True
                    if use_stream and mentions_stream_options and stream_options_supported(
                        provider, stream_options_base, spec.model
                    ):
                        mark_stream_options_unsupported(provider, stream_options_base, spec.model)
                        rebuilt = True
                    if use_stream and mentions_stream and not mentions_stream_options:
                        use_stream = False
                        cap_updates["no_stream"] = True
                        rebuilt = True
                    if include_thinking and mentions_thinking and aliyun_qwen:
                        include_thinking = False
                        rebuilt = True
                    if not rebuilt and not specific_hit and generic:
                        if include_effort:
                            include_effort = False
                            rebuilt = True
                        elif include_rf:
                            include_rf = False
                            rebuilt = True
                        elif include_temp:
                            include_temp = False
                            rebuilt = True
                elif exc.code == 400 and protocol == "google_native":
                    if include_temp and "temperature" in low:
                        include_temp = False
                        cap_updates["no_temperature"] = True
                        rebuilt = True
                    if include_rf and any(k in low for k in ("responsemimetype", "response_mime_type", "json")):
                        include_rf = False
                        cap_updates["no_response_format"] = True
                        rebuilt = True
                    if include_max_tokens and any(
                        k in low for k in ("maxoutputtokens", "max_output_tokens", "max_tokens")
                    ):
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < max_tokens:
                            max_tokens = parsed_limit
                            cap_updates["max_tokens_cap"] = parsed_limit
                        else:
                            include_max_tokens = False
                            cap_updates["no_max_tokens"] = True
                        rebuilt = True
                elif exc.code == 400 and protocol == "anthropic_native":
                    if include_temp and "temperature" in low:
                        include_temp = False
                        cap_updates["no_temperature"] = True
                        rebuilt = True
                    if include_max_tokens and "max_tokens" in low:
                        parsed_limit = parse_max_tokens_limit_from_error(detail)
                        if parsed_limit is not None and parsed_limit < max_tokens:
                            max_tokens = parsed_limit
                            cap_updates["max_tokens_cap"] = parsed_limit
                            rebuilt = True
                if cap_updates:
                    update_endpoint_param_caps(provider, stream_options_base, spec.model, **cap_updates)
                if rebuilt and rebuilds < 5:
                    self._record_non_billable("param_rebuild")
                    rebuilds += 1
                    attempt -= 1
                    continue
                if exc.code == 429:
                    self._record_non_billable("http_429")
                if is_retryable_http_error(exc) and attempt < total_attempts:
                    delay = _retry_delay_seconds(spec, attempt, exc)
                    logger.warning(
                        "执行 AI 请求第 %s/%s 次失败 [model=%s]: HTTP %s，等待 %.2fs 后重试。",
                        attempt,
                        total_attempts,
                        spec.model,
                        exc.code,
                        delay,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                safe_detail = self.guard.redact_text(detail.strip())
                upstream_message = safe_detail[:500]
                summary = _summarize_upstream_error(safe_detail)
                message = f"模型 {spec.model} 的网关返回 HTTP {exc.code}。"
                if summary:
                    message = f"模型 {spec.model} 的网关返回 HTTP {exc.code}：{summary}"
                raise OrchestratorError(
                    "ERR_EXEC_AI_PROVIDER",
                    message,
                    {
                        "reason": "http_error",
                        "upstream_status": exc.code,
                        "upstream_message": upstream_message,
                        "attempts": attempt,
                        "timeout_seconds": timeout,
                        "model": spec.model,
                        "billable_calls": self.billable_calls,
                        "non_billable_calls": self.non_billable_count,
                        "failed_attempts_by_reason": dict(self.failed_attempts_by_reason),
                    },
                ) from None
            except (OSError, HTTPException) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                is_timeout = isinstance(cause, TimeoutError)
                self._record_non_billable("timeout" if is_timeout else "connection_error")
                if is_retryable_http_error(exc) and attempt < total_attempts:
                    delay = _retry_delay_seconds(spec, attempt, exc)
                    logger.warning(
                        "执行 AI 请求第 %s/%s 次失败 [model=%s]: %s，等待 %.2fs 后重试。",
                        attempt,
                        total_attempts,
                        spec.model,
                        "timeout" if is_timeout else "connection_error",
                        delay,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                if is_timeout:
                    raise OrchestratorError(
                        "ERR_EXEC_AI_PROVIDER",
                        f"模型 {spec.model} 在 {timeout:g} 秒内未响应。",
                        {
                            "reason": "timeout",
                            "timeout_seconds": timeout,
                            "attempts": attempt,
                            "model": spec.model,
                            "received_chars": 0,
                            "stream_idle_timeout": idle_timeout if use_stream else None,
                        },
                    ) from None
                raise OrchestratorError(
                    "ERR_EXEC_AI_PROVIDER",
                    f"无法连接模型 {spec.model} 的网关。",
                    {
                        "reason": "connection_error",
                        "timeout_seconds": timeout,
                        "attempts": attempt,
                        "model": spec.model,
                    },
                ) from None
            finally:
                _stop_nonstream_heartbeat(hb_handle)
        if raw is None and len(raw_bytes) > MAX_RESPONSE_BYTES:
            raise OrchestratorError(
                "ERR_EXEC_AI_PROVIDER",
                f"模型 {spec.model} 的响应超过读取上限。",
                {
                    "reason": "body_too_large",
                    "limit_reason": "wire_limit_exceeded",
                    "max_bytes": MAX_RESPONSE_BYTES,
                    "wire_bytes": len(raw_bytes),
                    "effective_bytes": 0,
                    "events": 0,
                    "finish_reason": None,
                    "reasoning_loop_detected": False,
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                },
            )
        if raw is None:
            try:
                raw = json.loads(raw_bytes)
                if not isinstance(raw, dict):
                    raise ValueError("expected object")
            except (ValueError, TypeError, AttributeError, OverflowError):
                raise OrchestratorError(
                    "ERR_EXEC_AI_RESPONSE",
                    f"模型 {spec.model} 的网关响应 JSON 结构无效。",
                    {
                        "reason": "invalid_gateway_json",
                        "attempts": attempt,
                        "timeout_seconds": timeout,
                        "model": spec.model,
                    },
                ) from None
        self.last_upstream_status = 200
        if isinstance(raw, dict):
            served = str(raw.get("model") or raw.get("modelVersion") or "").strip()
            if served:
                self.last_served_model = served
        if (
            isinstance(raw, dict)
            and raw.get("error")
            and not raw.get("choices")
            and not raw.get("candidates")
            and not raw.get("content")
            and not raw.get("stop_reason")
        ):
            err_raw = raw.get("error")
            err_text = err_raw if isinstance(err_raw, str) else json.dumps(err_raw, ensure_ascii=False)
            safe_err = self.guard.redact_text(err_text)[:500]
            summary = _summarize_upstream_error(safe_err)
            raise OrchestratorError(
                "ERR_EXEC_AI_PROVIDER",
                f"模型 {spec.model} 的网关返回错误：{summary}",
                {
                    "reason": "upstream_error_payload",
                    "upstream_status": 200,
                    "upstream_message": safe_err,
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                    "billable_calls": self.billable_calls,
                    "non_billable_calls": self.non_billable_count,
                    "failed_attempts_by_reason": dict(self.failed_attempts_by_reason),
                },
            ) from None
        try:
            request_text = f"{instructions}\n{prompt_user}"
            _, _, cost = extract_usage_and_cost(
                raw,
                protocol,
                spec.model,
                provider=spec.provider,
                api_base=base or "",
                request_text=request_text,
            )
        except (ValueError, TypeError, AttributeError, OverflowError):
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"模型 {spec.model} 的网关响应 JSON 结构无效。",
                {
                    "reason": "invalid_gateway_json",
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                },
            ) from None
        self.cost += cost
        diagnostics = _message_diagnostics(raw, protocol)
        if is_truncated_finish_reason(extract_llm_finish_reason(raw, protocol)):
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"模型 {spec.model} 的输出达到长度上限，结果不完整。",
                {
                    "reason": "output_truncated",
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                    **diagnostics,
                },
            )
        content_text = ""
        try:
            content_text = client.extract_content(raw, protocol) or ""
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            content_text = ""
        try:
            # Compatible gateways/models often wrap JSON in ```json fences
            # despite instructions; robust extraction handles fences/prose.
            # §8.6 护栏：有限修复（去围栏/首个完整 JSON）后仍失败才走结构化错误。
            result = parse_model_json(content_text)
            if not isinstance(result, dict):
                raise ValueError("expected object")
            if attempt_thinking_applied:
                update_endpoint_param_caps(
                    provider, stream_options_base, spec.model, thinking_disable_supported=True
                )
            return result
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            if used_stream and content_text.strip() and not stream_fallback_done:
                # 流式拼装对个别成员可能丢字符/被截断：回退一次整包请求再解析，
                # 避免把「流式传输问题」误报成模型输出无效。
                stream_fallback_done = True
                logger.warning(
                    "执行 AI 流式响应不是合法 JSON [model=%s content=%s 字符]，回退整包请求重试。",
                    spec.model,
                    len(content_text),
                )
                fallback = self._api_once(
                    client,
                    spec,
                    secret,
                    instructions,
                    prompt_user,
                    timeout=timeout,
                    effort=effort if include_effort else "",
                    max_tokens=max_tokens if include_max_tokens else 0,
                    include_temp=include_temp,
                    include_rf=include_rf,
                    stream=False,
                    thinking_disable_param=thinking_disable_param,
                )
                if fallback is not None:
                    self.count += 1
                    if isinstance(fallback, dict):
                        fb_served = str(fallback.get("model") or "").strip()
                        if fb_served:
                            self.last_served_model = fb_served
                    try:
                        _, _, retry_cost = extract_usage_and_cost(
                            fallback,
                            protocol,
                            spec.model,
                            provider=spec.provider,
                            api_base=base or "",
                            request_text=request_text,
                        )
                        self.cost += retry_cost
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        pass
                    retry_text = ""
                    try:
                        retry_text = client.extract_content(fallback, protocol) or ""
                        retry_result = parse_model_json(retry_text)
                        if isinstance(retry_result, dict):
                            if thinking_disable_param is not None:
                                update_endpoint_param_caps(
                                    provider,
                                    stream_options_base,
                                    spec.model,
                                    thinking_disable_supported=True,
                                )
                            return retry_result
                    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
                        pass
                    # 回退也解析失败：保留回退内容用于诊断（区别于「模型完全没给 content」）。
                    if retry_text.strip():
                        content_text = retry_text
                    diagnostics = _message_diagnostics(fallback, protocol)
            if not content_text.strip():
                if diagnostics.get("content_chars"):
                    # 网关给了 content，但流式拼装/回退后仍解析不出（已被上面的回退处理）。
                    reason = "invalid_model_json"
                    message = f"模型 {spec.model} 没有返回可解析的 JSON 对象。"
                elif diagnostics.get("reasoning_chars"):
                    reason = "reasoning_only"
                    message = f"模型 {spec.model} 只返回了推理内容，没有返回可解析的 JSON 对象。"
                else:
                    reason = "empty_content"
                    message = f"模型 {spec.model} 返回了空内容。"
            else:
                reason = "invalid_model_json"
                message = f"模型 {spec.model} 没有返回可解析的 JSON 对象。"
            details = {
                "reason": reason,
                "attempts": attempt,
                "timeout_seconds": timeout,
                "model": spec.model,
                **diagnostics,
            }
            # 非法 JSON（含流式回退整包仍失败）：带上 content 头部便于离线诊断，
            # 避免只剩「16011 字符但不是 JSON」这种无法定位的信息。
            head = self.guard.redact_text(content_text.strip()[:CONTENT_HEAD_CHARS])
            if head:
                details["content_head"] = head
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", message, details) from None

    def _call_cli(self, spec: Model, instructions: str, context: dict, *, attempts: int = 1) -> dict:
        worker = CliLlmClient(
            runtime=spec.provider,
            model=spec.model,
            api_key_env=RUNTIME_DEFAULT_ENV_KEYS[spec.provider][0],
            api_key=spec.access_key(),
        )
        timeout = clamp_http_timeout(
            spec.timeout_sec, default=CALL_TIMEOUT, minimum=1.0, maximum=MAX_CALL_TIMEOUT
        )
        # 多文件大联调任务允许一次充分的 CLI 超时窗口（仅当原配置已是长超时门槛，
        # 避免影响显式小超时测试/调用）；超时不再连重试，总时长受控。
        if (
            timeout >= 180
            and timeout < MAX_CALL_TIMEOUT
            and _is_integ_runtime_cli_context(context)
        ):
            timeout = float(MAX_CALL_TIMEOUT)
        total_attempts = max(1, min(int(attempts), MAX_CALL_ATTEMPTS))
        last_message = ""
        for attempt in range(1, total_attempts + 1):
            hb_handle = None
            result = None
            timed_out_exc = False
            try:
                hb_handle = _start_nonstream_heartbeat(self.heartbeat)
                with _safe_temp_dir(prefix="se-exec-cli-") as folder:
                    try:
                        result = worker.invoke(
                            "execution",
                            f"{instructions}\n仅返回结果数据，不执行命令，除读取提示文件外不修改工作区文件。",
                            context,
                            timeout_sec=int(timeout),
                            cwd=folder,
                        )
                    except TimeoutExpired:
                        timed_out_exc = True
            finally:
                _stop_nonstream_heartbeat(hb_handle)
            if timed_out_exc or result is None:
                self.count += 1
                self.cost += 0.1
                last_message = f"CLI ({spec.provider}) 调用超时 ({int(timeout)}s)。"
                timeout_reason = True
            else:
                self.count += result.calls_used
                self.cost += 0.1 * result.calls_used
                if result.ok and isinstance(result.payload, dict):
                    return result.payload
                last_message = result.error_message or f"{spec.provider} 调用失败或未返回 JSON 对象。"
                timeout_reason = _cli_failure_is_timeout(last_message)
            if timeout_reason:
                logger.warning(
                    "CLI 模型请求超时 [%s attempt=%s/%s timeout=%ss]: %s，"
                    "按快速停机策略不再盲目重试。",
                    spec.provider,
                    attempt,
                    total_attempts,
                    timeout,
                    last_message[:200],
                )
                raise OrchestratorError(
                    "ERR_EXEC_AI_PROVIDER",
                    f"{spec.provider} 调用超时（{timeout:g}s）："
                    f"{self.guard.redact_text(last_message)[:200]}",
                    {
                        "reason": "timeout",
                        "attempts": attempt,
                        "timeout_seconds": timeout,
                        "model": spec.model,
                        "retry_suppressed": True,
                    },
                )
            if attempt < total_attempts:
                logger.warning(
                    "CLI 模型请求第 %s/%s 次失败 [%s]: %s，将重试。",
                    attempt,
                    total_attempts,
                    spec.provider,
                    last_message[:200],
                )
                continue
            reason = "cli_error"
            raise OrchestratorError(
                "ERR_EXEC_AI_PROVIDER",
                f"{spec.provider} 调用失败或未返回 JSON 对象：{self.guard.redact_text(last_message)[:200]}",
                {
                    "reason": reason,
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                },
            )
        raise OrchestratorError("ERR_EXEC_AI_PROVIDER", f"{spec.provider} 调用失败或未返回 JSON 对象。")

    def note(self, value):
        if not isinstance(value, str) or not value.strip():
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "模型响应缺少有效说明。")
        return self.guard.redact_text(value.strip()[:NOTE_MAX_CHARS])


def _resolve_discipline_wait_sec(wait_timeout: float | None = None) -> float:
    if wait_timeout is not None:
        try:
            return max(0.0, float(wait_timeout))
        except (TypeError, ValueError):
            return 180.0
    raw = os.environ.get("SE_EXEC_DISCIPLINE_WAIT_SEC", "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 180.0


class ProjectWorkers:
    def __init__(self, default_wait_sec: float | None = None):
        self._producer_locks = {}
        self._role_locks = {}
        self._last_producer = {}
        self._lock = Lock()
        self._default_wait_sec = default_wait_sec

    def reserve(self, project, roster, discipline, preferred=None, wait_timeout: float | None = None):
        timeout_sec = _resolve_discipline_wait_sec(
            self._default_wait_sec if wait_timeout is None else wait_timeout
        )
        deadline = time.monotonic() + timeout_sec
        while True:
            single_lock = None
            single_spec = None
            key = None
            with self._lock:
                target_discipline = discipline
                options = [spec for spec in roster.producers if spec.discipline == target_discipline]
                if not options and target_discipline == "tech":
                    # TECH-001 bootstrap group routes to a system producer when no dedicated tech producer is listed
                    target_discipline = "system"
                    options = [spec for spec in roster.producers if spec.discipline == target_discipline]
                if not options:
                    break
                key = (project, target_discipline)
                start = next((index + 1 for index, spec in enumerate(options) if spec.id == self._last_producer.get(key)), 0)
                choices = options[start:] + options[:start]
                choices.sort(key=lambda spec: spec.id != preferred)
                for spec in choices:
                    lock = self._producer_locks.setdefault((project, spec.id), Lock())
                    if lock.acquire(blocking=False):
                        self._last_producer[key] = spec.id
                        return spec, lock
                if len(choices) == 1:
                    single_spec = choices[0]
                    single_lock = self._producer_locks[(project, single_spec.id)]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if single_lock is not None and single_spec is not None and key is not None:
                if single_lock.acquire(timeout=remaining):
                    with self._lock:
                        self._last_producer[key] = single_spec.id
                    return single_spec, single_lock
                break
            time.sleep(min(0.1, remaining))
        raise OrchestratorError("ERR_EXEC_CONFLICT", "此工种的执行 AI 正忙，请稍后重试。")

    def role(self, project, role):
        with self._lock:
            return self._role_locks.setdefault((project, role), Lock())

    def drop_project(self, project) -> None:
        """清理项目级 AI 并发锁与轮转缓存（项目删除时使用）。"""
        with self._lock:
            for key in [k for k in self._producer_locks if isinstance(k, tuple) and k and k[0] == project]:
                self._producer_locks.pop(key, None)
            for key in [k for k in self._role_locks if isinstance(k, tuple) and k and k[0] == project]:
                self._role_locks.pop(key, None)
            for key in [k for k in self._last_producer if isinstance(k, tuple) and k and k[0] == project]:
                self._last_producer.pop(key, None)


_BINARY_ARTIFACT_SUFFIXES = frozenset(
    {
        ".bin",
        ".bmp",
        ".class",
        ".dat",
        ".dll",
        ".dylib",
        ".eot",
        ".exe",
        ".flac",
        ".gif",
        ".gz",
        ".ico",
        ".jar",
        ".jpeg",
        ".jpg",
        ".m4a",
        ".mov",
        ".mp3",
        ".mp4",
        ".ogg",
        ".otf",
        ".pdf",
        ".png",
        ".pyc",
        ".so",
        ".tar",
        ".ttf",
        ".wav",
        ".wasm",
        ".webm",
        ".webp",
        ".woff",
        ".woff2",
        ".zip",
        ".7z",
    }
)


def _artifact_is_binary_path(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in _BINARY_ARTIFACT_SUFFIXES


def _materialize_error_details(
    path: str,
    reason: str,
    *,
    content,
    encoded,
    selected: str | None,
    extra: dict | None = None,
) -> dict:
    details = {
        "reason": reason,
        "path": path,
        "content_type": type(content).__name__ if content is not None else "missing",
        "has_base64": encoded is not None,
        "selected": selected,
    }
    if encoded is not None:
        details["base64_type"] = type(encoded).__name__
    if extra:
        details.update(extra)
    return details


def _artifact_path_violation(path, seen_casefold: set, writable_paths) -> str | None:
    """Return the rejection reason for one artifact path, or None if it may be written.

    ``seen_casefold`` holds the case-folded paths already seen in this batch
    (duplicate detection).  Reason precedence matches the historical
    per-file check in :func:`materialize`: malformed path first, then
    duplicate, then out of the authorized write scope.
    """
    parts = PurePosixPath(path).parts if isinstance(path, str) else ()
    if not parts or len(path) > 384 or "\\" in path or path != "/".join(parts):
        return "invalid_path"
    if any(
        part.endswith((".", " "))
        or _is_reserved_windows_name(part)
        or any(ord(char) < 32 or char in '<>"|?*' for char in part)
        for part in parts
    ):
        return "invalid_path_component"
    if path.casefold() in seen_casefold:
        return "duplicate_path"
    if not is_path_allowed(path, writable_paths):
        return "path_out_of_scope"
    return None


def _guard_artifact_write_scope(files: list, context: dict) -> None:
    """Write-scope hard guard: validate every ``files[].path`` before any write.

    The whole batch is rejected (nothing is materialized, in-scope files
    included) if any path is malformed, duplicated, or outside the
    authorized write scope.  Out-of-scope files are never silently dropped
    so production can continue without them: the rejection lists every
    offending path up front in the error message, so the existing
    ``_record_ai_failure`` feedback note (``message[:600]`` appended to the
    item feedback, replayed as ``previous_feedback`` next attempt) tells
    the model exactly which paths to move inside the scope.  The full
    violation list also rides in ``details`` for the event log / UI.
    ``ERR_EXEC_AI_RESPONSE`` is retryable, so autorun re-queues the item
    instead of aborting.
    """
    writable_paths = list(context.get("writable_paths") or [])
    violations: list[dict] = []
    seen: set = set()
    for entry in files:
        path = entry.get("path") if isinstance(entry, dict) else None
        reason = _artifact_path_violation(path, seen, writable_paths)
        if isinstance(path, str):
            seen.add(path.casefold())
        if reason is not None:
            violations.append(
                {"path": path if isinstance(path, str) else None, "reason": reason}
            )
    if not violations:
        return
    out_of_scope = [v["path"] for v in violations if v["reason"] == "path_out_of_scope"]
    other = [v for v in violations if v["reason"] != "path_out_of_scope"]
    segments = []
    if out_of_scope:
        segments.append(f"越域路径 {len(out_of_scope)} 个：{', '.join(out_of_scope)}")
    if other:
        segments.append(
            "无效/重复路径："
            + ", ".join(f"{v['path']!r}（{v['reason']}）" for v in other)
        )
    scope_text = ", ".join(str(scope) for scope in writable_paths) or "（无授权写域）"
    raise OrchestratorError(
        "ERR_EXEC_AI_RESPONSE",
        "写域护栏整批拒绝，未落盘任何文件；"
        + "；".join(segments)
        + f"。授权写域：{scope_text}。"
        "请仅在授权写域内重新产出全部文件，越域内容须改放到写域内，不得写到域外、不得静默省略。",
        {
            "reason": "path_out_of_scope" if out_of_scope else violations[0]["reason"],
            "path": violations[0]["path"],
            "write_scope_guard": True,
            "rejected_batch": True,
            "files_written": 0,
            "retryable": True,
            "out_of_scope_paths": out_of_scope,
            "violations": violations,
            "writable_paths": writable_paths[:20],
            "reported_paths": [
                e.get("path") for e in files if isinstance(e, dict) and isinstance(e.get("path"), str)
            ],
        },
    )



_BINARY_ASSET_SUFFIXES = (".svg", ".png", ".wav")


def _declared_asset_paths(context: dict, root: Path, manifest) -> list:
    """index.yaml 逐项声明的资产文件路径（相对写域根的 posix 路径）。

    解析失败/无声明返回 []，调用侧回退旧 any-binary 行为。
    """
    idx = next((f.path for f in manifest.files
                if f.path.lower().endswith("index.yaml")), None)
    if not idx:
        return []
    try:
        import yaml as _yaml
        raw = _yaml.safe_load((root / idx).read_text(encoding="utf-8"))
    except Exception:
        return []
    items = None
    if isinstance(raw, dict):
        items = raw.get("items") or raw.get("assets") or raw.get("entries")
    elif isinstance(raw, list):
        items = raw
    if not isinstance(items, list):
        return []
    scopes = list(context.get("writable_paths") or [])
    base = (scopes[0].replace("\\", "/").rstrip("/") + "/") if scopes else ""
    declared = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        rel = str(entry.get("file") or "").replace("\\", "/").strip().lstrip("/")
        if not rel:
            continue
        if base and not rel.startswith(base):
            rel = base + rel.rsplit("/", 1)[-1] if "/" not in rel else rel
        declared.append(rel)
    return declared


def _materialize_assets_per_item(kind: str, context: dict, root: Path, manifest):
    """逐项判断资产合成：只合成缺失/不合格（空文件）的声明项。

    旧行为 any-binary 绕开：只要有一件 SVG/PNG/WAV 就整批不合成，单项
    缺失只能靠 L1 打回整份重生成。新行为先逐项核对 index.yaml 声明：
    全齐则原样保留模型产物；有缺失时优先用 asset_synth 的逐项 API
    （materialize_missing_assets 或 materialize_assets 的
    only_paths/missing_paths/only_missing 参数，防御性探测）；新 API
    不存在时回退旧行为（无任何二进制才整批合成），不擅自覆盖模型已
    产出的合格资产。
    """
    declared = _declared_asset_paths(context, root, manifest)
    present = {f.path for f in manifest.files}
    def _ok(path):
        if path not in present:
            return False
        try:
            return (root / path).stat().st_size > 0
        except OSError:
            return False
    missing = [path for path in declared if not _ok(path)]
    if declared:
        # 新逐项 API 自带合格判定（存在/尺寸/色板/结构差异），有声明即
        # 委托全项判定：缺失/不合格只合成该项，合格模型件保留。
        fn = getattr(_asset_synth, "materialize_missing_assets", None)
        if callable(fn):
            return fn(kind=kind, ctx=context, workdir=root,
                      manifest=manifest, missing_paths=missing)
        if not missing:
            return manifest
        try:
            import inspect as _inspect
            params = _inspect.signature(materialize_assets).parameters
        except (TypeError, ValueError):
            params = {}
        for kw in ("only_paths", "missing_paths", "only_missing"):
            if kw in params:
                value = True if kw == "only_missing" else missing
                return materialize_assets(kind=kind, ctx=context, workdir=root,
                                          manifest=manifest, **{kw: value})
        # 新 API 不存在：回退旧行为（见下）。
    has_binary = any(f.path.lower().endswith(_BINARY_ASSET_SUFFIXES)
                     for f in manifest.files)
    if not has_binary:
        return materialize_assets(kind=kind, ctx=context, workdir=root,
                                  manifest=manifest)
    return manifest


def materialize(result: dict, context: dict, root: Path, *, enable_asset_synth: bool = True) -> ArtifactManifest:
    files = result.get("files") if isinstance(result, dict) else None
    if files is None and isinstance(result, dict) and isinstance(result.get("result"), list):
        # 2026-12-21 真跑实证：qwen4-max 把产物列表写在 result 键下
        # （{"result": [{"path": ..., "content": ...}]}），内容合格但键名
        # 不符被 missing_files_field 整批拒收、返工空转。接受 result
        # 列表为 files 别名；写域护栏与逐文件校验不变，不降标准。
        files = result["result"]
    if not isinstance(files, list) or not 1 <= len(files) <= 100:
        if not isinstance(result, dict) or "files" not in result:
            reason = "missing_files_field"
        elif not isinstance(files, list):
            reason = "files_not_list"
        elif len(files) == 0:
            reason = "empty_files_list"
        else:
            reason = "too_many_files"
        try:
            preview = json.dumps(result, ensure_ascii=False, default=str)[:400]
        except Exception:
            preview = repr(result)[:400]
        raise OrchestratorError(
            "ERR_EXEC_AI_RESPONSE",
            "模型必须返回 1 至 100 个产物文件。",
            {
                "reason": reason,
                "files_type": type(files).__name__,
                "files_count": len(files) if isinstance(files, list) else None,
                "result_keys": sorted(str(k) for k in result.keys())[:30] if isinstance(result, dict) else [],
                "raw_preview": preview,
            },
        )
    # 字段别名归一：升级模型曾用 filename/file/name 写路径、code/text 写
    # 内容，path=None 被写域护栏整批拒（2026-12-23 真跑 SYS-002 实证）。
    # 只认别名键，写域护栏与逐文件校验不变，不降标准。
    for entry in files:
        if isinstance(entry, dict):
            if not entry.get("path"):
                for _alias in ("filename", "file", "name", "filepath", "file_path"):
                    if isinstance(entry.get(_alias), str) and entry[_alias].strip():
                        entry["path"] = entry[_alias]
                        break
            if entry.get("content") is None:
                for _alias in ("code", "text", "body"):
                    if isinstance(entry.get(_alias), str):
                        entry["content"] = entry[_alias]
                        break
    # Hard guard first: no file of this batch touches disk until every path
    # is proven inside the authorized write scope (see helper docstring).
    _guard_artifact_write_scope(files, context)
    written, paths = [], set()
    for entry in files:
        path = entry.get("path") if isinstance(entry, dict) else None
        # Defense in depth: the batch guard above already proved every path,
        # re-check at the write site so a future caller bypassing the guard
        # still cannot land a file outside the write scope.
        reason = _artifact_path_violation(path, paths, context.get("writable_paths") or [])
        if reason is not None:
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"模型产物路径无效或越界：{path if isinstance(path, str) else entry!r}（{reason}）。",
                {
                    "reason": reason,
                    "path": path if isinstance(path, str) else None,
                    "writable_paths": list(context.get("writable_paths") or [])[:20],
                    "reported_paths": [
                        e.get("path") for e in files[:60] if isinstance(e, dict) and isinstance(e.get("path"), str)
                    ],
                },
            )
        paths.add(path.casefold())
        text = entry.get("content")
        encoded = entry.get("base64")
        has_content = text is not None
        has_base64 = encoded is not None
        content_type = type(text).__name__ if has_content else "missing"
        if not has_content and not has_base64:
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"无法写入模型产物 {path}：缺少 content 或 base64。",
                _materialize_error_details(
                    path, "missing_content", content=text, encoded=encoded, selected=None
                ),
            )
        is_binary = _artifact_is_binary_path(path)
        # 文本路径优先 content（支持 dict/list 序列化为等价 JSON 文本）；
        # 二进制路径优先 base64。首选表示不可用时再尝试另一种。
        if has_content and has_base64:
            preferred = "base64" if is_binary else "content"
            order = [preferred, "content" if preferred == "base64" else "base64"]
        else:
            order = ["content"] if has_content else ["base64"]
        data = None
        selected = None
        failures: list[dict] = []
        for source in order:
            if source == "content":
                if not has_content:
                    continue
                if isinstance(text, str):
                    data = text.replace("\r\n", "\n").encode("utf-8")
                    selected = "content"
                    break
                if isinstance(text, (dict, list)):
                    if is_binary:
                        failures.append(
                            {
                                "source": "content",
                                "reason": "unsupported_content_type",
                                "detail": f"二进制产物不接受 {content_type} 类型 content。",
                            }
                        )
                        continue
                    try:
                        serialized = json.dumps(text, ensure_ascii=False, indent=2)
                    except (TypeError, ValueError) as exc:
                        failures.append(
                            {
                                "source": "content",
                                "reason": "unsupported_content_type",
                                "detail": f"content 无法序列化为 JSON 文本: {exc}",
                            }
                        )
                        continue
                    data = serialized.replace("\r\n", "\n").encode("utf-8")
                    selected = "content"
                    break
                failures.append(
                    {
                        "source": "content",
                        "reason": "unsupported_content_type",
                        "detail": f"content 类型 {content_type} 不受支持。",
                    }
                )
                continue
            if not has_base64:
                continue
            if not isinstance(encoded, str):
                failures.append(
                    {
                        "source": "base64",
                        "reason": "unsupported_content_type",
                        "detail": f"base64 类型 {type(encoded).__name__} 不受支持。",
                    }
                )
                continue
            try:
                data = b64decode(encoded, validate=True)
            except ValueError as exc:
                failures.append(
                    {
                        "source": "base64",
                        "reason": "invalid_base64",
                        "detail": f"base64 解码失败: {exc}",
                    }
                )
                continue
            selected = "base64"
            break
        if data is None:
            first = failures[0] if failures else {
                "reason": "missing_content",
                "detail": "缺少可用的 content 或 base64。",
            }
            reason = first["reason"]
            extra = {"failures": failures} if failures else None
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"无法写入模型产物 {path}：{first.get('detail', reason)}",
                _materialize_error_details(
                    path,
                    reason,
                    content=text,
                    encoded=encoded,
                    selected=None,
                    extra=extra,
                ),
            )
        if has_content and has_base64:
            logger.warning(
                "模型产物同时提供 content 与 base64 [path=%s content_type=%s base64_type=%s binary=%s selected=%s]",
                path,
                content_type,
                type(encoded).__name__,
                is_binary,
                selected,
            )
        try:
            dest = root / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            written.append(ArtifactFile(path=path, sha256=compute_file_sha256(dest)))
        except OSError as exc:
            extra = {
                "os_error": str(exc),
                "errno": exc.errno,
                "strerror": exc.strerror,
                "filename": str(exc.filename) if exc.filename is not None else path,
            }
            if has_content and has_base64:
                extra["selected_representation"] = selected
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"无法写入模型产物 {path}：{exc.strerror or exc}。",
                _materialize_error_details(
                    path,
                    "os_error",
                    content=text,
                    encoded=encoded,
                    selected=selected,
                    extra=extra,
                ),
            ) from exc
    manifest = ArtifactManifest(
        task_id=context["task_id"],
        attempt=int(context.get("attempt", 1)),
        files=written,
    )
    # Deterministic ART/AUD asset synthesizer, per declared item: synthesize
    # only the missing/empty assets from index.yaml intent;合格的模型产物
    # 原样保留（旧 any-binary 整批绕开已改为逐项判断）。
    kind = str(context.get("kind") or "")
    if enable_asset_synth and kind in ("ART", "AUD"):
        manifest = _materialize_assets_per_item(kind, context, root, manifest)
    return manifest


class RepairPatchRejected(ValueError):
    """受限修复补丁被严格校验拒绝；``reason`` 为确定停因，供审计与升级路径使用。"""

    def __init__(self, reason: str, message: str, *, violations: list | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.violations = list(violations or [])


def _repair_patch_payload(path: str, entry: dict) -> tuple[bytes, int]:
    """按 ``materialize`` 的口径解码补丁里的新文件内容，返回 ``(原始字节, 计入补丁大小的字符数)``。

    文本文件优先 ``content``（字符串，或 dict/list 序列化为缩进 JSON；CRLF 归一为 LF，
    与 ``materialize`` 写盘口径一致）；二进制文件优先 ``base64``。两者都提供时按文件类型取用
    其一，另一项不参与大小计算，避免重复计费。
    """
    text = entry.get("content")
    encoded = entry.get("base64")
    if text is None and encoded is None:
        raise ValueError("缺少 content 或 base64")
    is_binary = _artifact_is_binary_path(path)
    if text is not None and encoded is not None:
        order = ["base64", "content"] if is_binary else ["content", "base64"]
    else:
        order = ["content"] if text is not None else ["base64"]
    for source in order:
        if source == "content":
            if isinstance(text, str):
                return text.replace("\r\n", "\n").encode("utf-8"), len(text)
            if isinstance(text, (dict, list)):
                serialized = json.dumps(text, ensure_ascii=False, indent=2)
                return serialized.replace("\r\n", "\n").encode("utf-8"), len(serialized)
            continue
        if isinstance(encoded, str):
            try:
                data = b64decode(encoded, validate=True)
            except ValueError:
                continue
            return data, len(data)
    raise ValueError("content/base64 类型不支持或无法解码")


def apply_repair_patch(
    result,
    base_files: list[dict],
    *,
    base_artifact_sha256: str,
    authorized_files,
    write_scope,
    max_patch_chars: int,
    max_files: int,
) -> dict:
    """R-03 受限修复补丁的严格校验与应用（纯函数：不写盘、不修改入参）。

    校验顺序：响应形态与补丁数量 → 基版本摘要回显 → 逐路径“合法/写域内/白名单/基文件摘要”
    → 内容解码与补丁大小 → 至少一个文件摘要发生变化。任一越界、基摘要不符或格式非法
    都整批拒绝（不部分应用），抛 :class:`RepairPatchRejected`，其 ``reason`` 即确定停因：
    ``out_of_scope`` / ``base_mismatch`` / ``invalid_patch`` / ``scope_too_large`` /
    ``patch_too_large``。

    返回 ``files`` 为应用补丁后的完整产物条目列表：未修改（或内容未变）的文件沿用基版本
    条目、摘要原样保留；被修改文件重算 sha256。``changed``/``preserved`` 记录前后摘要，
    ``artifact_sha256`` 为按路径排序后的声明摘要，可直接与版本管理/``claim`` 对账。
    """
    if not isinstance(result, dict):
        raise RepairPatchRejected(
            "invalid_patch",
            "修复模型必须返回 JSON 对象。",
            violations=[{"path": None, "reason": "non_object_response"}],
        )
    if "patches" not in result:
        returned_keys = sorted(str(k) for k in result.keys())[:20]
        if "files" in result:
            raise RepairPatchRejected(
                "invalid_patch",
                f"修复响应误用了 files 键而非 patches 数组（实际顶层键：{returned_keys}）；"
                "必须返回含 base_artifact_sha256 与非空 patches 数组的 JSON 对象。",
                violations=[{"path": None, "reason": "returned_files_instead_of_patches", "returned_keys": returned_keys}],
            )
        raise RepairPatchRejected(
            "invalid_patch",
            f"修复响应缺少 patches 数组键（实际顶层键：{returned_keys}）。",
            violations=[{"path": None, "reason": "missing_patches_key", "returned_keys": returned_keys}],
        )
    patches = result.get("patches")
    if not isinstance(patches, list):
        raise RepairPatchRejected(
            "invalid_patch",
            f"patches 必须是数组，实际类型为 {type(patches).__name__}。",
            violations=[{"path": None, "reason": "patches_not_list"}],
        )
    if not patches:
        raise RepairPatchRejected(
            "invalid_patch",
            "patches 为空数组，必须包含至少一个被修改文件的完整新内容。",
            violations=[{"path": None, "reason": "empty_patches"}],
        )
    if len(patches) > max_files:
        raise RepairPatchRejected(
            "scope_too_large", f"补丁文件数 {len(patches)} 超过 max_files={max_files} 上限，整批拒绝。"
        )
    base_by_path: dict[str, dict] = {}
    for entry in base_files or []:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("path"), str)
            or not isinstance(entry.get("sha256"), str)
        ):
            raise RepairPatchRejected(
                "invalid_patch",
                "基版本文件条目缺少 path/sha256，无法校验补丁。",
                violations=[{"path": None, "reason": "invalid_base_files"}],
            )
        base_by_path[entry["path"]] = entry
    if not base_by_path:
        raise RepairPatchRejected(
            "invalid_patch",
            "基版本无文件，无法应用局部修复。",
            violations=[{"path": None, "reason": "invalid_base_files"}],
        )
    echoed = result.get("base_artifact_sha256")
    expected_art_sha = str(base_artifact_sha256).strip().lower()
    if not isinstance(echoed, str) or echoed.strip().lower() != expected_art_sha:
        actual_art_sha = echoed.strip().lower() if isinstance(echoed, str) else "<missing>"
        raise RepairPatchRejected(
            "base_mismatch",
            f"修复返回的 base_artifact_sha256 缺失或与当前已验证版本摘要不符"
            f"（expected={expected_art_sha[:12]}... actual={actual_art_sha[:12]}...），拒绝应用任何补丁。",
            violations=[{"path": None, "reason": "base_artifact_sha256_mismatch"}],
        )
    authorized = {path for path in (authorized_files or []) if isinstance(path, str)}
    scope = list(write_scope or [])
    seen: set[str] = set()
    violations: list[dict] = []
    violation_notes: list[str] = []
    pending: list[tuple[str, bytes, int]] = []
    for index, entry in enumerate(patches):
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            violations.append({"path": None, "reason": f"invalid_patch_entry[{index}]"})
            violation_notes.append(f"<batch>（invalid_patch_entry[{index}]）")
            continue
        path = entry["path"]
        path_issue = _artifact_path_violation(path, seen, scope)
        seen.add(path.casefold())
        if path_issue is not None:
            violations.append({"path": path, "reason": path_issue})
            violation_notes.append(f"{path}（{path_issue}）")
            continue
        if path not in authorized or path not in base_by_path:
            violations.append({"path": path, "reason": "not_authorized"})
            violation_notes.append(f"{path}（not_authorized）")
            continue
        base_entry = base_by_path[path]
        base_sha = entry.get("base_sha256")
        expected_file_sha = base_entry["sha256"].lower()
        if not isinstance(base_sha, str) or base_sha.strip().lower() != expected_file_sha:
            actual_file_sha = base_sha.strip().lower() if isinstance(base_sha, str) else "<missing>"
            violations.append({"path": path, "reason": "base_sha256_mismatch"})
            violation_notes.append(
                f"{path}（base_sha256_mismatch: expected={expected_file_sha[:12]}... actual={actual_file_sha[:12]}...）"
            )
            continue
        try:
            data, chars = _repair_patch_payload(path, entry)
        except (ValueError, TypeError) as exc:
            violations.append({"path": path, "reason": f"invalid_content: {exc}"})
            violation_notes.append(f"{path}（invalid_content: {exc}）")
            continue
        pending.append((path, data, chars))
    if violations:
        reasons = {item["reason"] for item in violations}
        if reasons & {"path_out_of_scope", "invalid_path", "invalid_path_component", "not_authorized"}:
            stop_reason = "out_of_scope"
        elif reasons & {"base_sha256_mismatch"}:
            stop_reason = "base_mismatch"
        else:
            stop_reason = "invalid_patch"
        message = "修复补丁校验未通过，整批拒绝（未应用任何文件）：" + "；".join(violation_notes)
        raise RepairPatchRejected(stop_reason, message, violations=violations)
    patch_chars = sum(chars for _, _, chars in pending)
    if patch_chars > max_patch_chars:
        raise RepairPatchRejected(
            "patch_too_large",
            f"修复补丁总字符数 {patch_chars} 超过 max_patch_chars={max_patch_chars} 上限，整批拒绝。",
            violations=[{"path": None, "reason": "patch_too_large"}],
        )
    new_raw = {path: data for path, data, _ in pending}
    new_chars = {path: chars for path, _, chars in pending}
    files: list[dict] = []
    changed: list[dict] = []
    preserved: list[dict] = []
    for entry in base_files:
        path = entry["path"]
        base_sha = entry["sha256"]
        raw = new_raw.get(path)
        if raw is None:
            files.append(entry)
            preserved.append({"path": path, "sha256": base_sha})
            continue
        new_sha = hashlib.sha256(raw).hexdigest()
        if new_sha == base_sha:
            files.append(entry)
            preserved.append({"path": path, "sha256": base_sha})
            continue
        files.append(artifact_file(path, new_sha, raw))
        changed.append({
            "path": path,
            "base_sha256": base_sha,
            "new_sha256": new_sha,
            "chars": new_chars.get(path, len(raw)),
        })
    if not changed:
        raise RepairPatchRejected(
            "invalid_patch",
            "修复补丁未实际改变任何授权文件内容（新摘要与基版本一致），无法推进修复。",
            violations=[{"path": path, "reason": "unchanged_content"} for path in new_raw],
        )
    declared = {entry["path"]: entry["sha256"] for entry in files}
    return {
        "files": files,
        "changed": changed,
        "preserved": preserved,
        "base_artifact_sha256": base_artifact_sha256,
        "artifact_sha256": stable_json_sha256(declared),
        "patch_chars": patch_chars,
        "reason": str(result.get("reason") or "")[:500],
    }


class ExecutionAiRunner:
    """Encapsulates L3 live AI execution (dispatch / submit / candidate) outside L2 orchestrator."""

    def __init__(self, guard: BudgetGuard) -> None:
        self.guard = guard
        self.workers = ProjectWorkers()
        self._inflight: dict = {}
        self._lock = Lock()

    def test_connection(self, body: dict, *, force_mock: bool = False) -> dict:
        payload = body
        if isinstance(body, dict):
            nested = body.get("model_spec")
            merged: dict = dict(nested) if isinstance(nested, dict) else {}
            for key, value in body.items():
                if key in ("role", "model_spec"):
                    continue
                merged[key] = value
            payload = merged
        spec = validate_model_settings(Model, payload)
        if spec.adapter == "mock":
            return {"ok": True, "message": "Mock 模式可用。"}
        if force_mock:
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", "固定 Mock 实例仅支持 Mock 连接检查。")
        response = Calls(self.guard).call(spec, '只返回 JSON 对象 {"ping":"ok"}。', {})
        if response.get("ping") != "ok":
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "已连接，但模型未返回预期响应。")
        return {"ok": True, "message": "连接成功。"}

    def reserve_inflight(self, project_id: str, action: str, prepared: dict, budget_model) -> tuple:
        group = prepared.get("group", {})
        key = (project_id, action, group.get("group_id"), prepared.get("item", {}).get("task_id"))
        roster = prepared["roster"]
        if action == "submit":
            discipline = prepared["item"]["discipline"]
            has_prod = any(
                (agent.discipline == discipline or (discipline == "tech" and agent.discipline == "system"))
                and agent.adapter != "mock"
                for agent in roster.producers
            )
            needed = int(has_prod) + int(roster.reviewer_for(discipline).adapter != "mock")
        else:
            if _lean_coord_enabled():
                needed = 0
            else:
                needed = int((roster.dispatch if action == "dispatch" else roster.merge).adapter != "mock")
        with self._lock:
            if key in self._inflight:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "此执行操作正在调用模型，请稍后刷新。")
            pending = sum(count for entry, count in self._inflight.items() if entry[0] == project_id)
            allowed, reason = self.guard.can_dispatch(budget_model, pending_calls=pending + needed)
            if not allowed or (budget_model.per_attempt_call_cap and needed > budget_model.per_attempt_call_cap):
                # F14：文案区分「已用」与「在途预留」——预留只是并发占位，
                # 在途操作结束/被拒收/取消时即释放，不计入已用账本；拒收
                # 本身不落预留（raise 前未写入 _inflight）。
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "预算预留不足（非已用超限）："
                    f"已用 {budget_model.calls_used} 次/${budget_model.cost_used:.4f}，"
                    f"在途预留 {pending} 次、本次需预留 {needed} 次，"
                    f"上限 {budget_model.calls_cap} 次/${budget_model.cost_cap:.4f}；"
                    "在途预留将在对应操作结束/拒收/取消时释放。"
                    + (f"（{reason}）" if reason else ""),
                    {"budget_reserved_pending": pending,
                     "budget_reserve_needed": needed,
                     "calls_used": budget_model.calls_used,
                     "cost_used": budget_model.cost_used},
                )
            self._inflight[key] = needed
        return key

    def release_inflight(self, key: tuple) -> None:
        """释放预算预留（幂等）：成功/拒收/取消/异常路径统一经
        execute_command 的 finally 调用，重复释放无副作用。"""
        with self._lock:
            self._inflight.pop(key, None)

    def forget_project(self, project_id: str) -> None:
        """清理项目维度的在途预留与并发锁缓存（项目删除时使用）。"""
        with self._lock:
            for key in [k for k in self._inflight if isinstance(k, tuple) and k and k[0] == project_id]:
                self._inflight.pop(key, None)
        workers = getattr(self, "workers", None)
        if workers is not None and hasattr(workers, "drop_project"):
            workers.drop_project(project_id)

    def run_prepared(self, produce_fn, session, bundle, action: str, prepared: dict, calls: Calls) -> dict:
        roster: Roster = prepared["roster"]
        if getattr(calls, "roster", None) is None:
            # §8.6：熔断替代选型需要按 roster 查同工种 reviewer；roster 本身不被改写。
            calls.roster = roster
        project = session.project_id
        if action == "submit":
            item = prepared["item"]
            kind = item["discipline"]
            preferred = prepared["group"].get("dispatch_ai", {}).get("assignments", {}).get(item["task_id"])
            agent, slot = self.workers.reserve(project, roster, kind, preferred)
            reviewer = roster.reviewer_for(kind)
            override_id = item.get("next_round_model_override")
            if isinstance(override_id, dict):
                override_id = override_id.get("model_id")
            override_id = str(override_id or "").strip()
            override_used = None
            if override_id:
                from ._service_review import (
                    load_local_model_pool_entries,
                    validate_override_model_for_item,
                )
                from model_library import _to_execution_model_spec

                override_entry = next(
                    (
                        entry
                        for entry in load_local_model_pool_entries(
                            state_root=prepared.get("state_root") or None,
                            base_dir=prepared.get("base_dir") or None,
                        )
                        if str(entry.get("id") or "").strip() == override_id
                    ),
                    None,
                )
                validate_override_model_for_item(roster, kind, override_id, override_entry)
                override_spec = _to_execution_model_spec(dict(override_entry))
                override_payload = {
                    **{
                        k: v for k, v in agent.model_dump(mode="json").items()
                        if k not in {"api_key", "fallback_model"}
                    },
                    **{k: v for k, v in override_spec.items() if k != "api_key"},
                    "id": agent.id,
                    "discipline": agent.discipline,
                    "fallback_model": "",
                }
                if override_spec.get("api_key"):
                    override_payload["api_key"] = override_spec["api_key"]
                effective_agent = validate_model_settings(Producer, override_payload)
                escalation_event = None
                override_used = {
                    "model_id": override_id,
                    "provider": effective_agent.provider,
                    "model": effective_agent.model,
                    "label": str((override_entry or {}).get("label") or effective_agent.model or override_id),
                    "discipline": kind,
                    "original_provider": agent.provider,
                    "original_model": agent.model,
                }
            else:
                # 升级档：同一子项返工达阈值后，本次生产自动换强模型（通用
                # 机制，默认 system/art 工种开启；与同工种验收同 provider+model
                # 时拒绝升级并记录原因，见 escalation.resolve_escalation）。
                # 锁仍按原 producer 持有，roster 配置本身不被改写。
                effective_agent, escalation_event = resolve_escalation(
                    agent, reviewer, discipline=kind, item=item,
                    policies=getattr(roster, "escalation", None),
                )
            try:
                try:
                    artifact = produce_fn(
                        session,
                        bundle,
                        prepared["group"],
                        item,
                        prepared["budget"],
                        agent=effective_agent,
                        reviewer=reviewer,
                        calls=calls,
                        review_lock=self.workers.role(project, f"review:{kind}"),
                    )
                except OrchestratorError as exc:
                    if (
                        override_used is None
                        and effective_agent is not agent
                        and getattr(effective_agent, "model", "") != getattr(agent, "model", "")
                    ):
                        if escalation_event is None:
                            escalation_event = {}
                        escalation_event["fallback_to_original"] = True
                        escalation_event["escalation_error"] = str(exc)[:300]
                        logger.warning(
                            "升级模型 %s 调用失败 [task=%s discipline=%s]：%s；"
                            "同一次 submit 自动回退原模型 %s 重试一次。",
                            getattr(effective_agent, "model", ""),
                            item.get("task_id", ""),
                            kind,
                            str(exc)[:300],
                            getattr(agent, "model", ""),
                        )
                        artifact = produce_fn(
                            session,
                            bundle,
                            prepared["group"],
                            item,
                            prepared["budget"],
                            agent=agent,
                            reviewer=reviewer,
                            calls=calls,
                            review_lock=self.workers.role(project, f"review:{kind}"),
                        )
                    else:
                        raise
            finally:
                slot.release()
            if escalation_event is not None and isinstance(artifact, dict):
                # Attempt evidence: persisted with the artifact version and
                # re-emitted into the event stream by the service on submit.
                artifact["model_escalation"] = escalation_event
            if override_used is not None and isinstance(artifact, dict):
                artifact["model_override"] = dict(override_used)
            return {"artifact": artifact, "input_sha256": prepared["input_sha256"],
                    "model_escalation": escalation_event,
                    **({"model_override": override_used} if override_used is not None else {})}

        if action == "dispatch":
            lean_dispatch = roster.dispatch.adapter != "mock" and _lean_coord_enabled()
            if roster.dispatch.adapter == "mock" or lean_dispatch:
                first = prepared["groups"][0]
                result = {
                    "group_id": first["group_id"],
                    "reason": (
                        "确定性分派（遵循 L2 就绪顺序，0-Token）"
                        if lean_dispatch
                        else "Mock 分派选择首个就绪组。"
                    ),
                    "assignments": {
                        task["task_id"]: next(
                            agent.id
                            for agent in roster.producers
                            if agent.discipline == task["discipline"]
                            or (task["discipline"] == "tech" and agent.discipline == "system")
                        )
                        for task in first["tasks"]
                    },
                }
            else:
                with self.workers.role(project, "dispatch"):
                    _dispatch_payload = {
                        "project_id": project,
                        "spec_version": session.spec_version,
                        "groups": prepared["groups"],
                        "producers": [{"id": agent.id, "discipline": agent.discipline} for agent in roster.producers],
                    }
                    _dispatch_prompt = (
                        "从符合规则的候选执行组中选一个，将该组每项任务分配给同工种执行 AI。"
                        '返回 {"group_id":"...","reason":"...","assignments":{"任务 ID":"执行 AI ID"}}。'
                    )
                    import inspect as _inspect

                    try:
                        _call_params = _inspect.signature(calls.call).parameters
                    except (TypeError, ValueError):
                        _call_params = {}
                    _accepts_role = "call_role" in _call_params or any(
                        getattr(param, "kind", None) == _inspect.Parameter.VAR_KEYWORD
                        for param in _call_params.values()
                    )
                    if _accepts_role:
                        result = calls.call(
                            roster.dispatch,
                            _dispatch_prompt,
                            _dispatch_payload,
                            call_role="dispatch",
                            discipline="dispatch",
                        )
                    else:
                        # Legacy test doubles keep the 3-argument call shape.
                        result = calls.call(
                            roster.dispatch, _dispatch_prompt, _dispatch_payload
                        )
            group_id = result.get("group_id")
            chosen = next((group for group in prepared["groups"] if group_id == group["group_id"]), None)
            if not chosen:
                raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "分派 AI 选择了未授权的执行组。")
            assignments = result.get("assignments")
            disciplines = {agent.id: agent.discipline for agent in roster.producers}
            if (
                not isinstance(assignments, dict)
                or assignments.keys() != {task["task_id"] for task in chosen["tasks"]}
                or any(
                    not isinstance(assignments[task["task_id"]], str)
                    or (
                        disciplines.get(assignments[task["task_id"]]) != task["discipline"]
                        and not (task["discipline"] == "tech" and disciplines.get(assignments[task["task_id"]]) == "system")
                    )
                    for task in chosen["tasks"]
                )
            ):
                raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "分派 AI 必须为每项任务选择同工种执行 AI。")
            return {
                "group_id": group_id,
                "plan_pin": prepared["plan_pin"],
                "decision": {
                    "model": "deterministic-lean" if lean_dispatch else (roster.dispatch.model or roster.dispatch.provider),
                    "reason": calls.note(result.get("reason")),
                    "assignments": assignments,
                },
            }

        group = prepared["group"]
        inputs = {
            tid: {"depends_on": item["depends_on"], "files": prepared["package"]["items"][tid]["files"]}
            for tid, item in group["items"].items()
        }
        lean_merge = roster.merge.adapter != "mock" and _lean_coord_enabled()
        if roster.merge.adapter == "mock" or lean_merge:
            graph = {tid: item["depends_on"] for tid, item in inputs.items()}
            result = {
                "order": list(TopologicalSorter(graph).static_order()),
                "summary": (
                    "确定性 Kahn 拓扑合流（0-Token）"
                    if lean_merge
                    else "Mock 合流按子项依赖排列。"
                ),
            }
        else:
            with self.workers.role(project, "merge"):
                result = calls.call(
                    roster.merge,
                    "为全部已批子项生成符合依赖的集成顺序和对接说明。"
                    '返回 {"order":["子项 ID"],"summary":"对接说明"}。禁止添加子项或修改产物。',
                    {"group_id": group["group_id"], "items": inputs, "bindings": prepared["package"]["bindings"]},
                )
        order = result.get("order")
        if (
            not isinstance(order, list)
            or len(order) != len(inputs)
            or any(not isinstance(tid, str) or tid not in inputs for tid in order)
            or len(set(order)) != len(order)
        ):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "合流 AI 必须列出全部已批子项，每项一次。")
        positions = {tid: index for index, tid in enumerate(order)}
        if any(positions[dep] >= positions[tid] for tid in order for dep in inputs[tid]["depends_on"]):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "合流 AI 的执行顺序违反依赖。")
        return {
            "package_sha256": prepared["package_sha256"],
            "merge_ai": {
                "model": "deterministic-lean" if lean_merge else (roster.merge.model or roster.merge.provider),
                "order": order,
                "summary": calls.note(result.get("summary")),
            },
        }

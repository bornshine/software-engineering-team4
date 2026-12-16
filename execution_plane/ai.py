"""L3 Execution AI roster, structured model calls, asset materialization, and AI runner.

This module owns all L3 AI execution responsibilities previously embedded in orchestrator/engine.py
and orchestrator/execution_ai.py, importing exclusively from se_contracts and se_llm.
"""

from __future__ import annotations

from base64 import b64decode
from dataclasses import dataclass, field
from graphlib import TopologicalSorter
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from pydantic import ConfigDict, Field, ValidationError, field_validator, model_validator

from se_contracts.budget import BudgetGuard
from se_contracts.hashing import compute_file_sha256
from se_contracts.model_pool import (
    ERR_MOCK_NOT_EXPLICIT,
    PoolModeError,
    from_l3_roster,
    normalize_mode,
)
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from se_contracts.write_scope import is_path_allowed
from se_llm.cli_client import RUNTIME_DEFAULT_ENV_KEYS, CliLlmClient, resolve_cli_executable
from se_llm.http_client import (
    DEFAULT_MAGPIE_API_BASE,
    HttpLlmClient,
    extract_usage_and_cost,
    is_retryable_http_error,
    is_loopback_url,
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

from .asset_synth import materialize_assets
from .config import Discipline, Identifier, Policy

DISCIPLINES = ("system", "narrative", "art", "audio")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CALL_TIMEOUT = 150
MAX_CALL_TIMEOUT = 180
MAX_CALL_ATTEMPTS = 3
API_PROVIDERS = {"openai", "deepseek", "google", "anthropic", "compatible", "magpie"}
CLI_PROVIDERS = {"agy-cli", "codex-cli", "claude-cli", "gemini-cli"}
logger = logging.getLogger("execution_plane.ai")


def _is_reserved_windows_name(part: str) -> bool:
    if hasattr(os.path, "isreserved"):
        return bool(os.path.isreserved(part))
    return PureWindowsPath(part).is_reserved()


class Model(Policy):
    adapter: Literal["api", "cli", "mock"] = "api"
    provider: Literal[
        "openai",
        "deepseek",
        "google",
        "anthropic",
        "compatible",
        "magpie",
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
    timeout_sec: int = Field(default=CALL_TIMEOUT, ge=1, le=MAX_CALL_TIMEOUT)
    max_attempts: int = Field(default=1, ge=1, le=MAX_CALL_ATTEMPTS)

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
        if not self.model or not self.access_key():
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", f"请填写模型并在服务端设置 {self.api_key_env}。")
        if self.provider == "compatible" and not self.api_base:
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", "兼容服务需要填写 API Base URL。")

    def access_key(self):
        found = (self.api_key or "").strip() or os.environ.get(self.api_key_env, "").strip()
        if found:
            return found
        if self.provider == "magpie":
            return os.environ.get("MAGPIE_API_KEY", "").strip() or "magpie"
        if is_loopback_url(self.api_base):
            return "magpie"
        return ""

    def credential_target(self):
        return self.adapter, self.provider, self.api_base, self.api_key_env

    def public_settings(self):
        return self.model_dump(mode="json", exclude={"api_key"})


class Producer(Model):
    id: Identifier
    discipline: Discipline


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
        self.validate_pool()
        return self

    def effective_mode(self) -> str:
        """Unified ``live``/``mock`` mode actually in force for this roster."""
        if self.mode == "mock":
            return "mock"
        return "mock" if any(agent.adapter == "mock" for agent in self.models().values()) else "live"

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
        return cls(
            producers=[Producer(id=kind, discipline=kind) for kind in DISCIPLINES],
            reviewers={kind: Model() for kind in DISCIPLINES},
            dispatch=Model(),
            merge=Model(),
        )

    def models(self):
        return {
            **{f"producer:{agent.id}": agent for agent in self.producers},
            **{f"reviewer:{kind}": agent for kind, agent in self.reviewers.items()},
            "dispatch": self.dispatch,
            "merge": self.merge,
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
        }

    def keep_existing_keys(self, previous):
        previous_models = previous.models()
        for role, agent in self.models().items():
            old = previous_models.get(role)
            if agent.api_key is None and old and old.credential_target() == agent.credential_target():
                agent.api_key = old.api_key

    def ensure_ready(self):
        for agent in self.models().values():
            agent.check_ready()


def validate_model_settings(schema, payload):
    try:
        return schema.model_validate(payload)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        raise OrchestratorError("ERR_EXEC_AI_CONFIG", "执行 AI 配置无效。", {"fields": errors}) from exc


def validated_roster(payload):
    return validate_model_settings(Roster, payload)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


@dataclass
class Calls:
    guard: BudgetGuard
    count: int = 0
    cost: float = 0.0
    opener: object | None = None
    last_error: dict | None = None
    last_used_fallback: bool = False
    last_model_used: str = ""

    def _resolve_opener(self, url: str):
        if self.opener is not None:
            return self.opener
        if is_loopback_url(url):
            return build_opener(ProxyHandler({}), NoRedirect())
        return build_opener(NoRedirect())

    def call(self, spec: Model, instructions: str, context: dict) -> dict:
        spec.check_ready()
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
        self.last_model_used = spec.model or spec.provider
        fallback = None
        fallback_name = (spec.fallback_model or "").strip()
        if fallback_name and fallback_name != spec.model:
            try:
                fallback = spec.model_copy(update={"model": fallback_name})
            except Exception:
                fallback = None
        try:
            return self._call_primary(spec, instructions, context, attempts=spec.max_attempts)
        except OrchestratorError as primary_exc:
            if fallback is None:
                self.last_error = self._error_entry(
                    primary_exc, spec, attempts=spec.max_attempts, fallback_attempted=False
                )
                logger.warning(
                    "模型调用失败 [model=%s attempts=%s timeout=%ss]: %s",
                    spec.model,
                    spec.max_attempts,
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
            try:
                return self._call_primary(fallback, instructions, context, attempts=1)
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
                    merged, fallback, attempts=1, fallback_attempted=True
                )
                logger.error(
                    "模型 %s 与备用模型 %s 均调用失败: %s",
                    spec.model,
                    fallback_name,
                    merged.message,
                )
                raise merged from None

    def _call_primary(self, spec: Model, instructions: str, context: dict, *, attempts: int) -> dict:
        if spec.adapter == "cli":
            return self._call_cli(spec, instructions, context, attempts=attempts)
        if spec.adapter != "api":
            raise ValueError("Mock roles use the execution workflow's deterministic results")
        return self._call_api(spec, instructions, context, attempts=attempts)

    def _error_entry(self, exc: BaseException, spec: Model, *, attempts: int, fallback_attempted: bool) -> dict:
        message = exc.message if isinstance(exc, OrchestratorError) else str(exc)
        return {
            "error_code": exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__,
            "message": self.guard.redact_text(message)[:500],
            "details": self.guard.redact_obj(exc.details) if isinstance(exc, OrchestratorError) else {},
            "model": spec.model,
            "attempts": attempts,
            "timeout_seconds": getattr(spec, "timeout_sec", CALL_TIMEOUT),
            "fallback_attempted": fallback_attempted,
        }

    def _call_api(self, spec: Model, instructions: str, context: dict, *, attempts: int) -> dict:
        secret = spec.access_key()
        base = spec.api_base or {
            "magpie": os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE,
            "openai": "https://api.openai.com/v1",
            "deepseek": "https://api.deepseek.com/v1",
        }.get(spec.provider)
        client = HttpLlmClient(provider=spec.provider, model=spec.model, api_base=base)
        include_temp = True
        include_rf = True
        prompt_user = json.dumps(context, ensure_ascii=False)
        raw_bytes = b""
        protocol = "openai_compat"
        timeout = clamp_http_timeout(
            spec.timeout_sec, default=CALL_TIMEOUT, minimum=1.0, maximum=MAX_CALL_TIMEOUT
        )
        total_attempts = max(1, min(int(attempts), MAX_CALL_ATTEMPTS))
        attempt = 0
        rebuilds = 0
        while attempt < total_attempts:
            attempt += 1
            request, protocol = client.build_request(
                secret,
                instructions,
                prompt_user,
                include_response_format=include_rf,
                include_temperature=include_temp,
            )
            target = urlsplit(request.full_url)
            if (
                protocol == "openai_compat"
                and spec.model == "qwen3.8-flash"
                and (target.hostname or "").endswith(".maas.aliyuncs.com")
                and target.path == "/compatible-mode/v1/chat/completions"
            ):
                payload = json.loads(request.data)
                payload["enable_thinking"] = False
                request.data = json.dumps(payload).encode("utf-8")
            self.count += 1
            try:
                with self._resolve_opener(request.full_url).open(request, timeout=timeout) as response:
                    raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
                break
            except HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:320]
                except Exception:
                    pass
                try:
                    exc.close()
                except Exception:
                    pass
                low = detail.lower()
                rebuilt = False
                if exc.code == 400 and protocol == "openai_compat":
                    if include_temp and "temperature" in low:
                        include_temp = False
                        rebuilt = True
                    if include_rf and any(k in low for k in ("response_format", "json_object", "unsupported", "invalid")):
                        if "temperature" not in low or "response_format" in low or "json_object" in low:
                            include_rf = False
                            rebuilt = True
                if rebuilt and rebuilds < 2:
                    rebuilds += 1
                    attempt -= 1
                    continue
                if is_retryable_http_error(exc) and attempt < total_attempts:
                    logger.warning(
                        "执行 AI 请求第 %s/%s 次失败 [model=%s]: HTTP %s，将重试。",
                        attempt,
                        total_attempts,
                        spec.model,
                        exc.code,
                    )
                    continue
                raise OrchestratorError(
                    "ERR_EXEC_AI_PROVIDER",
                    f"模型 {spec.model} 的网关返回 HTTP {exc.code}。",
                    {
                        "reason": "http_error",
                        "upstream_status": exc.code,
                        "attempts": attempt,
                        "timeout_seconds": timeout,
                        "model": spec.model,
                    },
                ) from None
            except (OSError, HTTPException) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                is_timeout = isinstance(cause, TimeoutError)
                if is_retryable_http_error(exc) and attempt < total_attempts:
                    logger.warning(
                        "执行 AI 请求第 %s/%s 次失败 [model=%s]: %s，将重试。",
                        attempt,
                        total_attempts,
                        spec.model,
                        "timeout" if is_timeout else "connection_error",
                    )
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
        if len(raw_bytes) > MAX_RESPONSE_BYTES:
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"模型 {spec.model} 的响应超过读取上限。",
                {
                    "reason": "body_too_large",
                    "max_bytes": MAX_RESPONSE_BYTES,
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                },
            )
        try:
            raw = json.loads(raw_bytes)
            if not isinstance(raw, dict):
                raise ValueError("expected object")
            _, _, cost = extract_usage_and_cost(raw, protocol, spec.model)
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
        choices = raw.get("choices")
        if (
            protocol == "openai_compat"
            and isinstance(choices, list)
            and choices
            and isinstance(choices[0], dict)
            and choices[0].get("finish_reason") == "length"
        ):
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"模型 {spec.model} 的输出达到长度上限，结果不完整。",
                {
                    "reason": "output_truncated",
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                },
            )
        try:
            result = json.loads(client.extract_content(raw, protocol))
            if not isinstance(result, dict):
                raise ValueError("expected object")
            return result
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"模型 {spec.model} 没有返回可解析的 JSON 对象。",
                {
                    "reason": "invalid_model_json",
                    "attempts": attempt,
                    "timeout_seconds": timeout,
                    "model": spec.model,
                },
            ) from None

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
        total_attempts = max(1, min(int(attempts), MAX_CALL_ATTEMPTS))
        last_message = ""
        for attempt in range(1, total_attempts + 1):
            with TemporaryDirectory(prefix="se-exec-cli-") as folder:
                result = worker.invoke(
                    "execution",
                    f"{instructions}\n仅返回结果数据，不执行命令或访问文件。",
                    context,
                    timeout_sec=int(timeout),
                    cwd=folder,
                )
            self.count += result.calls_used
            self.cost += 0.1 * result.calls_used
            if result.ok and isinstance(result.payload, dict):
                return result.payload
            last_message = result.error_message or f"{spec.provider} 调用失败或未返回 JSON 对象。"
            if attempt < total_attempts:
                logger.warning(
                    "CLI 模型请求第 %s/%s 次失败 [%s]: %s，将重试。",
                    attempt,
                    total_attempts,
                    spec.provider,
                    last_message[:200],
                )
                continue
            reason = "timeout" if "超时" in last_message else "cli_error"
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
        return self.guard.redact_text(value.strip()[:2000])


class ProjectWorkers:
    def __init__(self):
        self._producer_locks = {}
        self._role_locks = {}
        self._last_producer = {}
        self._lock = Lock()

    def reserve(self, project, roster, discipline, preferred=None):
        with self._lock:
            target_discipline = discipline
            options = [spec for spec in roster.producers if spec.discipline == target_discipline]
            if not options and target_discipline == "tech":
                # TECH-001 bootstrap group routes to a system producer when no dedicated tech producer is listed
                target_discipline = "system"
                options = [spec for spec in roster.producers if spec.discipline == target_discipline]
            key = (project, target_discipline)
            start = next((index + 1 for index, spec in enumerate(options) if spec.id == self._last_producer.get(key)), 0)
            choices = options[start:] + options[:start]
            choices.sort(key=lambda spec: spec.id != preferred)
            for spec in choices:
                lock = self._producer_locks.setdefault((project, spec.id), Lock())
                if lock.acquire(blocking=False):
                    self._last_producer[key] = spec.id
                    return spec, lock
        raise OrchestratorError("ERR_EXEC_CONFLICT", "此工种的执行 AI 正忙，请稍后重试。")

    def role(self, project, role):
        with self._lock:
            return self._role_locks.setdefault((project, role), Lock())


def materialize(result: dict, context: dict, root: Path, *, enable_asset_synth: bool = True) -> ArtifactManifest:
    files = result.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 100:
        raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "模型必须返回 1 至 100 个产物文件。")
    written, paths = [], set()
    for entry in files:
        path = entry.get("path") if isinstance(entry, dict) else None
        parts = PurePosixPath(path).parts if isinstance(path, str) else ()
        if (
            not parts
            or len(path) > 384
            or "\\" in path
            or path != "/".join(parts)
            or any(
                part.endswith((".", " "))
                or _is_reserved_windows_name(part)
                or any(ord(char) < 32 or char in '<>"|?*' for char in part)
                for part in parts
            )
            or path.casefold() in paths
            or not is_path_allowed(path, context["writable_paths"])
        ):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "模型产物包含重复、无效或越界路径。")
        paths.add(path.casefold())
        text = entry.get("content")
        encoded = entry.get("base64")
        try:
            if isinstance(text, str) and encoded is None:
                data = text.replace("\r\n", "\n").encode("utf-8")
            elif isinstance(encoded, str) and text is None:
                data = b64decode(encoded, validate=True)
            else:
                raise ValueError("expected one representation")
            dest = root / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            written.append(ArtifactFile(path=path, sha256=compute_file_sha256(dest)))
        except (OSError, ValueError) as exc:
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", f"无法写入模型产物 {path}。") from exc
    manifest = ArtifactManifest(
        task_id=context["task_id"],
        attempt=int(context.get("attempt", 1)),
        files=written,
    )
    # Deterministic ART/AUD asset synthesizer: if the LLM only emitted index.yaml (no SVG/WAV binaries),
    # synthesize L1-compliant SVG/WAV files from the declared intent automatically.
    kind = str(context.get("kind") or "")
    if enable_asset_synth and kind in ("ART", "AUD"):
        has_binary = any(f.path.lower().endswith((".svg", ".png", ".wav")) for f in manifest.files)
        if not has_binary:
            manifest = materialize_assets(kind=kind, ctx=context, workdir=root, manifest=manifest)
    return manifest


class ExecutionAiRunner:
    """Encapsulates L3 live AI execution (dispatch / submit / candidate) outside L2 orchestrator."""

    def __init__(self, guard: BudgetGuard) -> None:
        self.guard = guard
        self.workers = ProjectWorkers()
        self._inflight: dict = {}
        self._lock = Lock()

    def test_connection(self, body: dict, *, force_mock: bool = False) -> dict:
        spec = validate_model_settings(Model, body)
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
            needed = int((roster.dispatch if action == "dispatch" else roster.merge).adapter != "mock")
        with self._lock:
            if key in self._inflight:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "此执行操作正在调用模型，请稍后刷新。")
            pending = sum(count for entry, count in self._inflight.items() if entry[0] == project_id)
            allowed, reason = self.guard.can_dispatch(budget_model, pending_calls=pending + needed)
            if not allowed or (budget_model.per_attempt_call_cap and needed > budget_model.per_attempt_call_cap):
                raise OrchestratorError("ERR_EXEC_CONFLICT", reason or "单次尝试的调用预算不足。")
            self._inflight[key] = needed
        return key

    def release_inflight(self, key: tuple) -> None:
        with self._lock:
            self._inflight.pop(key, None)

    def run_prepared(self, produce_fn, session, bundle, action: str, prepared: dict, calls: Calls) -> dict:
        roster: Roster = prepared["roster"]
        project = session.project_id
        if action == "submit":
            item = prepared["item"]
            kind = item["discipline"]
            preferred = prepared["group"].get("dispatch_ai", {}).get("assignments", {}).get(item["task_id"])
            agent, slot = self.workers.reserve(project, roster, kind, preferred)
            try:
                artifact = produce_fn(
                    session,
                    bundle,
                    prepared["group"],
                    item,
                    prepared["budget"],
                    agent=agent,
                    reviewer=roster.reviewer_for(kind),
                    calls=calls,
                    review_lock=self.workers.role(project, f"review:{kind}"),
                )
            finally:
                slot.release()
            return {"artifact": artifact, "input_sha256": prepared["input_sha256"]}

        if action == "dispatch":
            if roster.dispatch.adapter == "mock":
                first = prepared["groups"][0]
                result = {
                    "group_id": first["group_id"],
                    "reason": "Mock 分派选择首个就绪组。",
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
                    result = calls.call(
                        roster.dispatch,
                        "从符合规则的候选执行组中选一个，将该组每项任务分配给同工种执行 AI。"
                        '返回 {"group_id":"...","reason":"...","assignments":{"任务 ID":"执行 AI ID"}}。',
                        {
                            "project_id": project,
                            "spec_version": session.spec_version,
                            "groups": prepared["groups"],
                            "producers": [{"id": agent.id, "discipline": agent.discipline} for agent in roster.producers],
                        },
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
                    "model": roster.dispatch.model or roster.dispatch.provider,
                    "reason": calls.note(result.get("reason")),
                    "assignments": assignments,
                },
            }

        group = prepared["group"]
        inputs = {
            tid: {"depends_on": item["depends_on"], "files": prepared["package"]["items"][tid]["files"]}
            for tid, item in group["items"].items()
        }
        if roster.merge.adapter == "mock":
            graph = {tid: item["depends_on"] for tid, item in inputs.items()}
            result = {"order": list(TopologicalSorter(graph).static_order()), "summary": "Mock 合流按子项依赖排列。"}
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
                "model": roster.merge.model or roster.merge.provider,
                "order": order,
                "summary": calls.note(result.get("summary")),
            },
        }

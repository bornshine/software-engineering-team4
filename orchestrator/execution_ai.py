"""Project execution roster and structured model calls."""

from __future__ import annotations

import json
import os
from base64 import b64decode
from contextlib import nullcontext
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from pydantic import Field, ValidationError, field_validator, model_validator

from .asset_synth import materialize_assets
from .budget_guard import BudgetGuard
from .execution_config import Discipline, Identifier, Policy
from .handoff_loader import compute_file_sha256
from .schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from .workers.api_worker import (
    DEFAULT_MAGPIE_API_BASE,
    ApiWorker,
    extract_usage_and_cost,
    get_local_gateway_semaphore,
    is_loopback_url,
)
from .workers.cli_worker import RUNTIME_DEFAULT_ENV_KEYS, extract_json_object, resolve_cli_executable
from .workspace_manager import is_path_allowed


DISCIPLINES = ("system", "narrative", "art", "audio")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CALL_TIMEOUT = 150
API_PROVIDERS = {"magpie", "openai", "deepseek", "google", "anthropic", "compatible"}
CLI_PROVIDERS = {"codex-cli", "claude-cli", "gemini-cli"}


class Model(Policy):
    adapter: Literal["api", "cli", "mock"] = "api"
    provider: Literal["magpie", "openai", "deepseek", "google", "anthropic", "compatible", "codex-cli", "claude-cli", "gemini-cli", "mock"] = "openai"
    model: str = Field(default="", max_length=128, pattern=r"^[a-zA-Z0-9._/:-]*$")
    api_base: str = Field(default="", max_length=2048)
    api_key_env: str = Field(default="OPENAI_API_KEY", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    api_key: str | None = Field(default=None, max_length=4096, repr=False)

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
        if (not url.hostname or url.username or url.password or url.query or url.fragment
                or (url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}))
                or any(char.isspace() for char in value)):
            raise ValueError("API 地址必须使用 HTTPS，本地服务可使用回环 HTTP")
        _ = url.port
        return value.rstrip("/")

    def is_local_gateway(self):
        return self.adapter == "api" and (self.provider == "magpie" or is_loopback_url(self.api_base))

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
    mode: Literal["mock", "api"] = "mock"
    producers: list[Producer] = Field(min_length=4, max_length=10)
    reviewers: dict[Discipline, Model]
    dispatch: Model
    merge: Model

    @model_validator(mode="after")
    def roles(self):
        if {agent.discipline for agent in self.producers} != set(DISCIPLINES):
            raise ValueError("程序、叙事、美术和音频各需至少一个执行 AI")
        if len({agent.id for agent in self.producers}) != len(self.producers):
            raise ValueError("执行 AI 的 ID 必须唯一")
        if set(self.reviewers) != set(DISCIPLINES):
            raise ValueError("每个工种恰需一个验收 AI")
        return self

    @classmethod
    def defaults(cls):
        return cls(producers=[Producer(id=kind, discipline=kind) for kind in DISCIPLINES],
                   reviewers={kind: Model() for kind in DISCIPLINES}, dispatch=Model(), merge=Model())

    def models(self):
        return {
            **{f"producer:{agent.id}": agent for agent in self.producers},
            **{f"reviewer:{kind}": agent for kind, agent in self.reviewers.items()},
            "dispatch": self.dispatch, "merge": self.merge,
        }

    def public_settings(self):
        return {
            "mode": self.mode,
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

    def _resolve_opener(self, url: str):
        if self.opener is not None:
            return self.opener
        if is_loopback_url(url):
            return build_opener(ProxyHandler({}), NoRedirect())
        return build_opener(NoRedirect())

    def call(self, spec: Model, instructions: str, context: dict) -> dict:
        spec.check_ready()
        if spec.adapter == "cli":
            return self._call_cli(spec, instructions, context)
        if spec.adapter != "api":
            raise ValueError("Mock roles use the execution workflow's deterministic results")
        secret = spec.access_key()
        base = spec.api_base or {
            "magpie": os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE,
            "openai": "https://api.openai.com/v1",
            "deepseek": "https://api.deepseek.com/v1",
        }.get(spec.provider)
        worker = ApiWorker("execution", provider=spec.provider, model=spec.model, api_base=base)
        include_rf = True
        include_temp = True
        user_json = json.dumps(context, ensure_ascii=False)
        raw_bytes = b""
        protocol = "openai_compat"
        for _ in range(3):
            request, protocol = worker._build_http_request(
                secret,
                instructions,
                user_json,
                include_response_format=include_rf,
                include_temperature=include_temp,
            )
            target = urlsplit(request.full_url)
            if (protocol == "openai_compat" and spec.model == "qwen3.8-flash"
                    and (target.hostname or "").endswith(".maas.aliyuncs.com")
                    and target.path == "/compatible-mode/v1/chat/completions"):
                payload = json.loads(request.data)
                payload["enable_thinking"] = False
                request.data = json.dumps(payload).encode("utf-8")
            self.count += 1
            opener = self._resolve_opener(request.full_url)
            guard = get_local_gateway_semaphore() if (self.opener is None and is_loopback_url(request.full_url)) else nullcontext()
            try:
                with guard:
                    with opener.open(request, timeout=CALL_TIMEOUT) as response:
                        raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
                break
            except HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:320]
                except Exception:
                    pass
                exc.close()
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
                if rebuilt:
                    continue
                raise OrchestratorError("ERR_EXEC_AI_PROVIDER", f"模型 {spec.model} 的网关返回 HTTP {exc.code}。",
                                        {"reason": "http_error", "upstream_status": exc.code}) from None
            except (OSError, HTTPException) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                if isinstance(cause, TimeoutError):
                    raise OrchestratorError("ERR_EXEC_AI_PROVIDER", f"模型 {spec.model} 在 {CALL_TIMEOUT} 秒内未响应。",
                                            {"reason": "timeout", "timeout_seconds": CALL_TIMEOUT}) from None
                raise OrchestratorError("ERR_EXEC_AI_PROVIDER", f"无法连接模型 {spec.model} 的网关。",
                                        {"reason": "connection_error"}) from None
        if len(raw_bytes) > MAX_RESPONSE_BYTES:
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", f"模型 {spec.model} 的响应超过读取上限。",
                                    {"reason": "body_too_large", "max_bytes": MAX_RESPONSE_BYTES})
        try:
            raw = json.loads(raw_bytes)
            if not isinstance(raw, dict):
                raise ValueError("expected object")
            _, _, cost = extract_usage_and_cost(raw, protocol, spec.model)
        except (ValueError, TypeError, AttributeError, OverflowError):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", f"模型 {spec.model} 的网关响应 JSON 结构无效。",
                                    {"reason": "invalid_gateway_json"}) from None
        self.cost += cost
        choices = raw.get("choices")
        if (protocol == "openai_compat" and isinstance(choices, list) and choices
                and isinstance(choices[0], dict) and choices[0].get("finish_reason") == "length"):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", f"模型 {spec.model} 的输出达到长度上限，结果不完整。",
                                    {"reason": "output_truncated"})
        try:
            content = worker._extract_content(raw, protocol)
            try:
                result = json.loads(content)
            except ValueError:
                result = extract_json_object(content)
            if not isinstance(result, dict):
                raise ValueError("expected object")
            return result
        except (ValueError, KeyError, IndexError, AttributeError, TypeError):
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", f"模型 {spec.model} 没有返回可解析的 JSON 对象。",
                                    {"reason": "invalid_model_json"}) from None

    def _call_cli(self, spec, instructions, context):
        from deliberation.adapters.cli_adapter import CliRuntimeAdapter

        worker = CliRuntimeAdapter("execution", runtime=spec.provider, model=spec.model,
                                   api_key_env=RUNTIME_DEFAULT_ENV_KEYS[spec.provider][0],
                                   api_key=spec.access_key())
        with TemporaryDirectory(prefix="se-exec-cli-") as folder:
            result = worker.invoke("execution", f"{instructions}\n仅返回结果数据，不执行命令或访问文件。",
                                   context, timeout_sec=CALL_TIMEOUT, cwd=folder)
        self.count += result.calls_used
        self.cost += 0.1 * result.calls_used
        if not result.ok or not isinstance(result.payload, dict):
            raise OrchestratorError("ERR_EXEC_AI_PROVIDER", f"{spec.provider} 调用失败或未返回 JSON 对象。")
        return result.payload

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
            key = (project, discipline)
            options = [spec for spec in roster.producers if spec.discipline == discipline]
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


def materialize(result: dict, context: dict, root: Path) -> ArtifactManifest:
    files = result.get("files")
    if not isinstance(files, list) or not 1 <= len(files) <= 100:
        raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "模型必须返回 1 至 100 个产物文件。")
    written, paths = [], set()
    for entry in files:
        path = entry.get("path") if isinstance(entry, dict) else None
        parts = PurePosixPath(path).parts if isinstance(path, str) else ()
        if (not parts or len(path) > 384 or "\\" in path or path != "/".join(parts) or any(
            part.endswith((".", " ")) or PureWindowsPath(part).is_reserved() or any(ord(char) < 32 or char in '<>"|?*' for char in part)
            for part in parts
        ) or path.casefold() in paths or not is_path_allowed(path, context["writable_paths"])):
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
            with dest.open("xb") as stream:
                stream.write(data)
        except (OSError, ValueError) as exc:
            raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "模型产物的文件格式或路径无效。") from exc
        written.append(ArtifactFile(path=path, sha256=compute_file_sha256(dest)))
    if str(context.get("kind") or "").upper() in ("ART", "AUD") and any(
        af.path.endswith(("index.yaml", "index.json")) for af in written
    ):
        written = materialize_assets(context, root, written)
    return ArtifactManifest(task_id=context["task_id"], attempt=context["attempt"], files=written)

"""Project execution roster and structured model calls."""

from __future__ import annotations

import json
import os
from base64 import b64decode
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from pydantic import Field, ValidationError, field_validator, model_validator

from .budget_guard import BudgetGuard
from .execution_config import Discipline, Identifier, Policy
from .handoff_loader import compute_file_sha256
from .schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from .workers.api_worker import ApiWorker, extract_usage_and_cost
from .workspace_manager import is_path_allowed


DISCIPLINES = ("system", "narrative", "art", "audio")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CALL_TIMEOUT = 45


class Model(Policy):
    provider: Literal["openai", "deepseek", "google", "anthropic", "compatible"] = "openai"
    model: str = Field(default="", max_length=128, pattern=r"^[a-zA-Z0-9._/:-]*$")
    api_base: str = Field(default="", max_length=2048)
    api_key_env: str = Field(default="OPENAI_API_KEY", pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")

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

    def check_ready(self):
        if not self.model or not os.environ.get(self.api_key_env, "").strip():
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", f"请填写模型并在服务端设置 {self.api_key_env}。")
        if self.provider == "compatible" and not self.api_base:
            raise OrchestratorError("ERR_EXEC_AI_CONFIG", "兼容服务需要填写 API Base URL。")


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

    def ensure_ready(self):
        if self.mode == "api":
            for agent in [*self.producers, *self.reviewers.values(), self.dispatch, self.merge]:
                agent.check_ready()


def validated_roster(payload):
    try:
        roster = Roster.model_validate(payload)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        raise OrchestratorError("ERR_EXEC_AI_CONFIG", "执行 AI 配置无效。", {"fields": errors}) from exc
    roster.ensure_ready()
    return roster


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


@dataclass
class Calls:
    guard: BudgetGuard
    count: int = 0
    cost: float = 0.0
    opener: object = field(default_factory=lambda: build_opener(NoRedirect()))

    def call(self, spec: Model, instructions: str, context: dict) -> dict:
        spec.check_ready()
        secret = os.environ.get(spec.api_key_env, "").strip()
        base = spec.api_base or {"openai": "https://api.openai.com/v1", "deepseek": "https://api.deepseek.com/v1"}.get(spec.provider)
        worker = ApiWorker("execution", provider=spec.provider, model=spec.model, api_base=base)
        request, protocol = worker._build_http_request(secret, instructions, json.dumps(context, ensure_ascii=False))
        self.count += 1
        try:
            with self.opener.open(request, timeout=CALL_TIMEOUT) as response:
                raw_bytes = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raise ValueError("response limit")
            raw = json.loads(raw_bytes)
            _, _, cost = extract_usage_and_cost(raw, protocol, spec.model)
            self.cost += cost
            result = json.loads(worker._extract_content(raw, protocol))
            if not isinstance(result, dict):
                raise ValueError("expected object")
            return result
        except HTTPError as exc:
            exc.close()
            reason = f"HTTP {exc.code}"
        except (OSError, ValueError, KeyError, IndexError, AttributeError, TypeError):
            reason = "连接失败、响应超限或返回格式无效"
        raise OrchestratorError("ERR_EXEC_AI_PROVIDER", f"模型 {spec.model} 调用失败：{reason}。")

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
    return ArtifactManifest(task_id=context["task_id"], attempt=context["attempt"], files=written)

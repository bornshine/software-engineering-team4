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
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from pydantic import Field, ValidationError, field_validator, model_validator

from se_contracts.budget import BudgetGuard
from se_contracts.hashing import compute_file_sha256
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from se_contracts.write_scope import is_path_allowed
from se_llm.cli_client import RUNTIME_DEFAULT_ENV_KEYS, CliLlmClient, resolve_cli_executable
from se_llm.http_client import (
    DEFAULT_MAGPIE_API_BASE,
    HttpLlmClient,
    extract_usage_and_cost,
    is_loopback_url,
)

from .asset_synth import materialize_assets
from .config import Discipline, Identifier, Policy

DISCIPLINES = ("system", "narrative", "art", "audio")
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CALL_TIMEOUT = 150
API_PROVIDERS = {"openai", "deepseek", "google", "anthropic", "compatible", "magpie"}
CLI_PROVIDERS = {"agy-cli", "codex-cli", "claude-cli", "gemini-cli"}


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
    mode: Literal["mock", "api"] = "mock"
    producers: list[Producer] = Field(min_length=4, max_length=12)
    reviewers: dict[Discipline, Model]
    dispatch: Model
    merge: Model

    @model_validator(mode="after")
    def roles(self):
        present = {agent.discipline for agent in self.producers}
        if not set(DISCIPLINES).issubset(present):
            raise ValueError("程序、叙事、美术和音频各需至少一个执行 AI")
        if len({agent.id for agent in self.producers}) != len(self.producers):
            raise ValueError("执行 AI 的 ID 必须唯一")
        if not set(DISCIPLINES).issubset(set(self.reviewers)):
            raise ValueError("每个工种恰需一个验收 AI")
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
        if isinstance(context, dict):
            tp_raw = context.get("tech_profile")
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
                except Exception:
                    pass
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
        client = HttpLlmClient(provider=spec.provider, model=spec.model, api_base=base)
        include_temp = True
        include_rf = True
        prompt_user = json.dumps(context, ensure_ascii=False)
        raw_bytes = b""
        protocol = "openai_compat"
        for _ in range(3):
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
                with self._resolve_opener(request.full_url).open(request, timeout=CALL_TIMEOUT) as response:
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
                if exc.code == 400 and protocol == "openai_compat":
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
                raise OrchestratorError(
                    "ERR_EXEC_AI_PROVIDER",
                    f"模型 {spec.model} 的网关返回 HTTP {exc.code}。",
                    {"reason": "http_error", "upstream_status": exc.code},
                ) from None
            except (OSError, HTTPException) as exc:
                cause = exc.reason if isinstance(exc, URLError) else exc
                if isinstance(cause, TimeoutError):
                    raise OrchestratorError(
                        "ERR_EXEC_AI_PROVIDER",
                        f"模型 {spec.model} 在 {CALL_TIMEOUT} 秒内未响应。",
                        {"reason": "timeout", "timeout_seconds": CALL_TIMEOUT},
                    ) from None
                raise OrchestratorError(
                    "ERR_EXEC_AI_PROVIDER",
                    f"无法连接模型 {spec.model} 的网关。",
                    {"reason": "connection_error"},
                ) from None
        if len(raw_bytes) > MAX_RESPONSE_BYTES:
            raise OrchestratorError(
                "ERR_EXEC_AI_RESPONSE",
                f"模型 {spec.model} 的响应超过读取上限。",
                {"reason": "body_too_large", "max_bytes": MAX_RESPONSE_BYTES},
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
                {"reason": "invalid_gateway_json"},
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
                {"reason": "output_truncated"},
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
                {"reason": "invalid_model_json"},
            ) from None

    def _call_cli(self, spec: Model, instructions: str, context: dict) -> dict:
        worker = CliLlmClient(
            runtime=spec.provider,
            model=spec.model,
            api_key_env=RUNTIME_DEFAULT_ENV_KEYS[spec.provider][0],
            api_key=spec.access_key(),
        )
        with TemporaryDirectory(prefix="se-exec-cli-") as folder:
            result = worker.invoke(
                "execution",
                f"{instructions}\n仅返回结果数据，不执行命令或访问文件。",
                context,
                timeout_sec=CALL_TIMEOUT,
                cwd=folder,
            )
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

"""Model registry for the L2 modular-DAG architect (``ROLE_DAG_ARCHITECT``).

The DAG architect is an orchestrator-side role: it receives the handoff bundle
(策划案 / GDD / 约束) and returns the module-oriented architecture plan.  Its model
is chosen from the unified model pool (``orch::ROLE_DAG_ARCHITECT``) and can be
hot-swapped from the Studio model centre, independently from the independent
QA verifier (``ROLE_QA_INTEG``) and from L3 execution workers.

This module owns:
- ``ArchitectModelRegistry``: persisted planner settings (``_architect_settings.json``),
  public snapshot (secrets stripped), ``apply_settings`` / ``test_connection`` and
  ``get_planner_config`` used by ``OrchestratorEngine._plan_and_compile_architecture``.
- ``CliArchitectClient``: thin adapter over ``se_llm.CliLlmClient`` exposing the same
  ``call_json(system_prompt, user_prompt, *, timeout_sec, temperature, max_tokens,
  max_attempts) -> (payload, prompt_tokens, completion_tokens, cost)`` contract that
  ``orchestrator.architecture_planner.plan_architecture`` expects from HTTP clients.
- ``CompositeOrchestratorRegistry``: fan-out registry exposed to L1 (deliberation) /
  Studio so both orchestrator roles can be inspected and hot-applied together.
"""

from __future__ import annotations

import json
import logging
import os
import threading

logger = logging.getLogger(__name__)
from pathlib import Path
from typing import Any, Dict, Optional

from se_contracts.model_pool import (
    ERR_MOCK_NOT_EXPLICIT,
    ERR_SLOT_INVALID,
    PoolModeError,
    normalize_mode,
    normalize_model_bare_name,
)
from se_contracts.state_owner import atomic_write_text
from se_llm import CliLlmClient, HttpLlmClient, detect_local_runtimes
from se_llm.http_client import (
    DEFAULT_MAGPIE_API_BASE,
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    is_loopback_url,
    normalize_http_provider,
)

from orchestrator.architecture_planner import (
    ARCHITECT_REASONING_EFFORTS,
    DEFAULT_ARCHITECT_CONFIG,
    normalize_arch_config,
    normalize_reasoning_effort,
)

ARCHITECT_ROLE = "ROLE_DAG_ARCHITECT"
ARCHITECT_DEFAULT_TIMEOUT_SEC = 120
ARCHITECT_MAX_TIMEOUT_SEC = 600
ARCHITECT_DEFAULT_MAX_ATTEMPTS = 1
ARCHITECT_MAX_ATTEMPTS = 4
ARCHITECT_DEFAULT_MAX_TOKENS = 6144
ARCHITECT_MAX_TOKENS_LIMIT = 32768

# settings that describe *how* the planner runs (persisted alongside the model slot)
_PLANNER_KEYS = (
    "timeout_sec",
    "max_tokens",
    "temperature",
    "max_attempts",
    "max_repair_rounds",
    "reasoning_effort",
    "fallback",
    "record_plan",
)


def _bounded_int(
    value: Any,
    default: int,
    *,
    minimum: int,
    maximum: int,
    zero_means_default: bool = False,
) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if zero_means_default and parsed <= 0:
        parsed = default
    return max(minimum, min(parsed, maximum))


def _bounded_float(value: Any, default: float, *, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(parsed, maximum))


_HTTP_PROVIDERS = {
    "magpie", "openai", "google", "gemini", "anthropic", "claude",
    "deepseek", "ollama", "lmstudio", "compatible",
}


def _normalize_base_url(value: Any) -> str:
    return str(value or "").strip().rstrip("/").lower()


def _provider_default_bases(provider: Any) -> set:
    raw = str(provider or "").strip().lower()
    if not raw:
        return set()
    bases: set = set()
    try:
        norm = normalize_http_provider(raw)
        default_base = default_api_base_for_provider(norm)
        if default_base:
            bases.add(_normalize_base_url(default_base))
        if norm == "magpie":
            bases.add(_normalize_base_url(DEFAULT_MAGPIE_API_BASE))
            env_base = os.environ.get("MAGPIE_BASE_URL")
            if env_base:
                bases.add(_normalize_base_url(env_base))
    except Exception:
        pass
    return bases


class CliArchitectClient:
    """Adapt a local CLI model (Claude/Codex/Gemini/AGY ...) to the planner's client contract."""

    def __init__(self, spec: Dict[str, Any]) -> None:
        runtime = str(spec.get("runtime") or spec.get("provider") or "codex-cli")
        self._cli = CliLlmClient(
            runtime=runtime,
            model=str(spec.get("model") or ""),
            api_key_env=str(spec.get("api_key_env") or ""),
            api_key=str(spec.get("api_key") or ""),
        )
        self.runtime = runtime
        self.model = str(spec.get("model") or "")

    def call_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        timeout_sec: float = 120.0,
        temperature: float = 0.2,
        max_tokens: int = 6144,
        max_attempts: int = 1,
    ) -> tuple[Any, int, int, float]:
        # temperature / max_tokens / extra attempts are not exposed by CLI runtimes;
        # the planner still applies its own repair loop on top of this single call.
        from tempfile import TemporaryDirectory
        from se_contracts.schemas import OrchestratorError

        with TemporaryDirectory(prefix="se-arch-cli-") as cli_cwd:
            res = self._cli.invoke(
                "arch_plan",
                system_prompt,
                {"instructions": user_prompt},
                timeout_sec=int(timeout_sec),
                cwd=cli_cwd,
            )
        if not res.ok:
            raise OrchestratorError(
                "ERR_ARCH_LLM",
                f"CLI 架构师调用失败（{res.provider or self.runtime} · {res.model or self.model}）：{res.error_message or '未知错误'}",
            )
        return res.payload, 0, 0, 0.0


def build_architect_client(spec: Dict[str, Any]) -> Optional[CliArchitectClient]:
    """Return a custom client for CLI-slot planners; API planners use the built-in HTTP client."""
    if str(spec.get("adapter") or "api") == "cli":
        return CliArchitectClient(spec)
    return None


class ArchitectModelRegistry:
    """Hot-swappable model & planner settings for the L2 DAG architect role."""

    def __init__(self, config: Dict[str, Any], *, state_root: Path, force_mock: bool = False) -> None:
        self.config = config if isinstance(config, dict) else {}
        self.state_root = Path(state_root).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.state_root / "_architect_settings.json"
        self._lock = threading.RLock()
        self.arch_cfg = dict(self.config.get("dag_architect") or {})
        norm = normalize_arch_config(self.config)
        self._config_enabled = bool(norm.get("enabled"))
        self._config_mode_off = str(norm.get("mode") or "off") == "off"
        self._cli_force_mock = bool(force_mock)
        self._config_test_mode = bool((self.config.get("test_mode") or {}).get("all_workers_mock", False))
        self._force_mock_locked = bool(self._cli_force_mock or self._config_test_mode)
        self._stored_force_mock: Optional[bool] = None
        self._notice: Optional[Dict[str, Any]] = None
        self.force_mock = bool(self._force_mock_locked)
        self._spec: Dict[str, Any] = self._default_spec()
        self._load_disk()
        self.force_mock = bool(self._force_mock_locked or self._stored_force_mock)
        self._spec["mode"] = "mock" if self.force_mock else self._spec["adapter"]

    # ---- defaults / persistence -------------------------------------------------

    def _default_spec(self) -> Dict[str, Any]:
        block = self.arch_cfg
        raw_mode = str(block.get("mode", DEFAULT_ARCHITECT_CONFIG["mode"]) or "api").lower()
        if raw_mode in ("api", "llm"):
            adapter = "api"
        elif raw_mode == "cli":
            adapter = "cli"
        elif raw_mode == "mock":
            adapter = "mock"
        else:
            # config is off: keep the last-known/default model slot visible in the
            # model centre, but planning is disabled through ``_config_enabled``.
            adapter = "api"
        raw_provider = str(block.get("provider", DEFAULT_ARCHITECT_CONFIG["provider"]) or "magpie").strip().lower()
        provider = raw_provider if adapter in ("cli", "mock") else normalize_http_provider(raw_provider)
        raw_model = block.get("model")
        if raw_model is None or not str(raw_model).strip():
            model = DEFAULT_ARCHITECT_CONFIG["model"] if provider == "magpie" else ""
        else:
            model = str(raw_model).strip()
        runtime = str(block.get("runtime") or ("api" if adapter != "cli" else provider))
        if adapter in ("cli", "mock"):
            default_base = ""
        else:
            default_base = default_api_base_for_provider(provider)
        raw_api_base = block.get("api_base")
        api_base = str(raw_api_base if raw_api_base is not None else default_base).strip()
        default_key_env = default_api_key_env_for_provider(provider)
        spec: Dict[str, Any] = {
            "role": ARCHITECT_ROLE,
            "mode": adapter if adapter != "api" else "api",
            "adapter": adapter,
            "provider": provider,
            "runtime": runtime,
            "model": model,
            "fallback_model": str(block.get("fallback_model", DEFAULT_ARCHITECT_CONFIG["fallback_model"]) or "").strip(),
            "api_base": api_base,
            "api_key_env": str(block.get("api_key_env") or default_key_env),
            # P2-7: 配置文件明文 api_key 不再读取，只经 api_key_env 环境变量注入。
            "api_key": "",
            "timeout_sec": _bounded_int(
                block.get("timeout_sec"), ARCHITECT_DEFAULT_TIMEOUT_SEC, minimum=5, maximum=ARCHITECT_MAX_TIMEOUT_SEC
            ),
            "max_tokens": _bounded_int(
                block.get("max_tokens"),
                ARCHITECT_DEFAULT_MAX_TOKENS,
                minimum=512,
                maximum=ARCHITECT_MAX_TOKENS_LIMIT,
                zero_means_default=True,
            ),
            "temperature": _bounded_float(block.get("temperature"), 0.2, minimum=0.0, maximum=1.5),
            "max_attempts": _bounded_int(
                block.get("max_attempts"), ARCHITECT_DEFAULT_MAX_ATTEMPTS, minimum=1, maximum=ARCHITECT_MAX_ATTEMPTS
            ),
            "max_repair_rounds": _bounded_int(block.get("max_repair_rounds"), 2, minimum=0, maximum=5),
            "reasoning_effort": normalize_reasoning_effort(block.get("reasoning_effort")),
            "fallback": str(block.get("fallback", DEFAULT_ARCHITECT_CONFIG["fallback"]) or "").strip() or "error",
            "record_plan": bool(block.get("record_plan", True)),
        }
        return spec

    def _load_disk(self) -> None:
        if not self.settings_file.is_file():
            return
        try:
            raw = json.loads(self.settings_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            if "force_mock" in raw:
                self._stored_force_mock = bool(raw.get("force_mock"))
            for key in (
                "mode",
                "adapter",
                "provider",
                "runtime",
                "model",
                "fallback_model",
                "api_base",
                "api_key_env",
                "api_key",
                "timeout_sec",
                "max_tokens",
                "temperature",
                "max_attempts",
                "max_repair_rounds",
                "reasoning_effort",
                "fallback",
                "record_plan",
            ):
                if key in raw and raw[key] is not None:
                    self._spec[key] = raw[key]
            if "max_tokens" in self._spec:
                self._spec["max_tokens"] = _bounded_int(
                    self._spec.get("max_tokens"),
                    ARCHITECT_DEFAULT_MAX_TOKENS,
                    minimum=512,
                    maximum=ARCHITECT_MAX_TOKENS_LIMIT,
                    zero_means_default=True,
                )
            self._spec["adapter"] = self._normalize_adapter(self._spec)
            self._spec["reasoning_effort"] = normalize_reasoning_effort(self._spec.get("reasoning_effort"))
            # 历史旧版 _architect_settings.json 可能残留 "fallback": "deterministic"；
            # 当运行配置已禁止静默回退（fallback != deterministic）时，磁盘旧存档不得将其覆写回 deterministic。
            cfg_fb = str((self.config.get("dag_architect") or {}).get("fallback") or "error").strip().lower()
            raw_fb = str(self._spec.get("fallback") or "").strip().lower()
            if not self.force_mock and cfg_fb != "deterministic" and raw_fb == "deterministic":
                self._spec["fallback"] = "error"
            else:
                self._spec["fallback"] = raw_fb or "error"
            self._spec["mode"] = "mock" if self.force_mock else self._spec["adapter"]
        except Exception as exc:
            logger.warning("Failed to load architect model settings: %s", exc)

    def _save_disk(self) -> None:
        payload = dict(self._spec)
        if self._force_mock_locked:
            stored = bool(self._stored_force_mock) if self._stored_force_mock is not None else False
        else:
            stored = bool(self._stored_force_mock if self._stored_force_mock is not None else self.force_mock)
        payload["force_mock"] = stored
        atomic_write_text(self.settings_file, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        self._stored_force_mock = stored

    @staticmethod
    def _normalize_adapter(spec: Dict[str, Any]) -> str:
        adapter = str(spec.get("adapter") or "").lower()
        if adapter in ("api", "cli", "mock"):
            return adapter
        mode = str(spec.get("mode") or "").lower()
        if mode in ("cli",):
            return "cli"
        if mode in ("mock",):
            return "mock"
        return "api"

    # ---- reads -------------------------------------------------------------------

    def can_generate(self) -> bool:
        """True when the runtime config enables DAG architect planning."""
        return bool(self._config_enabled and not self._config_mode_off)

    def _reload(self) -> None:
        with self._lock:
            self._load_disk()
            self.force_mock = bool(self._force_mock_locked or self._stored_force_mock)
            self._spec["adapter"] = self._normalize_adapter(self._spec)
            self._spec["mode"] = "mock" if self.force_mock else self._spec["adapter"]

    def get_arch_spec(self) -> Dict[str, Any]:
        self._reload()
        spec = dict(self._spec)
        spec["pool_mode"] = "mock" if self.force_mock else "live"
        spec["effective_mode"] = "mock" if self.force_mock else ("off" if not self.can_generate() else spec["adapter"])
        return spec

    def get_planner_config(self) -> Dict[str, Any]:
        """Config dict for ``plan_architecture`` reflecting the currently applied slot."""
        spec = self.get_arch_spec()
        cfg = dict(DEFAULT_ARCHITECT_CONFIG)
        cfg.update(
            {k: spec[k] for k in ("provider", "runtime", "api_base", "api_key_env", "api_key") if k in spec}
        )
        # Allow GOOGLE_API_KEY seamlessly when provider is google and GEMINI_API_KEY is unset.
        prov_norm = normalize_http_provider(cfg.get("provider") or "")
        if (
            spec["adapter"] == "api"
            and prov_norm == "google"
            and cfg.get("api_key_env") == "GEMINI_API_KEY"
            and not os.environ.get("GEMINI_API_KEY", "").strip()
            and os.environ.get("GOOGLE_API_KEY", "").strip()
        ):
            cfg["api_key_env"] = "GOOGLE_API_KEY"
        cfg.update(
            {
                "model": spec["model"],
                "fallback_model": spec.get("fallback_model", ""),
                "timeout_sec": spec["timeout_sec"],
                "max_tokens": spec["max_tokens"],
                "temperature": spec["temperature"],
                "max_attempts": spec["max_attempts"],
                "max_repair_rounds": spec["max_repair_rounds"],
                "reasoning_effort": spec.get("reasoning_effort", ""),
                "fallback": str(spec.get("fallback") or "").strip() or "error",
                "record_plan": spec["record_plan"],
                "mode": "off" if not self.can_generate() else ("mock" if (self.force_mock or spec["adapter"] == "mock") else spec["adapter"]),
                "enabled": bool(self.can_generate()),
            }
        )
        # CliArchitectClient is injected by the engine; planner only needs a non-off mode
        # so that it takes the LLM branch.
        return cfg

    def get_settings_snapshot(self) -> Dict[str, Any]:
        spec = self.get_arch_spec()
        public = {k: v for k, v in spec.items() if k != "api_key"}
        prov_norm = normalize_http_provider(spec.get("provider") or "")
        key_env_name = str(spec.get("api_key_env") or "").strip()
        is_local_http = (
            spec.get("adapter") == "api"
            and (
                prov_norm in ("ollama", "lmstudio")
                or is_loopback_url(str(spec.get("api_base") or ""))
            )
            and prov_norm != "magpie"
        )
        public["has_api_key"] = (
            bool(spec.get("api_key"))
            or bool(os.environ.get(key_env_name, "").strip())
            or (prov_norm == "google" and key_env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY") and bool(os.environ.get("GOOGLE_API_KEY", "").strip()))
            or is_local_http
        )
        snap: Dict[str, Any] = {
            "layer": "orchestrator_architect",
            "force_mock": self.force_mock,
            "pool_mode": spec.get("pool_mode", "live"),
            "effective_mode": spec.get("effective_mode", "live"),
            "architect": public,
            "role": ARCHITECT_ROLE,
            "roles": {ARCHITECT_ROLE: public},
            "can_generate": self.can_generate(),
            "local_runtimes": detect_local_runtimes(),
        }
        if self._notice is not None:
            snap["mode_error"] = dict(self._notice)
            snap["mode_notice"] = dict(self._notice)
        return snap

    # ---- writes ------------------------------------------------------------------

    def apply_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._reload()
            self._notice = None
            payload = payload if isinstance(payload, dict) else {}
            updates: Optional[Dict[str, Any]] = None
            if isinstance(payload.get("architect"), dict):
                updates = dict(payload["architect"])
            elif isinstance((payload.get("roles") or {}).get(ARCHITECT_ROLE), dict):
                updates = dict(payload["roles"][ARCHITECT_ROLE])
            elif isinstance(payload.get("agents"), list):
                for entry in payload["agents"]:
                    if isinstance(entry, dict) and entry.get("key") == ARCHITECT_ROLE:
                        updates = dict(entry)
                        break
            if updates is None and not isinstance(payload.get("agents"), list):
                if any(k in payload for k in ("adapter", "mode", "model", "provider", "runtime", "api_base")):
                    updates = dict(payload)
            if updates is None:
                return self.get_settings_snapshot()

            new_spec = dict(self._spec)
            prev_provider = str(new_spec.get("provider") or "").strip().lower()
            prev_adapter = self._normalize_adapter(new_spec)
            persist_mode = bool(payload.get("persist_mode", True))
            explicit_mode: Optional[bool] = None
            if payload.get("force_mock") is not None:
                explicit_mode = bool(payload["force_mock"])
            if payload.get("pool_mode") is not None:
                nm = normalize_mode(payload["pool_mode"])
                if nm is None:
                    raise PoolModeError(
                        ERR_SLOT_INVALID,
                        f"未知的 pool_mode：{payload['pool_mode']!r}（仅允许 live/mock）。",
                        {"pool_mode": payload["pool_mode"]},
                    )
                explicit_mode = nm == "mock"
            requested_mock = self.force_mock if explicit_mode is None else explicit_mode

            adapter_in = str(updates.get("adapter") or "").lower()
            mode_in = str(updates.get("mode") or "").lower()
            if not adapter_in:
                if mode_in in ("cli",):
                    adapter_in = "cli"
                elif mode_in in ("mock",):
                    adapter_in = "mock"
                elif mode_in in ("api", "llm", "live"):
                    adapter_in = "api"
                else:
                    adapter_in = str(new_spec.get("adapter") or "api")
            if adapter_in == "mock" and not requested_mock:
                raise PoolModeError(
                    ERR_MOCK_NOT_EXPLICIT,
                    "live 模式下不能把 DAG 架构师模型设为 mock；如需离线演示请显式切换到 mock 模式。",
                    {"role": ARCHITECT_ROLE, "adapter": "mock", "pool_mode": "live"},
                )

            # force_mock / test_mode hard lock: never silently flip locked process to live.
            if self._force_mock_locked and not requested_mock:
                self._notice = {
                    "error_code": "ERR_MODE_CONFLICT",
                    "message": "当前进程以 --mock / test_mode 启动，忽略把 DAG 架构师切换为 live 的请求；请去掉 --mock 重启。",
                    "details": {"role": ARCHITECT_ROLE, "requested": "live", "applied": "mock"},
                }
                return self.get_settings_snapshot()
            effective_mock = bool(requested_mock or self._force_mock_locked)

            for key in ("model", "provider", "runtime", "api_base", "api_key_env", "fallback_model", "fallback"):
                if key in updates and updates[key] is not None:
                    new_spec[key] = str(updates[key])
            if "timeout_sec" in updates and updates["timeout_sec"] is not None:
                new_spec["timeout_sec"] = _bounded_int(
                    updates["timeout_sec"], ARCHITECT_DEFAULT_TIMEOUT_SEC, minimum=5, maximum=ARCHITECT_MAX_TIMEOUT_SEC
                )
            if "max_tokens" in updates and updates["max_tokens"] is not None:
                new_spec["max_tokens"] = _bounded_int(
                    updates["max_tokens"], ARCHITECT_DEFAULT_MAX_TOKENS, minimum=512, maximum=ARCHITECT_MAX_TOKENS_LIMIT,
                    zero_means_default=True,
                )
            if "temperature" in updates and updates["temperature"] is not None:
                new_spec["temperature"] = _bounded_float(updates["temperature"], 0.2, minimum=0.0, maximum=1.5)
            if "max_attempts" in updates and updates["max_attempts"] is not None:
                new_spec["max_attempts"] = _bounded_int(
                    updates["max_attempts"], ARCHITECT_DEFAULT_MAX_ATTEMPTS, minimum=1, maximum=ARCHITECT_MAX_ATTEMPTS
                )
            if "max_repair_rounds" in updates and updates["max_repair_rounds"] is not None:
                new_spec["max_repair_rounds"] = _bounded_int(updates["max_repair_rounds"], 2, minimum=0, maximum=5)
            if "reasoning_effort" in updates and updates["reasoning_effort"] is not None:
                raw_effort = str(updates["reasoning_effort"]).strip().lower()
                if raw_effort and raw_effort not in ARCHITECT_REASONING_EFFORTS:
                    raise PoolModeError(
                        ERR_SLOT_INVALID,
                        f"不支持的 reasoning_effort：{raw_effort}（仅允许留空或 {'/'.join(ARCHITECT_REASONING_EFFORTS)}）。",
                        {"role": ARCHITECT_ROLE, "reasoning_effort": raw_effort},
                    )
                new_spec["reasoning_effort"] = raw_effort
            if "record_plan" in updates and updates["record_plan"] is not None:
                new_spec["record_plan"] = bool(updates["record_plan"])
            if isinstance(updates.get("api_key"), str) and updates["api_key"].strip():
                new_spec["api_key"] = updates["api_key"].strip()
            if updates.get("clear_api_key"):
                new_spec["api_key"] = ""

            if effective_mock or adapter_in == "mock":
                new_spec["adapter"] = "mock"
                new_spec["mode"] = "mock"
                new_spec["runtime"] = "mock"
                # keep provider/model values so the UI can show which slot is being mocked.
                if not str(new_spec.get("provider") or ""):
                    new_spec["provider"] = "mock"
            elif adapter_in == "cli":
                new_spec["adapter"] = "cli"
                new_spec["mode"] = "cli"
                update_runtime = str(updates.get("runtime") or "").strip()
                update_provider = str(updates.get("provider") or "").strip()
                runtime = update_runtime
                if not runtime:
                    if update_provider and update_provider.lower() not in _HTTP_PROVIDERS and update_provider.lower() not in ("api", "mock"):
                        runtime = update_provider
                    elif str(new_spec.get("runtime") or "").strip() not in ("", "api", "mock"):
                        runtime = str(new_spec.get("runtime") or "").strip()
                    elif prev_adapter == "cli" and prev_provider and prev_provider not in _HTTP_PROVIDERS:
                        runtime = prev_provider
                    else:
                        runtime = "codex-cli"
                new_spec["runtime"] = runtime
                if update_provider and update_provider.lower() not in ("api", "mock"):
                    new_spec["provider"] = update_provider
                elif not new_spec.get("provider") or str(new_spec.get("provider")) in ("api", "mock") or str(new_spec.get("provider")).lower() in _HTTP_PROVIDERS:
                    new_spec["provider"] = runtime
                if not str(new_spec.get("model") or "").strip():
                    raise PoolModeError(
                        ERR_SLOT_INVALID,
                        "CLI 架构师槽位缺少模型名（例如 gemini-4-neon-high / gpt-5.4-codex）。",
                        {"role": ARCHITECT_ROLE, "adapter": "cli"},
                    )
            else:
                new_spec["adapter"] = "api"
                new_spec["mode"] = "api"
                if "provider" not in updates and prev_adapter == "cli" and normalize_http_provider(prev_provider) not in _HTTP_PROVIDERS:
                    new_spec["provider"] = "magpie"
                new_provider = normalize_http_provider(new_spec.get("provider") or "magpie")
                new_spec["provider"] = new_provider
                prev_provider_norm = normalize_http_provider(prev_provider or "magpie")
                if prev_adapter != "api" or new_provider != prev_provider_norm:
                    old_default_model = (
                        DEFAULT_ARCHITECT_CONFIG["model"]
                        if prev_provider_norm == "magpie"
                        else ""
                    )
                    model_present = "model" in updates and updates.get("model") is not None
                    submitted_model = (
                        str(updates.get("model") or "").strip() if model_present else ""
                    )
                    if (
                        not model_present
                        or not submitted_model
                        or submitted_model == old_default_model
                    ):
                        new_spec["model"] = (
                            DEFAULT_ARCHITECT_CONFIG["model"]
                            if new_provider == "magpie"
                            else ""
                        )
                    old_bases = _provider_default_bases(prev_provider or "magpie")
                    base_present = "api_base" in updates and updates.get("api_base") is not None
                    submitted_base = str(updates.get("api_base") or "").strip() if base_present else ""
                    if not base_present or not submitted_base or _normalize_base_url(submitted_base) in old_bases:
                        new_spec["api_base"] = default_api_base_for_provider(new_provider)
                    else:
                        new_spec["api_base"] = submitted_base
                    old_env = default_api_key_env_for_provider(prev_provider_norm)
                    env_present = "api_key_env" in updates and updates.get("api_key_env") is not None
                    submitted_env = str(updates.get("api_key_env") or "").strip() if env_present else ""
                    if not env_present or not submitted_env or submitted_env.upper() == old_env.upper():
                        new_spec["api_key_env"] = default_api_key_env_for_provider(new_provider)
                    else:
                        new_spec["api_key_env"] = submitted_env
                if "runtime" not in updates or not str(updates.get("runtime") or "").strip():
                    if prev_adapter != "api" or not str(new_spec.get("runtime") or "").strip() or str(new_spec.get("runtime")) in ("mock", "cli"):
                        new_spec["runtime"] = "api"
                if not new_spec.get("runtime") or str(new_spec.get("runtime")) in ("mock", "cli"):
                    new_spec["runtime"] = "api"
                if new_provider == "magpie" and not str(new_spec.get("model") or "").strip():
                    new_spec["model"] = DEFAULT_ARCHITECT_CONFIG["model"]
                if not str(new_spec.get("model") or "").strip():
                    raise PoolModeError(
                        ERR_SLOT_INVALID,
                        (
                            f"DAG 架构师配置错误：provider={new_provider} 未指定 model"
                            "（拒绝兜底使用 gpt-4o-mini / auto/glm-5.4 等默认模型）。"
                        ),
                        {"role": ARCHITECT_ROLE, "adapter": "api", "provider": new_provider, "model": ""},
                    )

            self._spec = new_spec
            self.force_mock = effective_mock
            if (
                persist_mode
                and explicit_mode is not None
                and not (self._force_mock_locked and not explicit_mode)
            ):
                self._stored_force_mock = bool(explicit_mode)
            self._save_disk()
            return self.get_settings_snapshot()

    def test_connection(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        spec = self.get_arch_spec()
        merged = dict(spec)
        if isinstance(payload, dict):
            nested = payload.get("architect")
            if not isinstance(nested, dict):
                roles = payload.get("roles")
                if isinstance(roles, dict) and isinstance(roles.get(ARCHITECT_ROLE), dict):
                    nested = roles.get(ARCHITECT_ROLE)
            src = nested if isinstance(nested, dict) else payload
            merged.update({k: v for k, v in src.items() if v not in (None, "")})
            if not src.get("adapter") and src.get("mode"):
                merged["adapter"] = self._normalize_adapter({"mode": src["mode"]})
        if merged.get("adapter") == "mock" or self.force_mock:
            return {"ok": True, "mode": "mock", "role": ARCHITECT_ROLE, "message": "DAG 架构师 Mock 模式就绪（将使用确定性架构基线）。"}
        if merged.get("adapter") == "cli":
            eff_model = str(merged.get("model") or "").strip()
            if not eff_model:
                return {
                    "ok": False,
                    "mode": "cli",
                    "role": ARCHITECT_ROLE,
                    "provider": str(merged.get("provider") or merged.get("runtime") or ""),
                    "model": "",
                    "latency_sec": 0.0,
                    "error_message": "配置错误：DAG 架构师 CLI 槽位未指定 model，无法测试连接。",
                }
            runtime = str(merged.get("runtime") or "").strip()
            provider_raw = str(merged.get("provider") or "").strip()
            if not runtime or runtime in ("api", "mock"):
                runtime = provider_raw if provider_raw and provider_raw.lower() not in _HTTP_PROVIDERS else "codex-cli"
            client = CliLlmClient(
                runtime=runtime,
                model=eff_model,
                api_key_env=str(merged.get("api_key_env") or ""),
                api_key=str(merged.get("api_key") or ""),
            )
            res = client.invoke(
                "ping",
                '你是 DAG 架构师。严格只输出 JSON：{"ping":"ok","role":"architect"}。',
                {"ping": "hello"},
                timeout_sec=35,
            )
            return {
                "ok": res.ok,
                "mode": "cli",
                "role": ARCHITECT_ROLE,
                "provider": res.provider,
                "model": res.model,
                "latency_sec": res.runtime_sec,
                "error_message": res.error_message,
            }
        provider = normalize_http_provider(merged.get("provider") or "magpie")
        src_payload = payload if isinstance(payload, dict) else {}
        nested = src_payload.get("architect") if isinstance(src_payload.get("architect"), dict) else None
        if nested is None and isinstance(src_payload.get("roles"), dict) and isinstance(src_payload["roles"].get(ARCHITECT_ROLE), dict):
            nested = src_payload["roles"][ARCHITECT_ROLE]
        eff_src = nested if isinstance(nested, dict) else src_payload
        prev_provider = normalize_http_provider(spec.get("provider") or "magpie")
        provider_changed = bool(eff_src.get("provider")) and provider != prev_provider
        if provider_changed:
            old_default_model = (
                DEFAULT_ARCHITECT_CONFIG["model"] if prev_provider == "magpie" else ""
            )
            submitted_model = str(eff_src.get("model") or "").strip()
            if not submitted_model or submitted_model == old_default_model:
                merged["model"] = (
                    DEFAULT_ARCHITECT_CONFIG["model"] if provider == "magpie" else ""
                )
        elif "model" in eff_src and not str(eff_src.get("model") or "").strip():
            merged["model"] = ""
        if provider_changed:
            old_bases = _provider_default_bases(prev_provider)
            submitted_base = str(eff_src.get("api_base") or "").strip()
            if not submitted_base or _normalize_base_url(submitted_base) in old_bases:
                api_base = default_api_base_for_provider(provider)
            else:
                api_base = submitted_base
            old_env = default_api_key_env_for_provider(prev_provider)
            submitted_env = str(eff_src.get("api_key_env") or "").strip()
            if not submitted_env or submitted_env.upper() == old_env.upper():
                api_key_env = default_api_key_env_for_provider(provider)
            else:
                api_key_env = submitted_env
        else:
            api_base = str(merged.get("api_base") or "").strip() or default_api_base_for_provider(provider)
            api_key_env = str(merged.get("api_key_env") or "").strip() or default_api_key_env_for_provider(provider)
        eff_model = str(merged.get("model") or "").strip()
        if not eff_model:
            if provider == "magpie":
                eff_model = DEFAULT_ARCHITECT_CONFIG["model"]
            else:
                return {
                    "ok": False,
                    "mode": "api",
                    "role": ARCHITECT_ROLE,
                    "provider": provider,
                    "model": "",
                    "latency_sec": 0.0,
                    "error_message": (
                        f"配置错误：DAG 架构师 provider={provider} 未指定 model，"
                        "拒绝兜底使用 gpt-4o-mini / auto/glm-5.4 等默认模型。"
                    ),
                }
        client = HttpLlmClient(
            provider=provider,
            model=eff_model,
            api_base=api_base or None,
            api_key_env=api_key_env,
            api_key=str(merged.get("api_key") or "") or None,
            max_retries=0,
            reasoning_effort=(
                normalize_reasoning_effort(
                    merged.get("reasoning_effort")
                )
                or ("low" if normalize_model_bare_name(eff_model).startswith("glm") else None)
            ),
        )
        return client.ping(timeout_sec=35)


class CompositeOrchestratorRegistry:
    """Expose both orchestrator-side roles (QA verifier + DAG architect) as one registry.

    The deliberation engine's ``_orch_registry`` hook and the Studio model centre use
    ``get_settings_snapshot`` / ``apply_settings`` / ``test_connection``; this composite
    fans those calls out to the two independent, domain-specific registries while
    keeping their persisted settings separate.
    """

    def __init__(self, qa_registry: Any, arch_registry: ArchitectModelRegistry) -> None:
        self.qa_registry = qa_registry
        self.arch_registry = arch_registry

    @staticmethod
    def _qa_payload(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        out: Dict[str, Any] = {}
        for key in ("force_mock", "pool_mode", "persist_mode"):
            if key in payload:
                out[key] = payload[key]
        if isinstance(payload.get("qa_verifier"), dict):
            out["qa_verifier"] = payload["qa_verifier"]
        if isinstance((payload.get("roles") or {}).get("ROLE_QA_INTEG"), dict):
            out["roles"] = {"ROLE_QA_INTEG": payload["roles"]["ROLE_QA_INTEG"]}
        if isinstance(payload.get("agents"), list):
            picked = [e for e in payload["agents"] if isinstance(e, dict) and e.get("key") == "ROLE_QA_INTEG"]
            if picked:
                out["agents"] = picked
        if not out or (set(out) <= {"force_mock", "pool_mode", "persist_mode"}):
            return None
        return out

    @staticmethod
    def _arch_payload(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        out: Dict[str, Any] = {}
        for key in ("force_mock", "pool_mode", "persist_mode"):
            if key in payload:
                out[key] = payload[key]
        if isinstance(payload.get("architect"), dict):
            out["architect"] = payload["architect"]
        if isinstance((payload.get("roles") or {}).get(ARCHITECT_ROLE), dict):
            out["roles"] = {ARCHITECT_ROLE: payload["roles"][ARCHITECT_ROLE]}
        if isinstance(payload.get("agents"), list):
            picked = [e for e in payload["agents"] if isinstance(e, dict) and e.get("key") == ARCHITECT_ROLE]
            if picked:
                out["agents"] = picked
        if not out or (set(out) <= {"force_mock", "pool_mode", "persist_mode"}):
            return None
        return out

    def get_settings_snapshot(self) -> Dict[str, Any]:
        qa = self.qa_registry.get_settings_snapshot()
        arch = self.arch_registry.get_settings_snapshot()
        snap: Dict[str, Any] = dict(qa)
        roles = dict(qa.get("roles") or {})
        roles.update(arch.get("roles") or {})
        snap["roles"] = roles
        snap["layer"] = "orchestrator"
        snap["force_mock"] = bool(qa.get("force_mock") or arch.get("force_mock"))
        if "mode_error" in arch and arch["mode_error"] is not None:
            snap["architect_mode_error"] = arch["mode_error"]
        return snap

    def apply_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        qa_payload = self._qa_payload(payload)
        arch_payload = self._arch_payload(payload)
        # Model-centre "apply" always sends an agents list that contains both roles.
        # A role-specific payload (studio QA-only settings etc.) must not disturb the other.
        if qa_payload is not None:
            self.qa_registry.apply_settings({**qa_payload, "force_mock": payload.get("force_mock", qa_payload.get("force_mock"))} if "force_mock" in payload else qa_payload)
        if arch_payload is not None:
            self.arch_registry.apply_settings({**arch_payload, "force_mock": payload.get("force_mock", arch_payload.get("force_mock"))} if "force_mock" in payload else arch_payload)
        return self.get_settings_snapshot()

    def test_connection(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        role = str(payload.get("role") or (payload.get("architect") and ARCHITECT_ROLE) or "").upper()
        roles = payload.get("roles")
        if (
            role == ARCHITECT_ROLE
            or isinstance(payload.get("architect"), dict)
            or (isinstance(roles, dict) and isinstance(roles.get(ARCHITECT_ROLE), dict))
        ):
            return self.arch_registry.test_connection(payload)
        return self.qa_registry.test_connection(payload)

    # convenience passthroughs used by the orchestrator/Studio
    @property
    def force_mock(self) -> bool:
        return bool(self.arch_registry.force_mock or getattr(self.qa_registry, "force_mock", False))

    def get_arch_spec(self) -> Dict[str, Any]:
        return self.arch_registry.get_arch_spec()

    def get_qa_spec(self) -> Dict[str, Any]:
        return self.qa_registry.get_qa_spec()

    def get_planner_config(self) -> Dict[str, Any]:
        return self.arch_registry.get_planner_config()

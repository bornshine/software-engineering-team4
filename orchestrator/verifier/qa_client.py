"""L2 QA-only model settings & connectivity client (replaces production WorkerRegistry in L2)."""

from __future__ import annotations

import json
import logging
import os

logger = logging.getLogger(__name__)
from pathlib import Path
from typing import Any, Dict, Optional

from se_contracts.model_pool import (
    ERR_MODE_CONFLICT,
    ERR_MOCK_NOT_EXPLICIT,
    ERR_SLOT_INVALID,
    PoolModeError,
    from_l2_qa_spec,
    inspect_pool_mode,
    normalize_mode,
)
from se_contracts.state_owner import atomic_write_text
from se_llm import (
    CliLlmClient,
    HttpLlmClient,
    detect_local_runtimes,
)
from se_llm.http_client import (
    DEFAULT_MAGPIE_API_BASE,
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    is_loopback_url,
    normalize_http_provider,
)

QA_ROLE = "ROLE_QA_INTEG"
QA_DEFAULT_TIMEOUT_SEC = 180
QA_MAX_TIMEOUT_SEC = 180  # 与共享 QA 一致，脚本请求 600 秒也截断
QA_DEFAULT_MAX_ATTEMPTS = 2
QA_HARD_MAX_ATTEMPTS = 4
QA_DEFAULT_MAX_TOKENS = 24576
QA_MAX_TOKENS = 32768


def _bounded_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    """Clamp an integer setting; None / unparseable / non-positive -> default.

    ``0`` (or a negative value) means "not specified / use the safe default",
    never the minimum bound.  Treating explicit ``0`` as ``1`` caused L2 QA to
    send ``max_tokens=1`` and truncate every response at 1-2 characters.
    """
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if parsed <= 0:
        parsed = default
    return max(minimum, min(parsed, maximum))


def _normalize_base_url(value: Any) -> str:
    return str(value or "").strip().rstrip("/").lower()


def _provider_default_bases(provider: Any) -> set:
    """All canonical default base URLs for a provider (magpie also honors env/base)."""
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


def _reset_provider_switch_defaults(
    new_spec: Dict[str, Any], updates: Dict[str, Any], prev_provider: str
) -> None:
    """Reset stale provider defaults on switch while preserving custom endpoint overrides."""
    new_provider = normalize_http_provider(new_spec.get("provider") or "magpie")
    new_spec["provider"] = new_provider
    prev_norm = normalize_http_provider(prev_provider) if str(prev_provider or "").strip() else ""
    if not prev_norm or new_provider == prev_norm:
        return
    old_bases = _provider_default_bases(prev_provider)
    submitted_base_present = "api_base" in updates and updates.get("api_base") is not None
    submitted_base = str(updates.get("api_base") or "").strip() if submitted_base_present else ""
    if (
        not submitted_base_present
        or not submitted_base
        or _normalize_base_url(submitted_base) in old_bases
    ):
        new_spec["api_base"] = default_api_base_for_provider(new_provider)
    else:
        new_spec["api_base"] = submitted_base
    old_env = default_api_key_env_for_provider(prev_norm)
    submitted_env_present = "api_key_env" in updates and updates.get("api_key_env") is not None
    submitted_env = str(updates.get("api_key_env") or "").strip() if submitted_env_present else ""
    if (
        not submitted_env_present
        or not submitted_env
        or submitted_env.upper() == old_env.upper()
    ):
        new_spec["api_key_env"] = default_api_key_env_for_provider(new_provider)
    else:
        new_spec["api_key_env"] = submitted_env


class QaModelRegistry:
    """Manages hot-swappable model configuration exclusively for L2 independent QA & scenario authoring."""

    def __init__(self, config: Dict[str, Any], *, state_root: Path, force_mock: bool = False) -> None:
        self.config = config
        self.state_root = state_root.resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.state_root / "_qa_settings.json"
        qa_cfg = dict(config.get("qa_verifier") or config.get("workers", {}).get(QA_ROLE) or {})
        # CLI --mock / test_mode 是运维硬约束，优先级高于持久化设置。
        self._cli_force_mock = bool(force_mock)
        # 配置里显式写 qa_verifier.mode=mock 也视为显式 mock（不得被静默改成 live）。
        self._config_spec_mock = normalize_mode(qa_cfg.get("mode")) == "mock"
        self._config_test_mode = bool(config.get("test_mode", {}).get("all_workers_mock", False)) or self._config_spec_mock
        self._force_mock_locked = bool(self._cli_force_mock or self._config_test_mode)
        self._persisted: Dict[str, Any] = {}
        self._stored_force_mock: Optional[bool] = None
        self._mode_notice: Optional[Dict[str, Any]] = None
        self.force_mock = self._force_mock_locked
        self._spec: Dict[str, Any] = self._default_spec()
        self._load_disk()
        # 统一模式解析：显式硬约束 > 持久化 > 默认 live；持久化自相矛盾直接抛明确错误码。
        self.force_mock = self._resolve_force_mock()
        self._spec["mode"] = "mock" if self.force_mock else self._live_adapter_mode()

    def _live_adapter_mode(self, raw_mode: Any = None) -> str:
        candidate = str(raw_mode if raw_mode is not None else self._spec.get("mode") or "api").strip().lower()
        return "cli" if candidate == "cli" else "api"

    def _persisted_mode_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if "force_mock" in self._persisted:
            payload["force_mock"] = bool(self._persisted["force_mock"])
        if "pool_mode" in self._persisted:
            payload["pool_mode"] = self._persisted["pool_mode"]
        if "mode" in self._persisted:
            payload["mode"] = self._persisted["mode"]
        return payload

    def mode_resolution(self):
        return inspect_pool_mode(
            self._cli_force_mock,
            self._config_test_mode,
            self._persisted_mode_payload(),
        )

    def _resolve_force_mock(self) -> bool:
        resolution = self.mode_resolution()
        if resolution.error_code:
            raise PoolModeError(resolution.error_code, resolution.message, resolution.details)
        return resolution.mode == "mock"

    def pool_mode(self) -> str:
        return "mock" if self.force_mock else "live"

    def model_pool(self):
        """当前 QA 配置对应的统一模型池（脱敏由调用方决定是否 public_view）。"""
        self._validate_live_model()
        return from_l2_qa_spec(self._spec, force_mock=self.force_mock)

    def validate_pool(self) -> None:
        """live 进程禁止 mock QA adapter；mock 必须是显式声明。"""
        if not self.force_mock and normalize_mode(self._spec.get("mode")) == "mock":
            raise PoolModeError(
                ERR_MOCK_NOT_EXPLICIT,
                "live 模式下 L2 QA 不能使用 mock adapter；如需离线演示请显式切换到 mock 模式。",
                {"role": QA_ROLE, "adapter": "mock", "pool_mode": "live"},
            )
        self._validate_live_model()
        self.model_pool().validate()

    def _validate_live_model(
        self, spec: Optional[Dict[str, Any]] = None, *, force_mock: Optional[bool] = None
    ) -> None:
        """Non-Magpie HTTP slots must name a model explicitly (never silently reuse defaults)."""
        target = self._spec if spec is None else spec
        mock_now = self.force_mock if force_mock is None else bool(force_mock)
        if mock_now or self._live_adapter_mode(target.get("mode")) != "api":
            return
        provider = normalize_http_provider(target.get("provider") or "magpie")
        if provider == "magpie":
            return
        if not str(target.get("model") or "").strip():
            raise PoolModeError(
                ERR_SLOT_INVALID,
                (
                    f"L2 QA 配置错误：provider={provider} 未指定 model"
                    "（拒绝兜底使用 gpt-4o-mini / auto/qwen4-max）。"
                ),
                {"role": QA_ROLE, "provider": provider, "model": ""},
            )

    def _default_spec(self) -> Dict[str, Any]:
        qa_cfg = dict(self.config.get("qa_verifier") or self.config.get("workers", {}).get(QA_ROLE) or {})
        raw_mode = str(qa_cfg.get("mode", "api") or "api").strip().lower()
        default_provider = "magpie"
        raw_provider = str(qa_cfg.get("provider", default_provider) or default_provider).strip().lower()
        provider = raw_provider if raw_mode in ("cli", "mock") else normalize_http_provider(raw_provider)
        default_runtime = "api" if raw_mode != "cli" else "codex-cli"
        # Magpie keeps its own gateway default; every other provider MUST be
        # configured explicitly (no silent gpt-4o-mini fallback).
        default_model = "auto/qwen4-max" if provider == "magpie" else ""
        raw_model = qa_cfg.get("model")
        raw_model_text = str(raw_model).strip() if raw_model is not None else ""
        model = raw_model_text or default_model
        if raw_mode in ("cli", "mock"):
            default_base = ""
        else:
            default_base = default_api_base_for_provider(provider)
        default_key_env = default_api_key_env_for_provider(provider)
        raw_api_base = qa_cfg.get("api_base")
        api_base = str(raw_api_base if raw_api_base is not None else default_base).strip()
        return {
            "role": QA_ROLE,
            "mode": "mock" if self.force_mock else str(qa_cfg.get("mode", "api")),
            "provider": provider,
            "runtime": str(qa_cfg.get("runtime", default_runtime)),
            "model": model,
            "api_base": api_base,
            "api_key_env": str(qa_cfg.get("api_key_env") or default_key_env),
            # P2-7: 配置文件明文 api_key 不再读取，密钥只经 api_key_env
            # 环境变量注入（HttpLlmClient 环境变量优先）；UI 录入的密钥
            # 走 state_root 持久化设置，不进仓库配置。
            "api_key": "",
            "stream": qa_cfg.get("stream") is not False,
            "vision": bool(qa_cfg.get("vision", True)),
            "timeout_sec": _bounded_int(
                qa_cfg.get("timeout_sec"), QA_DEFAULT_TIMEOUT_SEC, minimum=1, maximum=QA_MAX_TIMEOUT_SEC
            ),
            "max_attempts": _bounded_int(
                qa_cfg.get("max_attempts"), QA_DEFAULT_MAX_ATTEMPTS, minimum=1, maximum=QA_HARD_MAX_ATTEMPTS
            ),
            "max_tokens": _bounded_int(
                qa_cfg.get("max_tokens"), QA_DEFAULT_MAX_TOKENS, minimum=1, maximum=QA_MAX_TOKENS
            ),
            "fallback_model": str(qa_cfg.get("fallback_model", "") or ""),
            "api_backoff": self._api_backoff(),
        }

    def _api_backoff(self) -> Dict[str, Any]:
        raw = ((self.config.get("budget") or {}).get("api_backoff") or {})
        try:
            max_retries = max(0, int(raw.get("max_retries", 3)))
        except (TypeError, ValueError):
            max_retries = 3
        try:
            base_sec = max(0.0, float(raw.get("base_sec", 2.0)))
        except (TypeError, ValueError):
            base_sec = 2.0
        return {"max_retries": max_retries, "base_sec": base_sec}

    def _load_disk(self) -> None:
        if not self.settings_file.is_file():
            return
        try:
            raw = json.loads(self.settings_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                # 只记录持久化内容；模式判定统一交给 inspect_pool_mode。
                self._persisted = dict(raw)
                self._spec.update({k: v for k, v in raw.items() if k in self._spec})
                self._spec["timeout_sec"] = _bounded_int(
                    self._spec.get("timeout_sec"), QA_DEFAULT_TIMEOUT_SEC, minimum=1, maximum=QA_MAX_TIMEOUT_SEC
                )
                self._spec["max_attempts"] = _bounded_int(
                    self._spec.get("max_attempts"), QA_DEFAULT_MAX_ATTEMPTS, minimum=1, maximum=QA_HARD_MAX_ATTEMPTS
                )
                self._spec["max_tokens"] = _bounded_int(
                    self._spec.get("max_tokens"), QA_DEFAULT_MAX_TOKENS, minimum=1, maximum=QA_MAX_TOKENS
                )
                mode_payload = self._persisted_mode_payload()
                if mode_payload:
                    resolution = inspect_pool_mode(False, False, mode_payload)
                    self._stored_force_mock = (resolution.mode == "mock") if resolution.ok else None
        except Exception as exc:
            logger.warning("Failed to load QA model settings: %s", exc)

    def _save_disk(self, stored_mock: Optional[bool] = None) -> None:
        stored = self._stored_force_mock if stored_mock is None else bool(stored_mock)
        if stored is None:
            stored = False
        payload = dict(self._spec)
        # mode 是旧口径（api|cli|mock），保留 live adapter=cli，运行期 --mock 硬约束不污染磁盘偏好。
        payload["mode"] = "mock" if stored else self._live_adapter_mode(self._spec.get("mode"))
        payload["force_mock"] = stored
        payload["pool_mode"] = "mock" if stored else "live"
        atomic_write_text(self.settings_file, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        self._persisted = dict(payload)
        self._stored_force_mock = stored

    def get_qa_spec(self) -> Dict[str, Any]:
        self._load_disk()
        self.force_mock = self._resolve_force_mock()
        self._spec["mode"] = "mock" if self.force_mock else self._live_adapter_mode()
        spec = dict(self._spec)
        spec["pool_mode"] = self.pool_mode()
        spec["effective_mode"] = self.pool_mode()
        spec["api_backoff"] = self._api_backoff()
        return spec

    def get_settings_snapshot(self) -> Dict[str, Any]:
        self._load_disk()
        resolution = self.mode_resolution()
        if resolution.error_code:
            spec = dict(self._spec)
            spec["pool_mode"] = self.pool_mode()
            spec["effective_mode"] = self.pool_mode()
            spec["api_backoff"] = self._api_backoff()
        else:
            spec = self.get_qa_spec()
        public = {k: v for k, v in spec.items() if k != "api_key"}
        prov_norm = normalize_http_provider(spec.get("provider") or "")
        key_env_name = str(spec.get("api_key_env") or "").strip()
        is_local_http = (
            spec.get("mode") == "api"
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
        snapshot = {
            "layer": "orchestrator_qa_only",
            "force_mock": self.force_mock,
            "pool_mode": spec.get("pool_mode", "live"),
            "effective_mode": spec.get("effective_mode", "live"),
            "mode_source": resolution.source,
            "qa_verifier": public,
            "roles": {QA_ROLE: public},
            "local_runtimes": detect_local_runtimes(),
        }
        if resolution.error_code:
            snapshot["mode_error"] = {
                "error_code": resolution.error_code,
                "message": resolution.message,
                "details": dict(resolution.details),
            }
        elif self._mode_notice is not None:
            snapshot["mode_error"] = dict(self._mode_notice)
            snapshot["mode_notice"] = dict(self._mode_notice)
        return snapshot

    def apply_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._load_disk()
        self._mode_notice = None
        explicit_mode: Optional[bool] = None
        if payload.get("force_mock") is not None:
            explicit_mode = bool(payload["force_mock"])
        if payload.get("pool_mode") is not None:
            normalized = normalize_mode(payload["pool_mode"])
            if normalized is None:
                raise PoolModeError(
                    ERR_SLOT_INVALID,
                    f"未知的 pool_mode：{payload['pool_mode']!r}（仅允许 live/mock）。",
                    {"pool_mode": payload["pool_mode"]},
                )
            pool_mock = normalized == "mock"
            if explicit_mode is not None and explicit_mode != pool_mock:
                raise PoolModeError(
                    ERR_MODE_CONFLICT,
                    "请求同时给出互相矛盾的 force_mock 与 pool_mode。",
                    {"force_mock": explicit_mode, "pool_mode": payload["pool_mode"]},
                )
            explicit_mode = pool_mock
        requested_mock = self.force_mock if explicit_mode is None else explicit_mode
        notice: Optional[Dict[str, Any]] = None
        if self._force_mock_locked:
            # CLI --mock / test_mode 硬约束：界面不能把 mock 反转为 live；
            # 显式忽略并回传 mode_notice，而不是静默成功。
            if not requested_mock:
                notice = {
                    "error_code": ERR_MODE_CONFLICT,
                    "message": "当前进程以 --mock / test_mode 启动，忽略切换为 live 的请求；请去掉 --mock 重启。",
                    "details": {
                        "cli_force_mock": self._cli_force_mock,
                        "config_test_mode": self._config_test_mode,
                        "requested": "live",
                        "applied": "mock",
                    },
                }
            requested_mock = True
        effective_mock = requested_mock
        if explicit_mode is not None:
            if self._force_mock_locked and not explicit_mode:
                stored_mock = self._stored_force_mock if self._stored_force_mock is not None else False
            else:
                stored_mock = explicit_mode
        elif self._force_mock_locked:
            stored_mock = self._stored_force_mock if self._stored_force_mock is not None else False
        else:
            stored_mock = self._stored_force_mock if self._stored_force_mock is not None else False

        # 事务式更新：在副本上应用全部变更并校验，失败时不留半成品。
        new_spec = dict(self._spec)
        prev_provider = str(new_spec.get("provider") or "").strip().lower()
        prev_provider_norm = normalize_http_provider(prev_provider) if prev_provider else ""
        updates = payload.get("qa_verifier") or (payload.get("roles") or {}).get(QA_ROLE)
        if updates is None and isinstance(payload.get("agents"), list):
            for entry in payload["agents"]:
                if isinstance(entry, dict) and entry.get("key") == QA_ROLE:
                    updates = dict(entry)
                    if "adapter" in updates and "mode" not in updates:
                        updates["mode"] = updates["adapter"]
                    break
        if updates is None:
            updates = payload
        if isinstance(updates, dict):
            if "adapter" in updates and "mode" not in updates:
                updates = {**updates, "mode": updates["adapter"]}
            incoming_mode = updates.get("mode")
            if incoming_mode is not None:
                normalized_incoming = normalize_mode(incoming_mode)
                if normalized_incoming is None:
                    raise PoolModeError(
                        ERR_SLOT_INVALID,
                        f"未知的 QA 模式：{incoming_mode!r}（仅允许 live/mock，旧值 api/cli 自动归一化）。",
                        {"mode": incoming_mode},
                    )
                if normalized_incoming == "mock" and not effective_mock:
                    raise PoolModeError(
                        ERR_MOCK_NOT_EXPLICIT,
                        "live 模式下不能把 L2 QA 模型设为 mock；如需离线演示请显式切换到 mock 模式。",
                        {"role": QA_ROLE, "adapter": "mock", "pool_mode": "live"},
                    )
                # 持久化保留旧口径 api|cli|mock，避免静默把 cli 覆盖为 api。
                updates = {
                    **updates,
                    "mode": "mock" if normalized_incoming == "mock" else self._live_adapter_mode(incoming_mode),
                }
            for key in (
                "mode",
                "provider",
                "runtime",
                "model",
                "api_base",
                "api_key_env",
                "vision",
                "stream",
                "max_tokens",
                "timeout_sec",
                "max_attempts",
                "fallback_model",
            ):
                if key in updates and updates[key] is not None:
                    if key in ("timeout_sec", "max_attempts", "max_tokens"):
                        if key == "max_tokens":
                            new_spec[key] = _bounded_int(
                                updates[key], QA_DEFAULT_MAX_TOKENS, minimum=1, maximum=QA_MAX_TOKENS
                            )
                        else:
                            new_spec[key] = _bounded_int(
                                updates[key],
                                QA_DEFAULT_MAX_ATTEMPTS if key == "max_attempts" else QA_DEFAULT_TIMEOUT_SEC,
                                minimum=1,
                                maximum=QA_HARD_MAX_ATTEMPTS if key == "max_attempts" else QA_MAX_TIMEOUT_SEC,
                            )
                    else:
                        new_spec[key] = updates[key]
            if "api_key" in updates and isinstance(updates["api_key"], str) and updates["api_key"].strip():
                new_spec["api_key"] = updates["api_key"].strip()
            if updates.get("clear_api_key"):
                new_spec["api_key"] = ""
            resolved_live_mode = self._live_adapter_mode(new_spec.get("mode"))
            if not effective_mock and resolved_live_mode == "api":
                new_provider = normalize_http_provider(new_spec.get("provider") or "magpie")
                new_spec["provider"] = new_provider
                provider_changed = bool(prev_provider_norm) and new_provider != prev_provider_norm
                if provider_changed:
                    old_default_model = "auto/qwen4-max" if prev_provider_norm == "magpie" else ""
                    submitted_model_present = "model" in updates and updates.get("model") is not None
                    submitted_model = (
                        str(updates.get("model") or "").strip() if submitted_model_present else ""
                    )
                    if (
                        not submitted_model_present
                        or not submitted_model
                        or submitted_model == old_default_model
                    ):
                        new_spec["model"] = "auto/qwen4-max" if new_provider == "magpie" else ""
                _reset_provider_switch_defaults(new_spec, updates, prev_provider)
                if not str(new_spec.get("model") or "").strip() and new_provider == "magpie":
                    new_spec["model"] = "auto/qwen4-max"
                self._validate_live_model(new_spec, force_mock=False)
        new_spec["mode"] = "mock" if effective_mock else self._live_adapter_mode(new_spec.get("mode"))
        # 统一契约校验（live 进程拒绝 mock 槽位；mock 必须显式）。
        from_l2_qa_spec(new_spec, force_mock=effective_mock).validate()
        self._spec = new_spec
        self.force_mock = effective_mock
        self._mode_notice = notice
        self._save_disk(stored_mock)
        return self.get_settings_snapshot()

    def test_connection(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        spec = self.get_qa_spec()
        payload = payload if isinstance(payload, dict) else {}
        src = payload
        if isinstance(payload.get("qa_verifier"), dict):
            src = payload["qa_verifier"]
        else:
            roles = payload.get("roles")
            if isinstance(roles, dict) and isinstance(roles.get(QA_ROLE), dict):
                src = roles[QA_ROLE]
        merged = {**spec, **{k: v for k, v in src.items() if v not in (None, "")}} if src else dict(spec)
        mode = str(merged.get("mode", "mock")).lower()
        if normalize_mode(mode) == "mock" or self.force_mock:
            return {"ok": True, "mode": "mock", "message": "L2 独立 QA Mock 模式就绪。"}
        prev_provider_raw = str(spec.get("provider") or "").strip().lower()
        prev_provider = normalize_http_provider(prev_provider_raw or "magpie")
        submitted_provider = str(src.get("provider") or "").strip()
        provider_changed = bool(submitted_provider) and mode != "cli" and (
            normalize_http_provider(submitted_provider) != prev_provider
        )
        if provider_changed:
            new_provider = normalize_http_provider(submitted_provider)
            submitted_model = str(src.get("model") or "").strip()
            old_default_model = "auto/qwen4-max" if prev_provider == "magpie" else ""
            if not submitted_model or submitted_model == old_default_model:
                merged["model"] = "auto/qwen4-max" if new_provider == "magpie" else ""
        elif "model" in src and not str(src.get("model") or "").strip():
            merged["model"] = ""
        eff_model = str(merged.get("model") or "").strip()
        provider_raw = str(merged.get("provider") or "magpie").strip().lower()
        provider = normalize_http_provider(provider_raw) if mode != "cli" else provider_raw
        if not eff_model:
            if mode != "cli" and provider == "magpie":
                eff_model = "auto/qwen4-max"
            else:
                return {
                    "ok": False,
                    "mode": mode,
                    "provider": provider,
                    "model": "",
                    "latency_sec": 0.0,
                    "reply": "",
                    "error_message": (
                        f"配置错误：provider={provider} 未指定 model，"
                        "拒绝兜底使用 gpt-4o-mini / auto/qwen4-max。"
                    ),
                }
        if mode == "cli":
            client = CliLlmClient(
                # CLI 仅显式可选：未指定 runtime 时不再默认 gemini-cli，退回 provider。
                runtime=str(merged.get("runtime") or merged.get("provider") or "codex-cli"),
                model=eff_model,
                api_key_env=str(merged.get("api_key_env") or ""),
                api_key=str(merged.get("api_key") or ""),
            )
            res = client.invoke("ping", '严格只输出 JSON：{"ping":"ok"}。', {"ping": "hello"}, timeout_sec=35)
            return {
                "ok": res.ok,
                "mode": "cli",
                "provider": res.provider,
                "model": res.model,
                "latency_sec": res.runtime_sec,
                "error_message": res.error_message,
            }
        if provider_changed:
            old_bases = _provider_default_bases(prev_provider_raw)
            submitted_base = str(src.get("api_base") or "").strip()
            if not submitted_base or _normalize_base_url(submitted_base) in old_bases:
                api_base = default_api_base_for_provider(provider)
            else:
                api_base = submitted_base
            old_env = default_api_key_env_for_provider(prev_provider)
            submitted_env = str(src.get("api_key_env") or "").strip()
            if not submitted_env or submitted_env.upper() == old_env.upper():
                api_key_env = default_api_key_env_for_provider(provider)
            else:
                api_key_env = submitted_env
        else:
            api_base = str(merged.get("api_base") or "").strip() or default_api_base_for_provider(provider)
            api_key_env = str(merged.get("api_key_env") or "").strip() or default_api_key_env_for_provider(provider)
        client = HttpLlmClient(
            provider=provider,
            model=eff_model,
            api_base=api_base or None,
            api_key_env=api_key_env,
            api_key=str(merged.get("api_key") or "") or None,
            max_retries=int((merged.get("api_backoff") or {}).get("max_retries", 3)),
            backoff_base_sec=float((merged.get("api_backoff") or {}).get("base_sec", 2.0)),
        )
        return client.ping(timeout_sec=35)

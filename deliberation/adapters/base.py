from __future__ import annotations

import copy
import json
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Protocol, Tuple

from se_contracts.model_pool import (
    ERR_MODE_CONFLICT,
    ERR_MOCK_NOT_EXPLICIT,
    ERR_SLOT_INVALID,
    PoolMode,
    PoolModeError,
    PoolModeResolution,
    from_l1_specs,
    inspect_pool_mode,
    normalize_mode,
)

try:  # 与 API adapter 共用同一 magpie 网关地址常量
    from se_llm.http_client import (
        DEFAULT_MAGPIE_API_BASE,
        default_api_base_for_provider,
        default_api_key_env_for_provider,
        is_foreign_provider_default_base,
        is_foreign_provider_default_env,
        normalize_http_provider,
    )
except Exception:  # pragma: no cover - 极端环境下退回内置默认
    DEFAULT_MAGPIE_API_BASE = "http://127.0.0.1:3425/v1"

    def normalize_http_provider(provider: Any) -> str:  # type: ignore[misc]
        prov = str(provider or "openai").strip().lower()
        if prov == "gemini":
            return "google"
        if prov == "claude":
            return "anthropic"
        return prov or "openai"

    def default_api_base_for_provider(provider: Any) -> str:  # type: ignore[misc]
        prov = normalize_http_provider(provider)
        return {
            "magpie": DEFAULT_MAGPIE_API_BASE,
            "google": "https://generativelanguage.googleapis.com/v1beta",
            "anthropic": "https://api.anthropic.com/v1",
            "deepseek": "https://api.deepseek.com/v1",
            "ollama": "http://127.0.0.1:11434/v1",
            "lmstudio": "http://127.0.0.1:1234/v1",
            "compatible": "",
        }.get(prov, "https://api.openai.com/v1")

    def default_api_key_env_for_provider(provider: Any) -> str:  # type: ignore[misc]
        return {
            "magpie": "MAGPIE_API_KEY",
            "google": "GEMINI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
            "ollama": "OLLAMA_API_KEY",
        }.get(normalize_http_provider(provider), "OPENAI_API_KEY")

    def is_foreign_provider_default_base(provider: Any, api_base: Any) -> bool:  # type: ignore[misc]
        return False

    def is_foreign_provider_default_env(provider: Any, api_key_env: Any) -> bool:  # type: ignore[misc]
        return False


@dataclass
class AdapterResponse:
    """统一的模型/CLI 调用返回结构（屏蔽底层厂商与传输差异）。"""

    ok: bool
    payload: Dict[str, Any] = field(default_factory=dict)
    raw_text: str = ""
    error_message: str = ""
    provider: str = "mock"
    model: str = "mock-deliberation"
    calls_used: int = 1
    runtime_sec: float = 0.0
    upstream_status: Optional[int] = None
    error_detail: str = ""


class RuntimeAdapter(Protocol):
    """第一层讨论层统一热插拔底座接口（mock / api / cli 零代码替换）。"""

    role: str
    mode: Literal["mock", "api", "cli"]
    provider: str
    model: str

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
    ) -> AdapterResponse:
        ...


AGENT_CATALOG: List[Dict[str, Any]] = [
    {
        "key": "card_pool:0",
        "group": "创意发牌",
        "label": "创意发牌手 A",
        "recommended_trait": "高发散创意发牌，建议与 B/C 错开厂商避免同质化",
        "recommended_models": ["auto/mimo-v2.6-flash", "auto/deepseek-v4.1-flash", "auto/muse-ember-1.1-free"],
    },
    {
        "key": "card_pool:1",
        "group": "创意发牌",
        "label": "创意发牌手 B",
        "recommended_trait": "玩法机制与规则张力敏感，建议与 A/C 跨厂商混搭",
        "recommended_models": ["auto/qwen3.8-flash", "auto/deepseek-v4.1-flash", "auto/glm-5-turbo"],
    },
    {
        "key": "card_pool:2",
        "group": "创意发牌",
        "label": "创意发牌手 C",
        "recommended_trait": "脑洞反差与多模态想象力，适合 Gemini 系列快速出牌",
        "recommended_models": ["auto/glm-5-turbo", "auto/mimo-v2.6-flash", "auto/subq-savant-1.4-free"],
    },
    {
        "key": "feasibility_and_fusion_judge",
        "group": "创意发牌",
        "label": "可行性与融合判官",
        "recommended_trait": "客观算体量、剔除伪玩法与检两两冲突，首选强逻辑工程模型",
        "recommended_models": ["auto/deepseek-v4.1-flash", "auto/qwen3.8-flash", "auto/glm-5-turbo"],
    },
    {
        "key": "lead_designer",
        "group": "策划与评审",
        "label": "主策划（解析/起草/合稿）",
        "recommended_trait": "全局统筹、树骨架起草与冲突合稿，推荐使用本机最强旗舰主力模型",
        "recommended_models": ["auto/deepseek-v4.1-flash", "auto/mimo-v2.6-flash", "auto/glm-5-turbo"],
    },
    {
        "key": "reviewer:commercial_player",
        "group": "策划与评审",
        "label": "评审 · 玩家视角",
        "recommended_trait": "挑刺前 5 分钟留存与商业钩子，建议与主策划跨厂商异构",
        "recommended_models": ["auto/glm-5-turbo", "auto/qwen3.8-flash", "auto/deepseek-v4.1-flash"],
    },
    {
        "key": "reviewer:narrative",
        "group": "策划与评审",
        "label": "评审 · 叙事策划",
        "recommended_trait": "把关人物动机、文风克制与剧情张力，偏强中文叙事模型",
        "recommended_models": ["auto/mimo-v2.6-flash", "auto/qwen3.8-flash", "auto/glm-5-turbo"],
    },
    {
        "key": "reviewer:tech",
        "group": "策划与评审",
        "label": "评审 · 程序评估",
        "recommended_trait": "查状态死锁、并发边界与架构可行性，首选编程推理模型或 CLI",
        "recommended_models": ["auto/deepseek-v4.1-flash", "auto/qwen3.8-flash", "auto/glm-5-turbo"],
    },
    {
        "key": "reviewer:art",
        "group": "策划与评审",
        "label": "评审 · 美术评估",
        "recommended_trait": "查风格统一、图底分离与 2D 资产控量，偏强视觉审美模型",
        "recommended_models": ["auto/glm-5-turbo", "auto/qwen3.8-flash", "auto/mimo-v2.6-flash"],
    },
    {
        "key": "conflict_triage",
        "group": "策划与评审",
        "label": "分歧归类助手",
        "recommended_trait": "仅读修改单摘要做轻量归类，选响应快、低成本模型即可",
        "recommended_models": ["auto/qwen3.8-flash", "auto/deepseek-v4.1-flash", "auto/subq-savant-1.4-free"],
    },
    {
        "key": "specialist:system",
        "group": "设计展开与体检",
        "label": "详细设计 · 程序系统",
        "recommended_trait": "编写严谨 5 槽位规则与交互矩阵，偏强结构化工程规格模型",
        "recommended_models": ["auto/deepseek-v4.1-flash", "auto/qwen3.8-flash", "auto/glm-5-turbo"],
    },
    {
        "key": "specialist:narrative",
        "group": "设计展开与体检",
        "label": "详细设计 · 叙事文案",
        "recommended_trait": "撰写场景情绪节拍与对话样例，偏文笔自然细腻的模型",
        "recommended_models": ["auto/mimo-v2.6-flash", "auto/qwen3.8-flash", "auto/deepseek-v4.1-flash"],
    },
    {
        "key": "specialist:art",
        "group": "设计展开与体检",
        "label": "详细设计 · 美术视觉",
        "recommended_trait": "细化色板、镜头与差分资产规格，偏多模态与视觉理解模型",
        "recommended_models": ["auto/glm-5-turbo", "auto/mimo-v2.6-flash", "auto/muse-ember-1.1-free"],
    },
    {
        "key": "specialist:audio",
        "group": "设计展开与体检",
        "label": "详细设计 · 音频声景",
        "recommended_trait": "设计乐器编制、自适应切轨与交互音效，快速通用模型即可",
        "recommended_models": ["auto/qwen3.8-flash", "auto/glm-5-turbo", "auto/subq-savant-1.4-free"],
    },
    {
        "key": "post_write_auditor",
        "group": "设计展开与体检",
        "label": "质量体检评估员",
        "recommended_trait": "独立冷读盲测体验与跨表一致性，强烈建议与主策划异构",
        "recommended_models": ["auto/glm-5-turbo", "auto/deepseek-v4.1-flash", "auto/qwen3.8-flash"],
    },
]


_FAILOVER_HTTP_STATUS_RE = re.compile(r"\b(401|403|404|408|429|500|502|503|504)\b")
_FAILOVER_ERROR_KEYWORDS: Tuple[str, ...] = (
    "timeout",
    "timed out",
    "超时",
    "empty content",
    "no content",
    "空内容",
    "未返回有效 json",
    "json 解析失败",
    "json解析失败",
    "invalid json",
    "jsondecodeerror",
    "rate limit",
    "ratelimit",
    "too many requests",
    "限流",
    "quota",
    "配额",
    "overloaded",
    "exhausted",
    "insufficient",
    "connection",
    "refused",
    "reset",
    "unreachable",
    "bad gateway",
    "service unavailable",
    "authentication",
    "unauthorized",
    "forbidden",
    "invalid api key",
    "api key",
    "model not found",
    "not found",
    "unavailable",
    "cli exited",
    "exited non-zero",
    "non-zero",
    "exit code",
    "退出码",
)


def _is_failover_worthy_error(error_message: str) -> bool:
    """判断错误是否属于可自动切模恢复的传输/鉴权/限流/空响应/JSON解析类故障。"""
    msg = str(error_message or "").strip().lower()
    if not msg:
        return False
    if _FAILOVER_HTTP_STATUS_RE.search(msg):
        return True
    return any(kw in msg for kw in _FAILOVER_ERROR_KEYWORDS)


def _preserve_error_tail(text: str, limit: int = 1000) -> str:
    raw = str(text or "").strip()
    if len(raw) <= limit:
        return raw
    head = max(1, limit // 3)
    tail = max(1, limit - head - 1)
    return raw[:head] + "…" + raw[-tail:]


class _FailoverRuntimeAdapter:
    """
    运行期透明自动切模代理：
    - 仅在 live 模式且注册了 failover_handler 时由 registry.get()/card_pool() 返回；
    - raw adapter 仍保存在 registry._adapters 中，不破坏既有单测直接替换/读取行为；
    - 失败时优先尝试同角色 fallback，再回调 registry._failover_handler（模型池先探活后切换）。
    """

    def __init__(
        self,
        registry: "AdapterRegistry",
        agent_key: str,
        primary: RuntimeAdapter,
        max_failovers: int = 2,
    ) -> None:
        self._registry = registry
        self._agent_key = agent_key
        self._current: RuntimeAdapter = primary
        self._max_failovers = max(0, int(max_failovers))

    @property
    def role(self) -> str:
        return str(getattr(self._current, "role", self._agent_key))

    @property
    def mode(self) -> Literal["mock", "api", "cli"]:
        return getattr(self._current, "mode", "mock")

    @property
    def provider(self) -> str:
        return str(getattr(self._current, "provider", ""))

    @property
    def model(self) -> str:
        return str(getattr(self._current, "model", ""))

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
    ) -> AdapterResponse:
        current = self._current
        resp = current.invoke(
            task_kind,
            system_prompt,
            user_payload,
            timeout_sec=timeout_sec,
            max_attempts=max_attempts,
        )
        if resp.ok:
            return resp
        if getattr(current, "mode", "mock") not in ("api", "cli"):
            return resp
        if not _is_failover_worthy_error(resp.error_message):
            return resp

        tried: set[Tuple[str, str]] = {
            (str(getattr(current, "provider", "") or ""), str(getattr(current, "model", "") or ""))
        }
        for _ in range(self._max_failovers):
            next_adp: Optional[RuntimeAdapter] = None
            fallback = self._registry.get_fallback(self._agent_key)
            if fallback is not None and getattr(fallback, "mode", "mock") != "mock":
                fb_pair = (
                    str(getattr(fallback, "provider", "") or ""),
                    str(getattr(fallback, "model", "") or ""),
                )
                if fb_pair not in tried:
                    next_adp = fallback

            if next_adp is None:
                handler = self._registry._get_failover_handler()
                if handler is None:
                    break
                try:
                    next_adp = handler(
                        agent_key=self._agent_key,
                        failed_provider=str(getattr(current, "provider", "") or ""),
                        failed_model=str(getattr(current, "model", "") or ""),
                        error_message=str(resp.error_message or ""),
                        tried=set(tried),
                    )
                except Exception:
                    break

            if next_adp is None or getattr(next_adp, "mode", "mock") == "mock":
                break
            next_pair = (
                str(getattr(next_adp, "provider", "") or ""),
                str(getattr(next_adp, "model", "") or ""),
            )
            if next_pair in tried:
                break

            event = {
                "agent_key": self._agent_key,
                "from_model": str(getattr(current, "model", "") or ""),
                "to_model": str(getattr(next_adp, "model", "") or ""),
                "from_provider": str(getattr(current, "provider", "") or ""),
                "to_provider": str(getattr(next_adp, "provider", "") or ""),
                "task_kind": str(task_kind or ""),
                "reason": _preserve_error_tail(str(resp.error_message or ""), 1000),
                "reason_detail": str(
                    getattr(resp, "error_detail", "") or resp.error_message or ""
                )[:4000],
                "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            self._registry._notify_failover(event)

            current = next_adp
            self._current = next_adp
            tried.add(next_pair)
            resp = current.invoke(
                task_kind,
                system_prompt,
                user_payload,
                timeout_sec=timeout_sec,
                max_attempts=max_attempts,
            )
            if resp.ok:
                return resp
            if getattr(current, "mode", "mock") not in ("api", "cli"):
                return resp
            if not _is_failover_worthy_error(resp.error_message):
                return resp

        return resp


class AdapterRegistry:
    """
    按角色解析、缓存并支持「零重启实时热插拔」的 RuntimeAdapter 注册表：
    - 可随时在界面「设置」中切换全局 Mock/实时模式，或为每个 Agent 单独指定 adapter/provider/model/api_base/api_key；
    - 持久化到本地 .deliberation/_runtime_settings.json（已 gitignore，不污染仓库）。
    """

    def __init__(
        self,
        config: Dict[str, Any],
        *,
        force_mock: bool = False,
        settings_path: Optional[Path] = None,
    ) -> None:
        self._lock = threading.RLock()
        self.config = copy.deepcopy(config)
        self.settings_path = settings_path
        self._cli_force_mock = bool(force_mock)
        self._config_test_mode = bool(config.get("test_mode", {}).get("all_adapters_mock", False))
        self._persisted: Dict[str, Any] = {}
        self._stored_force_mock: Optional[bool] = None
        self._mode_notice: Optional[Dict[str, Any]] = None
        self.force_mock = False
        self._specs: Dict[str, Dict[str, Any]] = {}
        self._adapters: Dict[str, RuntimeAdapter] = {}
        self._fallbacks: Dict[str, RuntimeAdapter] = {}
        self._card_pool: List[RuntimeAdapter] = []
        self._failover_handler: Optional[Callable[..., Optional[RuntimeAdapter]]] = None
        self._failover_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._init_default_specs()
        self._load_persisted_settings()
        self._stored_force_mock = self._read_stored_mock()
        # 统一模式解析：显式 CLI/配置硬约束 > 持久化设置 > 默认 live。
        # 持久化设置既不能把 mock 反转为 live，也不能把 live 静默降级为 mock；
        # 自相矛盾时抛 PoolModeError（明确错误码），而不是静默选边。
        self.force_mock = self._resolve_force_mock()
        # 启动即校验：live 进程绝不允许携带 mock 槽位（含备用模型）。
        self._validate_specs(self._specs, self.force_mock)
        self._rebuild_all()

    # -- 统一模式解析 -------------------------------------------------------
    def _persisted_mode_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if "force_mock" in self._persisted:
            payload["force_mock"] = bool(self._persisted["force_mock"])
        if "pool_mode" in self._persisted:
            payload["pool_mode"] = self._persisted["pool_mode"]
        if "mode" in self._persisted:
            payload["mode"] = self._persisted["mode"]
        return payload

    def mode_resolution(self) -> PoolModeResolution:
        """统一模式解析结果（含来源与冲突错误码），供设置面板与审计使用。"""
        with self._lock:
            return inspect_pool_mode(
                self._cli_force_mock,
                self._config_test_mode,
                self._persisted_mode_payload(),
            )

    def pool_mode(self) -> PoolMode:
        return self.mode_resolution().mode

    def _read_stored_mock(self) -> Optional[bool]:
        """Persisted operator preference, ignoring any CLI/test-mode hard lock."""
        payload = self._persisted_mode_payload()
        if not payload:
            return None
        resolution = inspect_pool_mode(False, False, payload)
        if not resolution.ok:
            return None
        return resolution.mode == "mock"

    def _resolve_force_mock(self) -> bool:
        resolution = inspect_pool_mode(
            self._cli_force_mock,
            self._config_test_mode,
            self._persisted_mode_payload(),
        )
        if resolution.error_code:
            raise PoolModeError(resolution.error_code, resolution.message, resolution.details)
        return resolution.mode == "mock"

    def _default_env_for(self, provider: str) -> str:
        p = provider.lower()
        if p == "magpie":
            return "MAGPIE_API_KEY"
        if p in ("google", "gemini"):
            return "GEMINI_API_KEY"
        if p in ("anthropic", "claude"):
            return "ANTHROPIC_API_KEY"
        if p == "deepseek":
            return "DEEPSEEK_API_KEY"
        if p == "ollama":
            return "OLLAMA_API_KEY"
        if p == "lmstudio":
            return "OPENAI_API_KEY"
        return "OPENAI_API_KEY"

    def _normalize_spec(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        raw_adapter = spec.get("adapter")
        if raw_adapter is None or not str(raw_adapter).strip():
            # 缺省是真实 API，而不是 mock：mock 必须显式声明。
            adapter = "api"
        else:
            # 非法值保留原样，交由统一契约校验显式拒绝（不再静默降级）。
            adapter = str(raw_adapter).strip().lower()
        if adapter == "mock":
            provider_default = "mock"
            runtime_default = "mock"
            model_default = "mock-v2.1"
        elif adapter == "cli":
            provider_default = "codex-cli"
            runtime_default = "codex-cli"
            model_default = ""
        else:
            # 真实测评默认：api adapter 走本机 magpie HTTP 网关，runtime 元数据写 "api"（不再默认本地 CLI）。
            provider_default = "magpie"
            runtime_default = "api"
            model_default = ""
        provider = str(spec.get("provider", spec.get("runtime", provider_default)) or provider_default).strip()
        runtime = str(spec.get("runtime", provider if adapter == "cli" else runtime_default) or runtime_default).strip()
        model = str(spec.get("model") or model_default).strip()
        api_base = str(spec.get("api_base") or "").strip().rstrip("/")
        api_key_env = str(spec.get("api_key_env") or "").strip()
        api_key = str(spec.get("api_key") or "").strip()
        if adapter == "api":
            eff_provider = normalize_http_provider(provider)
            if eff_provider == "magpie":
                default_base = (
                    os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE
                ).strip().rstrip("/")
            else:
                default_base = (default_api_base_for_provider(eff_provider) or "").strip().rstrip("/")
            default_env = default_api_key_env_for_provider(eff_provider) or "OPENAI_API_KEY"
            # Provider 切换后清理旧 provider 默认 base/env（例如残留的 Magpie 地址/密钥名）；
            # 用户自定义的非默认 base/env 保留。
            if not api_base or is_foreign_provider_default_base(eff_provider, api_base):
                api_base = default_base
            if not api_key_env or is_foreign_provider_default_env(eff_provider, api_key_env):
                api_key_env = default_env
        else:
            api_key_env = api_key_env or self._default_env_for(runtime if adapter == "cli" else provider)
        api_key_env = api_key_env or "OPENAI_API_KEY"
        normalized = {
            "adapter": adapter,
            "provider": provider or provider_default,
            "runtime": runtime or runtime_default,
            "model": model,
            "api_base": api_base,
            "api_key_env": api_key_env,
            "api_key": api_key,
        }
        # 可选备用模型（同角色降级）：仅写 {"model": "..."} 时自动继承主配置的 adapter/provider/api_base/key。
        raw_fb = spec.get("fallback")
        if isinstance(raw_fb, dict):
            fb_payload = {k: v for k, v in raw_fb.items() if k != "fallback"}
            if any(str(fb_payload.get(k, "") or "").strip() for k in ("adapter", "provider", "runtime", "model", "api_base")):
                fb_merged = dict(normalized)
                fb_merged.update(fb_payload)
                normalized["fallback"] = self._normalize_spec(fb_merged)
        return normalized

    def _init_default_specs(self) -> None:
        ra = self.config.get("runtime_adapters", {})
        self._specs["lead_designer"] = self._normalize_spec(ra.get("lead_designer", {}))
        self._specs["feasibility_and_fusion_judge"] = self._normalize_spec(ra.get("feasibility_and_fusion_judge", {}))
        self._specs["conflict_triage"] = self._normalize_spec(ra.get("conflict_triage", {}))
        self._specs["post_write_auditor"] = self._normalize_spec(ra.get("post_write_auditor", {}))

        for role in ("commercial_player", "narrative", "tech", "art"):
            self._specs[f"reviewer:{role}"] = self._normalize_spec(ra.get("roundtable_reviewers", {}).get(role, {}))
        for disc in ("system", "narrative", "art", "audio"):
            self._specs[f"specialist:{disc}"] = self._normalize_spec(ra.get("tree_fill_specialists", {}).get(disc, {}))

        pool_specs = ra.get("card_draw_pool") or [
            {"adapter": "api", "provider": "magpie", "runtime": "api", "model": "auto/subq-savant-1.4-free", "api_key_env": "MAGPIE_API_KEY"},
            {"adapter": "api", "provider": "magpie", "runtime": "api", "model": "auto/muse-ember-1.1-free", "api_key_env": "MAGPIE_API_KEY"},
            {"adapter": "api", "provider": "magpie", "runtime": "api", "model": "auto/glm-5-turbo", "api_key_env": "MAGPIE_API_KEY"},
        ]
        for idx in range(3):
            raw_item = pool_specs[idx] if idx < len(pool_specs) else pool_specs[-1]
            self._specs[f"card_pool:{idx}"] = self._normalize_spec(raw_item)

    def _load_persisted_settings(self) -> None:
        if self.settings_path is None or not self.settings_path.exists():
            return
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return
            # 只记录持久化内容；模式判定统一交给 inspect_pool_mode（_resolve_force_mock）。
            self._persisted = dict(saved)
            agents = saved.get("agents", {})
            if isinstance(agents, dict):
                for key, override in agents.items():
                    if key in self._specs and isinstance(override, dict):
                        merged = dict(self._specs[key])
                        merged.update(override)
                        self._specs[key] = self._normalize_spec(merged)
        except Exception:
            pass

    def _persist_settings(self, stored_mock: Optional[bool] = None) -> None:
        persisted_mock = self._stored_force_mock if stored_mock is None else bool(stored_mock)
        if persisted_mock is None:
            persisted_mock = False
        payload = {
            "force_mock": persisted_mock,
            "pool_mode": "mock" if persisted_mock else "live",
            "agents": self._specs,
        }
        # 内存中的持久化视图与磁盘保持一致，供 mode_resolution() 立即反映新设置。
        self._persisted = dict(payload)
        if self.settings_path is None:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_path.with_name(
            f"{self.settings_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        )
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)

    def _validate_specs(self, specs: Dict[str, Dict[str, Any]], mock_mode: bool) -> None:
        """Validate a complete spec map through the unified pool contract."""
        pool = from_l1_specs(specs, mode="mock" if mock_mode else "live", force_mock=mock_mode)
        pool.validate()
        if not mock_mode:
            for role, spec in specs.items():
                fallback = spec.get("fallback")
                if isinstance(fallback, dict) and str(fallback.get("adapter", "")).strip().lower() == "mock":
                    raise PoolModeError(
                        ERR_MOCK_NOT_EXPLICIT,
                        f"live 模式下角色 {role} 的备用模型不得使用 mock adapter。",
                        {"role": f"{role}:fallback", "adapter": "mock", "pool_mode": "live"},
                    )

    @staticmethod
    def _extract_explicit_mode(payload: Dict[str, Any]) -> Optional[bool]:
        explicit: Optional[bool] = None
        if payload.get("force_mock") is not None:
            explicit = bool(payload["force_mock"])
        if payload.get("pool_mode") is not None:
            normalized = normalize_mode(payload["pool_mode"])
            if normalized is None:
                raise PoolModeError(
                    ERR_SLOT_INVALID,
                    f"未知的 pool_mode：{payload['pool_mode']!r}（仅允许 live/mock）。",
                    {"pool_mode": payload["pool_mode"]},
                )
            pool_mock = normalized == "mock"
            if explicit is not None and explicit != pool_mock:
                raise PoolModeError(
                    ERR_MODE_CONFLICT,
                    "请求同时给出互相矛盾的 force_mock 与 pool_mode。",
                    {
                        "force_mock": explicit,
                        "pool_mode": payload["pool_mode"],
                    },
                )
            explicit = pool_mock
        return explicit

    def _make_adapter(self, role: str, spec: Dict[str, Any]) -> RuntimeAdapter:
        from .api_adapter import ApiRuntimeAdapter
        from .cli_adapter import CliRuntimeAdapter
        from .mock_adapter import MockRuntimeAdapter

        mode = "mock" if self.force_mock else str(spec.get("adapter", "api")).lower()
        provider = str(spec.get("provider", spec.get("runtime", "openai")))
        model = str(spec.get("model", ""))
        if mode == "mock":
            return MockRuntimeAdapter(role=role, provider=provider, model=model)
        if mode == "cli":
            allowlist_map = self.config.get("safety", {}).get("env_allowlist", {})
            runtime = str(spec.get("runtime", provider or "gemini-cli"))
            return CliRuntimeAdapter(
                role=role,
                runtime=runtime,
                model=model,
                env_allowlist=list(allowlist_map.get(runtime, [spec.get("api_key_env", "OPENAI_API_KEY")])),
                api_key_env=str(spec.get("api_key_env", "")),
                api_key=spec.get("api_key") or None,
            )
        backoff = self.config.get("safety", {}).get("api_backoff", {})
        return ApiRuntimeAdapter(
            role=role,
            provider=provider,
            model=model,
            api_base=spec.get("api_base") or None,
            api_key_env=str(spec.get("api_key_env", "OPENAI_API_KEY")),
            api_key=spec.get("api_key") or None,
            max_retries=int(backoff.get("max_retries", 3)),
            backoff_base_sec=float(backoff.get("base_sec", 2.0)),
        )

    def _rebuild_all(self) -> None:
        new_adapters: Dict[str, RuntimeAdapter] = {}
        new_fallbacks: Dict[str, RuntimeAdapter] = {}
        for key, spec in self._specs.items():
            if not key.startswith("card_pool:"):
                new_adapters[key] = self._make_adapter(key, spec)
                fb_spec = spec.get("fallback")
                if isinstance(fb_spec, dict) and fb_spec.get("model"):
                    new_fallbacks[key] = self._make_adapter(f"{key}:fallback", fb_spec)
        new_pool: List[RuntimeAdapter] = []
        for idx in range(3):
            spec = self._specs[f"card_pool:{idx}"]
            new_pool.append(self._make_adapter(f"card_gen:{idx + 1}", spec))
        self._adapters = new_adapters
        self._fallbacks = new_fallbacks
        self._card_pool = new_pool

    def set_failover_handler(
        self,
        handler: Optional[Callable[..., Optional[RuntimeAdapter]]],
    ) -> None:
        with self._lock:
            self._failover_handler = handler

    def _get_failover_handler(self) -> Optional[Callable[..., Optional[RuntimeAdapter]]]:
        with self._lock:
            return self._failover_handler

    def add_failover_listener(self, listener: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if listener not in self._failover_listeners:
                self._failover_listeners.append(listener)

    def remove_failover_listener(self, listener: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            self._failover_listeners = [fn for fn in self._failover_listeners if fn is not listener]

    def _notify_failover(self, event: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._failover_listeners)
        for fn in listeners:
            try:
                fn(dict(event))
            except Exception:
                pass

    def replace_agent_spec(self, key: str, spec_updates: Dict[str, Any]) -> RuntimeAdapter:
        """在锁内仅重建并替换单个槽位的适配器（不影响其余角色），存在 settings_path 时落盘。"""
        with self._lock:
            if key not in self._specs:
                raise KeyError(f"Unknown agent key: {key}")
            merged = dict(self._specs[key])
            for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                if field_name in spec_updates and spec_updates[field_name] is not None:
                    merged[field_name] = spec_updates[field_name]
            if spec_updates.get("clear_api_key"):
                merged["api_key"] = ""
            elif spec_updates.get("api_key"):
                merged["api_key"] = str(spec_updates["api_key"]).strip()
            if isinstance(spec_updates.get("fallback"), dict):
                merged["fallback"] = spec_updates["fallback"]
            elif spec_updates.get("clear_fallback"):
                merged.pop("fallback", None)
            normalized = self._normalize_spec(merged)
            candidate_specs = dict(self._specs)
            candidate_specs[key] = normalized
            self._validate_specs(candidate_specs, self.force_mock)

            if key.startswith("card_pool:"):
                idx = int(key.split(":", 1)[1])
                new_adp = self._make_adapter(f"card_gen:{idx + 1}", normalized)
                self._specs[key] = normalized
                if 0 <= idx < len(self._card_pool):
                    self._card_pool[idx] = new_adp
            else:
                new_adp = self._make_adapter(key, normalized)
                self._specs[key] = normalized
                self._adapters[key] = new_adp
                fb_spec = normalized.get("fallback")
                if isinstance(fb_spec, dict) and fb_spec.get("model"):
                    self._fallbacks[key] = self._make_adapter(f"{key}:fallback", fb_spec)
                elif spec_updates.get("clear_fallback"):
                    self._fallbacks.pop(key, None)

            if self.settings_path is not None:
                self._persist_settings()
            return new_adp

    def get(self, key: str) -> RuntimeAdapter:
        with self._lock:
            if key not in self._adapters:
                from .mock_adapter import MockRuntimeAdapter

                return MockRuntimeAdapter(role=key, provider="mock", model="mock-fallback")
            adp = self._adapters[key]
            if self.force_mock or self._failover_handler is None or getattr(adp, "mode", "mock") == "mock":
                return adp
            return _FailoverRuntimeAdapter(registry=self, agent_key=key, primary=adp, max_failovers=2)

    def get_fallback(self, key: str) -> Optional[RuntimeAdapter]:
        """返回同角色备用模型适配器（未配置备用模型时返回 None）。"""
        with self._lock:
            return self._fallbacks.get(key)

    def card_pool(self) -> List[RuntimeAdapter]:
        with self._lock:
            if self.force_mock or self._failover_handler is None:
                return list(self._card_pool)
            out: List[RuntimeAdapter] = []
            for idx, adp in enumerate(self._card_pool):
                if getattr(adp, "mode", "mock") == "mock":
                    out.append(adp)
                else:
                    out.append(
                        _FailoverRuntimeAdapter(
                            registry=self,
                            agent_key=f"card_pool:{idx}",
                            primary=adp,
                            max_failovers=2,
                        )
                    )
            return out

    def get_settings_snapshot(self) -> Dict[str, Any]:
        """返回供前端「设置」面板展示与编辑的安全快照（附本机可用 CLI 探测，严禁明文回传已存 API Key）。"""
        from .api_adapter import is_loopback_url
        from .cli_adapter import detect_local_runtimes

        with self._lock:
            resolution = self.mode_resolution()
            pool = from_l1_specs(self._specs, mode="mock" if self.force_mock else "live", force_mock=self.force_mock)
            pool_effective_mode = pool.effective_mode()
            mock_slots = sorted(role for role, slot in pool.slots.items() if slot.is_mock)
            contract_error: Optional[Dict[str, Any]] = None
            try:
                pool.validate()
            except PoolModeError as exc:
                # live 池里仍残留 mock 槽位：绝不静默当作 live，显式报契约违规。
                contract_error = {
                    "error_code": exc.code,
                    "message": exc.message,
                    "details": dict(exc.details),
                }
            items: List[Dict[str, Any]] = []
            for entry in AGENT_CATALOG:
                key = entry["key"]
                spec = self._specs.get(key, self._normalize_spec({}))
                env_name = spec["api_key_env"]
                prov_low = spec["provider"].lower()
                is_local_gw = spec["adapter"] == "api" and (
                    prov_low in ("magpie", "ollama", "lmstudio")
                    or is_loopback_url(spec.get("api_base", ""))
                )
                has_key = bool(
                    spec.get("api_key")
                    or os.environ.get(env_name, "").strip()
                    or (prov_low in ("google", "gemini") and os.environ.get("GOOGLE_API_KEY", "").strip())
                    or is_local_gw
                )
                # 统一口径：只暴露 live/mock；真实底座细节由 adapter 字段承载。
                effective_mode = "mock" if (self.force_mock or spec["adapter"] == "mock") else "live"
                items.append(
                    {
                        "key": key,
                        "group": entry["group"],
                        "label": entry["label"],
                        "recommended_trait": entry.get("recommended_trait", ""),
                        "recommended_models": list(entry.get("recommended_models", [])),
                        "adapter": spec["adapter"],
                        "effective_mode": effective_mode,
                        "provider": spec["provider"],
                        "runtime": spec["runtime"],
                        "model": spec["model"],
                        "fallback_model": (spec.get("fallback") or {}).get("model", ""),
                        "api_base": spec["api_base"],
                        "api_key_env": env_name,
                        "has_api_key": has_key,
                    }
                )
            snapshot = {
                "force_mock": self.force_mock,
                # mode 为池声明态（live|mock）；effective_mode 为实际生效态，
                # 二者不一致即说明仍有 mock 槽位，属于显式可见状态而非静默。
                "mode": "mock" if self.force_mock else "live",
                "pool_mode": resolution.mode,
                "effective_mode": pool_effective_mode,
                "mock_slots": mock_slots,
                "mode_source": resolution.source,
                "local_env": detect_local_runtimes(),
                "agents": items,
            }
            if resolution.error_code:
                snapshot["mode_error"] = {
                    "error_code": resolution.error_code,
                    "message": resolution.message,
                    "details": dict(resolution.details),
                }
            elif self._mode_notice is not None:
                # 显式忽略硬约束下的 live 切换请求，但绝不静默：把冲突明确回传。
                snapshot["mode_error"] = dict(self._mode_notice)
                snapshot["mode_notice"] = dict(self._mode_notice)
            elif contract_error is not None:
                snapshot["mode_error"] = contract_error
            return snapshot

    def test_connection(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        实时连接测试（支持测试当前界面未保存草稿，或按 key 测试已保存的单个 Agent）：
        - 不受全局 force_mock 限制（除非明确测试 adapter=='mock'），让用户在切实时模式前就能先测通！
        """
        with self._lock:
            key = str(payload.get("key", "")).strip()
            base_spec = dict(self._specs[key]) if key in self._specs else {}
            merged = dict(base_spec)
            for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                if field_name in payload and payload[field_name] is not None:
                    merged[field_name] = payload[field_name]
            if payload.get("api_key"):
                merged["api_key"] = str(payload["api_key"]).strip()
            spec = self._normalize_spec(merged)

            # 临时构造目标适配器（直接测用户指定的真实底座，不强行覆盖成 mock）
            prev_force = self.force_mock
            self.force_mock = False
            try:
                adapter = self._make_adapter(key or "connection_test", spec)
            finally:
                self.force_mock = prev_force

        if adapter.mode == "mock":
            return {
                "ok": True,
                "mode": "mock",
                "provider": "mock",
                "model": spec["model"],
                "latency_sec": 0.0,
                "reply": "离线仿真模式正常就绪",
                "error_message": "",
            }

        raw_timeout = payload.get("timeout_sec")
        try:
            default_timeout = 55 if adapter.mode == "cli" else 25
            timeout_sec = max(5, min(120, int(raw_timeout))) if raw_timeout is not None else default_timeout
        except (TypeError, ValueError):
            timeout_sec = 55 if adapter.mode == "cli" else 25
        invoke_kwargs: Dict[str, Any] = {"timeout_sec": timeout_sec}
        if adapter.mode == "api":
            invoke_kwargs["max_attempts"] = 1
        resp = adapter.invoke(
            "connection_ping",
            '你是连接测试助手。请严格只返回 JSON 对象：{"ping":"ok"}，不要输出任何其他字符。',
            {"ping": "hello"},
            **invoke_kwargs,
        )
        return {
            "ok": resp.ok,
            "mode": adapter.mode,
            "provider": resp.provider,
            "model": resp.model,
            "latency_sec": resp.runtime_sec,
            "reply": json.dumps(resp.payload, ensure_ascii=False)[:120] if resp.ok else "",
            "error_message": resp.error_message,
        }

    def apply_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """零重启热更新全部或单个 Agent 的底座与指定模型，并持久化到本地。"""
        with self._lock:
            self._mode_notice = None
            explicit_mode = self._extract_explicit_mode(payload)
            # Explicit ``force_mock`` requests persist the user's mode preference;
            # internal derived mode (e.g. pool temporarily empty) must not rewrite
            # disk unless the caller explicitly asked for it.
            persist_mode = bool(payload.get("persist_mode", True))
            hard_locked = self._cli_force_mock or self._config_test_mode
            requested_mock = self.force_mock if explicit_mode is None else explicit_mode
            notice: Optional[Dict[str, Any]] = None

            # 显式 CLI --mock / test_mode 是硬约束：界面不能把 mock 改成 live。
            # 这里显式忽略并回传 mode_notice（而不是静默成功），确保对外状态永远反映真实模式。
            if hard_locked and not requested_mock:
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

            # 磁盘上的持久化偏好不应被 --mock 进程顺手污染成 mock；
            # 只有调用方显式请求 mock 时才写入 mock。
            if not persist_mode:
                stored_mock = self._stored_force_mock if self._stored_force_mock is not None else False
            elif explicit_mode is not None:
                if hard_locked and not explicit_mode:
                    stored_mock = self._stored_force_mock if self._stored_force_mock is not None else False
                else:
                    stored_mock = explicit_mode
            elif hard_locked:
                stored_mock = self._stored_force_mock if self._stored_force_mock is not None else False
            else:
                stored_mock = self._stored_force_mock if self._stored_force_mock is not None else False

            # 事务式更新：先在工作副本上应用全部变更并校验，失败时不留下半成品。
            new_specs = copy.deepcopy(self._specs)

            # 可选：一键将同一套模型配置套用到全部 Agent
            quick = payload.get("apply_all")
            if isinstance(quick, dict):
                for key in list(new_specs.keys()):
                    merged = dict(new_specs[key])
                    for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if field_name in quick and quick[field_name] is not None:
                            merged[field_name] = quick[field_name]
                    if quick.get("api_key"):
                        merged["api_key"] = str(quick["api_key"]).strip()
                    new_specs[key] = self._normalize_spec(merged)

            # 逐个 Agent 精细覆盖
            agents_payload = payload.get("agents")
            if isinstance(agents_payload, list):
                for item in agents_payload:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("key", ""))
                    if key not in new_specs:
                        continue
                    merged = dict(new_specs[key])
                    for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if field_name in item and item[field_name] is not None:
                            merged[field_name] = item[field_name]
                    if isinstance(item.get("fallback"), dict):
                        merged["fallback"] = item["fallback"]
                    elif item.get("clear_fallback"):
                        merged.pop("fallback", None)
                    # 只有用户显式输入新 api_key 或传 clear_api_key 时才改动密钥
                    if item.get("clear_api_key"):
                        merged["api_key"] = ""
                    elif item.get("api_key"):
                        merged["api_key"] = str(item["api_key"]).strip()
                    new_specs[key] = self._normalize_spec(merged)
            elif isinstance(agents_payload, dict):
                for key, item in agents_payload.items():
                    if key not in new_specs or not isinstance(item, dict):
                        continue
                    merged = dict(new_specs[key])
                    for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if field_name in item and item[field_name] is not None:
                            merged[field_name] = item[field_name]
                    if isinstance(item.get("fallback"), dict):
                        merged["fallback"] = item["fallback"]
                    elif item.get("clear_fallback"):
                        merged.pop("fallback", None)
                    if item.get("clear_api_key"):
                        merged["api_key"] = ""
                    elif item.get("api_key"):
                        merged["api_key"] = str(item["api_key"]).strip()
                    new_specs[key] = self._normalize_spec(merged)

            self._validate_specs(new_specs, effective_mock)
            self._specs = new_specs
            self.force_mock = effective_mock
            self._stored_force_mock = stored_mock
            self._mode_notice = notice
            self._rebuild_all()
            self._persist_settings(stored_mock)
            return self.get_settings_snapshot()

    def describe(self) -> Dict[str, Dict[str, str]]:
        with self._lock:
            info: Dict[str, Dict[str, str]] = {}
            for k, adp in self._adapters.items():
                info[k] = {"mode": adp.mode, "provider": adp.provider, "model": adp.model}
            for idx, adp in enumerate(self._card_pool, start=1):
                info[f"card_draw_pool[{idx}]"] = {"mode": adp.mode, "provider": adp.provider, "model": adp.model}
            return info


def build_adapter_registry(
    config: Dict[str, Any],
    *,
    force_mock: bool = False,
    settings_path: Optional[Path] = None,
) -> AdapterRegistry:
    return AdapterRegistry(config, force_mock=force_mock, settings_path=settings_path)

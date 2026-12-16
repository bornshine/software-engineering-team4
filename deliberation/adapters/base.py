from __future__ import annotations

import copy
import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Protocol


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
    ) -> AdapterResponse:
        ...


AGENT_CATALOG: List[Dict[str, Any]] = [
    {
        "key": "card_pool:0",
        "group": "创意发牌",
        "label": "创意发牌手 A",
        "recommended_trait": "高发散创意发牌，建议与 B/C 错开厂商避免同质化",
        "recommended_models": ["claude-sonnet-4-20250514", "gemini-2.5-pro", "claude-cli"],
    },
    {
        "key": "card_pool:1",
        "group": "创意发牌",
        "label": "创意发牌手 B",
        "recommended_trait": "玩法机制与规则张力敏感，建议与 A/C 跨厂商混搭",
        "recommended_models": ["gpt-4.1", "deepseek-chat", "codex-cli"],
    },
    {
        "key": "card_pool:2",
        "group": "创意发牌",
        "label": "创意发牌手 C",
        "recommended_trait": "脑洞反差与多模态想象力，适合 Gemini 系列快速出牌",
        "recommended_models": ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-cli"],
    },
    {
        "key": "feasibility_and_fusion_judge",
        "group": "创意发牌",
        "label": "可行性与融合判官",
        "recommended_trait": "客观算体量、剔除伪玩法与检两两冲突，首选强逻辑工程模型",
        "recommended_models": ["codex-cli", "o3-mini", "gpt-4.1"],
    },
    {
        "key": "lead_designer",
        "group": "策划与评审",
        "label": "主策划（解析/起草/合稿）",
        "recommended_trait": "全局统筹、树骨架起草与冲突合稿，推荐使用本机最强旗舰主力模型",
        "recommended_models": ["claude-sonnet-4-20250514", "gemini-2.5-pro", "gpt-4.1"],
    },
    {
        "key": "reviewer:commercial_player",
        "group": "策划与评审",
        "label": "评审 · 玩家视角",
        "recommended_trait": "挑刺前 5 分钟留存与商业钩子，建议与主策划跨厂商异构",
        "recommended_models": ["gpt-4.1", "deepseek-reasoner", "o3-mini"],
    },
    {
        "key": "reviewer:narrative",
        "group": "策划与评审",
        "label": "评审 · 叙事策划",
        "recommended_trait": "把关人物动机、文风克制与剧情张力，偏强中文叙事模型",
        "recommended_models": ["claude-sonnet-4-20250514", "deepseek-chat", "gemini-2.5-pro"],
    },
    {
        "key": "reviewer:tech",
        "group": "策划与评审",
        "label": "评审 · 程序评估",
        "recommended_trait": "查状态死锁、并发边界与架构可行性，首选编程推理模型或 CLI",
        "recommended_models": ["codex-cli", "o3-mini", "gpt-4.1"],
    },
    {
        "key": "reviewer:art",
        "group": "策划与评审",
        "label": "评审 · 美术评估",
        "recommended_trait": "查风格统一、图底分离与 2D 资产控量，偏强视觉审美模型",
        "recommended_models": ["gemini-2.5-pro", "gpt-4o", "claude-sonnet-4-20250514"],
    },
    {
        "key": "conflict_triage",
        "group": "策划与评审",
        "label": "分歧归类助手",
        "recommended_trait": "仅读修改单摘要做轻量归类，选响应快、低成本模型即可",
        "recommended_models": ["gemini-2.5-flash", "gpt-4o-mini", "deepseek-chat"],
    },
    {
        "key": "specialist:system",
        "group": "设计展开与体检",
        "label": "详细设计 · 程序系统",
        "recommended_trait": "编写严谨 5 槽位规则与交互矩阵，偏强结构化工程规格模型",
        "recommended_models": ["codex-cli", "gpt-4.1", "o3-mini"],
    },
    {
        "key": "specialist:narrative",
        "group": "设计展开与体检",
        "label": "详细设计 · 叙事文案",
        "recommended_trait": "撰写场景情绪节拍与对话样例，偏文笔自然细腻的模型",
        "recommended_models": ["claude-sonnet-4-20250514", "gemini-2.5-pro", "deepseek-chat"],
    },
    {
        "key": "specialist:art",
        "group": "设计展开与体检",
        "label": "详细设计 · 美术视觉",
        "recommended_trait": "细化色板、镜头与差分资产规格，偏多模态与视觉理解模型",
        "recommended_models": ["gemini-2.5-pro", "gpt-4o", "gemini-cli"],
    },
    {
        "key": "specialist:audio",
        "group": "设计展开与体检",
        "label": "详细设计 · 音频声景",
        "recommended_trait": "设计乐器编制、自适应切轨与交互音效，快速通用模型即可",
        "recommended_models": ["gemini-2.5-flash", "gpt-4o-mini", "gpt-4.1"],
    },
    {
        "key": "post_write_auditor",
        "group": "设计展开与体检",
        "label": "质量体检评估员",
        "recommended_trait": "独立冷读盲测体验与跨表一致性，强烈建议与主策划异构",
        "recommended_models": ["gpt-4.1", "o3-mini", "deepseek-reasoner"],
    },
]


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
        self.force_mock = force_mock or bool(config.get("test_mode", {}).get("all_adapters_mock", False))
        self._specs: Dict[str, Dict[str, Any]] = {}
        self._adapters: Dict[str, RuntimeAdapter] = {}
        self._card_pool: List[RuntimeAdapter] = []
        self._init_default_specs()
        self._load_persisted_settings()
        self._rebuild_all()

    def _default_env_for(self, provider: str) -> str:
        p = provider.lower()
        if p == "magpie":
            return "MAGPIE_API_KEY"
        if p in ("google", "gemini-cli", "agy-cli"):
            return "GEMINI_API_KEY"
        if p in ("anthropic", "claude-cli"):
            return "ANTHROPIC_API_KEY"
        if p == "deepseek":
            return "DEEPSEEK_API_KEY"
        return "OPENAI_API_KEY"

    def _normalize_spec(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        adapter = str(spec.get("adapter", "mock")).lower()
        if adapter not in ("mock", "api", "cli"):
            adapter = "mock"
        provider = str(spec.get("provider", spec.get("runtime", "openai" if adapter == "api" else "mock"))).strip()
        runtime = str(spec.get("runtime", provider if adapter == "cli" else "codex-cli")).strip()
        model = str(spec.get("model", "mock-v2.1")).strip() or "mock-v2.1"
        api_base = str(spec.get("api_base") or "").strip()
        api_key_env = str(spec.get("api_key_env") or self._default_env_for(runtime if adapter == "cli" else provider)).strip() or "OPENAI_API_KEY"
        api_key = str(spec.get("api_key") or "").strip()
        return {
            "adapter": adapter,
            "provider": provider or ("codex-cli" if adapter == "cli" else "openai"),
            "runtime": runtime or "codex-cli",
            "model": model,
            "api_base": api_base,
            "api_key_env": api_key_env,
            "api_key": api_key,
        }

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
            {"adapter": "api", "provider": "anthropic", "model": "claude-sonnet-4-20250514", "api_key_env": "ANTHROPIC_API_KEY"},
            {"adapter": "api", "provider": "openai", "model": "gpt-4.1", "api_key_env": "OPENAI_API_KEY"},
            {"adapter": "api", "provider": "google", "model": "gemini-2.5-pro", "api_key_env": "GEMINI_API_KEY"},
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
            if "force_mock" in saved:
                self.force_mock = bool(saved["force_mock"])
            agents = saved.get("agents", {})
            if isinstance(agents, dict):
                for key, override in agents.items():
                    if key in self._specs and isinstance(override, dict):
                        merged = dict(self._specs[key])
                        merged.update(override)
                        self._specs[key] = self._normalize_spec(merged)
        except Exception:
            pass

    def _persist_settings(self) -> None:
        if self.settings_path is None:
            return
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"force_mock": self.force_mock, "agents": self._specs}
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)

    def _make_adapter(self, role: str, spec: Dict[str, Any]) -> RuntimeAdapter:
        from .api_adapter import ApiRuntimeAdapter
        from .cli_adapter import CliRuntimeAdapter
        from .mock_adapter import MockRuntimeAdapter

        mode = "mock" if self.force_mock else str(spec.get("adapter", "mock")).lower()
        provider = str(spec.get("provider", spec.get("runtime", "mock")))
        model = str(spec.get("model", "mock-v2.1"))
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
        for key, spec in self._specs.items():
            if not key.startswith("card_pool:"):
                new_adapters[key] = self._make_adapter(key, spec)
        new_pool: List[RuntimeAdapter] = []
        for idx in range(3):
            spec = self._specs[f"card_pool:{idx}"]
            new_pool.append(self._make_adapter(f"card_gen:{idx + 1}", spec))
        self._adapters = new_adapters
        self._card_pool = new_pool

    def get(self, key: str) -> RuntimeAdapter:
        with self._lock:
            if key not in self._adapters:
                from .mock_adapter import MockRuntimeAdapter

                return MockRuntimeAdapter(role=key, provider="mock", model="mock-fallback")
            return self._adapters[key]

    def card_pool(self) -> List[RuntimeAdapter]:
        with self._lock:
            return list(self._card_pool)

    def get_settings_snapshot(self) -> Dict[str, Any]:
        """返回供前端「设置」面板展示与编辑的安全快照（附本机可用 CLI 探测，严禁明文回传已存 API Key）。"""
        from .api_adapter import is_loopback_url
        from .cli_adapter import detect_local_runtimes

        with self._lock:
            items: List[Dict[str, Any]] = []
            for entry in AGENT_CATALOG:
                key = entry["key"]
                spec = self._specs.get(key, self._normalize_spec({}))
                env_name = spec["api_key_env"]
                is_local_gw = spec["adapter"] == "api" and (
                    spec["provider"].lower() == "magpie" or is_loopback_url(spec.get("api_base", ""))
                )
                has_key = bool(spec.get("api_key") or os.environ.get(env_name, "").strip() or is_local_gw)
                effective_mode = "mock" if self.force_mock else spec["adapter"]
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
                        "api_base": spec["api_base"],
                        "api_key_env": env_name,
                        "has_api_key": has_key,
                    }
                )
            return {
                "force_mock": self.force_mock,
                "mode": "mock" if self.force_mock else "live",
                "local_env": detect_local_runtimes(),
                "agents": items,
            }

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

        resp = adapter.invoke(
            "connection_ping",
            '你是连接测试助手。请严格只返回 JSON 对象：{"ping":"ok"}，不要输出任何其他字符。',
            {"ping": "hello"},
            timeout_sec=35,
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
            if "force_mock" in payload:
                self.force_mock = bool(payload["force_mock"])

            # 可选：一键将同一套模型配置套用到全部 Agent
            quick = payload.get("apply_all")
            if isinstance(quick, dict):
                for key in list(self._specs.keys()):
                    merged = dict(self._specs[key])
                    for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if field_name in quick and quick[field_name] is not None:
                            merged[field_name] = quick[field_name]
                    if quick.get("api_key"):
                        merged["api_key"] = str(quick["api_key"]).strip()
                    self._specs[key] = self._normalize_spec(merged)

            # 逐个 Agent 精细覆盖
            agents_payload = payload.get("agents")
            if isinstance(agents_payload, list):
                for item in agents_payload:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("key", ""))
                    if key not in self._specs:
                        continue
                    merged = dict(self._specs[key])
                    for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if field_name in item and item[field_name] is not None:
                            merged[field_name] = item[field_name]
                    # 只有用户显式输入新 api_key 或传 clear_api_key 时才改动密钥
                    if item.get("clear_api_key"):
                        merged["api_key"] = ""
                    elif item.get("api_key"):
                        merged["api_key"] = str(item["api_key"]).strip()
                    self._specs[key] = self._normalize_spec(merged)
            elif isinstance(agents_payload, dict):
                for key, item in agents_payload.items():
                    if key not in self._specs or not isinstance(item, dict):
                        continue
                    merged = dict(self._specs[key])
                    for field_name in ("adapter", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if field_name in item and item[field_name] is not None:
                            merged[field_name] = item[field_name]
                    if item.get("clear_api_key"):
                        merged["api_key"] = ""
                    elif item.get("api_key"):
                        merged["api_key"] = str(item["api_key"]).strip()
                    self._specs[key] = self._normalize_spec(merged)

            self._rebuild_all()
            self._persist_settings()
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

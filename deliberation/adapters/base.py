from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Protocol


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


class AdapterRegistry:
    """按角色解析与缓存 RuntimeAdapter，支持 --mock 全局一键离线仿真。"""

    def __init__(self, config: Dict[str, Any], *, force_mock: bool = False) -> None:
        self.config = config
        self.force_mock = force_mock or bool(config.get("test_mode", {}).get("all_adapters_mock", False))
        self._adapters: Dict[str, RuntimeAdapter] = {}
        self._card_pool: List[RuntimeAdapter] = []
        self._build_all()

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
            runtime = str(spec.get("runtime", "codex-cli"))
            return CliRuntimeAdapter(
                role=role,
                runtime=runtime,
                model=model,
                env_allowlist=list(allowlist_map.get(runtime, [spec.get("api_key_env", "OPENAI_API_KEY")])),
            )
        backoff = self.config.get("safety", {}).get("api_backoff", {})
        return ApiRuntimeAdapter(
            role=role,
            provider=provider,
            model=model,
            api_base=spec.get("api_base"),
            api_key_env=str(spec.get("api_key_env", "OPENAI_API_KEY")),
            max_retries=int(backoff.get("max_retries", 3)),
            backoff_base_sec=float(backoff.get("base_sec", 2.0)),
        )

    def _build_all(self) -> None:
        ra = self.config.get("runtime_adapters", {})
        self._adapters["lead_designer"] = self._make_adapter("lead_designer", ra.get("lead_designer", {}))
        self._adapters["feasibility_and_fusion_judge"] = self._make_adapter(
            "feasibility_and_fusion_judge", ra.get("feasibility_and_fusion_judge", {})
        )
        self._adapters["conflict_triage"] = self._make_adapter("conflict_triage", ra.get("conflict_triage", {}))
        self._adapters["post_write_auditor"] = self._make_adapter(
            "post_write_auditor", ra.get("post_write_auditor", {})
        )

        for role, spec in ra.get("roundtable_reviewers", {}).items():
            self._adapters[f"reviewer:{role}"] = self._make_adapter(f"reviewer:{role}", spec)
        for disc, spec in ra.get("tree_fill_specialists", {}).items():
            self._adapters[f"specialist:{disc}"] = self._make_adapter(f"specialist:{disc}", spec)

        pool_specs = ra.get("card_draw_pool") or [
            {"adapter": "mock", "provider": "anthropic", "model": "creative-a"},
            {"adapter": "mock", "provider": "openai", "model": "creative-b"},
            {"adapter": "mock", "provider": "google", "model": "creative-c"},
        ]
        self._card_pool = [
            self._make_adapter(f"card_gen:{idx}", spec) for idx, spec in enumerate(pool_specs, start=1)
        ]

    def get(self, key: str) -> RuntimeAdapter:
        if key not in self._adapters:
            from .mock_adapter import MockRuntimeAdapter

            return MockRuntimeAdapter(role=key, provider="mock", model="mock-fallback")
        return self._adapters[key]

    def card_pool(self) -> List[RuntimeAdapter]:
        return list(self._card_pool)

    def describe(self) -> Dict[str, Dict[str, str]]:
        info: Dict[str, Dict[str, str]] = {}
        for k, adp in self._adapters.items():
            info[k] = {"mode": adp.mode, "provider": adp.provider, "model": adp.model}
        for idx, adp in enumerate(self._card_pool, start=1):
            info[f"card_draw_pool[{idx}]"] = {"mode": adp.mode, "provider": adp.provider, "model": adp.model}
        return info


def build_adapter_registry(config: Dict[str, Any], *, force_mock: bool = False) -> AdapterRegistry:
    return AdapterRegistry(config, force_mock=force_mock)

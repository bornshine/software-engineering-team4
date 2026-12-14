from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from .api_worker import ApiWorker, is_loopback_url
from .base import WorkerAdapter
from .cli_worker import CliWorker, detect_local_runtimes
from .mock_worker import MockWorker

WORKER_CATALOG: List[Dict[str, Any]] = [
    {
        "key": "ROLE_TECH_LEAD",
        "group": "架构与核心代码",
        "label": "主程架构师 (TECH)",
        "recommended_trait": "擅长工程脚手架、状态事件契约与目录规划，首选强代码 Agent CLI 或顶级编程模型",
        "recommended_models": ["codex-cli", "claude-cli", "gpt-4.1"],
    },
    {
        "key": "ROLE_SYS_DEV",
        "group": "架构与核心代码",
        "label": "系统程序开发 (SYS)",
        "recommended_trait": "负责玩法模块编码与单测自修，建议高代码准确率模型或本地编程 CLI",
        "recommended_models": ["codex-cli", "claude-cli", "deepseek-reasoner"],
    },
    {
        "key": "ROLE_NARRATIVE",
        "group": "内容与资产生产",
        "label": "叙事文案生产 (NAR)",
        "recommended_trait": "负责剧情分支、台词与结构化数据表，偏强中文文风与长上下文一致性模型",
        "recommended_models": ["claude-sonnet-4-20250514", "gemini-2.5-pro", "deepseek-chat"],
    },
    {
        "key": "ROLE_ART_2D",
        "group": "内容与资产生产",
        "label": "2D 美术资产 (ART)",
        "recommended_trait": "负责风格化 2D 资产规格与程序化图元脚本，建议强视觉审美与多模态模型",
        "recommended_models": ["gemini-2.5-pro", "gpt-4o", "claude-sonnet-4-20250514"],
    },
    {
        "key": "ROLE_AUDIO",
        "group": "内容与资产生产",
        "label": "音频声景生产 (AUD)",
        "recommended_trait": "负责配乐轨与交互音效合成脚本，通用高性价比快速模型即可胜任",
        "recommended_models": ["gemini-2.5-flash", "gpt-4o-mini", "deepseek-chat"],
    },
    {
        "key": "ROLE_QA_INTEG",
        "group": "集成与独立验收",
        "label": "集成与 QA 验收 (QA)",
        "recommended_trait": "负责独立场景编写、L2 审阅与视觉核查，建议与主程跨厂商异构且支持视觉的模型",
        "recommended_models": ["gemini-2.5-pro", "gpt-4o", "o3-mini"],
    },
]


class WorkerRegistry:
    """
    第二层（编排层）零重启热插拔 Worker 注册表：
    - 统一管理 6 大工种 Worker 的 mode (cli/api/mock)、provider/runtime、model、api_base、api_key；
    - 持久化到本地 .orchestrator/_runtime_settings.json（不进 Git，每台机器独立配置）；
    - 与第一层共用同一套热插拔语义，可由讨论层「模型配置」专页或编排器自身 API 实时热切换。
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
        self.force_mock = force_mock or bool(config.get("test_mode", {}).get("all_workers_mock", False))
        self._specs: Dict[str, Dict[str, Any]] = {}
        self._init_default_specs()
        self._load_persisted_settings()

    def _default_env_for(self, provider: str) -> str:
        p = provider.lower()
        if p == "magpie":
            return "MAGPIE_API_KEY"
        if p in ("google", "gemini-cli"):
            return "GEMINI_API_KEY"
        if p in ("anthropic", "claude-cli"):
            return "ANTHROPIC_API_KEY"
        if p == "deepseek":
            return "DEEPSEEK_API_KEY"
        return "OPENAI_API_KEY"

    def _normalize_spec(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        adapter = str(spec.get("adapter", spec.get("mode", "mock"))).lower()
        if adapter not in ("mock", "api", "cli"):
            adapter = "mock"
        provider = str(spec.get("provider", spec.get("runtime", "openai" if adapter == "api" else "mock"))).strip()
        runtime = str(spec.get("runtime", provider if adapter == "cli" else "codex-cli")).strip()
        model = str(spec.get("model", "")).strip()
        api_base = str(spec.get("api_base") or "").strip()
        api_key_env = str(spec.get("api_key_env") or self._default_env_for(runtime if adapter == "cli" else provider)).strip()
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
        workers_cfg = self.config.get("workers", {})
        for entry in WORKER_CATALOG:
            role = entry["key"]
            raw = dict(workers_cfg.get(role, {}))
            if "mode" in raw and "adapter" not in raw:
                raw["adapter"] = raw["mode"]
            if raw.get("adapter") == "api" and "provider" not in raw:
                if role in ("ROLE_ART_2D", "ROLE_QA_INTEG"):
                    raw["provider"] = "google"
                elif role == "ROLE_NARRATIVE":
                    raw["provider"] = "anthropic"
                else:
                    raw["provider"] = "openai"
            self._specs[role] = self._normalize_spec(raw)

    def _load_persisted_settings(self) -> None:
        if self.settings_path is None or not self.settings_path.exists():
            return
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict):
                return
            if "force_mock" in saved and not bool(self.config.get("test_mode", {}).get("all_workers_mock", False)):
                self.force_mock = bool(saved["force_mock"])
            workers = saved.get("workers", {})
            if isinstance(workers, dict):
                for key, override in workers.items():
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
        payload = {"force_mock": self.force_mock, "workers": self._specs}
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.settings_path)

    def reload_from_disk(self) -> None:
        """热读取磁盘最新设置（供编排器在收到独立配置页改动后无需重启即生效）。"""
        with self._lock:
            self._load_persisted_settings()

    def get_role_spec(self, role: str) -> Dict[str, Any]:
        """返回指定工种当前热生效的完整运行规格（供 L2 独立 QA 等内部调用同步读取）。"""
        with self._lock:
            self._load_persisted_settings()
            return dict(self._specs.get(role, self._normalize_spec({})))

    def build_worker(self, role: str, *, override_mode: Optional[str] = None) -> WorkerAdapter:
        with self._lock:
            self._load_persisted_settings()
            spec = self._specs.get(role, self._normalize_spec({}))
            if self.force_mock and override_mode not in ("api", "cli"):
                return MockWorker(role)
            resolved_mode = (override_mode or spec["adapter"]).lower()
            if resolved_mode == "api":
                backoff = self.config.get("budget", {}).get("api_backoff", {})
                return ApiWorker(
                    role,
                    provider=spec["provider"],
                    model=spec["model"] or "gpt-4o-mini",
                    api_base=spec["api_base"] or None,
                    api_key_env=spec["api_key_env"],
                    api_key=spec["api_key"] or None,
                    max_backoff_retries=int(backoff.get("max_retries", 3)),
                    backoff_base_sec=float(backoff.get("base_sec", 2.0)),
                )
            if resolved_mode == "cli":
                rt = spec["runtime"] or "codex-cli"
                allow = self.config.get("safety", {}).get("env_allowlist", {}).get(rt, [spec["api_key_env"]])
                return CliWorker(
                    role,
                    runtime=rt,
                    model=spec["model"],
                    env_allowlist=list(allow),
                    api_key_env=spec["api_key_env"],
                    api_key=spec["api_key"] or None,
                )
            return MockWorker(role)

    def get_settings_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._load_persisted_settings()
            items: List[Dict[str, Any]] = []
            for entry in WORKER_CATALOG:
                role = entry["key"]
                spec = self._specs.get(role, self._normalize_spec({}))
                env_name = spec["api_key_env"]
                is_local_gw = spec["adapter"] == "api" and (
                    spec["provider"].lower() == "magpie" or is_loopback_url(spec.get("api_base", ""))
                )
                has_key = bool(spec.get("api_key") or os.environ.get(env_name, "").strip() or is_local_gw)
                items.append(
                    {
                        "key": role,
                        "group": entry["group"],
                        "label": entry["label"],
                        "recommended_trait": entry["recommended_trait"],
                        "recommended_models": list(entry["recommended_models"]),
                        "adapter": spec["adapter"],
                        "effective_mode": "mock" if self.force_mock else spec["adapter"],
                        "provider": spec["provider"],
                        "runtime": spec["runtime"],
                        "model": spec["model"],
                        "api_base": spec["api_base"],
                        "api_key_env": env_name,
                        "has_api_key": has_key,
                    }
                )
            return {
                "layer": "orchestrator",
                "force_mock": self.force_mock,
                "mode": "mock" if self.force_mock else "live",
                "local_env": detect_local_runtimes(),
                "agents": items,
            }

    def apply_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if "force_mock" in payload:
                self.force_mock = bool(payload["force_mock"])
                self.config.setdefault("test_mode", {})["all_workers_mock"] = self.force_mock

            items = payload.get("agents") or payload.get("workers")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    key = str(item.get("key", ""))
                    if key not in self._specs:
                        continue
                    merged = dict(self._specs[key])
                    for f in ("adapter", "mode", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if f in item and item[f] is not None:
                            merged["adapter" if f == "mode" else f] = item[f]
                    if item.get("clear_api_key"):
                        merged["api_key"] = ""
                    elif item.get("api_key"):
                        merged["api_key"] = str(item["api_key"]).strip()
                    self._specs[key] = self._normalize_spec(merged)
            elif isinstance(items, dict):
                for key, item in items.items():
                    if key not in self._specs or not isinstance(item, dict):
                        continue
                    merged = dict(self._specs[key])
                    for f in ("adapter", "mode", "provider", "runtime", "model", "api_base", "api_key_env"):
                        if f in item and item[f] is not None:
                            merged["adapter" if f == "mode" else f] = item[f]
                    if item.get("clear_api_key"):
                        merged["api_key"] = ""
                    elif item.get("api_key"):
                        merged["api_key"] = str(item["api_key"]).strip()
                    self._specs[key] = self._normalize_spec(merged)

            self._persist_settings()
            return self.get_settings_snapshot()

    def test_connection(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            key = str(payload.get("key", "")).strip()
            base_spec = dict(self._specs[key]) if key in self._specs else {}
            merged = dict(base_spec)
            for f in ("adapter", "mode", "provider", "runtime", "model", "api_base", "api_key_env"):
                if f in payload and payload[f] is not None:
                    merged["adapter" if f == "mode" else f] = payload[f]
            if payload.get("api_key"):
                merged["api_key"] = str(payload["api_key"]).strip()
            spec = self._normalize_spec(merged)

        if spec["adapter"] == "mock":
            return {
                "ok": True,
                "mode": "mock",
                "provider": "mock",
                "model": spec["model"] or "mock-v1",
                "latency_sec": 0.0,
                "reply": "离线仿真模式正常就绪",
                "error_message": "",
            }
        if spec["adapter"] == "cli":
            rt = spec["runtime"] or "codex-cli"
            allow = self.config.get("safety", {}).get("env_allowlist", {}).get(rt, [spec["api_key_env"]])
            worker = CliWorker(
                key or "test",
                runtime=rt,
                model=spec["model"],
                env_allowlist=list(allow),
                api_key_env=spec["api_key_env"],
                api_key=spec["api_key"] or None,
            )
            return worker.ping()

        worker_api = ApiWorker(
            key or "test",
            provider=spec["provider"],
            model=spec["model"] or "gpt-4o-mini",
            api_base=spec["api_base"] or None,
            api_key_env=spec["api_key_env"],
            api_key=spec["api_key"] or None,
        )
        return worker_api.ping()

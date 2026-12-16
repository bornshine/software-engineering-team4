"""L2 QA-only model settings & connectivity client (replaces production WorkerRegistry in L2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

from se_contracts.state_owner import atomic_write_text
from se_llm import (
    CliLlmClient,
    HttpLlmClient,
    detect_local_runtimes,
)

QA_ROLE = "ROLE_QA_INTEG"


class QaModelRegistry:
    """Manages hot-swappable model configuration exclusively for L2 independent QA & scenario authoring."""

    def __init__(self, config: Dict[str, Any], *, state_root: Path, force_mock: bool = False) -> None:
        self.config = config
        self.state_root = state_root.resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.state_root / "_qa_settings.json"
        self.force_mock = bool(force_mock or config.get("test_mode", {}).get("all_workers_mock", False))
        self._spec: Dict[str, Any] = self._default_spec()
        self._load_disk()

    def _default_spec(self) -> Dict[str, Any]:
        qa_cfg = dict(self.config.get("qa_verifier") or self.config.get("workers", {}).get(QA_ROLE) or {})
        return {
            "role": QA_ROLE,
            "mode": "mock" if self.force_mock else str(qa_cfg.get("mode", "api")),
            "provider": str(qa_cfg.get("provider", "openai")),
            "runtime": str(qa_cfg.get("runtime", "gemini-cli")),
            "model": str(qa_cfg.get("model", "gpt-4o-mini")),
            "api_base": str(qa_cfg.get("api_base", "")),
            "api_key_env": str(qa_cfg.get("api_key_env", "OPENAI_API_KEY")),
            "api_key": str(qa_cfg.get("api_key", "")),
            "vision": bool(qa_cfg.get("vision", True)),
            "timeout_sec": int(qa_cfg.get("timeout_sec", 600)),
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
                self._spec.update({k: v for k, v in raw.items() if k in self._spec})
        except Exception:
            pass

    def _save_disk(self) -> None:
        atomic_write_text(self.settings_file, json.dumps(self._spec, ensure_ascii=False, indent=2) + "\n")

    def get_qa_spec(self) -> Dict[str, Any]:
        self._load_disk()
        spec = dict(self._spec)
        if self.force_mock:
            spec["mode"] = "mock"
        spec["api_backoff"] = self._api_backoff()
        return spec

    def get_settings_snapshot(self) -> Dict[str, Any]:
        spec = self.get_qa_spec()
        public = {k: v for k, v in spec.items() if k != "api_key"}
        public["has_api_key"] = bool(spec.get("api_key"))
        return {
            "layer": "orchestrator_qa_only",
            "force_mock": self.force_mock,
            "qa_verifier": public,
            "roles": {QA_ROLE: public},
            "local_runtimes": detect_local_runtimes(),
        }

    def apply_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._load_disk()
        if "force_mock" in payload and payload["force_mock"] is not None:
            self.force_mock = bool(payload["force_mock"])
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
            for key in ("mode", "provider", "runtime", "model", "api_base", "api_key_env", "vision", "timeout_sec"):
                if key in updates and updates[key] is not None:
                    self._spec[key] = updates[key]
            if "api_key" in updates and isinstance(updates["api_key"], str) and updates["api_key"].strip():
                self._spec["api_key"] = updates["api_key"].strip()
            if updates.get("clear_api_key"):
                self._spec["api_key"] = ""
        self._save_disk()
        return self.get_settings_snapshot()

    def test_connection(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        spec = self.get_qa_spec()
        if isinstance(payload, dict):
            merged = {**spec, **{k: v for k, v in payload.items() if v not in (None, "")}}
        else:
            merged = spec
        mode = str(merged.get("mode", "mock")).lower()
        if mode == "mock" or self.force_mock:
            return {"ok": True, "mode": "mock", "message": "L2 独立 QA Mock 模式就绪。"}
        if mode == "cli":
            client = CliLlmClient(
                runtime=str(merged.get("runtime") or merged.get("provider") or "gemini-cli"),
                model=str(merged.get("model") or ""),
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
        client = HttpLlmClient(
            provider=str(merged.get("provider") or "openai"),
            model=str(merged.get("model") or "gpt-4o-mini"),
            api_base=str(merged.get("api_base") or "") or None,
            api_key_env=str(merged.get("api_key_env") or "OPENAI_API_KEY"),
            api_key=str(merged.get("api_key") or "") or None,
            max_retries=int((merged.get("api_backoff") or {}).get("max_retries", 3)),
            backoff_base_sec=float((merged.get("api_backoff") or {}).get("base_sec", 2.0)),
        )
        return client.ping(timeout_sec=35)

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from .base import AdapterResponse


class ApiRuntimeAdapter:
    """OpenAI 兼容 Chat Completions 实时 API 底座（一次性上下文 + 指数退避 + 严格 JSON）。"""

    mode = "api"

    def __init__(
        self,
        role: str,
        *,
        provider: str = "openai",
        model: str = "gpt-4o-mini",
        api_base: Optional[str] = None,
        api_key_env: str = "OPENAI_API_KEY",
        api_key: Optional[str] = None,
        max_retries: int = 3,
        backoff_base_sec: float = 2.0,
    ) -> None:
        self.role = role
        self.provider = provider
        self.model = model
        self.api_base = (api_base or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.api_key_env = api_key_env
        self._inline_api_key = (api_key or "").strip()
        self.max_retries = max_retries
        self.backoff_base_sec = backoff_base_sec

    def has_api_key(self) -> bool:
        return bool(self._inline_api_key or os.environ.get(self.api_key_env, "").strip())

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
    ) -> AdapterResponse:
        started = time.perf_counter()
        api_key = self._inline_api_key or os.environ.get(self.api_key_env, "").strip()
        if not api_key:
            return AdapterResponse(
                ok=False,
                error_message=f"未配置 API 密钥（环境变量 {self.api_key_env} 为空），请在右上角「设置」填入密钥或切回离线仿真模式。",
                provider=self.provider,
                model=self.model,
                calls_used=0,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        body = json.dumps(
            {
                "model": self.model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                ],
                "temperature": 0.7 if task_kind == "step1_draw_card" else 0.25,
            }
        ).encode("utf-8")

        last_err = ""
        calls = 0
        for attempt in range(self.max_retries + 1):
            calls += 1
            req = urllib.request.Request(
                f"{self.api_base}/chat/completions",
                data=body,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=min(timeout_sec, 120)) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                content = raw["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                return AdapterResponse(
                    ok=True,
                    payload=parsed if isinstance(parsed, dict) else {"result": parsed},
                    raw_text=content,
                    provider=self.provider,
                    model=self.model,
                    calls_used=calls,
                    runtime_sec=round(time.perf_counter() - started, 4),
                )
            except urllib.error.HTTPError as exc:
                last_err = f"HTTP {exc.code}: {exc.reason}"
                if (exc.code == 429 or exc.code >= 500) and attempt < self.max_retries:
                    time.sleep(self.backoff_base_sec * (2**attempt))
                    continue
                break
            except Exception as exc:
                last_err = str(exc)
                if attempt < self.max_retries:
                    time.sleep(self.backoff_base_sec * (2**attempt))
                    continue
                break

        return AdapterResponse(
            ok=False,
            error_message=f"API 调用失败 ({self.role}/{task_kind}): {last_err}",
            provider=self.provider,
            model=self.model,
            calls_used=calls,
            runtime_sec=round(time.perf_counter() - started, 4),
        )

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from .base import AdapterResponse
from .cli_adapter import extract_json_object


class ApiRuntimeAdapter:
    """
    统一实时 API 底座：
    - 支持 OpenAI 兼容协议（OpenAI / DeepSeek / 通义 / OpenRouter / 各类中转站 / Google OpenAI 兼容端点）；
    - 支持 Google Gemini 原生 REST（选 google 且未填自定义 /openai 地址时自动走 :generateContent）；
    - 支持 Anthropic 原生 Messages REST（选 anthropic 且未填自定义地址时自动走 /v1/messages）。
    """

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
        self.provider = provider.strip().lower() or "openai"
        self.model = model
        self.raw_api_base = (api_base or "").strip().rstrip("/")
        self.api_base = (self.raw_api_base or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.api_key_env = api_key_env
        self._inline_api_key = (api_key or "").strip()
        self.max_retries = max_retries
        self.backoff_base_sec = backoff_base_sec

    def has_api_key(self) -> bool:
        return bool(self._inline_api_key or os.environ.get(self.api_key_env, "").strip())

    def _resolve_api_key(self) -> str:
        if self._inline_api_key:
            return self._inline_api_key
        if self.api_key_env and os.environ.get(self.api_key_env, "").strip():
            return os.environ.get(self.api_key_env, "").strip()
        fallback_envs = {
            "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
            "anthropic": ("ANTHROPIC_API_KEY",),
            "deepseek": ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
            "openai": ("OPENAI_API_KEY",),
        }
        for k in fallback_envs.get(self.provider, ("OPENAI_API_KEY",)):
            v = os.environ.get(k, "").strip()
            if v:
                return v
        return ""

    def _build_http_request(
        self,
        api_key: str,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
    ) -> tuple[urllib.request.Request, str]:
        temp = 0.7 if task_kind == "step1_draw_card" else 0.25
        user_text = json.dumps(user_payload, ensure_ascii=False)

        # 1. Google Gemini 原生 REST（未显式填写 /openai 兼容地址时默认走原生接口）
        if self.provider == "google" and (not self.raw_api_base or "openai" not in self.raw_api_base.lower()):
            base = self.raw_api_base or "https://generativelanguage.googleapis.com/v1beta"
            url = f"{base}/models/{self.model}:generateContent"
            body = json.dumps(
                {
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                    "generationConfig": {
                        "temperature": temp,
                        "responseMimeType": "application/json",
                    },
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                method="POST",
            )
            return req, "google_native"

        # 2. Anthropic 原生 Messages REST
        if self.provider == "anthropic" and not self.raw_api_base:
            url = "https://api.anthropic.com/v1/messages"
            body = json.dumps(
                {
                    "model": self.model,
                    "max_tokens": 2048,
                    "temperature": temp,
                    "system": f"{system_prompt}\n严格只输出合法 JSON 对象。",
                    "messages": [{"role": "user", "content": user_text}],
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            return req, "anthropic_native"

        # 3. 标准 OpenAI 兼容 Chat Completions
        base = self.raw_api_base or (
            "https://api.deepseek.com/v1" if self.provider == "deepseek" else self.api_base
        )
        body = json.dumps(
            {
                "model": self.model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_text},
                ],
                "temperature": temp,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/chat/completions",
            data=body,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        return req, "openai_compat"

    def _extract_content(self, raw: Dict[str, Any], protocol: str) -> str:
        if protocol == "google_native":
            parts = raw.get("candidates", [{}])[0].get("content", {}).get("parts", [])
            return "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
        if protocol == "anthropic_native":
            blocks = raw.get("content", [])
            return "".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        return str(raw["choices"][0]["message"]["content"])

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
    ) -> AdapterResponse:
        started = time.perf_counter()
        api_key = self._resolve_api_key()
        if not api_key:
            return AdapterResponse(
                ok=False,
                error_message=f"未配置 API 密钥（环境变量 {self.api_key_env} 为空），请在右上角「设置」填入密钥或切换为本地 CLI / Mock。",
                provider=self.provider,
                model=self.model,
                calls_used=0,
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        req, protocol = self._build_http_request(api_key, task_kind, system_prompt, user_payload)
        last_err = ""
        calls = 0
        for attempt in range(self.max_retries + 1):
            calls += 1
            try:
                with urllib.request.urlopen(req, timeout=min(timeout_sec, 120)) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
                content = self._extract_content(raw, protocol)
                parsed = extract_json_object(content)
                return AdapterResponse(
                    ok=True,
                    payload=parsed,
                    raw_text=content,
                    provider=self.provider,
                    model=self.model,
                    calls_used=calls,
                    runtime_sec=round(time.perf_counter() - started, 4),
                )
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:200]
                except Exception:
                    pass
                last_err = f"HTTP {exc.code}: {detail or exc.reason}"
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
            error_message=f"API 调用失败 ({self.provider}/{self.model})：{last_err}",
            provider=self.provider,
            model=self.model,
            calls_used=calls,
            runtime_sec=round(time.perf_counter() - started, 4),
        )

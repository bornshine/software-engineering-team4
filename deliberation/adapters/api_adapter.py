from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import nullcontext
from typing import Any, Dict, Optional

from .base import AdapterResponse
from .cli_adapter import extract_json_object

DEFAULT_MAGPIE_API_BASE = "http://127.0.0.1:3425/v1"
_LOCAL_GATEWAY_LOCK = threading.Lock()
_LOCAL_GATEWAY_SEM: Optional[threading.Semaphore] = None
_LOCAL_GATEWAY_SEM_LIMIT: int = 0
_LOCAL_MODEL_SEMS: Dict[str, threading.Semaphore] = {}
_LOCAL_MODEL_SEM_LIMIT: int = 0


def is_loopback_url(url: str) -> bool:
    """判断地址是否为本机回环网关（避免被系统代理劫持，并触发本地网关并发保护）。"""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _get_local_gateway_semaphore() -> threading.Semaphore:
    """本机反代网关总并发闸门：默认允许跨不同模型最多 4 路并行，既提速又不把本地代理打爆。"""
    global _LOCAL_GATEWAY_SEM, _LOCAL_GATEWAY_SEM_LIMIT
    raw = os.environ.get("MAGPIE_MAX_CONCURRENCY", "4").strip()
    try:
        limit = max(1, int(raw))
    except ValueError:
        limit = 4
    with _LOCAL_GATEWAY_LOCK:
        if _LOCAL_GATEWAY_SEM is None or _LOCAL_GATEWAY_SEM_LIMIT != limit:
            _LOCAL_GATEWAY_SEM = threading.Semaphore(limit)
            _LOCAL_GATEWAY_SEM_LIMIT = limit
        return _LOCAL_GATEWAY_SEM


def _get_local_model_semaphore(key: str) -> threading.Semaphore:
    """单模型并发闸门：同一免费路由组/模型默认严格 1 路串行，防突发并发触发 429 并回落付费通道。"""
    global _LOCAL_MODEL_SEM_LIMIT
    raw = os.environ.get("MAGPIE_PER_MODEL_CONCURRENCY", "1").strip()
    try:
        limit = max(1, int(raw))
    except ValueError:
        limit = 1
    with _LOCAL_GATEWAY_LOCK:
        if _LOCAL_MODEL_SEM_LIMIT != limit:
            _LOCAL_MODEL_SEMS.clear()
            _LOCAL_MODEL_SEM_LIMIT = limit
        sem = _LOCAL_MODEL_SEMS.get(key)
        if sem is None:
            sem = threading.Semaphore(limit)
            _LOCAL_MODEL_SEMS[key] = sem
        return sem


def _open_http_request(req: urllib.request.Request, *, timeout: float) -> Any:
    """对本机回环地址绕过系统 HTTP/HTTPS 代理，防止 Windows 代理软件拦截 127.0.0.1。"""
    if is_loopback_url(req.full_url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


class ApiRuntimeAdapter:
    """
    统一实时 API 底座：
    - 支持 Magpie 本地统一反代网关（provider='magpie'，默认 http://127.0.0.1:3425/v1，绕过系统代理并自带并发限流）；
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
        if self.provider == "magpie":
            default_base = os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE
            self.api_base = (self.raw_api_base or default_base).rstrip("/")
        else:
            self.api_base = (self.raw_api_base or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.api_key_env = api_key_env
        self._inline_api_key = (api_key or "").strip()
        self.max_retries = max_retries
        self.backoff_base_sec = backoff_base_sec

    def _is_local_gateway(self) -> bool:
        target = self.raw_api_base or self.api_base
        return self.provider == "magpie" or is_loopback_url(target)

    def has_api_key(self) -> bool:
        if self._inline_api_key or os.environ.get(self.api_key_env, "").strip():
            return True
        return self._is_local_gateway()

    def _resolve_api_key(self) -> str:
        if self._inline_api_key:
            return self._inline_api_key
        if self.api_key_env and os.environ.get(self.api_key_env, "").strip():
            return os.environ.get(self.api_key_env, "").strip()
        fallback_envs = {
            "magpie": ("MAGPIE_API_KEY", "OPENAI_API_KEY"),
            "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
            "anthropic": ("ANTHROPIC_API_KEY",),
            "deepseek": ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
            "openai": ("OPENAI_API_KEY",),
        }
        for k in fallback_envs.get(self.provider, ("OPENAI_API_KEY",)):
            v = os.environ.get(k, "").strip()
            if v:
                return v
        if self._is_local_gateway():
            return "magpie"
        return ""

    def _build_http_request(
        self,
        api_key: str,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        include_response_format: bool = True,
        include_temperature: bool = True,
        max_tokens: Optional[int] = None,
    ) -> tuple[urllib.request.Request, str]:
        temp = 0.7 if task_kind in ("step1_draw_card", "step1_draw_cards_batch") else 0.25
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

        # 3. 标准 OpenAI 兼容 Chat Completions（含 Magpie / DeepSeek / 自定义中转站）
        base = self.raw_api_base or (
            "https://api.deepseek.com/v1" if self.provider == "deepseek" else self.api_base
        )
        enforced_sys = system_prompt.rstrip()
        if "严格只输出" not in enforced_sys and "只输出一个合法 JSON" not in enforced_sys:
            enforced_sys = f"{enforced_sys}\n严格只输出一个合法 JSON 对象，不要输出 Markdown 标题或任何额外解释文字。"
        req_payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": enforced_sys},
                {"role": "user", "content": user_text},
            ],
        }
        if include_temperature:
            req_payload["temperature"] = temp
        if include_response_format:
            req_payload["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            req_payload["max_tokens"] = max_tokens
        body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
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
        msg = raw.get("choices", [{}])[0].get("message", {}) or {}
        content = msg.get("content")
        return "" if content is None else str(content)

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

        include_rf = True
        include_temp = True
        cur_max_tokens: Optional[int] = None
        cur_sys_prompt = system_prompt
        req, protocol = self._build_http_request(
            api_key,
            task_kind,
            cur_sys_prompt,
            user_payload,
            include_response_format=include_rf,
            include_temperature=include_temp,
            max_tokens=cur_max_tokens,
        )
        use_local_sem = is_loopback_url(req.full_url)
        http_timeout = max(30, min(timeout_sec, 180))
        json_repair_used = False
        length_retry_used = False
        last_err = ""
        calls = 0
        for attempt in range(self.max_retries + 2):
            calls += 1
            try:
                model_key = f"{self.api_base}::{self.model}"
                model_guard = _get_local_model_semaphore(model_key) if use_local_sem else nullcontext()
                global_guard = _get_local_gateway_semaphore() if use_local_sem else nullcontext()
                with model_guard:
                    with global_guard:
                        with _open_http_request(req, timeout=http_timeout) as resp:
                            raw = json.loads(resp.read().decode("utf-8"))
                choice0 = (raw.get("choices") or [{}])[0] if isinstance(raw.get("choices"), list) else {}
                finish_reason = choice0.get("finish_reason") if isinstance(choice0, dict) else None
                content = self._extract_content(raw, protocol)
                if finish_reason == "length" and protocol == "openai_compat" and not length_retry_used:
                    length_retry_used = True
                    cur_max_tokens = 32000
                    req, protocol = self._build_http_request(
                        api_key,
                        task_kind,
                        cur_sys_prompt,
                        user_payload,
                        include_response_format=include_rf,
                        include_temperature=include_temp,
                        max_tokens=cur_max_tokens,
                    )
                    continue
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
            except ValueError as exc:
                last_err = str(exc)
                if not json_repair_used:
                    json_repair_used = True
                    cur_sys_prompt = (
                        f"{system_prompt.rstrip()}\n"
                        "【格式纠偏】上一次回复不是合法 JSON 对象。本次禁止输出任何 # 标题、说明文字或 Markdown 段落，"
                        "必须以 `{` 开头、以 `}` 结束，严格只输出一个合法 JSON 对象。"
                    )
                    req, protocol = self._build_http_request(
                        api_key,
                        task_kind,
                        cur_sys_prompt,
                        user_payload,
                        include_response_format=include_rf,
                        include_temperature=include_temp,
                        max_tokens=cur_max_tokens,
                    )
                    continue
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:320]
                except Exception:
                    pass
                last_err = f"HTTP {exc.code}: {detail or exc.reason}"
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
                    if cur_max_tokens is not None and "max_tokens" in low:
                        cur_max_tokens = None
                        rebuilt = True
                    if rebuilt:
                        req, protocol = self._build_http_request(
                            api_key,
                            task_kind,
                            cur_sys_prompt,
                            user_payload,
                            include_response_format=include_rf,
                            include_temperature=include_temp,
                            max_tokens=cur_max_tokens,
                        )
                        continue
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

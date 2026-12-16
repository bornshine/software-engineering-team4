from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..asset_synth import materialize_assets
from ..budget_guard import call_with_backoff
from ..handoff_loader import compute_file_sha256
from ..schemas import ArtifactFile, ArtifactManifest
from .base import WorkerResult
from .cli_worker import extract_json_object

DEFAULT_MAGPIE_API_BASE = "http://127.0.0.1:3425/v1"
_LOCAL_GATEWAY_LOCK = threading.Lock()
_LOCAL_GATEWAY_SEM: Optional[threading.Semaphore] = None
_LOCAL_GATEWAY_SEM_LIMIT: int = 0


def is_loopback_url(url: str) -> bool:
    """判断地址是否为本机回环网关（避免系统代理劫持，并启用本机网关并发保护）。"""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def get_local_gateway_semaphore() -> threading.Semaphore:
    """本机反代网关（如 Magpie）并发闸门，默认 1 路串行，避免免费上游（如 WorkBuddy）突发并发触发 429 并回落到付费通道。"""
    global _LOCAL_GATEWAY_SEM, _LOCAL_GATEWAY_SEM_LIMIT
    raw = os.environ.get("MAGPIE_MAX_CONCURRENCY", "1").strip()
    try:
        limit = max(1, int(raw))
    except ValueError:
        limit = 1
    with _LOCAL_GATEWAY_LOCK:
        if _LOCAL_GATEWAY_SEM is None or _LOCAL_GATEWAY_SEM_LIMIT != limit:
            _LOCAL_GATEWAY_SEM = threading.Semaphore(limit)
            _LOCAL_GATEWAY_SEM_LIMIT = limit
        return _LOCAL_GATEWAY_SEM


def open_http_request(req: urllib.request.Request, *, timeout: float) -> Any:
    """对本机回环地址绕过系统代理，防止 Windows 代理工具拦截 127.0.0.1 网关请求。"""
    if is_loopback_url(req.full_url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


MODEL_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
    "subq-savant-1.4-free": (0.0, 0.0),
    "hy4flash-free": (0.0, 0.0),
    "hy4-flash": (0.15, 0.60),
    "hy4flash": (0.15, 0.60),
    "hy4std": (0.60, 2.40),
    "hy4": (0.60, 2.40),
    "deepseek-v4.1-flash": (0.15, 0.60),
    "deepseek-v4-pro": (0.55, 2.20),
    "glm-5.3-flash": (0.12, 0.42),
    "glm-5.4": (0.60, 2.40),
    "kimi-k3.1-pro": (0.60, 2.50),
    "minimax-m4": (0.30, 1.20),
    "step-5": (0.35, 1.40),
    "qwen3.8-flash": (0.12, 0.45),
    "qwen3.8-max": (0.50, 2.00),
    "qwen4-max": (0.60, 2.40),
    "mimo-v2.6-pro": (0.25, 1.00),
    "mimo-v2.6-flash": (0.10, 0.40),
    "claude-haiku-5-5": (0.80, 4.00),
    "gemini-4-argon": (1.00, 5.00),
    "gpt-6-luna": (2.00, 8.00),
    "gpt-5.6-luna": (1.50, 6.00),
    "gpt-4o": (2.5, 10.0),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4.1": (2.0, 8.0),
    "gpt-4.1-mini": (0.4, 1.6),
    "o3": (2.0, 8.0),
    "claude-3-5-sonnet": (3.0, 15.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-opus-4": (15.0, 75.0),
    "gemini-2.5-pro": (1.25, 10.0),
    "gemini-2.5-flash": (0.15, 0.60),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}


def extract_usage_and_cost(raw_resp: Dict[str, Any], protocol: str, model: str) -> Tuple[int, int, float]:
    """统一提取 OpenAI / Anthropic / Google 原生响应的真实 Token 用量并按模型定价核算费用。"""
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0

    if protocol == "google_native":
        meta = raw_resp.get("usageMetadata") or {}
        prompt_tokens = int(meta.get("promptTokenCount") or 0)
        completion_tokens = int(meta.get("candidatesTokenCount") or 0)
        cached_tokens = int(meta.get("cachedContentTokenCount") or 0)
    elif protocol == "anthropic_native":
        usage = raw_resp.get("usage") or {}
        prompt_tokens = int(usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("output_tokens") or 0)
        cached_tokens = int(usage.get("cache_read_input_tokens") or 0)
    else:
        usage = raw_resp.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        if isinstance(details, dict):
            cached_tokens = int(details.get("cached_tokens") or 0)

    in_rate, out_rate = (2.0, 8.0)
    low_m = (model or "").lower()
    for prefix, rates in MODEL_PRICING_PER_1M.items():
        if prefix in low_m:
            in_rate, out_rate = rates
            break

    if prompt_tokens == 0 and completion_tokens == 0:
        # 供应商未返回 usage 字段时的保守兜底
        return 0, 0, 0.01

    billable_in = max(0, prompt_tokens - cached_tokens)
    cost = (
        (billable_in * in_rate / 1_000_000.0)
        + (cached_tokens * in_rate * 0.25 / 1_000_000.0)
        + (completion_tokens * out_rate / 1_000_000.0)
    )
    return prompt_tokens, completion_tokens, round(cost, 6)


class ApiWorker:
    """
    §7.4 热插拔实时 LLM API Worker：
    - 支持 Magpie 本地统一反代网关（provider='magpie'，默认 http://127.0.0.1:3425/v1，绕过系统代理并自带并发限流）；
    - 支持 OpenAI 兼容协议（OpenAI / DeepSeek / 通义 / OpenRouter / 各类中转站）；
    - 支持 Google Gemini 原生 REST（provider='google' 留空地址自动走 :generateContent）；
    - 支持 Anthropic 原生 Messages REST（provider='anthropic' 留空地址自动走 /v1/messages）；
    - 仅输出结构化 JSON 描述待写文件清单，由编排器安全落盘到尝试工作区。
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
        max_backoff_retries: int = 3,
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
        self.max_backoff_retries = max_backoff_retries
        self.backoff_base_sec = backoff_base_sec

    def _is_local_gateway(self) -> bool:
        target = self.raw_api_base or self.api_base
        return self.provider == "magpie" or is_loopback_url(target)

    def _resolve_api_key(self) -> str:
        if self._inline_api_key:
            return self._inline_api_key
        if self.api_key_env and os.environ.get(self.api_key_env, "").strip():
            return os.environ.get(self.api_key_env, "").strip()
        fallback = {
            "magpie": ("MAGPIE_API_KEY", "OPENAI_API_KEY"),
            "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
            "anthropic": ("ANTHROPIC_API_KEY",),
            "deepseek": ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
            "openai": ("OPENAI_API_KEY",),
        }
        for k in fallback.get(self.provider, ("OPENAI_API_KEY",)):
            v = os.environ.get(k, "").strip()
            if v:
                return v
        if self._is_local_gateway():
            return "magpie"
        return ""

    def _build_http_request(
        self,
        api_key: str,
        prompt_sys: str,
        prompt_user: str,
        *,
        include_response_format: bool = True,
        include_temperature: bool = True,
        max_tokens: Optional[int] = None,
    ) -> Tuple[urllib.request.Request, str]:
        if self.provider == "google" and (not self.raw_api_base or "openai" not in self.raw_api_base.lower()):
            base = self.raw_api_base or "https://generativelanguage.googleapis.com/v1beta"
            url = f"{base}/models/{self.model}:generateContent"
            body = json.dumps(
                {
                    "systemInstruction": {"parts": [{"text": prompt_sys}]},
                    "contents": [{"role": "user", "parts": [{"text": prompt_user}]}],
                    "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
                }
            ).encode("utf-8")
            return (
                urllib.request.Request(
                    url,
                    data=body,
                    headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                    method="POST",
                ),
                "google_native",
            )

        if self.provider == "anthropic" and not self.raw_api_base:
            body = json.dumps(
                {
                    "model": self.model,
                    "max_tokens": 4096,
                    "temperature": 0.2,
                    "system": f"{prompt_sys}\n严格只输出合法 JSON 对象。",
                    "messages": [{"role": "user", "content": prompt_user}],
                }
            ).encode("utf-8")
            return (
                urllib.request.Request(
                    "https://api.anthropic.com/v1/messages",
                    data=body,
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                ),
                "anthropic_native",
            )

        base = self.raw_api_base or (
            "https://api.deepseek.com/v1" if self.provider == "deepseek" else self.api_base
        )
        req_payload: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prompt_sys},
                {"role": "user", "content": prompt_user},
            ],
        }
        if include_temperature:
            req_payload["temperature"] = 0.2
        if include_response_format:
            req_payload["response_format"] = {"type": "json_object"}
        if max_tokens is not None:
            req_payload["max_tokens"] = max_tokens
        body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        return (
            urllib.request.Request(
                f"{base}/chat/completions",
                data=body,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                method="POST",
            ),
            "openai_compat",
        )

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

    def ping(self, *, timeout_sec: int = 35) -> Dict[str, Any]:
        """实时连通性探活。"""
        started = time.perf_counter()
        api_key = self._resolve_api_key()
        if not api_key:
            return {
                "ok": False,
                "mode": "api",
                "provider": self.provider,
                "model": self.model,
                "latency_sec": round(time.perf_counter() - started, 4),
                "reply": "",
                "error_message": f"未配置 API 密钥（环境变量 {self.api_key_env} 为空），请在「模型配置」填入密钥或切换本地 CLI / Mock。",
            }
        include_rf = True
        include_temp = True
        req, protocol = self._build_http_request(
            api_key,
            '你是连接测试助手。严格只输出 JSON：{"ping":"ok"}。',
            '{"ping":"hello"}',
            include_response_format=include_rf,
            include_temperature=include_temp,
        )
        use_local_sem = is_loopback_url(req.full_url)
        for _ in range(3):
            try:
                guard = get_local_gateway_semaphore() if use_local_sem else nullcontext()
                with guard:
                    with open_http_request(req, timeout=min(timeout_sec, 60)) as resp:
                        raw = json.loads(resp.read().decode("utf-8"))
                parsed = extract_json_object(self._extract_content(raw, protocol))
                return {
                    "ok": True,
                    "mode": "api",
                    "provider": self.provider,
                    "model": self.model,
                    "latency_sec": round(time.perf_counter() - started, 4),
                    "reply": json.dumps(parsed, ensure_ascii=False)[:120],
                    "error_message": "",
                }
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:240]
                except Exception:
                    pass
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
                    if rebuilt:
                        req, protocol = self._build_http_request(
                            api_key,
                            '你是连接测试助手。严格只输出 JSON：{"ping":"ok"}。',
                            '{"ping":"hello"}',
                            include_response_format=include_rf,
                            include_temperature=include_temp,
                        )
                        continue
                return {
                    "ok": False,
                    "mode": "api",
                    "provider": self.provider,
                    "model": self.model,
                    "latency_sec": round(time.perf_counter() - started, 4),
                    "reply": "",
                    "error_message": f"HTTP {exc.code}: {detail or exc.reason}",
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "mode": "api",
                    "provider": self.provider,
                    "model": self.model,
                    "latency_sec": round(time.perf_counter() - started, 4),
                    "reply": "",
                    "error_message": str(exc),
                }
        return {
            "ok": False,
            "mode": "api",
            "provider": self.provider,
            "model": self.model,
            "latency_sec": round(time.perf_counter() - started, 4),
            "reply": "",
            "error_message": "探活未返回有效响应",
        }

    def run(self, ctx: Dict[str, Any], workdir: Path, timeout_sec: int) -> WorkerResult:
        started = time.perf_counter()
        api_key = self._resolve_api_key()
        if not api_key:
            return WorkerResult(
                ok=False,
                error_message=f"未检测到真实 API 密钥环境变量 {self.api_key_env}，请在「模型配置」填入或启用 Mock。",
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        prompt_sys = (
            "你是 2D 风格化游戏工程的严格工种执行 Agent。"
            '严格只返回一个完整合法的 JSON 对象：{"files": [{"path": "...", "content": "..."}], "summary": "..."}。'
            "务必保持产出精炼且完整（避免超长冗余导致截断），并正确转义 content 字符串中的引号与换行（尤其是 .json 文件内不可出现非法字面 \\n）。"
            f"只能写入以下目录前缀之一: {ctx.get('writable_paths', [])}。"
        )
        prompt_user = json.dumps(ctx, ensure_ascii=False)
        include_rf = True
        include_temp = True
        cur_max_tokens: Optional[int] = None
        req, protocol = self._build_http_request(
            api_key,
            prompt_sys,
            prompt_user,
            include_response_format=include_rf,
            include_temperature=include_temp,
            max_tokens=cur_max_tokens,
        )
        use_local_sem = is_loopback_url(req.full_url)
        http_timeout = max(60, min(timeout_sec, 180))

        calls_made = 0

        def _invoke() -> Dict[str, Any]:
            nonlocal calls_made, req, protocol, include_rf, include_temp, cur_max_tokens
            guard = get_local_gateway_semaphore() if use_local_sem else nullcontext()
            length_retried = False
            for _ in range(3):
                calls_made += 1
                try:
                    with guard:
                        with open_http_request(req, timeout=http_timeout) as resp:
                            raw = json.loads(resp.read().decode("utf-8"))
                    choice0 = (raw.get("choices") or [{}])[0] if isinstance(raw.get("choices"), list) else {}
                    if (
                        isinstance(choice0, dict)
                        and choice0.get("finish_reason") == "length"
                        and protocol == "openai_compat"
                        and not length_retried
                    ):
                        length_retried = True
                        cur_max_tokens = 32000
                        req, protocol = self._build_http_request(
                            api_key,
                            prompt_sys,
                            prompt_user,
                            include_response_format=include_rf,
                            include_temperature=include_temp,
                            max_tokens=cur_max_tokens,
                        )
                        continue
                    return raw
                except urllib.error.HTTPError as exc:
                    if exc.code == 400 and protocol == "openai_compat":
                        detail = ""
                        try:
                            detail = exc.read().decode("utf-8", errors="replace")[:320]
                        except Exception:
                            pass
                        low = detail.lower()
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
                                prompt_sys,
                                prompt_user,
                                include_response_format=include_rf,
                                include_temperature=include_temp,
                                max_tokens=cur_max_tokens,
                            )
                            continue
                    raise
            raise RuntimeError("API 调用重试耗尽")

        def _retryable(exc: Exception) -> bool:
            if isinstance(exc, urllib.error.HTTPError):
                return exc.code == 429 or exc.code >= 500
            return isinstance(exc, (TimeoutError, urllib.error.URLError))

        try:
            raw_resp = call_with_backoff(
                _invoke,
                max_retries=self.max_backoff_retries,
                base_sec=self.backoff_base_sec,
                should_retry=_retryable,
            )
            content_text = self._extract_content(raw_resp, protocol)
            parsed = extract_json_object(content_text)
        except Exception as exc:
            return WorkerResult(
                ok=False,
                error_message=f"API 调用或响应解析失败 ({self.provider}/{self.model}): {exc}",
                api_calls=calls_made,
                cost=round(calls_made * 0.02, 4),
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        raw_files = parsed.get("files")
        if isinstance(raw_files, dict):
            file_entries = [{"path": k, "content": v} for k, v in raw_files.items()]
        elif isinstance(raw_files, list):
            file_entries = [x for x in raw_files if isinstance(x, dict) and x.get("path")]
        else:
            return WorkerResult(
                ok=False,
                error_message=(
                    f"API 返回 JSON 缺少有效的 files 列表 ({self.provider}/{self.model}, "
                    f"keys={list(parsed.keys())[:8]})"
                ),
                api_calls=calls_made,
                cost=round(calls_made * 0.02, 4),
                runtime_sec=round(time.perf_counter() - started, 4),
            )

        written: List[ArtifactFile] = []
        root_resolved = workdir.resolve()
        for fobj in file_entries:
            rel = str(fobj["path"]).replace("\\", "/").lstrip("/")
            dest = (root_resolved / rel).resolve()
            if not dest.is_relative_to(root_resolved):
                return WorkerResult(
                    ok=False,
                    error_message=f"API 返回非法逃逸路径: {rel}",
                    api_calls=calls_made,
                    cost=round(calls_made * 0.02, 4),
                    runtime_sec=round(time.perf_counter() - started, 4),
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            content_val = fobj.get("content", "")
            if isinstance(content_val, (dict, list)):
                content_str = json.dumps(content_val, ensure_ascii=False, indent=2)
            else:
                content_str = str(content_val)
            dest.write_text(content_str, encoding="utf-8", newline="\n")
            written.append(ArtifactFile(path=rel, sha256=compute_file_sha256(dest)))

        if str(ctx.get("kind") or "").upper() in ("ART", "AUD"):
            written = materialize_assets(ctx, workdir, written)

        _, _, est_cost = extract_usage_and_cost(raw_resp, protocol, self.model)
        return WorkerResult(
            ok=True,
            manifest=ArtifactManifest(
                task_id=ctx["task_id"],
                attempt=int(ctx.get("attempt", 1)),
                files=written,
                scenario_dispute=parsed.get("scenario_dispute"),
                summary=str(parsed.get("summary", "API Worker 产出完成")),
                api_calls=calls_made,
                cost=est_cost,
            ),
            api_calls=calls_made,
            cost=est_cost,
            runtime_sec=round(time.perf_counter() - started, 4),
        )

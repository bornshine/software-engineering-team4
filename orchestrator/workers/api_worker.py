from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..budget_guard import call_with_backoff
from ..handoff_loader import compute_file_sha256
from ..schemas import ArtifactFile, ArtifactManifest
from .base import WorkerResult
from .cli_worker import extract_json_object


MODEL_PRICING_PER_1M: Dict[str, Tuple[float, float]] = {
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
        self.api_base = (self.raw_api_base or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self.api_key_env = api_key_env
        self._inline_api_key = (api_key or "").strip()
        self.max_backoff_retries = max_backoff_retries
        self.backoff_base_sec = backoff_base_sec

    def _resolve_api_key(self) -> str:
        if self._inline_api_key:
            return self._inline_api_key
        if self.api_key_env and os.environ.get(self.api_key_env, "").strip():
            return os.environ.get(self.api_key_env, "").strip()
        fallback = {
            "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
            "anthropic": ("ANTHROPIC_API_KEY",),
            "deepseek": ("DEEPSEEK_API_KEY", "OPENAI_API_KEY"),
            "openai": ("OPENAI_API_KEY",),
        }
        for k in fallback.get(self.provider, ("OPENAI_API_KEY",)):
            v = os.environ.get(k, "").strip()
            if v:
                return v
        return ""

    def _build_http_request(
        self,
        api_key: str,
        prompt_sys: str,
        prompt_user: str,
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
        body = json.dumps(
            {
                "model": self.model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": prompt_sys},
                    {"role": "user", "content": prompt_user},
                ],
                "temperature": 0.2,
            }
        ).encode("utf-8")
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
        return str(raw["choices"][0]["message"]["content"])

    def ping(self, *, timeout_sec: int = 30) -> Dict[str, Any]:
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
        req, protocol = self._build_http_request(
            api_key,
            '你是连接测试助手。严格只输出 JSON：{"ping":"ok"}。',
            '{"ping":"hello"}',
        )
        try:
            with urllib.request.urlopen(req, timeout=min(timeout_sec, 60)) as resp:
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
                detail = exc.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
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
            '严格只返回 JSON 对象：{"files": [{"path": "...", "content": "..."}], "summary": "..."}。'
            f"只能写入以下目录前缀之一: {ctx.get('writable_paths', [])}。"
        )
        prompt_user = json.dumps(ctx, ensure_ascii=False)
        req, protocol = self._build_http_request(api_key, prompt_sys, prompt_user)

        calls_made = 0

        def _invoke() -> Dict[str, Any]:
            nonlocal calls_made
            calls_made += 1
            with urllib.request.urlopen(req, timeout=min(timeout_sec, 120)) as resp:
                return json.loads(resp.read().decode("utf-8"))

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

        written: List[ArtifactFile] = []
        root_resolved = workdir.resolve()
        for fobj in parsed.get("files", []):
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
            dest.write_text(str(fobj.get("content", "")), encoding="utf-8", newline="\n")
            written.append(ArtifactFile(path=rel, sha256=compute_file_sha256(dest)))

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

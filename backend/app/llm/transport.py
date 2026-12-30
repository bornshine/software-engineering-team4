from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings
from app.models.llm import ModelEntry

LOCAL_KEYLESS_PROVIDERS = frozenset({"ollama", "lmstudio"})
OPENAI_COMPAT_PROVIDERS = frozenset({"openai", "deepseek", "ollama", "lmstudio", "custom_openai"})


def is_loopback_url(url: str) -> bool:
    """Return True if url targets localhost / 127.0.0.1 / ::1."""
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower().strip("[]")
    return host in {"localhost", "127.0.0.1", "::1"}


def summarize_error_body(body: str, head_chars: int = 240, tail_chars: int = 240) -> str:
    """Keep head and tail of upstream error body for concise diagnostic messages."""
    clean = " ".join((body or "").split())
    if len(clean) <= head_chars + tail_chars + 16:
        return clean
    return f"{clean[:head_chars]} ... {clean[-tail_chars:]}"


def _retry_after(headers: httpx.Headers) -> float | None:
    delay_ms = headers.get("retry-after-ms")
    delay = delay_ms or headers.get("retry-after")
    if not delay:
        return None
    try:
        return max(0.0, float(delay) / (1000.0 if delay_ms else 1.0))
    except ValueError:
        try:
            return max(0.0, parsedate_to_datetime(delay).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return None


@dataclass
class DowngradeFlags:
    use_max_completion_tokens: bool = False
    disable_response_format: bool = False
    disable_reasoning_effort: bool = False
    disable_stream_options: bool = False
    disable_streaming: bool = False
    disable_temperature: bool = False


@dataclass
class LLMResponse:
    text: str
    reasoning_text: str = ""
    finish_reason: str = ""
    latency_sec: float = 0.0
    raw_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StreamProgress:
    elapsed_sec: float
    chunks: int
    output_chars: int


class TransportError(Exception):
    def __init__(
        self,
        message: str,
        *,
        kind: str = "transport_error",
        status_code: int | None = None,
        retryable: bool = True,
        cooldown_sec: float = 60.0,
        retry_after_sec: float | None = None,
        partial_response: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.status_code = status_code
        self.retryable = retryable
        self.cooldown_sec = cooldown_sec
        self.retry_after_sec = retry_after_sec
        self.partial_response = partial_response


class EmptyBodyRetryableError(TransportError):
    """HTTP 200 empty body or mid-stream JSON error frame; retry transport only."""

    def __init__(
        self, message: str, *, status_code: int | None = 200, partial_response: bool = False
    ) -> None:
        super().__init__(
            message,
            kind="empty_body",
            status_code=status_code,
            retryable=True,
            cooldown_sec=45.0,
            partial_response=partial_response,
        )


class TruncationError(TransportError):
    """finish_reason=length or reasoning text exceeded reasoning_char_cap."""

    def __init__(self, message: str, *, kind: str = "truncated") -> None:
        super().__init__(
            message,
            kind=kind,
            status_code=None,
            retryable=False,
            cooldown_sec=90.0,
        )


def _build_cli_argv(executable: str, args: list[str]) -> list[str]:
    """Resolve CLI executable and wrap Windows .ps1 / .cmd / .bat shims."""
    resolved = shutil.which(executable) or executable
    lower = resolved.lower()
    if lower.endswith(".ps1"):
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            resolved,
            *args,
        ]
    if lower.endswith(".cmd") or lower.endswith(".bat"):
        return ["cmd", "/c", resolved, *args]
    return [resolved, *args]


def _cli_prompt_via_arg(executable: str) -> bool:
    """Some local CLIs (agy / gemini) require the prompt as an argv value instead of stdin."""
    stem = os.path.splitext(os.path.basename(executable or ""))[0].lower()
    return stem in {"agy", "gemini"}


def _normalize_openai_endpoint(base_url: str) -> str:
    trimmed = (base_url or "https://api.openai.com/v1").rstrip("/")
    if trimmed.endswith("/chat/completions"):
        return trimmed
    return f"{trimmed}/chat/completions"


def _normalize_openai_models_endpoint(base_url: str) -> str:
    trimmed = (base_url or "").rstrip("/")
    if trimmed.endswith("/chat/completions"):
        trimmed = trimmed[: -len("/chat/completions")].rstrip("/")
    if trimmed.endswith("/models"):
        return trimmed
    if not trimmed.endswith("/v1") and "/v1/" not in trimmed:
        trimmed = f"{trimmed}/v1"
    return f"{trimmed}/models"


def _ollama_model_matches(target: str, available: list[str]) -> bool:
    t = target.strip().lower()
    if not t:
        return False
    for name in available:
        n = name.strip().lower()
        if n == t or n == f"{t}:latest" or f"{n}:latest" == t:
            return True
        if ":" not in t and n.split(":", 1)[0] == t:
            return True
    return False


def _normalize_gemini_endpoint(base_url: str, model_name: str, *, stream: bool) -> str:
    trimmed = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    if not trimmed.endswith("/v1beta") and "/v1beta/" not in trimmed and not trimmed.endswith("/v1"):
        trimmed = f"{trimmed}/v1beta"
    operation = "streamGenerateContent?alt=sse" if stream else "generateContent"
    return f"{trimmed}/models/{model_name}:{operation}"


def _normalize_anthropic_endpoint(base_url: str) -> str:
    trimmed = (base_url or "https://api.anthropic.com/v1").rstrip("/")
    if trimmed.endswith("/messages"):
        return trimmed
    if not trimmed.endswith("/v1"):
        trimmed = f"{trimmed}/v1"
    return f"{trimmed}/messages"


def _extract_server_root(base_url: str, fallback: str) -> str:
    if not base_url:
        return fallback
    parsed = urlparse(base_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return fallback


class LLMTransport:
    """Unified multi-vendor HTTP + local CLI transport with loopback proxy bypass
    and per-(provider, base_url, model) HTTP 400 downgrade cache.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._http_transport = http_transport
        self._downgrade_cache: dict[tuple[str, str, str], DowngradeFlags] = {}

    @property
    def downgrade_cache(self) -> dict[tuple[str, str, str], DowngradeFlags]:
        return self._downgrade_cache

    def _make_cli_cwd(self) -> str:
        """Run local CLIs in an isolated scratch directory so agentic CLIs never touch the repo."""
        base = self._settings.sandboxes_dir
        base.mkdir(parents=True, exist_ok=True)
        return tempfile.mkdtemp(prefix="cli_cwd_", dir=str(base))

    def _cache_key(self, entry: ModelEntry) -> tuple[str, str, str]:
        return (entry.provider, entry.base_url.rstrip("/"), entry.model_name)

    def get_downgrade_flags(self, entry: ModelEntry) -> DowngradeFlags:
        key = self._cache_key(entry)
        flags = self._downgrade_cache.get(key)
        if flags is None:
            flags = DowngradeFlags()
            self._downgrade_cache[key] = flags
        return flags

    def _make_client(self, url: str, timeout_sec: float) -> httpx.AsyncClient:
        # Force trust_env=False on loopback URLs to bypass system HTTP proxies.
        trust_env = not is_loopback_url(url)
        return httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_sec, connect=min(10.0, timeout_sec)),
            trust_env=trust_env,
            transport=self._http_transport,
        )

    def model_timeout(self, entry: ModelEntry) -> float:
        if entry.provider in LOCAL_KEYLESS_PROVIDERS:
            return max(180.0, float(entry.timeout_sec))
        return float(entry.timeout_sec)

    def _resolve_api_key(self, entry: ModelEntry) -> str:
        if entry.provider in LOCAL_KEYLESS_PROVIDERS:
            return os.environ.get(entry.api_key_env, "").strip() if entry.api_key_env else ""
        if entry.provider == "custom_openai" and is_loopback_url(entry.base_url) and not entry.api_key_env:
            return ""
        if not entry.api_key_env:
            raise TransportError(
                f"模型 {entry.display_name} 未配置环境变量密钥名（api_key_env）",
                kind="missing_key",
                status_code=401,
                retryable=False,
                cooldown_sec=60.0,
            )
        api_key = os.environ.get(entry.api_key_env, "").strip()
        if not api_key:
            raise TransportError(
                f"缺少环境变量密钥 {entry.api_key_env}",
                kind="missing_key",
                status_code=401,
                retryable=False,
                cooldown_sec=60.0,
            )
        return api_key

    def _apply_400_downgrade(self, entry: ModelEntry, body_text: str) -> bool:
        """Inspect HTTP 400 body and flip matching downgrade flag. Returns True if newly changed."""
        low = (body_text or "").lower()
        flags = self.get_downgrade_flags(entry)
        changed = False

        if "max_completion_tokens" in low and not flags.use_max_completion_tokens:
            flags.use_max_completion_tokens = True
            changed = True
        elif (
            "max_tokens" in low
            and "unsupported" in low
            and flags.use_max_completion_tokens
        ):
            flags.use_max_completion_tokens = False
            changed = True
        elif (
            "max_tokens" in low
            and ("unsupported" in low or "unknown" in low or "not supported" in low)
            and not flags.use_max_completion_tokens
        ):
            flags.use_max_completion_tokens = True
            changed = True

        if (
            ("response_format" in low or "responsemimetype" in low or "json_object" in low)
            and not flags.disable_response_format
        ):
            flags.disable_response_format = True
            changed = True

        if "reasoning_effort" in low and not flags.disable_reasoning_effort:
            flags.disable_reasoning_effort = True
            changed = True

        if "stream_options" in low and not flags.disable_stream_options:
            flags.disable_stream_options = True
            changed = True

        if (
            not flags.disable_streaming
            and "stream_options" not in low
            and re.search(r"\bstream(?:ing)?\b", low)
            and any(term in low for term in ("unsupported", "not supported", "unknown", "not allowed"))
        ):
            flags.disable_streaming = True
            changed = True

        if "temperature" in low and (
            "unsupported" in low or "not supported" in low or "does not support" in low
        ) and not flags.disable_temperature:
            flags.disable_temperature = True
            changed = True

        return changed

    async def complete(
        self,
        entry: ModelEntry,
        system_prompt: str,
        user_prompt: str,
        *,
        json_mode: bool = False,
        temperature: float = 0.4,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        stream_options: dict[str, Any] | None = None,
        timeout_sec: float | None = None,
        on_progress: Callable[[StreamProgress], None] | None = None,
    ) -> LLMResponse:
        timeout = self.model_timeout(entry) if timeout_sec is None else min(self.model_timeout(entry), timeout_sec)
        if entry.transport == "cli" or entry.provider == "cli":
            return await self._complete_cli(entry, system_prompt, user_prompt, timeout_sec=timeout)
        return await self._complete_http(
            entry,
            system_prompt,
            user_prompt,
            json_mode=json_mode,
            temperature=temperature,
            max_tokens=max_tokens or entry.max_output_tokens,
            reasoning_effort=entry.reasoning_effort or reasoning_effort,
            stream_options=stream_options,
            timeout_sec=timeout,
            on_progress=on_progress,
        )

    async def _complete_cli(
        self,
        entry: ModelEntry,
        system_prompt: str,
        user_prompt: str,
        *,
        timeout_sec: float | None = None,
    ) -> LLMResponse:
        executable = (entry.cli_command or entry.model_name).strip()
        resolved = shutil.which(executable)
        if not resolved:
            raise TransportError(
                f"本机未找到 CLI 可执行文件：{executable}",
                kind="cli_not_found",
                retryable=False,
                cooldown_sec=120.0,
            )

        prompt_parts = []
        if system_prompt.strip():
            prompt_parts.append(system_prompt.strip())
        prompt_parts.append(user_prompt)
        combined_text = "\n\n".join(prompt_parts)
        combined = combined_text.encode("utf-8")

        if _cli_prompt_via_arg(resolved):
            # Windows CreateProcess command lines are limited to 32767 UTF-16 code units.
            if len(combined_text) > 28000:
                raise TransportError(
                    f"CLI 模型 {entry.display_name} 的提示词超过命令行长度安全上限（{len(combined_text)} 字）",
                    kind="cli_prompt_too_long",
                    retryable=False,
                    cooldown_sec=60.0,
                )
            args = _build_cli_argv(resolved, [*list(entry.cli_args), combined_text])
            stdin_payload: bytes | None = None
        else:
            args = _build_cli_argv(resolved, list(entry.cli_args))
            stdin_payload = combined
        t0 = time.monotonic()
        cli_cwd = self._make_cli_cwd()
        timeout = float(entry.timeout_sec) if timeout_sec is None else timeout_sec
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE if stdin_payload is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cli_cwd,
            )
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(input=stdin_payload),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise TransportError(
                f"CLI 模型 {entry.display_name} 调用超时（{timeout:.1f}s）",
                kind="timeout",
                retryable=True,
                cooldown_sec=60.0,
            ) from exc
        except OSError as exc:
            raise TransportError(
                f"CLI 模型 {entry.display_name} 启动失败：{exc}",
                kind="cli_error",
                retryable=False,
                cooldown_sec=90.0,
            ) from exc
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            shutil.rmtree(cli_cwd, ignore_errors=True)

        latency = time.monotonic() - t0
        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            summary = summarize_error_body(stderr or stdout)
            raise TransportError(
                f"CLI 返回非零状态码 {proc.returncode}: {summary}",
                kind="cli_error",
                retryable=False,
                cooldown_sec=60.0,
            )
        if not stdout:
            raise EmptyBodyRetryableError(
                f"CLI 模型 {entry.display_name} 返回空输出",
                status_code=200,
            )
        return LLMResponse(
            text=stdout,
            reasoning_text="",
            finish_reason="stop",
            latency_sec=latency,
            raw_meta={"transport": "cli", "executable": executable},
        )

    async def _complete_http(
        self,
        entry: ModelEntry,
        system_prompt: str,
        user_prompt: str,
        *,
        json_mode: bool,
        temperature: float,
        max_tokens: int,
        reasoning_effort: str | None,
        stream_options: dict[str, Any] | None,
        timeout_sec: float,
        on_progress: Callable[[StreamProgress], None] | None,
    ) -> LLMResponse:
        api_key = self._resolve_api_key(entry)
        first_wait = min(timeout_sec, entry.first_output_timeout_sec or 120.0)
        idle_wait = min(timeout_sec, entry.stream_idle_timeout_sec or 45.0)
        partial = False

        def report(progress: StreamProgress) -> None:
            nonlocal partial
            partial = True
            if on_progress is not None:
                on_progress(progress)

        try:
            async with asyncio.timeout(timeout_sec):
                for attempt in range(8):
                    flags = self.get_downgrade_flags(entry)
                    stream = entry.streaming and not flags.disable_streaming
                    url, headers, payload = self._build_http_request(
                        entry,
                        api_key=api_key,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        json_mode=json_mode,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        reasoning_effort=reasoning_effort,
                        stream_options=stream_options,
                        stream=stream,
                        flags=flags,
                    )
                    started = time.monotonic()
                    async with self._make_client(url, timeout_sec) as client, AsyncExitStack() as stack:
                        try:
                            async with asyncio.timeout(first_wait):
                                response = await stack.enter_async_context(
                                    client.stream("POST", url, headers=headers, json=payload)
                                )
                        except TimeoutError as exc:
                            raise TransportError(
                                f"模型 {entry.display_name} 首次响应超时（{first_wait:.1f}s）",
                                kind="first_output_timeout",
                            ) from exc
                        status = response.status_code
                        if status == 200 and "text/event-stream" in response.headers.get("content-type", "").lower():
                            return await self._read_sse(entry, response, started, first_wait, idle_wait, report)

                        await response.aread()
                        if status == 200:
                            if response.text.lstrip().startswith("data:"):
                                return await self._read_sse(entry, response, started, first_wait, idle_wait, report)
                            return self._parse_http_response(entry, response, time.monotonic() - started)
                        if status == 400 and attempt < 7 and self._apply_400_downgrade(entry, response.text):
                            continue
                        retry_after = _retry_after(response.headers)
                        raise TransportError(
                            f"HTTP {status}: {summarize_error_body(response.text)}",
                            kind=f"http_{status}",
                            status_code=status,
                            retryable=status in {408, 429, 500, 502, 503, 504, 529},
                            cooldown_sec=max(retry_after or 0.0, 180.0 if status in {401, 403} else 60.0),
                            retry_after_sec=retry_after,
                        )
        except TimeoutError as exc:
            raise TransportError(
                f"模型 {entry.display_name} 单次调用超时（{timeout_sec:.1f}s）",
                kind="timeout",
                partial_response=partial,
            ) from exc
        except httpx.ConnectTimeout as exc:
            raise TransportError(f"模型 {entry.display_name} 连接超时", kind="connect_timeout") from exc
        except httpx.TimeoutException as exc:
            raise TransportError(
                f"模型 {entry.display_name} 读写超时", kind="timeout", partial_response=partial
            ) from exc
        except httpx.HTTPError as exc:
            raise TransportError(
                f"模型 {entry.display_name} 网络请求异常：{exc}",
                kind="network_error",
                cooldown_sec=45.0,
                partial_response=partial,
            ) from exc
        raise AssertionError("HTTP compatibility attempts did not return or raise")

    def _build_http_request(
        self,
        entry: ModelEntry,
        *,
        api_key: str,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool,
        temperature: float,
        max_tokens: int,
        reasoning_effort: str | None,
        stream_options: dict[str, Any] | None,
        stream: bool,
        flags: DowngradeFlags,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        if entry.provider == "gemini":
            url = _normalize_gemini_endpoint(entry.base_url, entry.model_name, stream=stream)
            headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
            gen_cfg: dict[str, Any] = {"maxOutputTokens": max_tokens}
            if not flags.disable_temperature:
                gen_cfg["temperature"] = temperature
            if json_mode and entry.supports_json_mode and not flags.disable_response_format:
                gen_cfg["responseMimeType"] = "application/json"
            payload: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": gen_cfg,
            }
            if system_prompt.strip():
                payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
            return url, headers, payload

        if entry.provider == "anthropic":
            url = _normalize_anthropic_endpoint(entry.base_url)
            headers = {
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            }
            payload = {
                "model": entry.model_name,
                "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": user_prompt}],
                "stream": stream,
            }
            if system_prompt.strip():
                payload["system"] = system_prompt
            if not flags.disable_temperature:
                payload["temperature"] = temperature
            return url, headers, payload

        # OpenAI-compatible: openai, deepseek, ollama, lmstudio, custom_openai
        url = _normalize_openai_endpoint(entry.base_url)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        messages: list[dict[str, str]] = []
        if system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": user_prompt})
        payload = {
            "model": entry.model_name,
            "messages": messages,
            "stream": stream,
        }
        if flags.use_max_completion_tokens:
            payload["max_completion_tokens"] = max_tokens
        else:
            payload["max_tokens"] = max_tokens
        if not flags.disable_temperature:
            payload["temperature"] = temperature
        if json_mode and entry.supports_json_mode and not flags.disable_response_format:
            payload["response_format"] = {"type": "json_object"}
        if reasoning_effort and not flags.disable_reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        if stream and stream_options and not flags.disable_stream_options:
            payload["stream_options"] = stream_options
        return url, headers, payload

    def _parse_http_response(
        self,
        entry: ModelEntry,
        resp: httpx.Response,
        latency: float,
    ) -> LLMResponse:
        raw_text = resp.text or ""
        if not raw_text.strip():
            raise EmptyBodyRetryableError(
                f"模型 {entry.display_name} 返回 HTTP 200 空响应体",
                status_code=200,
            )

        try:
            data = resp.json()
        except Exception as exc:
            raise EmptyBodyRetryableError(
                f"模型 {entry.display_name} 返回了无法解析的 HTTP 200 正文：{summarize_error_body(raw_text)}",
                status_code=200,
            ) from exc

        if not isinstance(data, dict):
            raise EmptyBodyRetryableError(
                f"模型 {entry.display_name} 返回了非对象 JSON 响应",
                status_code=200,
            )

        # Mid-body JSON error frame disguised as HTTP 200
        if "error" in data and data["error"]:
            raise EmptyBodyRetryableError(
                f"上游 HTTP 200 响应包含错误帧：{summarize_error_body(json.dumps(data['error'], ensure_ascii=False))}",
                status_code=200,
            )

        if entry.provider == "gemini":
            return self._parse_gemini_json(entry, data, latency)
        if entry.provider == "anthropic":
            return self._parse_anthropic_json(entry, data, latency)
        return self._parse_openai_json(entry, data, latency)

    @staticmethod
    async def _sse_data(response: httpx.Response) -> AsyncIterator[str]:
        fields: list[str] = []
        async for line in response.aiter_lines():
            if not line:
                if fields:
                    yield "\n".join(fields)
                    fields.clear()
            elif line.startswith("data:"):
                fields.append(line[5:].removeprefix(" "))
        if fields:
            yield "\n".join(fields)

    @staticmethod
    def _stream_delta(
        provider: str, data: dict[str, Any]
    ) -> tuple[str, str, str, dict[str, Any], bool]:
        if provider == "gemini":
            candidates = data.get("candidates") or []
            candidate = candidates[0] if candidates else {}
            parts = (candidate.get("content") or {}).get("parts") or []
            text = "".join(part.get("text") or "" for part in parts if not part.get("thought"))
            reasoning = "".join(part.get("text") or "" for part in parts if part.get("thought"))
            return text, reasoning, candidate.get("finishReason") or "", data.get("usageMetadata") or {}, bool(parts)
        if provider == "anthropic" and "choices" not in data:
            delta = data.get("delta") or data.get("content_block") or {}
            event = data.get("type")
            usage = data.get("usage") or (data.get("message") or {}).get("usage") or {}
            return (
                delta.get("text") or "",
                delta.get("thinking") or "",
                delta.get("stop_reason") or "",
                usage,
                event == "content_block_delta",
            )
        choices = data.get("choices") or []
        choice = choices[0] if choices else {}
        delta = choice.get("delta") or {}
        text = delta.get("content") or ""
        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
        return text, reasoning, choice.get("finish_reason") or "", data.get("usage") or {}, bool(text or reasoning)

    async def _read_sse(
        self,
        entry: ModelEntry,
        response: httpx.Response,
        started: float,
        first_wait: float,
        idle_wait: float,
        report: Callable[[StreamProgress], None],
    ) -> LLMResponse:
        iterator = self._sse_data(response)
        output: list[str] = []
        reasoning: list[str] = []
        output_chars = reasoning_chars = chunks = 0
        first_output: float | None = None
        first_content: float | None = None
        usage: dict[str, Any] = {}
        finish_reason = ""
        ended = False
        deadline = started + first_wait

        try:
            while True:
                try:
                    async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                        frame = await anext(iterator)
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    stage = "流式输出停顿" if chunks else "首个输出"
                    timeout = idle_wait if chunks else first_wait
                    raise TransportError(
                        f"模型 {entry.display_name} {stage}超时（{timeout:.1f}s）",
                        kind="stream_idle_timeout" if chunks else "first_output_timeout",
                        partial_response=bool(chunks),
                    ) from exc

                if frame.strip() == "[DONE]":
                    ended = True
                    break
                try:
                    data = json.loads(frame)
                    if not isinstance(data, dict):
                        raise ValueError("JSON frame is not an object")
                except ValueError as exc:
                    raise EmptyBodyRetryableError(
                        "流式响应包含无法解析的事件", partial_response=bool(chunks)
                    ) from exc
                if data.get("error") or data.get("type") == "error":
                    message = summarize_error_body(json.dumps(data.get("error") or data, ensure_ascii=False))
                    raise EmptyBodyRetryableError(
                        f"流式响应中途出现错误帧：{message}", partial_response=bool(chunks)
                    )
                if data.get("type") == "message_stop":
                    ended = True
                    break

                try:
                    text_delta, reasoning_delta, finish, frame_usage, active = self._stream_delta(entry.provider, data)
                except (AttributeError, IndexError, TypeError) as exc:
                    raise EmptyBodyRetryableError(
                        "流式响应事件结构不兼容", partial_response=bool(chunks)
                    ) from exc
                finish_reason = finish or finish_reason
                if isinstance(frame_usage, dict):
                    usage.update(frame_usage)
                if not active:
                    continue
                now = time.monotonic()
                deadline = now + idle_wait
                if first_output is None:
                    first_output = now - started
                if text_delta and first_content is None:
                    first_content = now - started
                output.append(text_delta)
                reasoning.append(reasoning_delta)
                output_chars += len(text_delta)
                reasoning_chars += len(reasoning_delta)
                chunks += 1
                if reasoning_chars > self._settings.reasoning_char_cap:
                    raise TruncationError(
                        f"模型 {entry.display_name} 流式思考字数超过上限 {self._settings.reasoning_char_cap}",
                        kind="reasoning_overflow",
                    )
                report(StreamProgress(now - started, chunks, output_chars))
        finally:
            await iterator.aclose()

        if finish_reason.lower() in {"length", "max_tokens"}:
            raise TruncationError(
                f"模型 {entry.display_name} 流式输出被长度截断（{finish_reason}）"
            )
        if not ended and not finish_reason:
            raise EmptyBodyRetryableError(
                f"模型 {entry.display_name} 的流式响应在结束前断开", partial_response=bool(chunks)
            )
        text = "".join(output)
        if not text.strip():
            raise EmptyBodyRetryableError(
                f"模型 {entry.display_name} 流式响应正文为空", partial_response=bool(chunks)
            )
        return LLMResponse(
            text=text,
            reasoning_text="".join(reasoning),
            finish_reason=finish_reason,
            latency_sec=time.monotonic() - started,
            raw_meta={
                "provider": entry.provider,
                "streamed": True,
                "chunks": chunks,
                "first_output_sec": first_output,
                "first_content_sec": first_content,
                "usage": usage,
                "request_id": response.headers.get("x-request-id") or response.headers.get("request-id"),
            },
        )

    def _parse_openai_json(self, entry: ModelEntry, data: dict[str, Any], latency: float) -> LLMResponse:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise EmptyBodyRetryableError(
                f"模型 {entry.display_name} 返回空 choices",
                status_code=200,
            )
        choice = choices[0] or {}
        finish_reason = str(choice.get("finish_reason") or "")
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", "")) if isinstance(part, dict) else str(part)
                for part in content
            )
        text = str(content or "")
        reasoning = str(message.get("reasoning_content") or message.get("reasoning") or "")

        if len(reasoning) > self._settings.reasoning_char_cap:
            raise TruncationError(
                f"模型 {entry.display_name} 思考字数（{len(reasoning)}）超过上限 {self._settings.reasoning_char_cap}",
                kind="reasoning_overflow",
            )
        if finish_reason == "length":
            raise TruncationError(
                f"模型 {entry.display_name} 输出被长度截断（finish_reason=length）",
                kind="truncated",
            )
        if not text.strip():
            raise EmptyBodyRetryableError(
                f"模型 {entry.display_name} 返回 HTTP 200 空正文（可能仅输出思考内容）",
                status_code=200,
            )
        return LLMResponse(
            text=text,
            reasoning_text=reasoning,
            finish_reason=finish_reason,
            latency_sec=latency,
            raw_meta={"provider": entry.provider, "usage": data.get("usage")},
        )

    def _parse_gemini_json(self, entry: ModelEntry, data: dict[str, Any], latency: float) -> LLMResponse:
        candidates = data.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise EmptyBodyRetryableError(
                f"Gemini 模型 {entry.display_name} 返回空 candidates",
                status_code=200,
            )
        cand = candidates[0] or {}
        finish_reason = str(cand.get("finishReason") or "")
        parts = (cand.get("content") or {}).get("parts") or []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("thought"):
                reasoning_parts.append(str(part.get("text") or ""))
            elif "text" in part:
                text_parts.append(str(part.get("text") or ""))
        text = "".join(text_parts)
        reasoning = "".join(reasoning_parts)

        if len(reasoning) > self._settings.reasoning_char_cap:
            raise TruncationError(
                f"Gemini 模型 {entry.display_name} 思考字数（{len(reasoning)}）超过上限 {self._settings.reasoning_char_cap}",
                kind="reasoning_overflow",
            )
        if finish_reason.upper() == "MAX_TOKENS":
            raise TruncationError(
                f"Gemini 模型 {entry.display_name} 输出被长度截断（MAX_TOKENS）",
                kind="truncated",
            )
        if not text.strip():
            raise EmptyBodyRetryableError(
                f"Gemini 模型 {entry.display_name} 返回 HTTP 200 空正文",
                status_code=200,
            )
        return LLMResponse(
            text=text,
            reasoning_text=reasoning,
            finish_reason=finish_reason,
            latency_sec=latency,
            raw_meta={"provider": "gemini", "usage": data.get("usageMetadata")},
        )

    def _parse_anthropic_json(self, entry: ModelEntry, data: dict[str, Any], latency: float) -> LLMResponse:
        if data.get("type") == "error":
            raise EmptyBodyRetryableError(
                f"Anthropic HTTP 200 返回错误帧：{summarize_error_body(json.dumps(data, ensure_ascii=False))}",
                status_code=200,
            )
        stop_reason = str(data.get("stop_reason") or "")
        blocks = data.get("content") or []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        if isinstance(blocks, list):
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    reasoning_parts.append(str(block.get("thinking") or ""))
                elif btype == "text":
                    text_parts.append(str(block.get("text") or ""))
        text = "".join(text_parts)
        reasoning = "".join(reasoning_parts)

        if len(reasoning) > self._settings.reasoning_char_cap:
            raise TruncationError(
                f"Anthropic 模型 {entry.display_name} 思考字数（{len(reasoning)}）超过上限 {self._settings.reasoning_char_cap}",
                kind="reasoning_overflow",
            )
        if stop_reason == "max_tokens":
            raise TruncationError(
                f"Anthropic 模型 {entry.display_name} 输出被长度截断（max_tokens）",
                kind="truncated",
            )
        if not text.strip():
            raise EmptyBodyRetryableError(
                f"Anthropic 模型 {entry.display_name} 返回 HTTP 200 空正文",
                status_code=200,
            )
        return LLMResponse(
            text=text,
            reasoning_text=reasoning,
            finish_reason=stop_reason,
            latency_sec=latency,
            raw_meta={"provider": "anthropic", "usage": data.get("usage")},
        )

    async def _run_cli_check(self, resolved: str, check_args: list[str], timeout_sec: float = 8.0) -> tuple[int, str, str]:
        argv = _build_cli_argv(resolved, check_args)
        cli_cwd = self._make_cli_cwd()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cli_cwd,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            raise
        finally:
            shutil.rmtree(cli_cwd, ignore_errors=True)
        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        return int(proc.returncode or 0), stdout, stderr

    async def probe_entry(self, entry: ModelEntry, *, deep_probe: bool = True) -> tuple[bool, float, str]:
        """Lightweight health probe for a single model entry.

        Returns (ok, latency_ms, message).
        """
        t0 = time.monotonic()
        if entry.transport == "cli" or entry.provider == "cli":
            executable = (entry.cli_command or entry.model_name).strip()
            found = shutil.which(executable)
            if not found:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, f"本机 PATH 未找到 CLI：{executable}"
            try:
                rc, stdout, stderr = await self._run_cli_check(found, ["--version"], timeout_sec=8.0)
                if rc != 0:
                    rc, stdout, stderr = await self._run_cli_check(found, ["--help"], timeout_sec=8.0)
            except asyncio.TimeoutError:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, f"CLI 执行检验超时（>8s）：{executable}"
            except OSError as exc:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, f"CLI 启动检验失败：{exc}"
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            combined = stdout or stderr
            first_line = combined.splitlines()[0].strip() if combined else ""
            if rc == 0:
                if not deep_probe:
                    if first_line:
                        return True, latency_ms, f"CLI 检验通过：{first_line[:80]}"
                    return True, latency_ms, f"CLI 检验通过：{found}"
                # Deep probe performs a minimal real model turn so version-only checks never
                # mask logged-out accounts, exhausted quota or broken CLI invocation flags.
                try:
                    probe_resp = await asyncio.wait_for(
                        self._complete_cli(entry, "", "只回复 OK，不要调用任何工具。"),
                        timeout=min(25.0, max(10.0, float(entry.timeout_sec))),
                    )
                    deep_latency = round((time.monotonic() - t0) * 1000.0, 2)
                    version_text = f"（版本：{first_line[:40]}）" if first_line else ""
                    return (
                        True,
                        deep_latency,
                        f"CLI 实测通过{version_text}：回复 {probe_resp.text.strip()[:40] or '空'}",
                    )
                except asyncio.TimeoutError:
                    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    return False, latency_ms, f"CLI {executable} 实测调用超时（账号/额度/交互确认待检查）"
                except TransportError as exc:
                    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    return False, latency_ms, f"CLI 实测失败：{exc.message}"
            err_snippet = summarize_error_body(stderr or stdout, head_chars=120, tail_chars=60)
            return False, latency_ms, f"CLI 执行检验失败 (exit={rc}): {err_snippet}"

        if entry.provider == "ollama":
            root = _extract_server_root(entry.base_url, "http://127.0.0.1:11434")
            probe_url = f"{root}/api/tags"
            try:
                async with self._make_client(probe_url, min(8.0, float(entry.timeout_sec))) as client:
                    resp = await client.get(probe_url)
                if resp.status_code != 200:
                    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    return False, latency_ms, f"本地服务返回 HTTP {resp.status_code}: {summarize_error_body(resp.text)}"
                installed: list[str] = []
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        installed = [
                            str(m.get("name") or "").strip()
                            for m in (payload.get("models") or [])
                            if isinstance(m, dict) and str(m.get("name") or "").strip()
                        ]
                except Exception:
                    installed = []

                if installed and not _ollama_model_matches(entry.model_name, installed):
                    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    sample = ", ".join(installed[:5])
                    return False, latency_ms, f"Ollama 在线，但未找到模型 {entry.model_name}（已安装：{sample}）"

                if deep_probe and installed:
                    try:
                        chat_resp = await asyncio.wait_for(
                            self.complete(
                                entry,
                                system_prompt="Reply OK.",
                                user_prompt="ping",
                                json_mode=False,
                                temperature=0.0,
                                max_tokens=8,
                                reasoning_effort=None,
                                stream_options=None,
                            ),
                            timeout=20.0,
                        )
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return True, latency_ms, f"实测连通正常（{round(latency_ms / 1000, 2)}s，返回 {len(chat_resp.text)} 字）"
                    except asyncio.TimeoutError:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return False, latency_ms, f"Ollama 模型 {entry.model_name} 推理探活超时（>20s）"
                    except TruncationError as exc:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        if exc.kind == "truncated":
                            return True, latency_ms, "实测连通正常（探针回复达到长度上限，接口与模型均可达）"
                        return False, latency_ms, exc.message
                    except TransportError as exc:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return False, latency_ms, exc.message

                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return True, latency_ms, f"Ollama 服务在线（{len(installed)} 个模型）" if installed else "本地服务探活成功"
            except httpx.HTTPError as exc:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, f"本地服务不可达：{exc}"

        if entry.provider == "lmstudio":
            probe_url = _normalize_openai_models_endpoint(entry.base_url or "http://127.0.0.1:1234/v1")
            try:
                async with self._make_client(probe_url, min(8.0, float(entry.timeout_sec))) as client:
                    resp = await client.get(probe_url)
                if resp.status_code != 200:
                    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    return False, latency_ms, f"本地服务返回 HTTP {resp.status_code}: {summarize_error_body(resp.text)}"
                model_ids: list[str] = []
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        model_ids = [
                            str(m.get("id") or "").strip()
                            for m in (payload.get("data") or [])
                            if isinstance(m, dict) and str(m.get("id") or "").strip()
                        ]
                except Exception:
                    model_ids = []

                if model_ids and entry.model_name not in model_ids:
                    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    sample = ", ".join(model_ids[:5])
                    return False, latency_ms, f"LM Studio 在线，但未找到模型 {entry.model_name}（已加载：{sample}）"

                if deep_probe and model_ids:
                    try:
                        chat_resp = await asyncio.wait_for(
                            self.complete(
                                entry,
                                system_prompt="Reply OK.",
                                user_prompt="ping",
                                json_mode=False,
                                temperature=0.0,
                                max_tokens=8,
                                reasoning_effort=None,
                                stream_options=None,
                            ),
                            timeout=20.0,
                        )
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return True, latency_ms, f"实测连通正常（{round(latency_ms / 1000, 2)}s，返回 {len(chat_resp.text)} 字）"
                    except asyncio.TimeoutError:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return False, latency_ms, f"LM Studio 模型 {entry.model_name} 推理探活超时（>20s）"
                    except TruncationError as exc:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        if exc.kind == "truncated":
                            return True, latency_ms, "实测连通正常（探针回复达到长度上限，接口与模型均可达）"
                        return False, latency_ms, exc.message
                    except TransportError as exc:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return False, latency_ms, exc.message

                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return True, latency_ms, f"LM Studio 服务在线（{len(model_ids)} 个模型）" if model_ids else "本地服务探活成功"
            except httpx.HTTPError as exc:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, f"本地服务不可达：{exc}"

        # Keyless local custom OpenAI-compatible proxy (e.g. Magpie on 127.0.0.1:8045/v1)
        if entry.provider == "custom_openai" and is_loopback_url(entry.base_url) and not entry.api_key_env:
            models_url = _normalize_openai_models_endpoint(entry.base_url)
            try:
                async with self._make_client(models_url, min(8.0, float(entry.timeout_sec))) as client:
                    resp = await client.get(models_url)
                if resp.status_code == 200:
                    model_ids = []
                    try:
                        payload = resp.json()
                        if isinstance(payload, dict):
                            model_ids = [
                                str(m.get("id") or "").strip()
                                for m in (payload.get("data") or [])
                                if isinstance(m, dict) and str(m.get("id") or "").strip()
                            ]
                    except Exception:
                        model_ids = []
                    if model_ids and entry.model_name not in model_ids:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        sample = ", ".join(model_ids[:5])
                        return False, latency_ms, f"本地网关在线，但未找到模型 {entry.model_name}（可用：{sample}）"
                    if not deep_probe:
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                        return True, latency_ms, f"本地网关在线（{len(model_ids)} 个模型）" if model_ids else "本地网关探活成功"
                elif resp.status_code not in {404, 405}:
                    latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    return False, latency_ms, f"本地网关返回 HTTP {resp.status_code}: {summarize_error_body(resp.text)}"
            except httpx.HTTPError as exc:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, f"本地网关不可达：{exc}"

            try:
                chat_resp = await asyncio.wait_for(
                    self.complete(
                        entry,
                        system_prompt="Reply OK.",
                        user_prompt="ping",
                        json_mode=False,
                        temperature=0.0,
                        max_tokens=64,
                        reasoning_effort=None,
                        stream_options=None,
                    ),
                    timeout=20.0,
                )
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return True, latency_ms, f"实测连通正常（{round(latency_ms / 1000, 2)}s，返回 {len(chat_resp.text)} 字）"
            except asyncio.TimeoutError:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, f"本地网关模型 {entry.model_name} 推理探活超时（>20s）"
            except TruncationError as exc:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                if exc.kind == "truncated":
                    return True, latency_ms, "实测连通正常（探针回复达到长度上限，接口与模型均可达）"
                return False, latency_ms, exc.message
            except TransportError as exc:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                return False, latency_ms, exc.message

        # Cloud HTTP provider: check env key first without wasting network IO.
        if not entry.api_key_env or not os.environ.get(entry.api_key_env, "").strip():
            return False, 0.0, f"缺少环境变量密钥 {entry.api_key_env or '(未设置)'}"

        try:
            resp = await self.complete(
                entry,
                system_prompt="Reply OK.",
                user_prompt="ping",
                json_mode=False,
                temperature=0.0,
                max_tokens=64,
                timeout_sec=20.0,
                reasoning_effort=None,
                stream_options=None,
            )
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return True, latency_ms, f"实测连通正常（{round(latency_ms / 1000, 2)}s，返回 {len(resp.text)} 字）"
        except TruncationError as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            if exc.kind == "truncated":
                return True, latency_ms, "实测连通正常（探针回复达到长度上限，接口与模型均可达）"
            return False, latency_ms, exc.message
        except TransportError as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return False, latency_ms, exc.message

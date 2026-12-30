from __future__ import annotations

from se_llm.http_limits import gateway_slot, read_body
import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from typing import Any, Dict, Optional

from se_llm.http_client import (
    DEFAULT_ANTHROPIC_API_BASE,
    DEFAULT_GOOGLE_API_BASE,
    DEFAULT_MAGPIE_API_BASE,
    _is_native_anthropic,
    _is_native_google,
    compute_retry_delay,
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    default_reasoning_guard_chars,
    default_reasoning_effort_for_model,
    extract_llm_finish_reason,
    get_endpoint_param_caps,
    get_local_gateway_semaphore,
    is_loopback_url,
    is_truncated_finish_reason,
    mark_stream_options_unsupported,
    normalize_http_provider,
    open_http_request,
    parse_max_tokens_limit_from_error,
    read_openai_stream,
    resolve_provider_api_key,
    stream_options_supported,
    update_endpoint_param_caps,
)

from .base import AdapterResponse
from .cli_adapter import extract_json_object

_MAX_TOKENS_LADDER = (8192, 16384, 24576)
_MAX_FORMAT_REBUILDS = 5


def _extract_max_tokens_cap(error_text: str) -> Optional[int]:
    return parse_max_tokens_limit_from_error(error_text)


def _condense_error_detail(text: str, limit: int = 1200) -> str:
    """Collapse whitespace and keep both head and tail of long upstream error bodies."""
    raw = " ".join(str(text or "").split())
    if len(raw) <= limit:
        return raw
    head = max(1, limit // 3)
    tail = max(1, limit - head - 1)
    return raw[:head] + "…" + raw[-tail:]


def _get_local_gateway_semaphore(url: str = "") -> threading.Semaphore:
    """本机反代网关并发闸门（委托共享底座按目标端口分桶）。"""
    return get_local_gateway_semaphore(url)


def _open_http_request(req: urllib.request.Request, *, timeout: float) -> Any:
    """对本机回环地址绕过系统 HTTP/HTTPS 代理，防止 Windows 代理软件拦截 127.0.0.1。"""
    return open_http_request(req, timeout=timeout)


def _parse_sse_chat_completion(body: bytes) -> Dict[str, Any]:
    """解析 OpenAI 兼容 SSE 流：逐行 data: {...} 拼接 delta.content，data: [DONE] 结束。

    识别流内 error 对象并抛出异常；累计 delta.reasoning_content / delta.reasoning 长度。
    返回形状与非流式响应一致（choices[0].delta.content + finish_reason），
    供下游统一走 _extract_content / finish_reason 逻辑。
    """
    text = body.decode("utf-8", errors="replace")
    parts: list = []
    reasoning_len = 0
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    model_name = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if not data or data == "[DONE]":
            if data == "[DONE]":
                break
            continue
        try:
            chunk = json.loads(data)
        except ValueError:
            continue
        if isinstance(chunk, dict) and chunk.get("error"):
            err_obj = chunk.get("error")
            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            raise RuntimeError(f"SSE stream error: {err_msg or err_obj}")
        if isinstance(chunk, dict):
            if chunk.get("model"):
                model_name = str(chunk["model"])
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
        choices = chunk.get("choices") if isinstance(chunk, dict) else None
        if not isinstance(choices, list) or not choices:
            continue
        choice0 = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice0.get("delta") or {}
        if isinstance(delta, dict):
            reasoning_len += len(str(delta.get("reasoning_content") or delta.get("reasoning") or ""))
            piece = delta.get("content")
            if piece:
                parts.append(str(piece))
        fr = choice0.get("finish_reason")
        if fr:
            finish_reason = fr
    choice_out: Dict[str, Any] = {"finish_reason": finish_reason, "delta": {"content": "".join(parts)}}
    if reasoning_len:
        choice_out["reasoning_len"] = reasoning_len
    result: Dict[str, Any] = {"choices": [choice_out], "usage": usage or {}}
    if model_name:
        result["model"] = model_name
    return result


def _read_response_json(resp: Any, *, protocol: str, stream: bool, timeout: float = 180) -> Dict[str, Any]:
    """读取响应体并解析为 dict。

    openai_compat 且请求了 stream 时委托共享底座 read_openai_stream（支持 SSE 与普通
    JSON 回退，含推理失控/停滞守卫）；其余情况继续使用 read_body 解析普通 JSON。
    """
    if protocol == "openai_compat" and stream:
        outcome = read_openai_stream(
            resp,
            idle_timeout_sec=timeout,
            reasoning_guard_seconds=min(float(timeout or 180.0), 180.0),
            reasoning_guard_chars=default_reasoning_guard_chars(),
            reasoning_stall_seconds=45.0,
        )
        if outcome.timed_out:
            raise TimeoutError("L1 流式响应读取超时")
        if outcome.too_large:
            raise ConnectionError("响应体超过读取上限")
        if outcome.reasoning_runaway:
            raise TimeoutError("模型推理失控/停滞，未在限定窗口内产出内容")
        if outcome.error_message:
            raise RuntimeError(f"SSE stream error: {outcome.error_message}")
        if outcome.raw is None:
            raise ValueError("L1 流式响应为空或无法解析为 JSON 对象")
        return outcome.raw
    try:
        body = read_body(resp, timeout)
    except Exception as exc:  # IncompleteRead: 流式响应尾部断连时用已读部分
        body = getattr(exc, "partial", b"") or b""
        if not body:
            raise
    return json.loads(body.decode("utf-8"))


def _is_quota_exhausted(code: int, detail: str) -> bool:
    """判断是否属于「额度/频率耗尽」——这类错误重试没有意义，应立即让位给下一档通道。"""
    if code == 429:
        return True
    low = (detail or "").lower()
    return any(
        k in low
        for k in (
            "quota",
            "rate limit",
            "rate_limit",
            "exceeded",
            "额度",
            "频率",
            "使用量已超出",
        )
    )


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
        reasoning_effort: Optional[str] = None,
    ) -> None:
        self.role = role
        self.provider = normalize_http_provider(provider)
        self.model = model
        self.raw_api_base = (api_base or "").strip().rstrip("/")
        default_base = default_api_base_for_provider(self.provider) or "https://api.openai.com/v1"
        self.api_base = (self.raw_api_base or default_base).rstrip("/")
        self.api_key_env = (api_key_env or "").strip() or default_api_key_env_for_provider(self.provider)
        self._inline_api_key = (api_key or "").strip()
        self.max_retries = max_retries
        self.backoff_base_sec = backoff_base_sec
        if reasoning_effort is not None:
            self.reasoning_effort = str(reasoning_effort).strip().lower()
        else:
            self.reasoning_effort = default_reasoning_effort_for_model(
                self.provider,
                self.model,
                self.raw_api_base or self.api_base,
                env_var="SE_DELIB_REASONING_EFFORT",
                fallback_default="none",
                cloud_thinking_default=True,
            )

    def _is_local_gateway(self) -> bool:
        target = self.raw_api_base or self.api_base
        return self.provider in ("magpie", "ollama", "lmstudio") or is_loopback_url(target)

    def has_api_key(self) -> bool:
        return bool(self._resolve_api_key())

    def _resolve_api_key(self) -> str:
        return resolve_provider_api_key(
            self.provider,
            api_key=self._inline_api_key,
            api_key_env=self.api_key_env,
            api_base=self.raw_api_base or self.api_base,
        )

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
        use_max_completion_tokens: bool = False,
        include_stream: bool = True,
        include_stream_options: bool = True,
        include_reasoning: bool = True,
    ) -> tuple[urllib.request.Request, str]:
        temp = 0.7 if task_kind in ("step1_draw_card", "step1_draw_cards_batch") else 0.25
        # 紧凑序列化：不发送多余空白，降低大载荷（如整份骨架 JSON）的 token 与传输开销
        user_text = json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))

        # 1. Google Gemini 原生 REST（未显式填写 /openai 兼容地址时默认走原生接口）
        if _is_native_google(self.provider, self.raw_api_base):
            base = (self.raw_api_base or DEFAULT_GOOGLE_API_BASE).rstrip("/")
            clean_model = self.model[7:] if str(self.model).startswith("models/") else self.model
            if base.endswith(":generateContent"):
                url = base
            else:
                url = f"{base}/models/{clean_model}:generateContent"
            gen_cfg: Dict[str, Any] = {}
            if include_temperature:
                gen_cfg["temperature"] = temp
            if include_response_format:
                gen_cfg["responseMimeType"] = "application/json"
            if max_tokens is not None:
                gen_cfg["maxOutputTokens"] = max_tokens
            payload_obj: Dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            }
            if gen_cfg:
                payload_obj["generationConfig"] = gen_cfg
            body = json.dumps(payload_obj).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=body,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                method="POST",
            )
            return req, "google_native"

        # 2. Anthropic 原生 Messages REST
        if _is_native_anthropic(self.provider, self.raw_api_base):
            base = (self.raw_api_base or DEFAULT_ANTHROPIC_API_BASE).rstrip("/")
            if base.endswith("/messages"):
                url = base
            elif base.endswith("/v1"):
                url = f"{base}/messages"
            else:
                url = f"{base}/v1/messages"
            anth_payload: Dict[str, Any] = {
                "model": self.model,
                "max_tokens": max_tokens or 8192,
                "system": f"{system_prompt}\n严格只输出合法 JSON 对象。",
                "messages": [{"role": "user", "content": user_text}],
            }
            if include_temperature:
                anth_payload["temperature"] = temp
            body = json.dumps(anth_payload).encode("utf-8")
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

        # 3. 标准 OpenAI 兼容 Chat Completions（含 Magpie / DeepSeek / Ollama / LM Studio / 自定义中转站）
        base = (self.raw_api_base or default_api_base_for_provider(self.provider) or self.api_base).rstrip("/")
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
            token_key = "max_completion_tokens" if use_max_completion_tokens else "max_tokens"
            req_payload[token_key] = max_tokens
        if include_stream:
            # 百炼等兼容网关对非流式大响应会断连（403/RemoteDisconnected/IncompleteRead），
            # 实证同载荷 stream=true 返回 200，故 openai_compat 默认走流式。
            req_payload["stream"] = True
            if include_stream_options and stream_options_supported(self.provider, base, self.model):
                req_payload["stream_options"] = {"include_usage": True}
        if include_reasoning and self.reasoning_effort:
            req_payload["reasoning_effort"] = self.reasoning_effort
        body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        req = urllib.request.Request(
            url,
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
        choice0 = raw.get("choices", [{}])[0]
        msg = choice0.get("message", {}) or {}
        content = msg.get("content")
        if content is None:
            # SSE 流式聚合后的结果放在 delta.content
            content = (choice0.get("delta") or {}).get("content")
        return "" if content is None else str(content)

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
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

        caps = get_endpoint_param_caps(self.provider, self.api_base, self.model)
        include_rf = not bool(caps.get("no_rf") or caps.get("no_response_format"))
        include_temp = not bool(caps.get("no_temp") or caps.get("no_temperature"))
        include_stream = not bool(caps.get("no_stream"))
        include_stream_options = bool(include_stream) and not bool(caps.get("no_stream_options"))
        include_reasoning = bool(self.reasoning_effort) and not bool(
            caps.get("no_reasoning") or caps.get("no_reasoning_effort")
        )
        use_max_completion_tokens = bool(caps.get("use_max_completion_tokens"))
        allow_max_tokens = not bool(caps.get("no_max_tokens"))
        cur_max_tokens: Optional[int] = None
        cached_cap: Optional[int] = None
        if allow_max_tokens and caps.get("max_tokens_cap") is not None:
            try:
                parsed_cached_cap = int(caps["max_tokens_cap"])
            except (TypeError, ValueError):
                parsed_cached_cap = 0
            if parsed_cached_cap > 0:
                cached_cap = parsed_cached_cap
                cur_max_tokens = parsed_cached_cap
        cur_sys_prompt = system_prompt
        req, protocol = self._build_http_request(
            api_key,
            task_kind,
            cur_sys_prompt,
            user_payload,
            include_response_format=include_rf,
            include_temperature=include_temp,
            max_tokens=cur_max_tokens,
            use_max_completion_tokens=use_max_completion_tokens,
            include_stream=include_stream,
            include_stream_options=include_stream_options,
            include_reasoning=include_reasoning,
        )
        use_local_sem = is_loopback_url(req.full_url)
        http_timeout = max(30, min(timeout_sec, 180))
        json_repair_used = False
        length_retry_idx = 0
        format_rebuilds = 0
        reasoning_strip_retried = False
        last_err = ""
        last_detail = ""
        last_status: Optional[int] = None
        calls = 0
        # 防止单专员因 5 次 × 180s 超时放大成 15 分钟卡死并占满网关并发槽位
        total_attempts = max(1, min(3, self.max_retries + 1))
        if max_attempts is not None:
            try:
                total_attempts = max(1, min(total_attempts, int(max_attempts)))
            except (TypeError, ValueError):
                pass
        attempt = 0
        while attempt < total_attempts:
            calls += 1
            try:
                global_guard = (
                    gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), http_timeout)
                    if use_local_sem
                    else nullcontext()
                )
                with global_guard:
                    with _open_http_request(req, timeout=http_timeout) as resp:
                        raw = _read_response_json(resp, protocol=protocol, stream=include_stream, timeout=http_timeout)
                choice0 = (raw.get("choices") or [{}])[0] if isinstance(raw.get("choices"), list) and raw.get("choices") else {}
                finish_reason = extract_llm_finish_reason(raw, protocol)
                content = self._extract_content(raw, protocol)
                msg0 = choice0.get("message") if isinstance(choice0, dict) and isinstance(choice0.get("message"), dict) else {}
                reasoning_len = int(choice0.get("reasoning_len") or 0) if isinstance(choice0, dict) else 0
                if not reasoning_len and msg0:
                    reasoning_len = len(str(msg0.get("reasoning_content") or msg0.get("reasoning") or ""))
                if not content.strip():
                    if reasoning_len > 0 and include_reasoning and not reasoning_strip_retried:
                        reasoning_strip_retried = True
                        include_reasoning = False
                        req, protocol = self._build_http_request(
                            api_key,
                            task_kind,
                            cur_sys_prompt,
                            user_payload,
                            include_response_format=include_rf,
                            include_temperature=include_temp,
                            max_tokens=cur_max_tokens,
                            use_max_completion_tokens=use_max_completion_tokens,
                            include_stream=include_stream,
                            include_stream_options=include_stream_options,
                            include_reasoning=include_reasoning,
                        )
                        continue
                    # 网关偶发 200 + finish_reason=stop 但正文为空（reasoning 模型
                    # 只返回思考流或上游瞬时截断）。这不是格式错误，不能消耗
                    # JSON 修复机会后直接失败；按传输失败重试，耗尽后明确报空。
                    last_err = "返回内容为空"
                    last_detail = last_err
                    if attempt + 1 < total_attempts:
                        time.sleep(compute_retry_delay(attempt, None, base_sec=self.backoff_base_sec, max_sec=20.0))
                        attempt += 1
                        continue
                    break
                if (
                    allow_max_tokens
                    and is_truncated_finish_reason(finish_reason)
                    and length_retry_idx < len(_MAX_TOKENS_LADDER)
                ):
                    next_tokens = _MAX_TOKENS_LADDER[length_retry_idx]
                    if cur_max_tokens is not None:
                        while length_retry_idx < len(_MAX_TOKENS_LADDER) and _MAX_TOKENS_LADDER[length_retry_idx] <= cur_max_tokens:
                            length_retry_idx += 1
                        if length_retry_idx >= len(_MAX_TOKENS_LADDER):
                            next_tokens = 0
                        else:
                            next_tokens = _MAX_TOKENS_LADDER[length_retry_idx]
                    if cached_cap is not None and next_tokens > cached_cap:
                        next_tokens = 0
                    if next_tokens > 0:
                        length_retry_idx += 1
                        cur_max_tokens = next_tokens
                        req, protocol = self._build_http_request(
                            api_key,
                            task_kind,
                            cur_sys_prompt,
                            user_payload,
                            include_response_format=include_rf,
                            include_temperature=include_temp,
                            max_tokens=cur_max_tokens,
                            use_max_completion_tokens=use_max_completion_tokens,
                            include_stream=include_stream,
                            include_stream_options=include_stream_options,
                            include_reasoning=include_reasoning,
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
                last_detail = last_err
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
                        use_max_completion_tokens=use_max_completion_tokens,
                        include_stream=include_stream,
                        include_stream_options=include_stream_options,
                        include_reasoning=include_reasoning,
                    )
                    continue
                break
            except urllib.error.HTTPError as exc:
                full_detail = ""
                try:
                    full_detail = read_body(exc, 5, 65536).decode("utf-8", errors="replace")[:8192]
                except Exception:
                    pass
                last_detail = full_detail
                last_status = int(exc.code)
                last_err = f"HTTP {exc.code}: {_condense_error_detail(full_detail) or exc.reason}"
                low = full_detail.lower()
                if exc.code == 400 and format_rebuilds < _MAX_FORMAT_REBUILDS:
                    rebuilt = False
                    cap_updates: Dict[str, Any] = {}
                    if protocol == "openai_compat":
                        mentions_stream_options = (
                            any(
                                k in low
                                for k in (
                                    "stream_options",
                                    "streamoptions",
                                    "stream options",
                                    "include_usage",
                                    "include usage",
                                )
                            )
                        )
                        if include_reasoning and ("reasoning_effort" in low or ("reasoning" in low and ("effort" in low or "unsupported" in low or "unknown" in low))):
                            include_reasoning = False
                            cap_updates["no_reasoning"] = True
                            cap_updates["no_reasoning_effort"] = True
                            rebuilt = True
                        if include_temp and "temperature" in low:
                            include_temp = False
                            cap_updates["no_temp"] = True
                            cap_updates["no_temperature"] = True
                            rebuilt = True
                        if include_rf and any(k in low for k in ("response_format", "json_object", "structured_output", "structured output", "json_schema")):
                            include_rf = False
                            cap_updates["no_rf"] = True
                            cap_updates["no_response_format"] = True
                            rebuilt = True
                        if include_stream and mentions_stream_options and include_stream_options:
                            mark_stream_options_unsupported(self.provider, self.api_base, self.model)
                            include_stream_options = False
                            cap_updates["no_stream_options"] = True
                            rebuilt = True
                        if include_stream and "stream" in low and not mentions_stream_options:
                            # 服务端不支持 stream 参数时降级为非流式重试（绝不因宽泛 unsupported 误关 stream）
                            include_stream = False
                            cap_updates["no_stream"] = True
                            rebuilt = True
                        if not use_max_completion_tokens and "max_completion_tokens" in low:
                            use_max_completion_tokens = True
                            cap_updates["use_max_completion_tokens"] = True
                            rebuilt = True
                        elif cur_max_tokens is not None and ("max_tokens" in low or "max_completion_tokens" in low):
                            parsed_cap = _extract_max_tokens_cap(low)
                            if parsed_cap is not None and parsed_cap < cur_max_tokens:
                                cur_max_tokens = parsed_cap
                                cached_cap = parsed_cap
                                cap_updates["max_tokens_cap"] = parsed_cap
                                rebuilt = True
                            elif parsed_cap is None and any(
                                k in low for k in ("unsupported", "not supported", "unknown", "unrecognized")
                            ):
                                cur_max_tokens = None
                                allow_max_tokens = False
                                cap_updates["no_max_tokens"] = True
                                rebuilt = True
                            else:
                                new_limit = max(1024, cur_max_tokens // 2)
                                if new_limit < cur_max_tokens:
                                    cur_max_tokens = new_limit
                                    cached_cap = new_limit
                                    cap_updates["max_tokens_cap"] = new_limit
                                    rebuilt = True
                    elif protocol == "google_native":
                        if include_temp and "temperature" in low:
                            include_temp = False
                            cap_updates["no_temp"] = True
                            cap_updates["no_temperature"] = True
                            rebuilt = True
                        if include_rf and any(k in low for k in ("responsemimetype", "response_mime_type", "json_mode")):
                            include_rf = False
                            cap_updates["no_rf"] = True
                            cap_updates["no_response_format"] = True
                            rebuilt = True
                        if cur_max_tokens is not None and any(
                            k in low for k in ("maxoutputtokens", "max_output_tokens", "max_tokens")
                        ):
                            parsed_cap = _extract_max_tokens_cap(low)
                            if parsed_cap is not None and parsed_cap < cur_max_tokens:
                                cur_max_tokens = parsed_cap
                                cached_cap = parsed_cap
                                cap_updates["max_tokens_cap"] = parsed_cap
                            else:
                                cur_max_tokens = None
                                allow_max_tokens = False
                                cap_updates["no_max_tokens"] = True
                            rebuilt = True
                    elif protocol == "anthropic_native":
                        if include_temp and "temperature" in low:
                            include_temp = False
                            cap_updates["no_temp"] = True
                            cap_updates["no_temperature"] = True
                            rebuilt = True
                        if cur_max_tokens is not None and "max_tokens" in low:
                            parsed_cap = _extract_max_tokens_cap(low)
                            new_limit = parsed_cap if (parsed_cap is not None and parsed_cap < cur_max_tokens) else max(1024, cur_max_tokens // 2)
                            if new_limit < cur_max_tokens:
                                cur_max_tokens = new_limit
                                cached_cap = new_limit
                                cap_updates["max_tokens_cap"] = new_limit
                                rebuilt = True
                    if cap_updates:
                        update_endpoint_param_caps(self.provider, self.api_base, self.model, **cap_updates)
                    if rebuilt:
                        format_rebuilds += 1
                        req, protocol = self._build_http_request(
                            api_key,
                            task_kind,
                            cur_sys_prompt,
                            user_payload,
                            include_response_format=include_rf,
                            include_temperature=include_temp,
                            max_tokens=cur_max_tokens,
                            use_max_completion_tokens=use_max_completion_tokens,
                            include_stream=include_stream,
                            include_stream_options=include_stream_options,
                            include_reasoning=include_reasoning,
                        )
                        continue
                if _is_quota_exhausted(exc.code, full_detail):
                    # 额度/频率耗尽：原地指数退避只会把整条流水线拖死，
                    # 直接结束本模型的尝试，让上层立刻切换到下一档通道。
                    break
                if (exc.code in (403, 408, 429) or exc.code >= 500) and attempt + 1 < total_attempts:
                    time.sleep(compute_retry_delay(attempt, exc, base_sec=self.backoff_base_sec, max_sec=20.0))
                    attempt += 1
                    continue
                break
            except Exception as exc:
                last_err = str(exc)
                last_detail = last_err
                if attempt + 1 < total_attempts:
                    time.sleep(compute_retry_delay(attempt, exc, base_sec=self.backoff_base_sec, max_sec=20.0))
                    attempt += 1
                    continue
                break

        return AdapterResponse(
            ok=False,
            error_message=f"API 调用失败 ({self.provider}/{self.model})：{last_err}",
            provider=self.provider,
            model=self.model,
            calls_used=calls,
            runtime_sec=round(time.perf_counter() - started, 4),
            upstream_status=last_status,
            error_detail=last_detail,
        )

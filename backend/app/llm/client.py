from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from typing import Any, TypeVar, cast

from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.db import Database
from app.errors import WorkbenchError
from app.events import EventBus
from app.llm.pool import ModelPoolManager
from app.llm.transport import (
    LLMResponse,
    LLMTransport,
    StreamProgress,
    TransportError,
    TruncationError,
)
from app.models.llm import CapabilitySlot, ModelEntry

T = TypeVar("T", bound=BaseModel)

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _extract_balanced_json(text: str) -> str | None:
    """Find the outermost balanced JSON object or array outside string literals."""
    start = -1
    open_ch = ""
    close_ch = ""
    for i, ch in enumerate(text):
        if ch == "{":
            start, open_ch, close_ch = i, "{", "}"
            break
        if ch == "[":
            start, open_ch, close_ch = i, "[", "]"
            break
    if start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def extract_json_payload(raw_text: str) -> str:
    """Deterministically strip markdown fences / prose wrappers and extract outermost JSON."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("模型返回为空文本，未找到 JSON 数据")

    # Prefer direct parse if already clean JSON.
    if text[0] in "{[":
        balanced = _extract_balanced_json(text)
        if balanced is not None:
            return balanced

    # Check fenced markdown blocks first.
    for match in _FENCE_RE.finditer(text):
        inner = match.group(1).strip()
        if not inner:
            continue
        balanced = _extract_balanced_json(inner)
        if balanced is not None:
            return balanced

    # Fall back to scanning the full text for outermost balanced object/array.
    balanced = _extract_balanced_json(text)
    if balanced is not None:
        return balanced

    raise ValueError("未能在模型输出中定位合法的 JSON 对象或数组")


def _compact_schema_for_prompt(schema: type[BaseModel]) -> dict[str, Any]:
    """Compact Pydantic JSON Schema for prompt injection.

    Keeps field names, types, required lists and enums, but resolves ``$defs``
    references and strips purely verbose keys (``title``/``default``/
    ``additionalProperties``). This cuts repeated schema boilerplate on every
    structured call without relaxing server-side Pydantic validation.
    """
    raw = schema.model_json_schema()
    defs = raw.get("$defs") if isinstance(raw, dict) else {}
    if not isinstance(defs, dict):
        defs = {}

    def _resolve(node: Any, stack: frozenset[str]) -> Any:
        if isinstance(node, list):
            return [_resolve(item, stack) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = str(node.get("$ref") or "")
            name = ref.rsplit("/", 1)[-1]
            extra = {
                key: _resolve(value, stack)
                for key, value in node.items()
                if key != "$ref"
            }
            if name in stack or name not in defs:
                return {"type": "object", **extra}
            resolved = _resolve(defs[name], stack | {name})
            if isinstance(resolved, dict):
                return {**resolved, **extra}
            return resolved
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in {"title", "default", "additionalProperties", "$defs"}:
                continue
            out[key] = _resolve(value, stack)
        any_of = out.get("anyOf")
        if isinstance(any_of, list):
            non_null = [item for item in any_of if item != {"type": "null"}]
            has_null = any(item == {"type": "null"} for item in any_of)
            if has_null and len(non_null) == 1 and set(non_null[0].keys()) == {"type"}:
                base_type = non_null[0]["type"]
                if isinstance(base_type, str) and not isinstance(base_type, list):
                    out = {"type": [base_type, "null"]}
                elif isinstance(base_type, list):
                    out = {"type": [*base_type, "null"]}
                else:
                    out = {"anyOf": any_of}
            else:
                out["anyOf"] = non_null if has_null else any_of
        return out

    compact = _resolve(raw, frozenset())
    return compact if isinstance(compact, dict) else raw


class LLMClient:
    """One deadline and retry policy for text, structured output and model fallback."""

    def __init__(
        self,
        settings: Settings,
        pool: ModelPoolManager,
        db: Database,
        event_bus: EventBus,
        transport: LLMTransport | None = None,
    ) -> None:
        self._settings = settings
        self._pool = pool
        self._db = db
        self._event_bus = event_bus
        self._transport = transport or LLMTransport(settings)
        self._semaphore = asyncio.Semaphore(settings.llm_max_concurrency)

    def _effective_avoid_model_ids(
        self,
        slot: str,
        avoid_model_ids: set[str] | None,
    ) -> set[str]:
        avoid = {mid for mid in (avoid_model_ids or set()) if mid}
        if slot == "independent_qa":
            cfg = self._pool.get_config()
            emap = {e.model_id: e for e in cfg.entries}
            for prod_slot in ("system_code", "content_design"):
                prod = emap.get(getattr(cfg.slots, prod_slot, ""))
                if prod is not None:
                    avoid.add(prod.model_id)
        return avoid

    def list_fast_flash_models(
        self,
        slot: str = "creative_review",
        max_models: int = 6,
    ) -> list[ModelEntry]:
        return self._pool.list_fast_flash_models(slot=slot, max_models=max_models)

    async def invoke_structured_with_entry(
        self,
        entry: ModelEntry,
        slot: CapabilitySlot,
        schema: type[T],
        system_prompt: str,
        user_prompt: str,
        *,
        project_id: str | None = None,
        temperature: float = 0.7,
        reasoning_effort: str | None = "low",
    ) -> tuple[T, dict[str, Any]]:
        result, meta = await self._invoke(
            slot, system_prompt, user_prompt, schema=schema, preferred=entry,
            project_id=project_id, temperature=temperature, reasoning_effort=reasoning_effort,
        )
        return cast(T, result), meta

    async def invoke_structured(
        self,
        slot: CapabilitySlot,
        schema: type[T],
        system_prompt: str,
        user_prompt: str,
        *,
        project_id: str | None = None,
        avoid_families: set[str] | None = None,
        avoid_model_ids: set[str] | None = None,
        temperature: float = 0.4,
    ) -> tuple[T, dict[str, Any]]:
        result, meta = await self._invoke(
            slot, system_prompt, user_prompt, schema=schema, project_id=project_id,
            avoid_model_ids=avoid_model_ids, temperature=temperature,
            reasoning_effort="low" if slot in ("creative_review", "fast_utility") else None,
        )
        return cast(T, result), meta

    async def invoke_text(
        self,
        slot: CapabilitySlot,
        system_prompt: str,
        user_prompt: str,
        *,
        project_id: str | None = None,
        avoid_families: set[str] | None = None,
        avoid_model_ids: set[str] | None = None,
        temperature: float = 0.5,
    ) -> tuple[str, dict[str, Any]]:
        result, meta = await self._invoke(
            slot, system_prompt, user_prompt, project_id=project_id,
            avoid_model_ids=avoid_model_ids, temperature=temperature,
        )
        return cast(str, result), meta

    async def _call_with_transport_retries(
        self,
        entry: ModelEntry,
        system_prompt: str,
        user_prompt: str,
        *,
        deadline: float,
        json_mode: bool,
        temperature: float,
        reasoning_effort: str | None,
        on_progress: Callable[[StreamProgress], None],
    ) -> tuple[LLMResponse, int]:
        loop = asyncio.get_running_loop()
        for retry in range(3):
            try:
                try:
                    async with asyncio.timeout_at(deadline):
                        await self._semaphore.acquire()
                except TimeoutError as exc:
                    raise TransportError(
                        "排队等待模型并发槽位超时", kind="queue_timeout", retryable=False
                    ) from exc
                try:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TransportError("模型调用时间预算耗尽", kind="timeout", retryable=False)
                    response = await self._transport.complete(
                        entry, system_prompt, user_prompt,
                        json_mode=json_mode,
                        temperature=temperature,
                        reasoning_effort=reasoning_effort,
                        timeout_sec=remaining,
                        on_progress=on_progress,
                    )
                finally:
                    self._semaphore.release()
                return response, retry
            except TransportError as exc:
                transient = exc.kind in {
                    "empty_body", "connect_timeout", "network_error",
                    "http_408", "http_429", "http_500", "http_502", "http_503", "http_504", "http_529",
                }
                delay = max(exc.retry_after_sec or 0.0, 0.25 * 2 ** retry)
                if (
                    retry == 2 or not exc.retryable or not transient or exc.partial_response
                    or loop.time() + delay >= deadline
                ):
                    raise
                await asyncio.sleep(delay)
        raise AssertionError("All model transport attempts must return or raise")

    async def _invoke(
        self,
        slot: CapabilitySlot,
        system_prompt: str,
        user_prompt: str,
        *,
        schema: type[T] | None = None,
        preferred: ModelEntry | None = None,
        project_id: str | None = None,
        avoid_families: set[str] | None = None,
        avoid_model_ids: set[str] | None = None,
        temperature: float,
        reasoning_effort: str | None = None,
    ) -> tuple[T | str, dict[str, Any]]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.llm_request_timeout_sec
        primary = self._pool.resolve_slot_model(slot)
        pool_config = self._pool.get_config()
        configured_id = preferred.model_id if preferred else getattr(pool_config.slots, slot)
        entries_by_id = {entry.model_id: entry for entry in pool_config.entries}
        configured_entry = preferred or entries_by_id.get(configured_id)
        ordered: dict[str, ModelEntry] = {}
        for entry in (preferred, primary):
            if entry and entry.enabled and entry.key_present and not self._pool.is_cooled_down(entry):
                ordered.setdefault(entry.model_id, entry)
        ordered.update(
            (entry.model_id, entry)
            for entry in self._pool.list_fallback_candidates(
                slot,
                exclude_ids=set(ordered),
                avoid_model_ids=self._effective_avoid_model_ids(slot, avoid_model_ids),
            )
            if entry.key_present
        )
        last_resort_entry: ModelEntry | None = None
        enabled_entry_count = sum(
            1 for entry in pool_config.entries if getattr(entry, "enabled", False)
        )
        if (
            not ordered
            and configured_entry is not None
            and configured_entry.enabled
            and configured_entry.key_present
            and (
                str(getattr(pool_config, "strategy", "")) == "single_model"
                or enabled_entry_count <= 1
            )
        ):
            # Single-model setups must not lock the user out after a short
            # cooldown: when every candidate is cooling down, retry the
            # configured primary as an explicit last resort.
            last_resort_entry = configured_entry
            ordered[last_resort_entry.model_id] = last_resort_entry

        if schema is not None:
            system_prompt = (
                f"{system_prompt.strip()}\n\n"
                "必须严格返回合法 JSON（不要 Markdown 围栏、不要多余解释），满足以下 JSON Schema：\n"
                f"{json.dumps(_compact_schema_for_prompt(schema), ensure_ascii=False, separators=(',', ':'))}"
            )

        attempted: list[str] = []
        last_error: ValueError | TransportError | None = None
        last_code = "MODEL_UNAVAILABLE"
        repair_round = 0

        initial_entry_ids = {
            entry.model_id
            for entry in (preferred, primary)
            if entry is not None
        }
        for entry in ordered.values():
            now = loop.time()
            if now >= deadline:
                break
            is_last_resort = (
                last_resort_entry is not None
                and entry.model_id == last_resort_entry.model_id
            )
            if self._pool.is_cooled_down(entry) and not is_last_resort:
                continue
            is_fallback = entry.model_id not in initial_entry_ids
            probe_latency_ms: float | None = None
            if is_fallback and not is_last_resort:
                try:
                    probe_ok, probe_latency_ms, probe_message = (
                        await self._transport.probe_entry(entry)
                    )
                except Exception as exc:  # pragma: no cover - defensive probe guard
                    probe_ok, probe_message = False, str(exc)
                if not probe_ok:
                    self._pool.set_cooldown(
                        entry.model_id,
                        60.0,
                        f"备用模型探活失败：{probe_message}",
                    )
                    last_error = TransportError(
                        f"备用模型 {entry.display_name} 探活失败：{probe_message}",
                        kind="probe_failed",
                        retryable=False,
                    )
                    continue
            model_deadline = min(deadline, now + self._transport.model_timeout(entry))
            from_id = attempted[-1] if attempted else configured_id
            if project_id and from_id and from_id != entry.model_id:
                self._event_bus.emit_event(
                    project_id=project_id, layer="system", kind="model_fallback", actor="model_pool",
                    title="本次请求使用备用模型",
                    message=(
                        f"槽位 {slot} 的本次请求改用备用模型 {entry.display_name}"
                        + (f"（探活 {probe_latency_ms:.0f}ms）" if probe_latency_ms is not None else "")
                        + f"；槽位绑定仍为 {configured_id}，未改写模型配置。"
                    ),
                    payload={
                        "slot": slot, "from_model_id": from_id, "to_model_id": entry.model_id,
                        "configured_model_id": configured_id,
                        "to_display_name": entry.display_name, "to_family": entry.family,
                        "to_transport": entry.transport,
                        "scope": "request_only", "binding_changed": False,
                        "reason": "auto_fallback_request_only",
                        "last_error": str(last_error)[:300] if last_error else "首选模型暂不可用",
                        "probe_latency_ms": probe_latency_ms,
                    },
                )
            attempted.append(entry.model_id)
            last_progress_at = -float("inf")

            def report(progress: StreamProgress) -> None:
                nonlocal last_progress_at
                current_time = loop.time()
                if project_id and current_time - last_progress_at >= 5.0:
                    last_progress_at = current_time
                    self._event_bus.emit_stream_delta(
                        project_id, layer="system", track=f"model:{slot}",
                        label="正在接收模型流式输出", progress=0.0,
                        detail=f"{entry.display_name} · 已接收 {progress.chunks} 个输出事件",
                        active_actor=entry.display_name,
                    )

            prompt = user_prompt
            model_retries = 0
            for repair_round in range(3 if schema else 1):
                try:
                    response, retries = await self._call_with_transport_retries(
                        entry, system_prompt, prompt, deadline=model_deadline,
                        json_mode=schema is not None and entry.supports_json_mode,
                        temperature=temperature, reasoning_effort=reasoning_effort,
                        on_progress=report,
                    )
                    model_retries += retries
                except TransportError as exc:
                    last_error = exc
                    last_code = "MODEL_TRUNCATED" if isinstance(exc, TruncationError) else "MODEL_UNAVAILABLE"
                    if exc.kind != "queue_timeout":
                        self._pool.set_cooldown(entry.model_id, exc.cooldown_sec, exc.message)
                    break

                try:
                    result = schema.model_validate_json(extract_json_payload(response.text)) if schema else response.text
                except (ValueError, ValidationError) as exc:
                    last_error = exc
                    last_code = "MODEL_FORMAT_INVALID"
                    if repair_round == 2:
                        self._pool.set_cooldown(entry.model_id, 60.0, "结构化输出纠偏耗尽")
                        break
                    prompt = (
                        f"{user_prompt}\n\n"
                        f"【第 {repair_round + 1} 轮格式纠偏】请只输出修正后的合法 JSON。\n"
                        f"上一次输出摘录：\n{response.text[:1500]}\n\n"
                        f"精确校验错误：\n{str(exc)[:1000]}"
                    )
                    continue

                elapsed = round(loop.time() - now, 3)
                switch_count = max(0, len(attempted) - 1) + int(bool(configured_id and attempted[0] != configured_id))
                model_first_pass = repair_round == 0 and model_retries == 0
                self._db.record_model_stat(
                    model_id=entry.model_id, slot=slot, latency_sec=elapsed,
                    first_pass=model_first_pass, last_error="",
                )
                metrics = {
                    "streamed": bool(response.raw_meta.get("streamed")),
                    "chunks": response.raw_meta.get("chunks", 0),
                    "first_output_sec": response.raw_meta.get("first_output_sec"),
                    "first_content_sec": response.raw_meta.get("first_content_sec"),
                    "usage": response.raw_meta.get("usage"),
                }
                if project_id:
                    self._event_bus.emit_event(
                        project_id=project_id, layer="system", kind="model_call_completed", actor="模型调度层",
                        title=f"模型调用完成 · {slot}",
                        message=f"{entry.display_name} · {elapsed:.1f}s",
                        payload={"slot": slot, "model_id": entry.model_id, "latency_sec": elapsed, **metrics},
                    )
                return result, {
                    "model_id": entry.model_id, "model": entry.model_name,
                    "display_name": entry.display_name, "provider": entry.provider, "family": entry.family,
                    "transport": entry.transport, "slot": slot, "latency_sec": elapsed,
                    "first_pass": model_first_pass and switch_count == 0, "repair_rounds": repair_round,
                    "transport_retries": model_retries, "switch_count": switch_count,
                    "switched_from": configured_id if switch_count else "",
                    "fallback_used": switch_count > 0,
                    "request_model_id": entry.model_id,
                    "configured_slot_model_id": configured_id,
                    "binding_changed": False,
                    **metrics,
                }

            self._db.record_model_stat(
                model_id=entry.model_id, slot=slot, latency_sec=loop.time() - now,
                first_pass=False, last_error=str(last_error)[:300],
            )

        reason = str(last_error)[:300] if last_error else "没有已启用且可用的模型"
        budget_exhausted = loop.time() >= deadline
        raise WorkbenchError(
            last_code,
            meaning=f"槽位 {slot} {'已到请求总时限' if budget_exhausted else '可用模型调用耗尽'}：{reason}",
            details={"slot": slot, "tried_models": attempted, "repair_rounds": repair_round},
        ) from last_error

    async def probe_and_switch_slot(
        self,
        slot: str,
        *,
        project_id: str | None = None,
        avoid_families: set[str] | None = None,
        avoid_model_ids: set[str] | None = None,
    ) -> tuple[bool, str, str]:
        """Probe candidates and hot-switch slot for the global modal retry button.

        Returns (ok, model_id, message).
        """
        effective_avoid_ids = self._effective_avoid_model_ids(slot, avoid_model_ids)
        cfg = self._pool.get_config()
        from_id = getattr(cfg.slots, slot, "")
        primary = self._pool.resolve_slot_model(slot)

        tried_ids: set[str] = set()
        ordered: list[ModelEntry] = []
        if primary is not None:
            ordered.append(primary)
            tried_ids.add(primary.model_id)
        ordered.extend(
            self._pool.list_fallback_candidates(
                slot,
                exclude_ids=tried_ids,
                avoid_model_ids=effective_avoid_ids,
            )
        )

        if not ordered:
            return False, "", f"槽位 {slot} 内没有已启用且未冷却的候选模型。"

        last_err = ""
        for cand in ordered:
            ok, latency_ms, message = await self._transport.probe_entry(cand)
            if ok:
                self._pool.hot_switch_slot(slot, cand.model_id)
                if project_id and cand.model_id != from_id:
                    self._event_bus.emit_event(
                        project_id=project_id,
                        layer="system",
                        kind="model_switch",
                        actor="model_pool",
                        title="一键探活已切换模型",
                        message=f"槽位 {slot} 已切换至 {cand.display_name}（探活延迟 {latency_ms:.0f}ms）",
                        payload={
                            "slot": slot,
                            "from_model_id": from_id,
                            "to_model_id": cand.model_id,
                            "to_display_name": cand.display_name,
                            "to_family": cand.family,
                            "to_transport": cand.transport,
                            "probe_latency_ms": latency_ms,
                            "reason": "manual_probe_and_switch",
                        },
                    )
                return True, cand.model_id, f"探活成功，槽位已就绪：{cand.display_name}（{latency_ms:.0f}ms）"
            last_err = message
            self._pool.set_cooldown(cand.model_id, 60.0, f"手动探活失败：{message}")

        return False, "", f"模型池内 {len(ordered)} 个候选模型均未通过探活（最近错误：{last_err}）"

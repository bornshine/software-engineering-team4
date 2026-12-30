from __future__ import annotations

import asyncio
import json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.db import Database
from app.errors import WorkbenchError
from app.events import EventBus
from app.llm.pool import ModelPoolManager
from app.llm.transport import (
    EmptyBodyRetryableError,
    LLMResponse,
    LLMTransport,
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


class LLMClient:
    """Structured LLM client with concurrency semaphore, empty-200 transport retry,
    bounded JSON format repair, and probe-before-hot-switch resilience.
    """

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

    def _effective_avoid_families(
        self,
        slot: str,
        avoid_families: set[str] | None,
    ) -> set[str]:
        avoid = {f for f in (avoid_families or set()) if f}
        if slot == "independent_qa":
            cfg = self._pool.get_config()
            emap = {e.model_id: e for e in cfg.entries}
            for prod_slot in ("system_code", "content_design"):
                prod = emap.get(getattr(cfg.slots, prod_slot, ""))
                if prod is not None:
                    avoid.add(prod.family)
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
        """Invoke a specific fast/flash pool model directly (for parallel multi-model Roll dealing
        and roundtable review), recording stats and falling back cleanly to slot-level
        invoke_structured on failure.
        """
        schema_hint = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        full_system = (
            f"{system_prompt.strip()}\n\n"
            "必须严格返回合法 JSON（不要 Markdown 围栏、不要多余解释），满足以下 JSON Schema：\n"
            f"{schema_hint}"
        )
        try:
            resp, _retries = await self._call_with_transport_retries(
                entry,
                full_system,
                user_prompt,
                json_mode=entry.supports_json_mode,
                temperature=temperature,
                reasoning_effort=reasoning_effort,
                max_transport_retries=1,
            )
            payload_str = extract_json_payload(resp.text)
            parsed = schema.model_validate_json(payload_str)
            self._db.record_model_stat(
                model_id=entry.model_id,
                slot=slot,
                latency_sec=resp.latency_sec,
                first_pass=True,
                last_error="",
            )
            return parsed, {
                "model_id": entry.model_id,
                "model": entry.model_name or entry.display_name,
                "family": entry.family,
                "latency_sec": resp.latency_sec,
                "repair_rounds": 0,
                "switched_from": "",
            }
        except Exception:
            return await self.invoke_structured(
                slot,
                schema,
                system_prompt,
                user_prompt,
                project_id=project_id,
                temperature=temperature,
            )

    async def _call_with_transport_retries(
        self,
        entry: ModelEntry,
        system_prompt: str,
        user_prompt: str,
        *,
        json_mode: bool,
        temperature: float,
        reasoning_effort: str | None = None,
        max_transport_retries: int = 2,
    ) -> tuple[LLMResponse, int]:
        """Run transport call retrying empty-200 / transient network errors WITHOUT
        consuming JSON format repair rounds.
        """
        retries = 0
        while True:
            try:
                async with self._semaphore:
                    resp = await self._transport.complete(
                        entry,
                        system_prompt,
                        user_prompt,
                        json_mode=json_mode,
                        temperature=temperature,
                        reasoning_effort=reasoning_effort,
                    )
                return resp, retries
            except TruncationError:
                raise
            except EmptyBodyRetryableError:
                if retries >= max_transport_retries:
                    raise
                retries += 1
                await asyncio.sleep(0.01)
            except TransportError as exc:
                if exc.retryable and exc.kind in {"network_error", "http_502", "http_503", "http_504"} and retries < max_transport_retries:
                    retries += 1
                    await asyncio.sleep(0.01)
                    continue
                raise

    async def _select_and_switch_backup(
        self,
        slot: str,
        *,
        from_model_id: str,
        tried_ids: set[str],
        avoid_families: set[str],
        reason: str,
        project_id: str | None,
    ) -> ModelEntry | None:
        candidates = self._pool.list_fallback_candidates(
            slot,
            exclude_ids=tried_ids,
            avoid_families=avoid_families,
        )
        for cand in candidates:
            tried_ids.add(cand.model_id)
            ok, latency_ms, message = await self._transport.probe_entry(cand)
            if not ok:
                self._pool.set_cooldown(cand.model_id, 60.0, f"探活失败：{message}")
                continue
            self._pool.hot_switch_slot(slot, cand.model_id)
            if project_id:
                self._event_bus.emit_event(
                    project_id=project_id,
                    layer="system",
                    kind="model_switch",
                    actor="model_pool",
                    title="模型已自动探活切换",
                    message=(
                        f"槽位 {slot} 从 {from_model_id or '未就绪模型'} "
                        f"探活切换至 {cand.display_name}（{cand.transport.upper()} / {cand.family}）。"
                        f"原因：{reason}"
                    ),
                    payload={
                        "slot": slot,
                        "from_model_id": from_model_id,
                        "to_model_id": cand.model_id,
                        "to_display_name": cand.display_name,
                        "to_family": cand.family,
                        "to_transport": cand.transport,
                        "reason": reason,
                        "probe_latency_ms": latency_ms,
                    },
                )
            return cand
        return None

    async def _resolve_initial_entry(
        self,
        slot: str,
        *,
        tried_ids: set[str],
        avoid_families: set[str],
        project_id: str | None,
    ) -> ModelEntry:
        primary = self._pool.resolve_slot_model(slot)
        if primary is not None and primary.key_present:
            tried_ids.add(primary.model_id)
            return primary

        from_id = primary.model_id if primary is not None else getattr(self._pool.get_config().slots, slot, "")
        if primary is not None:
            tried_ids.add(primary.model_id)
            reason = f"主模型 {primary.display_name} 缺少可用密钥或环境未就绪"
        else:
            reason = f"槽位 {slot} 主模型未启用、不存在或正处于冷却中"

        switched = await self._select_and_switch_backup(
            slot,
            from_model_id=from_id,
            tried_ids=tried_ids,
            avoid_families=avoid_families,
            reason=reason,
            project_id=project_id,
        )
        if switched is not None:
            return switched

        raise WorkbenchError(
            "MODEL_UNAVAILABLE",
            meaning=f"槽位 {slot} 当前无可用模型（{reason}），且池内备用模型探活全部失败。",
            details={"slot": slot, "tried_models": sorted(tried_ids)},
        )

    async def invoke_structured(
        self,
        slot: CapabilitySlot,
        schema: type[T],
        system_prompt: str,
        user_prompt: str,
        *,
        project_id: str | None = None,
        avoid_families: set[str] | None = None,
        temperature: float = 0.4,
    ) -> tuple[T, dict[str, Any]]:
        effective_avoid = self._effective_avoid_families(slot, avoid_families)
        tried_ids: set[str] = set()
        current = await self._resolve_initial_entry(
            slot,
            tried_ids=tried_ids,
            avoid_families=effective_avoid,
            project_id=project_id,
        )

        schema_hint = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        initial_system = (
            f"{system_prompt.strip()}\n\n"
            "必须严格返回合法 JSON（不要 Markdown 围栏、不要多余解释），满足以下 JSON Schema：\n"
            f"{schema_hint}"
        )

        last_error_code = "MODEL_UNAVAILABLE"
        last_error_msg = ""
        switched_from = ""
        switch_count = 0
        total_transport_retries = 0
        total_latency = 0.0
        max_format_repairs = 2

        while True:
            repair_rounds = 0
            prompt_for_round = user_prompt
            switched = False

            while True:
                try:
                    slot_reasoning = (
                        "low" if slot in ("creative_review", "fast_utility") else None
                    )
                    resp, t_retries = await self._call_with_transport_retries(
                        current,
                        initial_system,
                        prompt_for_round,
                        json_mode=True,
                        temperature=temperature,
                        reasoning_effort=slot_reasoning,
                    )
                    total_transport_retries += t_retries
                    total_latency += resp.latency_sec
                except TruncationError as exc:
                    last_error_code = "MODEL_TRUNCATED"
                    last_error_msg = exc.message
                    self._pool.set_cooldown(current.model_id, exc.cooldown_sec, exc.message)
                    self._db.record_model_stat(
                        model_id=current.model_id,
                        slot=slot,
                        latency_sec=0.1,
                        first_pass=False,
                        last_error=exc.message,
                    )
                    backup = await self._select_and_switch_backup(
                        slot,
                        from_model_id=current.model_id,
                        tried_ids=tried_ids,
                        avoid_families=effective_avoid,
                        reason=exc.message,
                        project_id=project_id,
                    )
                    if backup is not None:
                        if not switched_from:
                            switched_from = current.model_id
                        current = backup
                        switch_count += 1
                        switched = True
                        break
                    raise WorkbenchError(
                        "MODEL_TRUNCATED",
                        meaning=f"槽位 {slot} 输出被截断或思考超限，且备用模型耗尽：{exc.message}",
                        details={"slot": slot, "tried_models": sorted(tried_ids)},
                    ) from exc
                except TransportError as exc:
                    last_error_code = "MODEL_UNAVAILABLE"
                    last_error_msg = exc.message
                    self._pool.set_cooldown(current.model_id, exc.cooldown_sec, exc.message)
                    self._db.record_model_stat(
                        model_id=current.model_id,
                        slot=slot,
                        latency_sec=0.1,
                        first_pass=False,
                        last_error=exc.message,
                    )
                    backup = await self._select_and_switch_backup(
                        slot,
                        from_model_id=current.model_id,
                        tried_ids=tried_ids,
                        avoid_families=effective_avoid,
                        reason=exc.message,
                        project_id=project_id,
                    )
                    if backup is not None:
                        if not switched_from:
                            switched_from = current.model_id
                        current = backup
                        switch_count += 1
                        switched = True
                        break
                    raise WorkbenchError(
                        "MODEL_UNAVAILABLE",
                        meaning=f"槽位 {slot} 调用失败且池内备用模型全部不可用：{exc.message}",
                        details={"slot": slot, "tried_models": sorted(tried_ids)},
                    ) from exc

                try:
                    extracted = extract_json_payload(resp.text)
                    parsed_obj = json.loads(extracted)
                    validated = schema.model_validate(parsed_obj)
                    first_pass = repair_rounds == 0 and switch_count == 0
                    self._db.record_model_stat(
                        model_id=current.model_id,
                        slot=slot,
                        latency_sec=total_latency,
                        first_pass=first_pass,
                        last_error="",
                    )
                    meta = {
                        "model_id": current.model_id,
                        "display_name": current.display_name,
                        "provider": current.provider,
                        "family": current.family,
                        "transport": current.transport,
                        "slot": slot,
                        "latency_sec": round(total_latency, 3),
                        "first_pass": first_pass,
                        "repair_rounds": repair_rounds,
                        "transport_retries": total_transport_retries,
                        "switched_from": switched_from,
                        "switch_count": switch_count,
                    }
                    return validated, meta
                except (ValueError, json.JSONDecodeError, ValidationError) as parse_exc:
                    last_error_code = "MODEL_FORMAT_INVALID"
                    last_error_msg = str(parse_exc)
                    if repair_rounds >= max_format_repairs:
                        self._pool.set_cooldown(
                            current.model_id,
                            60.0,
                            f"结构化输出纠偏耗尽：{last_error_msg[:200]}",
                        )
                        self._db.record_model_stat(
                            model_id=current.model_id,
                            slot=slot,
                            latency_sec=total_latency,
                            first_pass=False,
                            last_error=last_error_msg[:300],
                        )
                        backup = await self._select_and_switch_backup(
                            slot,
                            from_model_id=current.model_id,
                            tried_ids=tried_ids,
                            avoid_families=effective_avoid,
                            reason=f"结构化输出连续 {max_format_repairs} 轮纠偏仍失败",
                            project_id=project_id,
                        )
                        if backup is not None:
                            if not switched_from:
                                switched_from = current.model_id
                            current = backup
                            switch_count += 1
                            switched = True
                            break
                        raise WorkbenchError(
                            "MODEL_FORMAT_INVALID",
                            meaning=(
                                f"槽位 {slot} 结构化输出经 {max_format_repairs} 轮自动纠偏及切模后仍未通过校验："
                                f"{last_error_msg[:300]}"
                            ),
                            details={
                                "slot": slot,
                                "repair_rounds": repair_rounds,
                                "tried_models": sorted(tried_ids),
                            },
                        ) from parse_exc

                    repair_rounds += 1
                    prompt_for_round = (
                        f"{user_prompt}\n\n"
                        f"【第 {repair_rounds} 轮格式纠偏】你上一次的输出未通过严格校验，请只输出修正后的合法 JSON。\n"
                        f"上一次原始输出摘录：\n{resp.text[:1500]}\n\n"
                        f"精确校验错误：\n{last_error_msg[:1000]}"
                    )

            if not switched:
                break

        raise WorkbenchError(
            last_error_code,
            meaning=f"槽位 {slot} 调用失败：{last_error_msg}",
            details={"slot": slot, "tried_models": sorted(tried_ids)},
        )

    async def invoke_text(
        self,
        slot: CapabilitySlot,
        system_prompt: str,
        user_prompt: str,
        *,
        project_id: str | None = None,
        avoid_families: set[str] | None = None,
        temperature: float = 0.5,
    ) -> tuple[str, dict[str, Any]]:
        effective_avoid = self._effective_avoid_families(slot, avoid_families)
        tried_ids: set[str] = set()
        current = await self._resolve_initial_entry(
            slot,
            tried_ids=tried_ids,
            avoid_families=effective_avoid,
            project_id=project_id,
        )

        switched_from = ""
        switch_count = 0
        total_transport_retries = 0
        total_latency = 0.0

        while True:
            try:
                resp, t_retries = await self._call_with_transport_retries(
                    current,
                    system_prompt,
                    user_prompt,
                    json_mode=False,
                    temperature=temperature,
                )
                total_transport_retries += t_retries
                total_latency += resp.latency_sec
                first_pass = switch_count == 0
                self._db.record_model_stat(
                    model_id=current.model_id,
                    slot=slot,
                    latency_sec=total_latency,
                    first_pass=first_pass,
                    last_error="",
                )
                meta = {
                    "model_id": current.model_id,
                    "display_name": current.display_name,
                    "provider": current.provider,
                    "family": current.family,
                    "transport": current.transport,
                    "slot": slot,
                    "latency_sec": round(total_latency, 3),
                    "first_pass": first_pass,
                    "transport_retries": total_transport_retries,
                    "switched_from": switched_from,
                    "switch_count": switch_count,
                }
                return resp.text, meta
            except TruncationError as exc:
                self._pool.set_cooldown(current.model_id, exc.cooldown_sec, exc.message)
                self._db.record_model_stat(
                    model_id=current.model_id,
                    slot=slot,
                    latency_sec=0.1,
                    first_pass=False,
                    last_error=exc.message,
                )
                backup = await self._select_and_switch_backup(
                    slot,
                    from_model_id=current.model_id,
                    tried_ids=tried_ids,
                    avoid_families=effective_avoid,
                    reason=exc.message,
                    project_id=project_id,
                )
                if backup is not None:
                    if not switched_from:
                        switched_from = current.model_id
                    current = backup
                    switch_count += 1
                    continue
                raise WorkbenchError(
                    "MODEL_TRUNCATED",
                    meaning=f"槽位 {slot} 文本输出被截断且无可用备用模型：{exc.message}",
                    details={"slot": slot, "tried_models": sorted(tried_ids)},
                ) from exc
            except TransportError as exc:
                self._pool.set_cooldown(current.model_id, exc.cooldown_sec, exc.message)
                self._db.record_model_stat(
                    model_id=current.model_id,
                    slot=slot,
                    latency_sec=0.1,
                    first_pass=False,
                    last_error=exc.message,
                )
                backup = await self._select_and_switch_backup(
                    slot,
                    from_model_id=current.model_id,
                    tried_ids=tried_ids,
                    avoid_families=effective_avoid,
                    reason=exc.message,
                    project_id=project_id,
                )
                if backup is not None:
                    if not switched_from:
                        switched_from = current.model_id
                    current = backup
                    switch_count += 1
                    continue
                raise WorkbenchError(
                    "MODEL_UNAVAILABLE",
                    meaning=f"槽位 {slot} 文本调用失败且无可用备用模型：{exc.message}",
                    details={"slot": slot, "tried_models": sorted(tried_ids)},
                ) from exc

    async def probe_and_switch_slot(
        self,
        slot: str,
        *,
        project_id: str | None = None,
        avoid_families: set[str] | None = None,
    ) -> tuple[bool, str, str]:
        """Probe candidates and hot-switch slot for the global modal retry button.

        Returns (ok, model_id, message).
        """
        effective_avoid = self._effective_avoid_families(slot, avoid_families)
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
                avoid_families=effective_avoid,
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

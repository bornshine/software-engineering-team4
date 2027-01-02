"""Generic per-discipline producer-model escalation after repeated rework.

Speed/quality tradeoff: a cheap producer model handles the first attempts;
once the same item has bounced back for rework ``rework_threshold`` times,
production for that item automatically switches to a stronger model.  The
mechanism is discipline-generic and roster-configurable -- ``system``
(program / SYS-class work) and ``art`` are enabled by default, escalating
to ``qwen4-max`` after 2 reworks (art: SVG state-semantics rework was the
M05 convergence bottleneck; qwen4-max is cross-family with the default art
reviewer deepseek-v4.1-flash-1214, and the reviewer-conflict guard still
applies to whatever reviewer is configured); narrative/audio stay off
unless configured.

Hard independence rule: the escalated producer must never collide with the
same discipline's reviewer on ``provider + model`` (the escalated spec
inherits the producer's adapter/provider/endpoint/key reference and only
swaps the model name).  On conflict the escalation is refused -- production
continues on the original model -- and the refusal is recorded with its
reason instead of silently breaking reviewer independence.
"""

from __future__ import annotations

import logging
import re
from typing import Collection, Literal, Mapping, Optional
from urllib.parse import urlparse

from pydantic import Field, model_validator

from se_contracts.model_pool import normalize_model_bare_name

from .config import Policy

logger = logging.getLogger("execution_plane.escalation")

#: Disciplines that own a producer/reviewer pair in the roster.  ``tech``
#: items are produced by the ``system`` producer and reviewed by the
#: ``system`` reviewer, so they follow the ``system`` policy.
ESCALATION_DISCIPLINES = ("system", "narrative", "art", "audio")
EscalationDiscipline = Literal["system", "narrative", "art", "audio"]

#: Default escalation target for program (system/SYS) work.  Cross-family
#: with the recommended system reviewer (glm-5.4); the conflict guard below
#: still applies to whatever reviewer is actually configured.
DEFAULT_SYSTEM_ESCALATION_MODEL = "qwen4-max"
DEFAULT_ART_ESCALATION_MODEL = "qwen4-max"
DEFAULT_REWORK_THRESHOLD = 2


class EscalationPolicy(Policy):
    """One discipline's escalation switch (roster-configurable)."""

    enabled: bool = False
    #: Rework count at which production escalates (>= 1).
    rework_threshold: int = Field(default=DEFAULT_REWORK_THRESHOLD, ge=1, le=100)
    #: Stronger model name; adapter/provider/endpoint/key are inherited
    #: from the producer spec, only the model name changes.
    model: str = Field(default="", max_length=128, pattern=r"^[a-zA-Z0-9._/:-]*$")

    @model_validator(mode="after")
    def _enabled_requires_model(self):
        if self.enabled and not self.model.strip():
            raise ValueError("启用升级档必须填写升级模型名（escalation.model）")
        return self


def default_escalation_policies() -> dict:
    """Default policies: program and art work escalate, the rest is off."""
    policies = {kind: EscalationPolicy() for kind in ESCALATION_DISCIPLINES}
    policies["system"] = EscalationPolicy(
        enabled=True,
        rework_threshold=DEFAULT_REWORK_THRESHOLD,
        model=DEFAULT_SYSTEM_ESCALATION_MODEL,
    )
    policies["art"] = EscalationPolicy(
        enabled=True,
        rework_threshold=DEFAULT_REWORK_THRESHOLD,
        model=DEFAULT_ART_ESCALATION_MODEL,
    )
    return policies


def merge_escalation_policies(configured: Optional[Mapping]) -> dict:
    """Fill any discipline missing from a (partial) roster config with defaults."""
    merged = default_escalation_policies()
    for kind, policy in dict(configured or {}).items():
        if kind in merged and policy is not None:
            merged[kind] = policy
    return merged


def effective_discipline(discipline: str) -> str:
    """Map an item discipline onto the roster discipline that produces it."""
    kind = str(discipline or "").strip()
    return "system" if kind == "tech" else kind


def _count(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def rework_breakdown(item: Mapping) -> dict:
    """How many times this item has already bounced back for rework.

    Two independent ledgers exist and neither covers every bounce path:

    - counters: ``machine_gap_count`` (screening/L1/AI-review FAIL) plus
      ``god_reject_count`` (human reject, package/total-merger item rework);
    - prior artifact ``versions``: every earlier version is an attempt that
      did not stick (also covers count-less bounces such as orchestrator
      REWORK_TASK and release reopen, and version history carried over).

    The rework count is the max of the two so no bounce path is invisible
    and none is double-counted (a screening FAIL bumps both ledgers once).
    AI-call failures produce no version and bump no counter: they are
    retries, not rework, and do not escalate.
    """
    item = item if isinstance(item, Mapping) else {}
    machine = _count(item.get("machine_gap_count"))
    god = _count(item.get("god_reject_count"))
    versions = item.get("versions")
    prior_versions = len(versions) if isinstance(versions, list) else 0
    return {
        "machine_gap_count": machine,
        "god_reject_count": god,
        "prior_versions": prior_versions,
        "rework_count": max(machine + god, prior_versions),
    }


def _model_family(model: str) -> str:
    """Infer broad vendor/model family from a normalized model identifier."""
    bare = normalize_model_bare_name(model)
    if not bare:
        return ""
    if "deepseek" in bare:
        return "deepseek"
    if "qwen" in bare:
        return "qwen"
    if "glm" in bare:
        return "glm"
    if "kimi" in bare or "moonshot" in bare:
        return "kimi"
    if "claude" in bare:
        return "anthropic"
    if "gemini" in bare:
        return "google"
    if "minimax" in bare:
        return "minimax"
    if "doubao" in bare:
        return "doubao"
    if "mimo" in bare:
        return "mimo"
    if "gpt" in bare or "chatgpt" in bare or re.search(r"(?:^|[-_/:])(?:o1|o3|o4)(?:$|[-_./\d])", bare):
        return "openai"
    return ""


def _is_aggregator_gateway(provider: str, api_base: str) -> bool:
    """Return True for multi-vendor aggregator gateways (Magpie / OpenRouter / OneAPI / NewAPI / LiteLLM)."""
    prov = str(provider or "").strip().lower()
    if prov == "magpie":
        return True
    raw_base = str(api_base or "").strip()
    if not raw_base:
        return False
    parsed = urlparse(raw_base)
    host = (parsed.hostname or "").strip().lower()
    port = parsed.port
    combined = f"{host}{parsed.path or ''}".lower()
    if host in {"localhost", "127.0.0.1", "::1"} and port == 3425:
        return True
    return any(tok in combined for tok in ("openrouter.ai", "one-api", "new-api", "litellm"))


def _infer_vendor_from_api_base(api_base: str) -> str:
    """Infer single-vendor API identity from well-known official endpoints."""
    raw_base = str(api_base or "").strip()
    if not raw_base:
        return ""
    parsed = urlparse(raw_base)
    host = (parsed.hostname or "").strip().lower()
    port = parsed.port
    if host == "api.deepseek.com" or host.endswith(".deepseek.com"):
        return "deepseek"
    if host == "api.openai.com" or host.endswith(".openai.com"):
        return "openai"
    if host == "api.anthropic.com" or host.endswith(".anthropic.com"):
        return "anthropic"
    if host == "generativelanguage.googleapis.com":
        return "google"
    if host in {"localhost", "127.0.0.1", "::1"} and port == 11434:
        return "ollama"
    if host in {"localhost", "127.0.0.1", "::1"} and port == 1234:
        return "lmstudio"
    return ""


def _normalize_known_models(known_models: Optional[Collection[str]]) -> set[str]:
    """Normalize an optional collection of advertised model IDs to bare names."""
    if not known_models:
        return set()
    return {
        bare
        for item in known_models
        for bare in (normalize_model_bare_name(item),)
        if bare
    }


def is_api_model_compatible(
    provider: str,
    api_base: str,
    model: str,
    *,
    current_model: str = "",
    known_models: Optional[Collection[str]] = None,
) -> bool:
    """Return True if escalating to ``model`` is safe on ``(provider, api_base)``.

    Multi-vendor aggregators (Magpie / OpenRouter / OneAPI / NewAPI / LiteLLM /
    local port 3425) allow cross-family model names (unless a non-empty
    ``known_models`` collection is supplied and does not contain the target
    bare model name).  Single-vendor APIs only
    accept their own model family; local inference servers (Ollama / LM Studio)
    never accept hardcoded cloud escalation targets; unknown ``compatible``
    non-aggregator endpoints refuse blind cross-family jumps (and refuse the
    hardcoded default ``qwen4-max`` unless the current model is also Qwen).
    """
    bare = normalize_model_bare_name(model)
    if not bare:
        return False
    prov = str(provider or "").strip().lower()
    if prov == "gemini":
        prov = "google"
    elif prov == "claude":
        prov = "anthropic"
    if _is_aggregator_gateway(prov, api_base):
        normalized_known = _normalize_known_models(known_models)
        if normalized_known and bare not in normalized_known:
            return False
        return True
    effective_prov = prov
    if prov == "compatible":
        inferred = _infer_vendor_from_api_base(api_base)
        if inferred:
            effective_prov = inferred
    if effective_prov == "deepseek":
        return "deepseek" in bare
    if effective_prov == "openai":
        return (
            "gpt" in bare
            or "chatgpt" in bare
            or bool(re.search(r"(?:^|[-_/:])(?:o1|o3|o4)(?:$|[-_./\d])", bare))
        )
    if effective_prov == "anthropic":
        return "claude" in bare
    if effective_prov == "google":
        return "gemini" in bare
    if effective_prov in ("ollama", "lmstudio"):
        return False
    # Unknown non-aggregator OpenAI-compatible endpoint.
    target_family = _model_family(bare)
    current_family = _model_family(current_model)
    default_bare = normalize_model_bare_name(DEFAULT_SYSTEM_ESCALATION_MODEL)
    if target_family and current_family and target_family != current_family:
        return False
    if bare == default_bare and current_family != "qwen":
        return False
    return True


def is_cli_model_compatible(provider: str, model: str) -> bool:
    """Return True if ``model`` belongs to the family accepted by the CLI ``provider``."""
    prov = str(provider or "").strip().lower()
    bare = normalize_model_bare_name(model)
    if not bare:
        return False
    if prov == "agy-cli":
        return any(tok in bare for tok in ("gemini", "claude", "agy"))
    if prov == "gemini-cli":
        return "gemini" in bare
    if prov == "claude-cli":
        return "claude" in bare
    if prov == "codex-cli":
        return any(tok in bare for tok in ("gpt", "codex", "o1", "o3", "o4"))
    return False


def resolve_escalation(agent, reviewer, *, discipline: str, item: Mapping,
                       policies: Optional[Mapping] = None,
                       known_models: Optional[Collection[str]] = None):
    """Return ``(effective_agent, event_or_None)`` for one production attempt.

    ``event`` is None when escalation does not engage (policy off, no model
    configured, or rework below threshold).  Once the threshold is reached
    an event dict is always returned -- escalated or blocked with a reason --
    carrying task id, original/escalation models and the rework count, for
    the caller to persist as attempt evidence / event-stream record.
    """
    kind = effective_discipline(discipline)
    policy = merge_escalation_policies(policies).get(kind)
    if policy is None or not policy.enabled or not policy.model.strip():
        return agent, None
    breakdown = rework_breakdown(item)
    if breakdown["rework_count"] < policy.rework_threshold:
        return agent, None

    escalation_model = policy.model.strip()
    event = {
        "task_id": str((item or {}).get("task_id") or ""),
        "discipline": kind,
        "rework_count": breakdown["rework_count"],
        "machine_gap_count": breakdown["machine_gap_count"],
        "god_reject_count": breakdown["god_reject_count"],
        "prior_versions": breakdown["prior_versions"],
        "rework_threshold": policy.rework_threshold,
        "original_provider": getattr(agent, "provider", ""),
        "original_model": getattr(agent, "model", ""),
        "escalation_model": escalation_model,
        "reviewer_provider": getattr(reviewer, "provider", "") if reviewer else "",
        "reviewer_model": getattr(reviewer, "model", "") if reviewer else "",
        "escalated": False,
        "reason": "",
    }

    if getattr(agent, "adapter", "") == "mock":
        # Mock placeholder semantics stay untouched: never pretend a mock
        # producer ran a stronger live model.
        event["reason"] = "mock_producer_not_escalated"
        logger.info("模型升级跳过（mock 生产者）: %s", event)
        return agent, event
    if getattr(agent, "adapter", "") == "cli" and not is_cli_model_compatible(
        getattr(agent, "provider", ""), escalation_model
    ):
        # Escalation only swaps model name without changing provider/adapter:
        # never slap an API model (e.g. qwen4-max) onto a headless CLI runtime.
        event["reason"] = "cli_adapter_incompatible"
        logger.warning(
            "模型升级被拒绝：升级模型 %s 与 CLI 适配器 %s 不兼容 "
            "[task=%s discipline=%s rework=%s]，继续使用原模型 %s。",
            escalation_model,
            event["original_provider"],
            event["task_id"],
            kind,
            event["rework_count"],
            event["original_model"],
        )
        return agent, event
    if getattr(agent, "adapter", "") == "api" and not is_api_model_compatible(
        getattr(agent, "provider", ""),
        getattr(agent, "api_base", ""),
        escalation_model,
        current_model=getattr(agent, "model", ""),
        known_models=known_models,
    ):
        normalized_known = _normalize_known_models(known_models)
        target_bare = normalize_model_bare_name(escalation_model)
        if (
            normalized_known
            and _is_aggregator_gateway(getattr(agent, "provider", ""), getattr(agent, "api_base", ""))
            and target_bare not in normalized_known
        ):
            event["reason"] = "escalation_model_not_in_known_models"
            logger.warning(
                "模型升级被拒绝：聚合网关 %s（%s）可用模型列表中未发现升级模型 %s "
                "[task=%s discipline=%s rework=%s]，继续使用原模型 %s。",
                event["original_provider"],
                getattr(agent, "api_base", "") or "default",
                escalation_model,
                event["task_id"],
                kind,
                event["rework_count"],
                event["original_model"],
            )
        else:
            event["reason"] = "api_provider_incompatible"
            logger.warning(
                "模型升级被拒绝：升级模型 %s 与 API 提供商 %s（%s）不兼容 "
                "[task=%s discipline=%s rework=%s]，继续使用原模型 %s。",
                escalation_model,
                event["original_provider"],
                getattr(agent, "api_base", "") or "default",
                event["task_id"],
                kind,
                event["rework_count"],
                event["original_model"],
            )
        return agent, event
    if escalation_model == (getattr(agent, "model", "") or ""):
        event["reason"] = "already_on_escalation_model"
        logger.info("模型升级无需切换（已在升级模型）: %s", event)
        return agent, event
    if (
        reviewer is not None
        and getattr(agent, "provider", "") == getattr(reviewer, "provider", "")
        and escalation_model == (getattr(reviewer, "model", "") or "")
    ):
        # Hard rule: escalated producer != same-discipline reviewer on
        # provider+model.  Refuse and record; keep producing on the
        # original model rather than breaking reviewer independence.
        event["reason"] = "reviewer_model_conflict"
        logger.warning(
            "模型升级被拒绝：升级模型 %s/%s 与同工种验收同 provider+model "
            "[task=%s discipline=%s rework=%s]，继续使用原模型 %s。",
            event["original_provider"], escalation_model,
            event["task_id"], kind, event["rework_count"], event["original_model"],
        )
        return agent, event

    update = {"model": escalation_model}
    fallback = (getattr(agent, "fallback_model", "") or "").strip()
    if fallback and reviewer is not None and fallback == (getattr(reviewer, "model", "") or ""):
        # A fallback onto the reviewer's own model (same inherited provider)
        # would break the same independence rule on the retry path.
        update["fallback_model"] = ""
        event["fallback_cleared"] = fallback
    effective = agent.model_copy(update=update)
    event["escalated"] = True
    event["reason"] = "rework_threshold_reached"
    logger.warning(
        "模型升级：任务 %s（%s）已返工 %s 次（阈值 %s），生产模型 %s/%s -> %s。",
        event["task_id"], kind, event["rework_count"], policy.rework_threshold,
        event["original_provider"], event["original_model"], escalation_model,
    )
    return effective, event

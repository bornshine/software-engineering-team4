"""Item claim/submit/approve/reject lifecycle, human parking, restore_version, and rework adjudication mixin."""

from __future__ import annotations

import copy
import hashlib
import logging
import os
import re
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from se_contracts.hashing import canonical_content_bytes, stable_json_sha256
from se_contracts.rework_ledger import (
    REWORK_LEDGER_KEY,
    append_round as _append_rework_ledger_round,
    get_ledger as _get_rework_ledger,
    summarize_checks as _summarize_rework_checks,
)
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError
from se_contracts.state_owner import safe_temp_dir as _safe_temp_dir
from se_contracts.write_scope import is_path_allowed

from .integ_runtime import (
    is_integ_task,
    static_violations as _integ_static_violations,
    system_declarations_for as _integ_system_declarations,
    runtime_write_scope as _integ_write_scope,
)
from .revision import artifact_input
from .rework import (
    HARD_PARKED_KINDS,
    REWORK_SCOPES,
    TOTAL_MERGE_SCOPE,
    VERDICT_NO_VERDICT,
    VERDICT_PASS,
    VERDICT_REJECT,
    WARNING_LEVELS,
    downstream,
    effective_convergence_threshold,
    impacted,
    normalize_scope,
    total_rejection_constraint_entry,
)
from ._service_helpers import (
    _check_failure_reason,
    _feedback_list,
    _feedback_text,
    human_review,
    require,
)
from ._service_prompts import _svc

logger = logging.getLogger("execution_plane.service")


# ---------------------------------------------------------------------------
# Customer-level disposition helpers (pure, side-effect free)
# ---------------------------------------------------------------------------

_DEFAULT_RETRYROUND_AUDIT_REASONS = frozenset({
    "用户确认发起新一轮重做",
    "用户触发自动通过并交付，开启新一轮重做",
    "人工确认开启新一轮重做",
    "开启新一轮重做",
    "人工确认开启新一轮",
})


def _is_default_retryround_audit_reason(reason) -> bool:
    text = str(reason or "").strip()
    return bool(text) and text in _DEFAULT_RETRYROUND_AUDIT_REASONS


def _item_latest_passed_tests(item) -> list:
    if not isinstance(item, dict):
        return []
    versions = item.get("versions") if isinstance(item.get("versions"), list) else []
    checks = versions[-1].get("checks") if versions and isinstance(versions[-1], dict) else []
    out = []
    for check in checks or []:
        if not isinstance(check, dict):
            continue
        result = str(check.get("result") or "").strip().upper()
        check_id = str(check.get("check_id") or "").strip()
        if check_id and result in ("PASS", "PASSED"):
            out.append(check_id)
    return out


def _overwrite_item_feedback(
    item,
    feedback,
    *,
    ledger_entry=None,
    record_ledger=True,
) -> None:
    """Update current item feedback while appending the bounded rework ledger.

    Single-group rejection paths replace ``item["feedback"]`` with the latest
    rejection reason; the cross-round constraint ledger accumulates every
    rejection round instead of forgetting previous constraints, and
    ``qa_final_rework_checklist`` survives the feedback overwrite.
    """
    if not isinstance(item, dict):
        return
    checklist = item.get("qa_final_rework_checklist")
    previous = _feedback_list(item.get("feedback"))
    new_feedback = _feedback_list(feedback)
    item["feedback"] = new_feedback
    if checklist is not None and "qa_final_rework_checklist" not in item:
        item["qa_final_rework_checklist"] = checklist
    if not record_ledger or not new_feedback:
        return
    ledger = _get_rework_ledger(item)
    if not ledger or not (ledger.get("rounds") or []):
        # Backfill a pre-ledger feedback round so the first append never drops it.
        if previous and previous != new_feedback:
            _append_rework_ledger_round(
                item,
                kind="legacy_feedback",
                failure_category="legacy_feedback",
                assertion_summary="\n".join(str(entry) for entry in previous),
            )
    if isinstance(ledger_entry, dict):
        entry = dict(ledger_entry)
        _append_rework_ledger_round(item, **entry)
    else:
        _append_rework_ledger_round(
            item,
            kind="feedback",
            failure_category="feedback",
            assertion_summary="\n".join(str(entry) for entry in new_feedback),
        )


def _item_previous_feedback_with_checklist(item) -> list:
    """Return item feedback with the full QA-FINAL checklist intact.

    Shared by single-group review/authorization paths so reviewers see every
    persisted QA-FINAL finding (not just the first one or a clipped tail).
    """
    feedback = _feedback_list(item.get("feedback")) if isinstance(item, dict) else []
    if not isinstance(item, dict) or not item.get("qa_final_rework_checklist"):
        return feedback
    try:
        from ._service_produce import _prepend_qa_final_checklist

        return _prepend_qa_final_checklist(feedback, item)
    except Exception:
        raw = item.get("qa_final_rework_checklist")
        text = ""
        if isinstance(raw, dict):
            text = str(raw.get("text") or "").strip()
        elif raw is not None:
            text = str(raw).strip()
        if text:
            existing = "\n".join(str(x) for x in feedback)
            if text not in existing:
                feedback.insert(0, text)
    return feedback


def _validate_disposition_guidance(body) -> str:
    """Optional ``guidance`` for retryround/reset: str, stripped, <= 2000 chars."""
    if not isinstance(body, dict) or "guidance" not in body:
        return ""
    raw = body.get("guidance")
    if raw is None:
        return ""
    require(isinstance(raw, str), "guidance 必须是字符串。")
    text = raw.strip()
    require(len(text) <= 2000, "guidance 最多 2000 字符。")
    return text


def _validate_override_model_value(body) -> str:
    """Optional ``override_model``: whitelisted model_id string (empty treated as absent)."""
    if not isinstance(body, dict) or "override_model" not in body:
        return ""
    raw = body.get("override_model")
    if raw is None:
        return ""
    require(isinstance(raw, str), "override_model 必须是模型 ID 字符串。")
    text = raw.strip()
    if not text:
        return ""
    require(len(text) <= 256, "override_model 最多 256 字符。")
    return text


def _model_pool_store_path(state_root=None, base_dir=None) -> Path:
    env_path = str(os.environ.get("SE_MODEL_POOL_PATH") or "").strip()
    if env_path:
        return Path(env_path).expanduser()
    sr = Path(state_root) if state_root else Path.cwd()
    base = Path(base_dir) if base_dir else sr.parent
    # 2) state root's own pool file (explicit isolated operator state).
    own = sr / "_model_pool.json"
    if own.is_file():
        return own
    # 3) --runtime-root sibling layout:
    #    <rt>/execution/state -> <rt>/deliberation/state/_model_pool.json
    if sr.name == "state" and sr.parent.name == "execution":
        sibling = sr.parent.parent / "deliberation" / "state" / "_model_pool.json"
        if sibling.is_file():
            return sibling
    # 4) default repo layouts: <repo>/.deliberation or <repo>/.execution_plane.
    from se_contracts.model_pool import find_model_pool_path

    try:
        sr_resolved = sr.resolve()
        default_dirs = {
            (base / ".deliberation").resolve(),
            (base / ".execution_plane").resolve(),
        }
    except OSError:
        sr_resolved = sr
        default_dirs = set()
    if sr_resolved in default_dirs:
        found = find_model_pool_path(base, sr)
        legacy = base / ".deliberation" / "_model_pool.json"
        # Isolated/temp bases stay self-contained (never polluted by the
        # operator's machine-local pool); the real repo keeps the canonical
        # find_model_pool_path preference.
        try:
            repo_root = Path(__file__).resolve().parents[1]
            is_repo_base = base.resolve() == repo_root.resolve()
        except OSError:
            is_repo_base = False
        if legacy.is_file() and not is_repo_base:
            return legacy
        if found is not None and Path(found).is_file():
            return Path(found)
        if legacy.is_file():
            return legacy
    # 5) other isolated/temp roots: caller checks is_file and returns [].
    return sr / "_model_pool.json"


def load_local_model_pool_entries(*, state_root=None, base_dir=None) -> list:
    """Read-only load of local ModelPoolStore entries.

    Resolution priority: explicit ``SE_MODEL_POOL_PATH`` > ``<state_root>/_model_pool.json``
    > ``--runtime-root`` sibling ``<rt>/deliberation/state/_model_pool.json`` >
    default repo layouts (``<base>/.deliberation`` / ``<base>/.execution_plane``) via
    ``find_model_pool_path``. Random isolated temp roots still return ``[]`` and never
    leak the operator's machine-local pool into unit tests.
    """
    try:
        path = _model_pool_store_path(state_root=state_root, base_dir=base_dir)
        if not path.is_file():
            return []
        from model_library import ModelPoolStore

        store = ModelPoolStore(path, auto_discover=False)
        snap = store.get_snapshot(refresh=False)
    except Exception:
        return []
    models = snap.get("models") if isinstance(snap, dict) else None
    return [dict(m) for m in (models or []) if isinstance(m, dict)]


def _model_pool_entry_for_id(model_id, *, state_root=None, base_dir=None):
    mid = str(model_id or "").strip()
    if not mid:
        return None
    for entry in load_local_model_pool_entries(state_root=state_root, base_dir=base_dir):
        if str(entry.get("id") or "").strip() == mid:
            return entry
    return None


_PROVIDER_ALIASES = {"gemini": "google", "claude": "anthropic"}


def _normalize_provider_name(provider) -> str:
    text = str(provider or "").strip().lower()
    return _PROVIDER_ALIASES.get(text, text)


def _entry_health_rejection_reason(pool_entry):
    if not isinstance(pool_entry, dict):
        return "模型不在本机健康模型池白名单中。"
    if not pool_entry.get("enabled", True):
        return "模型未启用。"
    if not pool_entry.get("available", True):
        return "模型当前不可用。"
    if str(pool_entry.get("modality") or "chat").strip().lower() != "chat":
        return "非对话模型不可用于生产重做。"
    adapter = str(pool_entry.get("adapter") or "api").strip().lower()
    if adapter not in ("api", "cli"):
        return "模型接入方式不支持（mock 不可用于覆盖生产模型）。"
    model = str(pool_entry.get("model") or "").strip()
    if not model:
        return "模型缺少名称。"
    from se_contracts.model_pool import is_banned_model

    if is_banned_model(model):
        return "模型位于禁用黑名单中。"
    if str(pool_entry.get("probe_status") or "").strip().lower() != "ok":
        return "模型尚未测通（probe_status 非 ok）。"
    return None


def _entry_provider_compatibility_reason(pool_entry, provider, model):
    adapter = str(pool_entry.get("adapter") or "api").strip().lower()
    from .escalation import is_api_model_compatible, is_cli_model_compatible

    if adapter == "cli":
        if not is_cli_model_compatible(provider, model):
            return "模型与 CLI 适配器不兼容。"
        return None
    allowed = {
        "openai", "deepseek", "google", "anthropic",
        "compatible", "magpie", "ollama", "lmstudio",
    }
    if provider not in allowed:
        return "模型提供商不受支持。"
    api_base = str(pool_entry.get("api_base") or "").strip()
    local = provider in ("ollama", "lmstudio")
    if not local and api_base:
        try:
            host = (urlsplit(api_base).hostname or "").strip().lower()
            if host in ("localhost", "127.0.0.1", "::1"):
                local = True
        except Exception:
            pass
    if local:
        return None
    if not is_api_model_compatible(provider, api_base, model, current_model=model):
        return "模型与提供商/端点不兼容。"
    return None


def _override_model_rejection_reason(roster, discipline, model_id, pool_entry):
    if not isinstance(model_id, str) or not model_id.strip():
        return "override_model 必须是有效的模型 ID 字符串。"
    mid = model_id.strip()
    if len(mid) > 256:
        return "override_model 最多 256 字符。"
    if not isinstance(pool_entry, dict):
        return "模型不在本机健康模型池白名单中。"
    entry_id = str(pool_entry.get("id") or "").strip()
    if entry_id and entry_id != mid:
        return "模型 ID 与模型池白名单条目不匹配。"
    health_reason = _entry_health_rejection_reason(pool_entry)
    if health_reason:
        return health_reason
    model = str(pool_entry.get("model") or "").strip()
    provider = _normalize_provider_name(pool_entry.get("provider"))
    if not provider:
        return "模型缺少 provider。"
    compat_reason = _entry_provider_compatibility_reason(pool_entry, provider, model)
    if compat_reason:
        return compat_reason
    if roster is None:
        return "缺少可用执行模型配置，无法校验异构独立性。"
    from se_contracts.model_pool import normalize_model_bare_name
    from .escalation import _model_family, effective_discipline

    disc = effective_discipline(discipline or "system")
    reviewer = roster.reviewer_for(disc) if hasattr(roster, "reviewer_for") else None
    total_qa = getattr(roster, "total_qa", None)
    cand_norm = normalize_model_bare_name(model)
    cand_family = _model_family(model)
    for label, other in (("同工种审校模型", reviewer), ("总合流独立 QA 模型", total_qa)):
        if other is None:
            continue
        if str(getattr(other, "adapter", "") or "").strip().lower() == "mock":
            continue
        other_model = str(getattr(other, "model", "") or "").strip()
        if not other_model:
            continue
        other_provider = _normalize_provider_name(getattr(other, "provider", ""))
        other_norm = normalize_model_bare_name(other_model)
        if other_provider == provider and cand_norm and other_norm and cand_norm == other_norm:
            return f"override_model 不得与{label}同源（{provider}/{model}）。"
        other_family = _model_family(other_model)
        if cand_family and other_family and cand_family == other_family:
            return f"override_model 不得与{label}同家族（{cand_family}）。"
    return None


def _override_model_summary(model_id, pool_entry) -> dict:
    from .escalation import _model_family

    model = str(pool_entry.get("model") or "").strip()
    provider = _normalize_provider_name(pool_entry.get("provider"))
    return {
        "model_id": str(model_id or "").strip(),
        "provider": provider,
        "model": model,
        "label": str(pool_entry.get("label") or model or model_id).strip(),
        "family": _model_family(model),
    }


def validate_override_model_for_item(roster, discipline, model_id, pool_entry) -> dict:
    """Hard-validate a one-shot producer model override for a specific item.

    Raises ``OrchestratorError(ERR_EXEC_CONFLICT)`` when the model is not in the
    healthy pool whitelist, incompatible with its provider/CLI, or same-source /
    same-family with the discipline reviewer or total-merger independent QA.
    Returns a secret-free summary dict on success.
    """
    reason = _override_model_rejection_reason(roster, discipline, model_id, pool_entry)
    if reason:
        raise OrchestratorError(
            "ERR_EXEC_CONFLICT",
            reason,
            {
                "reason": "override_model_rejected",
                "model_id": str(model_id or "")[:256],
                "discipline": str(discipline or ""),
            },
        )
    return _override_model_summary(model_id, pool_entry)


def build_model_options_payload(
    roster,
    discipline,
    current_model,
    *,
    mock_mode: bool = False,
    pool_entries=None,
) -> dict:
    disc = str(discipline or "")
    entries = list(pool_entries or [])
    if mock_mode:
        return {
            "ok": True,
            "available": False,
            "reason": "当前为 mock 模式，不支持真实模型切换。",
            "current_model": str(current_model or ""),
            "discipline": disc,
            "options": [],
        }
    options = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        if _override_model_rejection_reason(roster, discipline, mid, entry) is not None:
            continue
        summary = _override_model_summary(mid, entry)
        options.append({
            "model_id": mid,
            "provider": summary["provider"],
            "label": summary["label"],
            "family": summary["family"],
            "is_recommended": False,
        })
    if not options:
        reason = (
            "本机未配置模型池或未扫描到健康模型。"
            if not entries
            else "模型池中没有健康且与同工种审校/总合流独立 QA 异构的候选模型。"
        )
        return {
            "ok": True,
            "available": False,
            "reason": reason,
            "current_model": str(current_model or ""),
            "discipline": disc,
            "options": [],
        }
    options[0]["is_recommended"] = True
    return {
        "ok": True,
        "available": True,
        "reason": "",
        "current_model": str(current_model or ""),
        "discipline": disc,
        "options": options,
    }


_DIAG_ARTIFACT_FALLBACK_KEYS = ("checks", "repair", "version", "sha256", "files")


def _diagnostic_artifact(item) -> dict:
    if not isinstance(item, dict):
        return {}
    artifact = item.get("artifact")
    if isinstance(artifact, dict) and artifact:
        return artifact
    versions = item.get("versions")
    if isinstance(versions, list) and versions and isinstance(versions[-1], dict):
        return versions[-1]
    return artifact if isinstance(artifact, dict) else {}


def _diagnostic_failed_checks(item) -> list:
    checks = _diagnostic_artifact(item).get("checks") or []
    out = []
    if isinstance(checks, list):
        for check in checks:
            if not isinstance(check, dict):
                continue
            result = str(check.get("result") or "").strip().upper()
            if result in ("PASS", "NOT_APPLICABLE"):
                continue
            out.append(check)
    return out


def _extract_replay_payload(item):
    """Return (all_per_scenario_results, run_log, errors) from artifact checks."""
    per_results = []
    run_logs = []
    errors = []
    checks = _diagnostic_artifact(item).get("checks") or []
    if not isinstance(checks, list):
        checks = []
    seen_replays = set()
    for check in checks:
        if not isinstance(check, dict):
            continue
        ev = check.get("evidence") if isinstance(check.get("evidence"), dict) else {}
        details = ev.get("details") if isinstance(ev.get("details"), dict) else {}
        sources = []
        if isinstance(details.get("sys_replay"), dict):
            sources.append(details["sys_replay"])
        if isinstance(ev.get("sys_replay"), dict):
            sources.append(ev["sys_replay"])
        for rec in ev.get("check_records") or []:
            if (isinstance(rec, dict)
                    and str(rec.get("check_id") or "").upper() == "SYS.SCENARIO.REPLAY"
                    and isinstance(rec.get("evidence"), dict)):
                sources.append(rec["evidence"])
        for src in sources:
            key = id(src)
            if key in seen_replays:
                continue
            seen_replays.add(key)
            pr = src.get("per_scenario_results")
            if isinstance(pr, list):
                for entry in pr:
                    if isinstance(entry, dict):
                        per_results.append(entry)
            log = src.get("run_log")
            if isinstance(log, str) and log.strip():
                run_logs.append(log)
            for err in src.get("errors") or []:
                if isinstance(err, str) and err.strip():
                    errors.append(err)
    return per_results, "\n".join(dict.fromkeys(run_logs)), errors


def _format_diag_violation(violation) -> str:
    if isinstance(violation, str):
        return violation.strip()
    if isinstance(violation, dict):
        reason = str(violation.get("reason") or violation.get("detail") or "").strip()
        path = str(violation.get("path") or "").strip()
        if reason and path:
            return f"{reason}: {path}"
        return reason or path
    return str(violation or "").strip()


def _diag_add_highlight(out, text, limit: int = 3) -> None:
    if len(out) >= limit:
        return
    value = str(text or "").strip()
    if not value:
        return
    if len(value) > 280:
        value = value[:279] + "…"
    if value not in out:
        out.append(value)


def _diag_replay_objects(check):
    ev = check.get("evidence") if isinstance(check.get("evidence"), dict) else {}
    details = ev.get("details") if isinstance(ev.get("details"), dict) else {}
    out = []
    if isinstance(details.get("sys_replay"), dict):
        out.append(details["sys_replay"])
    if isinstance(ev.get("sys_replay"), dict):
        out.append(ev["sys_replay"])
    for rec in ev.get("check_records") or []:
        if (isinstance(rec, dict)
                and str(rec.get("check_id") or "").upper() == "SYS.SCENARIO.REPLAY"
                and isinstance(rec.get("evidence"), dict)):
            out.append(rec["evidence"])
    return out


_SCENARIO_GATE_TOKENS = ("SCENARIO.REPLAY", "SCENARIO_REPLAY")
_SCENARIO_FAILED_NAME_RE = re.compile(r"(?:^|[^a-z0-9])(?:scn?|sc)-\d", re.IGNORECASE)
_BUILD_SMOKE_FAILURE_CODES = frozenset({
    "E8_BUILD_SMOKE_FAILED", "E8_BUILD_SMOKE_NOT_RUN",
})


def _scenario_gate_id(value) -> bool:
    text = str(value or "").strip().upper()
    if not text:
        return False
    return any(token in text for token in _SCENARIO_GATE_TOKENS) or text.startswith("SCENARIO")


def _failed_name_is_scenario(name) -> bool:
    text = str(name or "").strip()
    if not text:
        return False
    upper = text.upper()
    if any(token in upper for token in _SCENARIO_GATE_TOKENS):
        return True
    if "SCENARIO" in upper and ("REPLAY" in upper or "场景回放" in text):
        return True
    if "场景回放" in text or "回放" in text:
        return True
    return bool(_SCENARIO_FAILED_NAME_RE.search(text))


def _structured_failed_names(value, *, assume_failed=False) -> list:
    if isinstance(value, str):
        return [value] if assume_failed else []
    if not isinstance(value, list):
        return []
    out = []
    for entry in value[:50]:
        if isinstance(entry, str):
            if assume_failed:
                out.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        passed = entry.get("passed")
        result = str(entry.get("result") or entry.get("status") or "").strip().upper()
        if passed is True or result in ("PASS", "PASSED", "OK"):
            continue
        if not assume_failed and not (
            passed is False
            or entry.get("failing") is True
            or result in ("FAIL", "FAILED", "ERROR", "REJECTED", "TIMEOUT")
        ):
            continue
        name = (
            entry.get("file") or entry.get("path") or entry.get("name")
            or entry.get("scenario_id") or entry.get("test")
            or entry.get("check_id") or entry.get("id") or ""
        )
        if str(name or "").strip():
            out.append(str(name))
    return out


def _structured_source_has_failed_scenario(source) -> bool:
    if not isinstance(source, dict):
        return False
    for key in (
        "failed_tests", "failed_cases", "failed_scenarios", "failed_scenario_ids",
        "failing_tests", "failing_cases", "failing_checks", "failed_checks",
        "failed_gate_names", "failed_checks_names", "failed_gates",
    ):
        for name in _structured_failed_names(source.get(key), assume_failed=True):
            if _failed_name_is_scenario(name):
                return True
    category = str(
        source.get("category") or source.get("failure_category") or ""
    ).strip().lower()
    if category in ("scenario_replay", "scenario", "场景回放"):
        return True
    if source.get("failing") is True and _failed_name_is_scenario(
        source.get("name") or source.get("check_id")
    ):
        return True
    for key in (
        "tests", "test_results", "cases", "scenario_results",
        "per_scenario_results", "checks", "check_records",
    ):
        for name in _structured_failed_names(source.get(key), assume_failed=False):
            if _failed_name_is_scenario(name):
                return True
    return False


def _replay_object_failed(replay) -> bool:
    if not isinstance(replay, dict):
        return False
    errors = replay.get("errors")
    if isinstance(errors, list) and any(str(err or "").strip() for err in errors):
        return True
    if str(replay.get("run_mode") or "").strip().upper() == "NONE":
        return True
    for entry in replay.get("per_scenario_results") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("passed") is False or entry.get("failing") is True:
            return True
        if str(entry.get("result") or entry.get("status") or "").strip().upper() in (
            "FAIL", "FAILED", "ERROR", "REJECTED",
        ):
            return True
        entry_errors = entry.get("errors")
        if isinstance(entry_errors, list) and any(
            str(err or "").strip() for err in entry_errors
        ):
            return True
    return False


def _check_scenario_signal(failed_checks, item) -> bool:
    """Only count scenario failures backed by structured fields/failed gates.

    A passed case name such as "authoritative scenario replay harness returns
    expected shape" appearing inside a failure summary string must not flip
    the diagnostic category to ``scenario_replay``.
    """
    for check in failed_checks or []:
        if not isinstance(check, dict):
            continue
        result = str(check.get("result") or "").strip().upper()
        if result in ("PASS", "PASSED", "NOT_APPLICABLE"):
            continue
        cid = str(check.get("check_id") or "").strip()
        if _scenario_gate_id(cid):
            return True
        for replay in _diag_replay_objects(check):
            if _replay_object_failed(replay):
                return True
        evidence = check.get("evidence") if isinstance(check.get("evidence"), dict) else {}
        details = evidence.get("details") if isinstance(evidence.get("details"), dict) else {}
        if (
            _structured_source_has_failed_scenario(check)
            or _structured_source_has_failed_scenario(evidence)
            or _structured_source_has_failed_scenario(details)
        ):
            return True
    if isinstance(item, dict) and isinstance(item.get("blocking"), dict):
        blocking = item["blocking"]
        if _structured_source_has_failed_scenario(blocking):
            return True
        gate = blocking.get("gate") if isinstance(blocking.get("gate"), dict) else {}
        if _structured_source_has_failed_scenario(gate):
            return True
    return False


def _check_build_smoke_signal(failed_checks, rejection_code) -> bool:
    if str(rejection_code or "").strip().upper() in _BUILD_SMOKE_FAILURE_CODES:
        return True
    for check in failed_checks or []:
        if not isinstance(check, dict):
            continue
        cid = str(check.get("check_id") or "").strip().upper()
        if "BUILD.SMOKE" in cid or "BUILD_AND_SMOKE" in cid:
            return True
    return False


def _check_contract_signal(failed_checks, item) -> bool:
    for check in failed_checks:
        cid = str(check.get("check_id") or "").strip().upper()
        if any(tok in cid for tok in (
            "INTEG.RUNTIME.STATIC", "FILE.MANIFEST", "CONTRACT", "SCOPE",
            "LANDING.REF", "XINTEG", "SEAM",
        )):
            return True
        ev = check.get("evidence") if isinstance(check.get("evidence"), dict) else {}
        violations = ev.get("violations")
        if isinstance(violations, list) and violations:
            return True
        text = " ".join([
            str(check.get("detail") or ""),
            str(check.get("message") or ""),
            str(ev.get("failed_checks") if isinstance(ev.get("failed_checks"), list) else ""),
        ]).lower()
        if any(tok in text for tok in (
            "写域", "越界", "out_of_scope", "path_out_of_scope",
            "契约", "未声明", "禁止路径", "scope violation",
        )):
            return True
    ae = item.get("last_ai_error") if isinstance(item, dict) and isinstance(item.get("last_ai_error"), dict) else {}
    details = ae.get("details") if isinstance(ae.get("details"), dict) else {}
    reason = str(details.get("reason") or "").strip().lower()
    if reason in ("path_out_of_scope", "out_of_scope", "invalid_path", "path_invalid", "write_scope_violation"):
        return True
    msg = str(ae.get("message") or "").lower()
    return any(tok in msg for tok in ("写域", "越界", "out_of_scope", "path_out_of_scope"))


def _check_model_or_format_signal(failed_checks, item) -> bool:
    ae = item.get("last_ai_error") if isinstance(item, dict) and isinstance(item.get("last_ai_error"), dict) else {}
    if ae:
        if str(ae.get("error_code") or "").upper() in (
            "ERR_EXEC_AI_PROVIDER", "ERR_EXEC_AI_RESPONSE", "ERR_EXEC_AI_CONFIG",
        ):
            return True
        details = ae.get("details") if isinstance(ae.get("details"), dict) else {}
        reason = str(details.get("reason") or "").strip().lower()
        if reason in (
            "output_truncated", "invalid_model_json", "missing_files_field",
            "files_not_list", "empty_files_list", "too_many_files", "timeout",
            "http_429", "http_401", "http_5xx", "no_verdict",
        ):
            return True
        msg = str(ae.get("message") or "").lower()
        if any(tok in msg for tok in (
            "截断", "truncated", "timeout", "超时", "429", "401", "限流",
            "模型调用失败", "finish_reason", "invalid json", "格式",
        )):
            return True
    for check in failed_checks:
        cid = str(check.get("check_id") or "").strip().upper()
        text = " ".join([
            cid,
            str(check.get("detail") or ""),
            str(check.get("message") or ""),
        ]).lower()
        if any(tok in text for tok in (
            "output_truncated", "truncated", "finish_reason", "输出截断",
            "模型调用失败", "err_exec_ai_provider", "err_exec_ai_response",
            "invalid_model_json", "missing_files_field", "rate limit", "限流",
        )):
            return True
    return False


def _check_repair_signal(failed_checks, item) -> bool:
    artifact = _diagnostic_artifact(item)
    repair = artifact.get("repair") if isinstance(artifact.get("repair"), dict) else {}
    if str(repair.get("outcome") or "").strip().lower() == "escalated" or repair.get("stop_reason"):
        return True
    for check in failed_checks:
        if str(check.get("check_id") or "").strip().upper() == "REPAIR.PATCH.V1":
            return True
    return False


_DIAG_SUMMARY_TEXT = {
    "build_overwrite": (
        "构建脚本覆写了任务提交的产物文件，导致返修反复被回退",
        "检查并修正构建脚本中覆写任务提交文件的步骤（或调整构建脚本与源码/构建产物归属），再开启新一轮重做",
    ),
    "build_smoke": (
        "构建或冒烟测试未通过，产物存在确定性失败",
        "按失败测试/断言修复产物或测试配置后，再开启新一轮重做",
    ),
    "scenario_replay": (
        "场景回放未通过，需核对实现与冻结场景",
        "核对实现与冻结场景；若场景与需求冲突请走 CCR/G2 修正后开启新一轮重做",
    ),
    "model_or_format": (
        "模型调用失败或输出格式/长度截断",
        "切换健康异构模型或补充人工指导后开启新一轮重做",
    ),
    "contract_or_scope": (
        "契约或写域校验未通过",
        "修正契约/写域越界或补充人工指导后开启新一轮重做",
    ),
    "repair_exhausted": (
        "自动修复回合已耗尽并升级",
        "切换健康模型并补充修复指导后开启新一轮重做",
    ),
    "other": (
        "任务待人工裁决处置",
        "人工确认失败明细后开启新一轮重做或放弃本组",
    ),
}


def _normalize_group_rejection(group_rejection):
    """Return the inner failure dict from a group's ``last_total_rejection``."""
    if not isinstance(group_rejection, dict):
        return {}
    failure = group_rejection.get("failure")
    if isinstance(failure, dict):
        return failure
    return group_rejection


def _add_group_rejection_highlights(
    highlights: list,
    group_rejection,
    limit: int,
    *,
    overwrite_only: bool = False,
) -> None:
    failure = _normalize_group_rejection(group_rejection)
    if not failure:
        return
    code = str(failure.get("code") or "").strip()
    detail = str(failure.get("detail") or "").strip()
    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}

    # 1) Build-step overwrite paths (highest priority for build_overwrite).
    overwritten = evidence.get("overwritten_files") or failure.get("overwritten_files") or []
    if isinstance(overwritten, dict):
        overwritten = [overwritten]
    for entry in overwritten if isinstance(overwritten, list) else []:
        if len(highlights) >= limit:
            break
        if isinstance(entry, dict):
            path = str(entry.get("path") or entry.get("file") or "").strip()
            exp = str(entry.get("expected_sha256") or "").strip()
            act = str(entry.get("actual_sha256") or "").strip()
            if not path:
                continue
            suffix = f"（任务提交 sha256={exp[:12] or '未知'}，构建后={act[:12] or '文件缺失'}）"
            _diag_add_highlight(
                highlights,
                f"被构建脚本覆写的候选文件：{path}{suffix}；建议检查构建脚本与源码/构建产物归属",
                limit,
            )
        else:
            text = str(entry or "").strip()
            if text:
                _diag_add_highlight(
                    highlights,
                    f"被构建脚本覆写的候选文件：{text}；建议检查构建脚本与源码/构建产物归属",
                    limit,
                )
    if overwrite_only:
        if not highlights:
            _diag_add_highlight(highlights, detail or code, limit)
        return

    # 2) Build / smoke core failure lines.
    bs = evidence.get("build_smoke")
    bs_inner = bs.get("evidence") if isinstance(bs, dict) and isinstance(bs.get("evidence"), dict) else {}
    for key in ("error", "stderr", "stdout"):
        if len(highlights) >= limit:
            break
        value = bs_inner.get(key) if bs_inner.get(key) not in (None, "") else (
            bs.get(key) if isinstance(bs, dict) else None
        )
        if value in (None, ""):
            value = evidence.get(key)
        text = str(value or "").strip()
        if text:
            if len(text) > 200:
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                text = "\n".join(lines[-3:]) if lines else text[-200:]
            _diag_add_highlight(highlights, f"构建冒烟失败（{key}）：{text}", limit)

    # 3) L2 QA findings.
    findings: list = []

    def _is_cross_scope_finding(value) -> bool:
        return isinstance(value, dict) and bool(
            value.get("cross_scope_upstream")
            or value.get("non_blocking_cross_scope")
        )

    def _collect(value, depth=0):
        if depth > 4 or len(findings) >= 6:
            return
        if isinstance(value, dict):
            if isinstance(value.get("finding"), dict):
                if not _is_cross_scope_finding(value["finding"]) and not _is_cross_scope_finding(value):
                    findings.append(value["finding"])
                return
            if any(k in value for k in ("ac_id", "failing_symbol_or_path", "fix_hint", "suggested_fix", "detail")):
                if not _is_cross_scope_finding(value):
                    findings.append(value)
                return
            for key in ("l2_reports", "l2_report", "l2_findings", "findings"):
                if key in value:
                    _collect(value[key], depth + 1)
            if not findings:
                for entry in value.values():
                    if isinstance(entry, dict) and "findings" in entry:
                        _collect(entry, depth + 1)
        elif isinstance(value, list):
            for entry in value:
                _collect(entry, depth + 1)

    for key in ("l2_reports", "l2_report", "l2_findings", "findings"):
        if evidence.get(key) is not None:
            _collect(evidence[key])
    for finding in findings:
        if len(highlights) >= limit:
            break
        if not isinstance(finding, dict):
            continue
        if _is_cross_scope_finding(finding):
            continue
        if str(finding.get("result") or "").strip().upper() in {"PASS", "PASSED", "OK"}:
            continue
        ac_id = str(finding.get("ac_id") or finding.get("acceptance_id") or "").strip()
        category = str(
            finding.get("category") or finding.get("failure_category")
            or finding.get("defect_type") or ""
        ).strip()
        path = str(
            finding.get("path") or finding.get("failing_symbol_or_path")
            or finding.get("file") or ""
        ).strip()
        detail_raw = (
            finding.get("detail") or finding.get("evidence")
            or finding.get("reason") or finding.get("message") or ""
        )
        detail_text = str(detail_raw or "").strip()
        fix = str(
            finding.get("suggested_fix") or finding.get("fix_hint")
            or finding.get("suggestion") or ""
        ).strip()
        line = f"[{ac_id or 'QA'}][{category or '未分类'}][{path or '未标注路径'}] {detail_text}"
        if fix:
            line += f"；建议：{fix}"
        _diag_add_highlight(highlights, line, limit)

    # 4) Real-entry failed step / reason.
    if len(highlights) < limit:
        real_entry = evidence.get("real_entry") or failure.get("real_entry") or evidence.get("release_gate_error")
        real_step = ""
        real_reason = ""
        if isinstance(real_entry, dict):
            real_step = str(
                real_entry.get("failed_step") or real_entry.get("step")
                or real_entry.get("stage") or ""
            ).strip()
            real_reason = str(
                real_entry.get("error") or real_entry.get("reason")
                or real_entry.get("detail") or real_entry.get("message") or ""
            ).strip()
        elif isinstance(real_entry, str):
            real_reason = real_entry.strip()
        if not real_step:
            real_step = str(evidence.get("real_entry_failed_step") or "").strip()
        if not real_reason:
            real_reason = str(
                evidence.get("real_entry_error") or evidence.get("real_entry_reason") or ""
            ).strip()
        if real_step or real_reason:
            _diag_add_highlight(
                highlights,
                f"真实入口失败步骤：{real_step or '未标注步骤'}；原因：{real_reason or detail}",
                limit,
            )

    # 5) Last-resort failure detail (never leave the disposition card blank).
    if len(highlights) < limit and (detail or code):
        _diag_add_highlight(highlights, detail or f"总合流退回：{code}", limit)


def build_item_diagnostic_summary(
    item,
    *,
    max_highlights: int = 3,
    group_rejection=None,
) -> dict:
    """Pure derived diagnostic summary for a waiting/retry-exhausted item."""
    try:
        limit = max(0, int(max_highlights))
    except (TypeError, ValueError):
        limit = 3
    rejection = group_rejection
    if rejection is None and isinstance(item, dict):
        rejection = item.get("last_total_rejection") or item.get("group_rejection")
    failure = _normalize_group_rejection(rejection)
    rejection_code = str(failure.get("code") or "").strip()
    failed_checks = _diagnostic_failed_checks(item)
    if rejection_code == "E8_BUILD_OVERWROTE_CANDIDATE":
        category = "build_overwrite"
    elif _check_build_smoke_signal(failed_checks, rejection_code):
        category = "build_smoke"
    elif _check_scenario_signal(failed_checks, item):
        category = "scenario_replay"
    elif _check_contract_signal(failed_checks, item):
        category = "contract_or_scope"
    elif _check_model_or_format_signal(failed_checks, item):
        category = "model_or_format"
    elif _check_repair_signal(failed_checks, item):
        category = "repair_exhausted"
    else:
        category = "other"

    highlights = []
    ae = item.get("last_ai_error") if isinstance(item, dict) and isinstance(item.get("last_ai_error"), dict) else {}
    if category == "build_overwrite":
        _add_group_rejection_highlights(
            highlights, rejection, limit, overwrite_only=True
        )
    if category == "build_smoke" and failure:
        _add_group_rejection_highlights(highlights, rejection, limit)
    if category == "model_or_format" and ae:
        _diag_add_highlight(highlights, ae.get("message") or ae.get("error_code"), limit)
    for check in failed_checks:
        if len(highlights) >= limit:
            break
        ev = check.get("evidence") if isinstance(check.get("evidence"), dict) else {}
        details = ev.get("details") if isinstance(ev.get("details"), dict) else {}
        for replay in _diag_replay_objects(check):
            for entry in replay.get("per_scenario_results") or []:
                if not isinstance(entry, dict):
                    continue
                if entry.get("passed") and not entry.get("errors"):
                    continue
                for err in entry.get("errors") or []:
                    _diag_add_highlight(highlights, err, limit)
                if not entry.get("errors"):
                    sid = str(entry.get("scenario_id") or "").strip()
                    if sid:
                        _diag_add_highlight(highlights, f"{sid}: 场景断言未通过", limit)
            for err in replay.get("errors") or []:
                _diag_add_highlight(highlights, err, limit)
        for rec in ev.get("check_records") or []:
            if not isinstance(rec, dict):
                continue
            if str(rec.get("check_id") or "").upper() != "SYS.SCENARIO.REPLAY":
                continue
            rev = rec.get("evidence") if isinstance(rec.get("evidence"), dict) else {}
            for entry in rev.get("per_scenario_results") or []:
                if isinstance(entry, dict) and (not entry.get("passed") or entry.get("errors")):
                    for err in entry.get("errors") or []:
                        _diag_add_highlight(highlights, err, limit)
        for err in ev.get("failed_checks") or []:
            _diag_add_highlight(highlights, err, limit)
        for violation in ev.get("violations") or []:
            _diag_add_highlight(highlights, _format_diag_violation(violation), limit)
        for err in ev.get("errors") or []:
            _diag_add_highlight(highlights, err, limit)
        if ev.get("last_detail"):
            _diag_add_highlight(highlights, ev.get("last_detail"), limit)
        for sub in ev.get("sub_reasons") or []:
            _diag_add_highlight(highlights, sub, limit)
        _diag_add_highlight(highlights, check.get("detail"), limit)
        _diag_add_highlight(highlights, check.get("message"), limit)
    if ae and not highlights:
        _diag_add_highlight(highlights, ae.get("message") or ae.get("error_code"), limit)
    if failure and (not failed_checks or not highlights):
        _add_group_rejection_highlights(highlights, rejection, limit)
    if not highlights:
        blk = item.get("blocking") if isinstance(item, dict) and isinstance(item.get("blocking"), dict) else {}
        _diag_add_highlight(highlights, blk.get("reason"), limit)
    headline_zh, recommended_action = _DIAG_SUMMARY_TEXT[category]
    return {
        "category": category,
        "headline_zh": headline_zh,
        "failed_highlights": highlights[:limit],
        "recommended_action": recommended_action,
    }


def build_item_diagnostic_payload(
    item,
    group_id=None,
    *,
    group_rejection=None,
    project_id="",
    project_name="",
    spec_version="",
    model_settings=None,
    recent_events=None,
    exported_at=None,
) -> dict:
    """Pure in-memory diagnostic whitelist payload (callers scrub secrets)."""
    artifact = _diagnostic_artifact(item)
    failed_checks = [copy.deepcopy(c) for c in _diagnostic_failed_checks(item)]
    per_results, run_log, _errors = _extract_replay_payload(item)
    files_out = []
    for entry in artifact.get("files") or []:
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        raw_bytes = entry.get("bytes")
        if not isinstance(raw_bytes, int):
            text = entry.get("text")
            raw_bytes = len(text.encode("utf-8")) if isinstance(text, str) else 0
        files_out.append({
            "path": str(entry.get("path") or ""),
            "sha256": str(entry.get("sha256") or ""),
            "bytes": raw_bytes,
        })
    repair = artifact.get("repair") if isinstance(artifact.get("repair"), (dict, list)) else None
    if repair is None:
        for check in failed_checks:
            if str(check.get("check_id") or "").strip().upper() == "REPAIR.PATCH.V1":
                if isinstance(check.get("evidence"), (dict, list)):
                    repair = check["evidence"]
                    break
    checklist_raw = (item or {}).get("qa_final_rework_checklist")
    checklist_text = ""
    if isinstance(checklist_raw, dict):
        checklist_text = str(checklist_raw.get("text") or "").strip()
    elif checklist_raw is not None:
        checklist_text = str(checklist_raw).strip()
    return {
        "ok": True,
        "project_id": str(project_id or ""),
        "project_name": str(project_name or project_id or ""),
        "spec_version": str(spec_version or ""),
        "item_id": str((item or {}).get("task_id") or ""),
        "group_id": str(group_id or ""),
        "state": str((item or {}).get("state") or ""),
        "discipline": str((item or {}).get("discipline") or ""),
        "model_settings": copy.deepcopy(model_settings) if isinstance(model_settings, dict) else {},
        "diagnostic_summary": build_item_diagnostic_summary(
            item, max_highlights=3, group_rejection=group_rejection
        ),
        "failed_checks": failed_checks,
        "per_scenario_results": copy.deepcopy(per_results),
        "run_log": run_log,
        "repair": copy.deepcopy(repair) if repair is not None else None,
        "qa_final_rework_checklist": checklist_text,
        "files": files_out,
        "recent_events": copy.deepcopy(list(recent_events or [])),
        "exported_at": str(exported_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
    }


class _ServiceReviewMixin:
    """Item state machine, human approval/parking, baseline rebinding, restore_version, and rework adjudication."""

    @staticmethod
    def _can_claim(group, item):
        claimable = item["state"] in {"QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"} or (
            item["state"] == "EXECUTING" and (item.get("claim") or {}).get("expires_at", 0) <= time.time()
        )
        return (
            claimable and not group.get("release_rework_receipt")
            and not _svc().ExecutionService._criteria_change_pending(group, item["task_id"])
            and not group.get("abandoned") and not group.get("pending_review")
            and not group.get("rework_stop") and not group["delivery"]
            and all(group["items"][dep]["state"] == "APPROVED" for dep in item["depends_on"])
        )

    def _transition(self, db, key, group, item, target, actor, **extra):
        previous = item["state"]
        item["state"] = target
        if target == "PENDING_GOD":
            item["pending_since"] = time.time()
        elif previous == "PENDING_GOD":
            item.pop("pending_since", None)
        item["state_revision"] += 1
        version = item["versions"][-1] if item["versions"] else {}
        self._emit(db, key, group, "artifact_state_changed", {
            "task_id": item["task_id"], "from_state": previous, "to_state": target,
            "state_revision": item["state_revision"], "artifact_version": version.get("version"),
            "sha256": version.get("sha256"), "god_reject_count": item["god_reject_count"],
            "machine_gap_count": item["machine_gap_count"], **extra,
        }, actor=actor)

    @staticmethod
    def _approval_audit(body, action):
        """区分人工审批与经显式授权的自动审批（清单第 12 项）。

        返回 (approval_mode, approval_source, actor)。缺省 approval_mode
        为 human（前端人工批准/打回/撤销路径不变，actor=human_director）；
        auto 只允许 approve/retryround，且必须带非空 approval_source
        说明授权来源（如 explicit_request:approve_pending 或配置键名），
        actor 记 auto_approver，绝不冒充 human_director。reject/revoke/
        abandongroup 等人工裁决不接受 auto。
        """
        mode = body.get("approval_mode") or "human"
        require(mode in {"human", "auto", "operator"},
                "approval_mode 只能是 human、auto 或 operator。")
        source = body.get("approval_source")
        if mode == "operator":
            # 运营裁决通道（2026-12-21）：收敛硬闸/NO_VERDICT 挂起的正式出口之一。
            # 与 auto 的区别：auto 是 approve_pending 批量自动通过，永不得重开硬闸挂起；
            # operator 是运营方在负责人显式授权（如限定尝试次数续跑）下逐项裁决，
            # 必须带 approval_source 说明授权出处，actor 记 operator_auto_approver，
            # 绝不冒充 human_director。只允许 retryround，不允许 approve/abandon。
            require(action == "retryround",
                    "运营裁决只适用于 retryround 解挂，approve/abandongroup 不能走 operator。")
            require(isinstance(source, str) and 0 < len(source.strip()) <= 256,
                    "运营裁决需要显式授权来源 approval_source。")
            return "operator", source.strip(), "operator_auto_approver"
        if mode == "auto":
            require(action in {"approve", "retryround"},
                    "自动审批只适用于 approve/retryround，人工裁决不能走 auto。")
            require(isinstance(source, str) and 0 < len(source.strip()) <= 256,
                    "自动审批需要显式授权来源 approval_source。")
            return "auto", source.strip(), "auto_approver"
        require(source is None or (isinstance(source, str) and len(source.strip()) <= 256),
                "approval_source 格式无效。")
        return "human", (source.strip() if isinstance(source, str) and source.strip() else "manual"), "human_director"

    def _item_action(self, db, key, plan, group, session, bundle, action, body, *, roster=None, checked_ai=None):
        task_id = body.get("task_id")
        item = group["items"].get(task_id) if isinstance(task_id, str) else None
        require(item is not None and not group["delivery"] and not group.get("pending_review"), "执行子项不存在或任务包已锁定。")
        revision = body.get("expected_revision")
        require(type(revision) is int and item["state_revision"] == revision, "子项已变化，请刷新后重试。")
        if action == "claim":
            require(self._can_claim(group, item), "前置审批未完成，或子项已有有效领取。")
            # autorun 重试计数只为可重试失败消耗：SCREEN_REJECTED 是机器
            # 初审打回（重做即重试）；QUEUED/REJECTED_BY_GOD 须 last_ai_error
            # 明确 retryable。不可重试错误即使调用方误标 autorun_retry，
            # 也不消耗重试次数（清单第 11 项）。
            last_error = item.get("last_ai_error")
            retryable_failure = item["state"] == "SCREEN_REJECTED" or (
                isinstance(last_error, dict) and bool(last_error.get("retryable"))
                # NO_VERDICT 机器失败不计返工/重试次数：其重试上限由
                # machine_failure_streak 独立封顶并挂起待人工。
                and last_error.get("verdict") != VERDICT_NO_VERDICT)
            item["generation"] += 1
            if body.get("autorun_retry") and retryable_failure:
                item["autorun_retry_count"] = int(item.get("autorun_retry_count") or 0) + 1
            item["claim"] = {
                "generation": item["generation"], "token": str(uuid4()),
                **({"strategy": "rebuild_sys"} if body.get("rebuild_sys") else {}),
                "expires_at": time.time() + _svc().CLAIM_SECONDS,
                # Bind the claim to the authorization generation/epoch it was
                # issued under; revoke or re-dispatch invalidates it.
                "authorization_generation": int(plan.get("authorization_generation") or 0),
                "authorization_epoch": int(group.get("authorization_epoch") or 1),
                "authorization_id": group["manifest"]["authorization_id"],
            }
            self._emit(db, key, group, "item_authorized", {
                "task_id": task_id, "write_scope": item["write_scope"],
                "source_task_id": item["source_task_id"], "generation": item["generation"],
                "previous_feedback": _item_previous_feedback_with_checklist(item),
                **({"strategy": "rebuild_sys"} if item["claim"].get("strategy") else {}),
            }, "orchestrator", "orchestrator")
            self._transition(db, key, group, item, "EXECUTING", "deterministic_mock", generation=item["generation"])
        elif action == "submit":
            claim = item["claim"]
            if item["state"] != "EXECUTING" or not claim:
                # 已被他人提交/打回，或本次执行被回收后重新领取。
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "子项已不在执行中：本次领取凭证已被他人提交、回收或替换。",
                    {
                        "reason": "claim_replaced",
                        "task_id": task_id,
                        "item_state": item["state"],
                        "has_claim": bool(claim),
                    },
                )
            if claim["generation"] != body.get("generation") or claim["token"] != body.get("claim_token"):
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "领取凭证已被替换：其他执行者重新领取了该子项。",
                    {
                        "reason": "claim_replaced",
                        "task_id": task_id,
                        "claim_generation": claim["generation"],
                        "expected_generation": body.get("generation"),
                    },
                )
            if (int(claim.get("authorization_generation") or 0)
                    != int(plan.get("authorization_generation") or 0)
                    or int(claim.get("authorization_epoch") or 1)
                    != int(group.get("authorization_epoch") or 1)
                    or claim.get("authorization_id", group["manifest"]["authorization_id"])
                    != group["manifest"]["authorization_id"]):
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "领取凭证属于已撤销/已被替换的旧授权世代，不能再提交。",
                    {
                        "reason": "authorization_generation_mismatch",
                        "task_id": task_id,
                        "claim_authorization_generation": claim.get("authorization_generation"),
                        "authorization_generation": plan.get("authorization_generation"),
                    },
                )
            if claim["expires_at"] <= time.time():
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "领取凭证已过期：本次执行耗时超过领取有效期，请重新领取后再提交。",
                    {
                        "reason": "claim_expired",
                        "task_id": task_id,
                        "claim_seconds": _svc().CLAIM_SECONDS,
                        "expired_by_seconds": round(time.time() - claim["expires_at"], 2),
                    },
                )
            budget = self._capacity(db, session, plan)["budget"]
            input_sha = artifact_input(group, item)
            if roster is not None:
                return {
                    "roster": roster, "item": item, "group": group, "budget": budget,
                    "input_sha256": input_sha,
                    "state_root": str(getattr(self, "state_root", "") or ""),
                }
            if checked_ai is not None:
                require(input_sha == checked_ai["input_sha256"], "上游产物已变化，请重新生成。")
                artifact = checked_ai["artifact"]
            else:
                artifact = self._produce(session, bundle, group, item, budget)
            if checked_ai is None or artifact.get("worker_mode") == "mock":
                plan["mock_submissions"] = plan.get("mock_submissions", 0) + 1
            artifact["input_sha256"] = input_sha
            artifact["generation"] = claim["generation"]
            item["versions"].append(artifact)
            override_applied = item.pop("next_round_model_override", None)
            if override_applied:
                override_model_id = (
                    override_applied.strip()
                    if isinstance(override_applied, str)
                    else str((override_applied or {}).get("model_id") or "").strip()
                )
                existing_override = artifact.get("model_override") if isinstance(artifact.get("model_override"), dict) else {}
                override_audit = {**existing_override, "model_id": override_model_id}
                artifact["model_override"] = override_audit
                self._emit(
                    db, key, group, "model_override_applied",
                    {
                        "task_id": task_id,
                        "artifact_version": artifact.get("version"),
                        "artifact_sha256": artifact.get("sha256"),
                        "model_id": override_model_id,
                        "model_override": override_audit,
                    },
                    actor="execution",
                )
            repair_event = artifact.get("repair")
            if isinstance(repair_event, dict) and repair_event.get("enabled"):
                # R-03 审计事件：无论修复通过（repaired）、无需修复（not_needed）还是
                # 确定停因升级（escalated），都在版本入库的同一事务里留痕，重送幂等
                # 命中同一版本时不会重复发事件。
                rounds = repair_event.get("rounds") or []
                self._emit(
                    db, key, group, "repair_round",
                    {
                        "task_id": item["task_id"],
                        "artifact_version": artifact.get("version"),
                        "generation": claim["generation"],
                        "artifact_sha256": artifact.get("sha256"),
                        "outcome": repair_event.get("outcome"),
                        "stop_reason": repair_event.get("stop_reason"),
                        "escalation": repair_event.get("escalation"),
                        "authorized_files": sorted({
                            path for record in rounds for path in (record.get("authorized_files") or [])
                        }),
                        "changed_files": [
                            entry for record in rounds for entry in (record.get("changed_files") or [])
                        ],
                        "rounds": rounds,
                        "calls": repair_event.get("calls"),
                    },
                    actor="execution",
                )
            item["claim"] = None
            escalation_event = artifact.get("model_escalation")
            if isinstance(escalation_event, dict) and escalation_event:
                # 升级档证据入事件流 + 子项记录（artifact 版本内亦留一份）：
                # 含原模型/升级模型/返工次数/任务 id，拒绝升级同样留痕。
                item.setdefault("model_escalation_events", []).append(escalation_event)
                self._emit(
                    db, key, group,
                    "model_escalated" if escalation_event.get("escalated")
                    else "model_escalation_blocked",
                    {**escalation_event, "artifact_version": artifact.get("version")},
                    actor="execution",
                )
            self._transition(db, key, group, item, "SUBMITTED", artifact["producer"], generation=item["generation"])
            self._transition(db, key, group, item, "SCREENING", "execution")
            passed = all(check["result"] == "PASS" for check in artifact["checks"])
            artifact["verdict"] = VERDICT_PASS if passed else VERDICT_REJECT
            if not passed:
                item["machine_gap_count"] += 1
                item["machine_failure_streak"] = 0
                failed_checks = [c for c in artifact["checks"] if c["result"] != "PASS"]
                history = item.setdefault("failure_fingerprints", [])
                failure_fp = _svc().failure_fingerprint(
                    error_code="SCREEN_REJECTED",
                    failed_check_ids=[c.get("check_id") for c in failed_checks],
                    message=" · ".join(
                        _check_failure_reason(c) for c in failed_checks),
                )
                history.append({
                    "fingerprint": failure_fp,
                    "artifact_sha256": artifact.get("sha256"),
                    "source": "screen_rejected",
                    "at": _svc().utc_now_iso(),
                })
                del history[:-8]
                failure_text = " · ".join(
                    reason
                    for reason in (
                        _check_failure_reason(check)
                        for check in artifact["checks"]
                        if check["result"] != "PASS"
                    )
                    if reason
                )
                _check_summary = _summarize_rework_checks(
                    artifact["checks"], error_code="SCREEN_REJECTED"
                )
                ledger_entry = {
                    "kind": "screen_rejected",
                    "failure_category": _check_summary.get("failure_category")
                    or "SCREEN_REJECTED",
                    "failure_fingerprint": failure_fp,
                    "failed_tests": _check_summary.get("failed_tests") or [],
                    "passed_tests": _check_summary.get("passed_tests") or [],
                    "assertion_summary": (
                        failure_text
                        or _check_summary.get("assertion_summary")
                        or "共享编排 L1 确定性检查"
                    ),
                }
                if checked_ai is not None:
                    _overwrite_item_feedback(
                        item,
                        failure_text or "共享编排 L1 确定性检查",
                        ledger_entry=ledger_entry,
                    )
                else:
                    _append_rework_ledger_round(item, **ledger_entry)
            else:
                item["autorun_retry_count"] = 0
                item["machine_failure_streak"] = 0
                item["failure_fingerprints"] = []
                item.pop("last_ai_error", None)
            target = ("PENDING_GOD" if human_review(item) else "APPROVED") if passed else "SCREEN_REJECTED"
            self._transition(db, key, group, item, target, "execution", checks=artifact["checks"],
                             verdict=artifact["verdict"])
            if not passed:
                effective_roster = roster
                if effective_roster is None and db is not None:
                    try:
                        _, effective_roster = self._roster(db, key[0])
                    except Exception:
                        effective_roster = None
                effective_threshold = effective_convergence_threshold(
                    item,
                    roster=effective_roster,
                    base_threshold=_svc().CONVERGENCE_FINGERPRINT_THRESHOLD,
                )
                gate = _svc().convergence_gate(
                    item.get("failure_fingerprints"),
                    threshold=effective_threshold,
                )
                if gate:
                    # 收敛硬闸：同指纹/产物无变化连续达阈值，硬停车挂起
                    # 待人工，不再让 autorun 烧轮次（WARNING_LEVELS 不变）。
                    self._park_item_for_human(
                        db, key, group, item, kind="convergence_gate",
                        verdict=VERDICT_REJECT,
                        reason=(f"同一任务连续 {gate['threshold']} 次同错误指纹"
                                f"（{gate['gate']}）未收敛，已硬停车挂起待人工裁决。"),
                        extra={"gate": gate})
        else:
            current = item["versions"][-1] if item["versions"] else {}
            require(bool(current) and current["version"] == body.get("artifact_version")
                    and current["sha256"] == body.get("sha256"), "审批只适用于当前产物版本和摘要。")
            if action == "revoke":
                require(human_review(item) and item["state"] == "APPROVED", "只有当前人工批准可以撤销。")
            else:
                require(item["state"] == "PENDING_GOD", "只有待批件可以审批或打回。")
            feedback = str(body.get("reason", "")).strip()
            require(action != "reject" or feedback, "请填写打回原因。")
            require(len(feedback) <= 2000, "审批说明最多 2000 字。")
            approval_mode, approval_source, approval_actor = self._approval_audit(body, action)
            _overwrite_item_feedback(
                item,
                feedback,
                ledger_entry=(
                    {
                        "kind": "human_reject",
                        "failure_category": "human_reject",
                        "failed_tests": [],
                        "passed_tests": _item_latest_passed_tests(item),
                        "assertion_summary": feedback,
                    }
                    if action == "reject"
                    else None
                ),
                record_ledger=(action == "reject"),
            )
            item["autorun_retry_count"] = 0
            if action == "reject":
                item.pop("last_ai_error", None)
            if action == "approve":
                item["last_approval"] = {
                    "approval_mode": approval_mode,
                    "approval_source": approval_source,
                    "actor": approval_actor,
                    "at": _svc().utc_now_iso(),
                    "artifact_version": current["version"],
                    "sha256": current["sha256"],
                    "reason": feedback,
                }
            target = {"approve": "APPROVED", "reject": "REJECTED_BY_GOD", "revoke": "PENDING_GOD"}[action]
            self._transition(db, key, group, item, target, approval_actor, reason=feedback,
                             approval_mode=approval_mode, approval_source=approval_source)
            if action in {"reject", "revoke"}:
                # Rework decision: old QA-FINAL (same head) must not release.
                plan["rework_generation"] = int(plan.get("rework_generation") or 0) + 1
                self._queue_total_rework_invalidation(
                    key, feedback or f"人工{action} {task_id}")
            if action == "reject":
                self._record_human_reject(db, key, plan, group, session, item)
            if action == "revoke":
                self._invalidate_dependents(db, key, group, item)
                self._invalidate_candidate(db, key, group)
        group["state_revision"] += 1

    def _invalidate_candidate(self, db, key, group):
        candidate = group["candidate"]
        if candidate:
            self._emit(db, key, group, "candidate_invalidated", {"candidate_id": candidate["candidate_id"]})
            group["candidate"] = group["delivery"] = None

    def _invalidate_dependents(self, db, key, group, item):
        edges = {tid: entry["downstream_intra"] for tid, entry in group["items"].items()}
        for tid in sorted(downstream(item["task_id"], edges)):
            dependent = group["items"][tid]
            if dependent["state"] not in {"QUEUED", "WAITING_DISPOSITION"}:
                dependent["claim"] = None
                self._transition(db, key, group, dependent, "QUEUED", "execution", invalidated_by=item["task_id"])

    def _park_item_for_human(self, db, key, group, item, *, kind, verdict,
                             reason, extra=None):
        """挂起待人工：复用 WAITING_DISPOSITION + blocking 人工关口。

        NO_VERDICT（机器失败重试耗尽）与收敛硬闸共用此出口；人工经
        retryround/abandongroup 裁决（auto 仅显式授权，默认人工关口开）。
        不计 god/machine 返工计数、不改 feedback——挂起不是打回。
        """
        block = {
            "block_id": str(uuid4()),
            "task_id": item["task_id"],
            "kind": kind,
            "verdict": verdict,
            "level": 3,
            "round": item.get("reject_round", 1),
            "round_rejects": item.get("round_rejects", 0),
            "reason": reason,
            "task_blocked": True,
            "blocked_since": _svc().utc_now_iso(),
            "affected_items": [item["task_id"]],
            "affected_tasks": [],
            "affected_groups": [group["group_id"]],
            **(extra or {}),
        }
        item["blocking"] = block
        item["claim"] = None
        self._transition(db, key, group, item, "WAITING_DISPOSITION",
                         "execution", verdict=verdict, park_kind=kind)
        self._emit(db, key, group, "item_parked_for_human", dict(block))
        return block

    def park_retry_exhausted_item(
        self,
        session,
        group_id: str,
        task_id: str,
        *,
        max_item_retries: int,
        reason: str,
    ) -> bool:
        """将连续自动重试耗尽的子项正式落库挂起为 WAITING_DISPOSITION（kind=retry_exhausted）。

        幂等：若子项已处于 WAITING_DISPOSITION / APPROVED / ABANDONED 或存在有效领取，返回 False。
        人工可通过 retryround / abandongroup / reset_autorun_retries 解挂。
        """
        key = (session.project_id, session.spec_version)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = self._load(db, key)
            if not plan:
                return False
            group = (plan.get("dispatched") or {}).get(group_id)
            if (
                not isinstance(group, dict)
                or group.get("delivery")
                or group.get("pending_review")
                or group.get("abandoned")
            ):
                return False
            item = (group.get("items") or {}).get(task_id)
            if not isinstance(item, dict):
                return False
            if item.get("state") not in {"QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"}:
                return False
            if self._claim_live(item, time.time()):
                return False
            retries_used = int(item.get("autorun_retry_count") or 0)
            self._park_item_for_human(
                db,
                key,
                group,
                item,
                kind="retry_exhausted",
                verdict=VERDICT_REJECT,
                reason=(
                    str(reason or "").strip()[:2000]
                    or f"子项 {task_id} 连续失败已达自动重试上限 {max_item_retries}，已挂起等待人工裁决。"
                ),
                extra={
                    "max_item_retries": int(max_item_retries),
                    "autorun_retry_count": retries_used,
                },
            )
            group["state_revision"] = int(group.get("state_revision") or 0) + 1
            self._save(db, key, plan)
            return True

    def _record_human_reject(self, db, key, plan, group, session, item):
        item["round_rejects"] = item.get("round_rejects", item["god_reject_count"]) + 1
        item["god_reject_count"] += 1
        count = item["round_rejects"]
        level = WARNING_LEVELS.get(min(count, 7))
        if level is None:
            return
        affected_items, affected_tasks, affected_groups = impacted(plan, session, group, item)
        warning = {
            "task_id": item["task_id"], "level": level, "round": item.get("reject_round", 1),
            "round_rejects": count, "ledger_seq": item["god_reject_count"],
            "god_reject_count": item["god_reject_count"], "reason": _feedback_text(item.get("feedback")),
            "task_blocked": level == 3, "affected_items": affected_items,
            "affected_tasks": affected_tasks, "affected_groups": affected_groups,
        }
        if level == 3:
            warning.update(
                kind="total_rework_exhausted",
                verdict=VERDICT_REJECT,
                block_id=str(uuid4()),
                blocked_since=_svc().utc_now_iso(),
                blocked_artifact_ids=[item["task_id"]],
                freeze_due_at=time.time() + self.freeze_seconds,
            )
            item["blocking"] = dict(warning)
            self._transition(db, key, group, item, "WAITING_DISPOSITION", "execution")
        self._emit(db, key, group, "delay_warning", warning)
        # 警告升级命中：顺带检查调度压力，超限则自动发 E12 压力报告
        # （失败不中断打回流程，见 _maybe_emit_schedule_pressure）。
        self._maybe_emit_schedule_pressure(
            db, key, session, plan, trigger="delay_warning",
            note=f"auto:delay_warning level={level} task={item['task_id']}",
        )

    def _rebind_baseline(self, db, key, session, group, action, body):
        """Pending reviews consume the old candidate in resolve in this same transaction."""
        revision = body.get("expected_revision")
        require(type(revision) is int and revision == group["state_revision"], "执行组已变化，请刷新后重试。")
        require(body.get("confirm_rebind") is True, "需要运营明确确认重绑基线。")
        mode, source, actor = self._approval_audit(body, action)
        reason = body.get("reason")
        require(isinstance(reason, str) and 0 < len(reason.strip()) <= 2000, "请填写重绑原因（最多 2000 字）。")
        target = _svc().integration_baseline(session)
        require(body.get("old_baseline") == group["baseline"] and body.get("new_baseline") == target,
                "重绑基线摘要已变化，请刷新后重新确认。")
        if action == "rebind_baseline":
            require(not group.get("pending_review"), "待裁决时请随 resolve 确认重绑。")
            require(not group.get("delivery"), "已交付执行组不能直接重绑。")
        # Remote execution checks the context digest on subsequent commands.
        # Keep the E1 authorization and its narrowed write scopes intact.
        context_change = {}
        if group.get("remote_context_sha256") or group.get("v2_remote_grant"):
            context_change = {
                "old_remote_context_sha256": group.get("remote_context_sha256"),
                "new_remote_context_sha256": self._remote_context(session),
            }
            group["remote_context_sha256"] = context_change["new_remote_context_sha256"]
        self._emit(db, key, group, "baseline_rebound", {
            **context_change,
            "old_baseline": group["baseline"], "new_baseline": target,
            "reason": reason.strip(), "command_id": body["command_id"], "action": action,
            "state_revision": revision, "approval_mode": mode, "approval_source": source,
            "review_id": (group.get("pending_review") or {}).get("review_id"),
            "candidate_id": (group.get("candidate") or {}).get("candidate_id"),
        }, actor=actor)
        group["baseline"] = target

    def _reset_autorun_retries(self, db, key, group, body):
        """正式重置子项 autorun 连续失败重试计数（解重试上限死锁）。

        背景：模型超时等可重试失败把子项打回 QUEUED 并保留 last_ai_error，
        autorun 每 claim 一次 autorun_retry_count +1，达上限后停止 claim；
        此时无 pending_review/candidate，resolve/reject/retryround 都不
        适用，计数又只在成功/打回时清零——新一轮运行或换模型后也永远
        claim 不了。本命令是该状态的正式出口：新一轮脚本运行 / 模型配置
        变更时由操作方显式下发（带 reason 留痕），计数清零、last_ai_error
        摘除（失败原文仍在 feedback 与 ai_call_failed 事件里，生产者仍
        可见），子项回到可 claim。只允许未交付、无待裁决、未被领取且
        确有重试计数的可 claim 态子项；不改状态、不动产物与返工计数
        （machine_gap/god_reject 与升级档判定不受影响）。
        """
        revision = body.get("expected_revision")
        require(type(revision) is int and group["state_revision"] == revision,
                "执行组已变化，请刷新后重试。")
        reason = body.get("reason")
        require(isinstance(reason, str) and 0 < len(reason.strip()) <= 2000,
                "请填写重置原因（最多 2000 字）。")
        reason = reason.strip()
        task_id = body.get("task_id")
        item = group["items"].get(task_id) if isinstance(task_id, str) else None
        require(item is not None, "执行子项不存在。")
        require(not group.get("delivery") and not group.get("pending_review"),
                "任务包已交付或有待裁决打回，请先走 resolve/返工通道。")
        # NO_VERDICT / 重试耗尽挂起（WAITING_DISPOSITION + blocking.kind in (no_verdict, retry_exhausted)）
        # 同样以本命令为人工出口：服务商恢复或问题修复后由操作方显式重置解挂。
        blocking = item.get("blocking") if isinstance(item.get("blocking"), dict) else {}
        resettable_parked = (
            item.get("state") == "WAITING_DISPOSITION"
            and blocking.get("kind") in ("no_verdict", "retry_exhausted")
        )
        require((item.get("state") in {"QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"}
                 or resettable_parked)
                and not item.get("claim"),
                "只有未被领取的可重试子项可重置 autorun 计数。")
        previous = int(item.get("autorun_retry_count") or 0)
        previous_streak = int(item.get("machine_failure_streak") or 0)
        require(previous > 0 or previous_streak > 0 or resettable_parked,
                "该子项 autorun 重试计数为 0，无需重置。")
        guidance = _validate_disposition_guidance(body)
        override_model_id = _validate_override_model_value(body)
        override_record = None
        if override_model_id:
            roster = self._roster(db, key[0])[1]
            pool_entry = _model_pool_entry_for_id(
                override_model_id,
                state_root=getattr(self, "state_root", None),
            )
            override_record = validate_override_model_for_item(
                roster, item.get("discipline") or "system",
                override_model_id, pool_entry,
            )
        record = {
            "at": _svc().utc_now_iso(), "previous_count": previous,
            "previous_machine_failure_streak": previous_streak,
            "reason": reason, "actor": "human_director",
            "guidance": guidance,
            "disposition_guidance": guidance,
            **({"override_model": override_model_id} if override_model_id else {}),
        }
        item["autorun_retry_count"] = 0
        item["machine_failure_streak"] = 0
        if resettable_parked:
            item["state"] = "QUEUED"
            item.pop("blocking", None)
        item.pop("last_ai_error", None)
        if guidance:
            feedback = _feedback_list(item.get("feedback"))
            marker = f"[人工补充指导] {guidance}"
            if marker not in feedback:
                feedback.append(marker)
            _overwrite_item_feedback(item, feedback, record_ledger=False)
        if override_model_id:
            item["next_round_model_override"] = override_model_id
        item.setdefault("autorun_retry_resets", []).append(record)
        item["state_revision"] += 1
        group["state_revision"] += 1
        self._emit(db, key, group, "autorun_retries_reset",
                   {
                       "task_id": task_id, **record,
                       **({"override_audit": override_record} if override_record else {}),
                   }, actor="human_director")

    def _restore_version(self, db, key, plan, group, session, bundle, body):
        """正式回退子项到历史版本：拷贝源版本生成新版本，不调模型。

        背景：revise 多轮整包重产回归时，老大拍板回退到历史真过版（如
        QA-FINAL 真过的 v4），但正式通道只有 submit 模型生产、无 restore
        命令。本命令是该状态的正式出口：组已重开（delivery/candidate
        均未生效、无 pending_review、子项 QUEUED 或 REJECTED_BY_GOD
        且未被领取）时，把源
        版本 files/bindings 深拷贝为新版本（version=len(versions)+1），
        保留源 verification_mode/worker_model/provider 等来源字段；
        源版本必须是 real 且带 PASS 的 AI.REVIEW（绝不把 mock 产物或
        未审产物洗成 real），AI.REVIEW 不真调模型、携带源结果并在
        restored_from 标注 review_carried_from_version；确定性检查
        （L1/联调静态门/FILE.MANIFEST/落地引用）对拷贝文件按真实口径
        重跑，任一 FAIL 整单拒绝且不落新版本、不改状态。状态迁移与
        submit 成功后一致（SUBMITTED→SCREENING→APPROVED/PENDING_GOD，
        刚性/抽查规则不变），之后 candidate→deliver→receive 全走既有
        通道。expected_revision 为组 state_revision（同
        reset_autorun_retries/rework 组命令口径）；command_id 幂等由
        command() 框架统一处理。

        可选 file_overrides（path->content）：回退时只修正源版本已有
        文件（如集成测试一处期望算术），路径必须在源版本文件集内且在
        write_scope 内，否则拒绝；override 后逐文件 sha 重算，
        restored_from 记录 override_paths 及各文件前后 sha，确定性
        检查对 override 后内容重跑。
        """
        def fail(reason, message, **details):
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT", message,
                {"reason": reason, **details})

        revision = body.get("expected_revision")
        if type(revision) is not int or group["state_revision"] != revision:
            fail("restore_revision_conflict", "执行组已变化，请刷新后重试。",
                 expected_revision=revision,
                 group_state_revision=group["state_revision"])
        actor = body.get("actor")
        audit_id = body.get("audit_id")
        reason = body.get("reason")
        if not (isinstance(actor, str) and 0 < len(actor.strip()) <= 128):
            fail("restore_actor_invalid",
                 "restore_version 需要显式 actor（最多 128 字）。")
        if not (isinstance(audit_id, str) and 0 < len(audit_id.strip()) <= 128):
            fail("restore_audit_id_invalid",
                 "restore_version 需要显式 audit_id（最多 128 字）。")
        if not (isinstance(reason, str) and 0 < len(reason.strip()) <= 2000):
            fail("restore_reason_invalid",
                 "请填写回退原因（最多 2000 字）。")
        actor, audit_id, reason = actor.strip(), audit_id.strip(), reason.strip()
        task_id = body.get("task_id")
        item = group["items"].get(task_id) if isinstance(task_id, str) else None
        if item is None:
            fail("restore_task_not_found", "执行子项不存在。", task_id=task_id)
        # 前置：组已重开。delivery/candidate 仍生效或有待裁决时必须先走
        # resolve/返工通道重开，不许在生效包上直接换版本。
        if group.get("delivery") or group.get("candidate") \
                or group.get("pending_review"):
            fail("restore_group_not_reopened",
                 "任务包仍有生效 delivery/candidate 或待裁决打回，"
                 "请先重开执行组再回退版本。",
                 task_id=task_id,
                 delivery_status=(group.get("delivery") or {}).get("status"),
                 has_candidate=bool(group.get("candidate")),
                 has_pending_review=bool(group.get("pending_review")))
        # QUEUED / REJECTED_BY_GOD / WAITING_DISPOSITION 均可在未领取时恢复：
        # 总合流或审校打回进 WAITING_DISPOSITION 后，人工可直接回退到历史
        # 真实已审版本并自动解除当前阻断（写明 disposition=RESTORE_VERSION
        # 与完整审计事件），仍须通过全部确定性检查与既有送审门禁。
        was_waiting_disposition = item.get("state") == "WAITING_DISPOSITION"
        if item.get("state") not in {"QUEUED", "REJECTED_BY_GOD", "WAITING_DISPOSITION"} \
                or item.get("claim"):
            fail("restore_item_not_queued",
                 "只有 QUEUED、REJECTED_BY_GOD 或 WAITING_DISPOSITION 且未被领取的子项"
                 "可回退版本。",
                 task_id=task_id, item_state=item.get("state"),
                 has_claim=bool(item.get("claim")))
        unapproved_deps = [dep for dep in item.get("depends_on") or []
                           if group["items"][dep]["state"] != "APPROVED"]
        if unapproved_deps:
            fail("restore_dependencies_not_approved",
                 "前置子项未批准，不能回退该子项版本。",
                 task_id=task_id, unapproved_dependencies=unapproved_deps)

        source_version = body.get("source_version")
        source_sha = body.get("source_package_sha256")
        if source_version is not None and type(source_version) is not int:
            fail("restore_source_version_invalid",
                 "source_version 必须是整数版本号。", task_id=task_id)
        if source_sha is not None and not (
                isinstance(source_sha, str) and source_sha.strip()):
            fail("restore_source_sha_invalid",
                 "source_package_sha256 必须是非空字符串。", task_id=task_id)
        if source_version is None and source_sha is None:
            fail("restore_source_missing",
                 "restore_version 需要 source_version 或 "
                 "source_package_sha256（二选一）。", task_id=task_id)
        source_sha = source_sha.strip() if isinstance(source_sha, str) else None
        versions = item.get("versions") or []
        by_version = next((v for v in versions
                           if v.get("version") == source_version), None) \
            if source_version is not None else None
        by_sha = next((v for v in versions
                       if v.get("sha256") == source_sha), None) \
            if source_sha is not None else None
        if source_version is not None and by_version is None:
            fail("restore_source_not_found", "源版本不存在于该子项 versions。",
                 task_id=task_id, source_version=source_version,
                 available_versions=[v.get("version") for v in versions])
        if source_sha is not None and by_sha is None:
            fail("restore_source_not_found",
                 "source_package_sha256 不对应该子项任一历史版本。",
                 task_id=task_id, source_package_sha256=source_sha,
                 available_versions=[v.get("version") for v in versions])
        if by_version is not None and by_sha is not None \
                and by_version is not by_sha:
            fail("restore_source_mismatch",
                 "source_version 与 source_package_sha256 指向不同版本。",
                 task_id=task_id, source_version=source_version,
                 source_package_sha256=source_sha,
                 version_artifact_sha256=by_version.get("sha256"),
                 sha_version=by_sha.get("version"))
        source = by_version if by_version is not None else by_sha
        # 真实性护栏：只许回退 real 版且源 AI.REVIEW 已 PASS；mock/未审
        # 产物绝不经 restore 洗成 real（verification_mode 原样保留）。
        if source.get("verification_mode") != "real":
            fail("restore_source_not_real",
                 "源版本 verification_mode 不是 real，拒绝回退"
                 "（mock 产物不得经 restore 冒充真实证据）。",
                 task_id=task_id, source_version=source.get("version"),
                 verification_mode=source.get("verification_mode"))
        source_checks = source.get("checks") or []
        reviews = [c for c in source_checks
                   if isinstance(c, dict) and c.get("check_id") == "AI.REVIEW.v1"]
        if not reviews or reviews[-1].get("result") != "PASS":
            fail("restore_review_not_passed",
                 "源版本没有 PASS 的 AI.REVIEW 结果，拒绝携带回退。",
                 task_id=task_id, source_version=source.get("version"),
                 review_result=reviews[-1].get("result") if reviews else None)

        # 源文件校验：写域内、路径不重复、逐文件 sha 与版本记录一致、
        # 版本 artifact sha 与文件清单摘要一致。
        source_files = source.get("files")
        if not isinstance(source_files, list) or not source_files:
            fail("restore_source_files_invalid", "源版本文件清单为空或无效。",
                 task_id=task_id, source_version=source.get("version"))
        blob_store = getattr(self.remote, "blob_store", None)
        declared, seen_paths = {}, set()
        for entry in source_files:
            path = entry.get("path") if isinstance(entry, dict) else None
            recorded_sha = entry.get("sha256") if isinstance(entry, dict) else None
            if not isinstance(path, str) or not isinstance(recorded_sha, str) \
                    or path.casefold() in seen_paths:
                fail("restore_source_files_invalid",
                     "源版本文件清单含无效或重复路径。",
                     task_id=task_id, path=path if isinstance(path, str) else None)
            seen_paths.add(path.casefold())
            if not is_path_allowed(path, item["write_scope"]):
                fail("restore_file_out_of_scope",
                     "源版本文件超出子项写域，拒绝回退。",
                     task_id=task_id, path=path,
                     write_scope=list(item["write_scope"]))
            try:
                raw = _svc().artifact_bytes(entry, blob_store=blob_store)
                canonical = canonical_content_bytes(Path(path), raw)
            except Exception as exc:
                fail("restore_file_unreadable",
                     f"源版本文件内容不可读：{path}（{type(exc).__name__}）。",
                     task_id=task_id, path=path)
            actual_sha = hashlib.sha256(canonical).hexdigest()
            if actual_sha != recorded_sha:
                fail("restore_file_sha_mismatch",
                     "源版本文件 sha 与版本记录不一致，拒绝回退。",
                     task_id=task_id, path=path,
                     recorded_sha256=recorded_sha, actual_sha256=actual_sha)
            declared[path] = recorded_sha
        if stable_json_sha256(declared) != source.get("sha256"):
            fail("restore_artifact_sha_mismatch",
                 "源版本 artifact sha 与文件清单摘要不一致，拒绝回退。",
                 task_id=task_id, source_version=source.get("version"),
                 artifact_sha256=source.get("sha256"))

        # file_overrides 护栏：只能改源版本已有且写域内的文件。
        overrides = body.get("file_overrides")
        if overrides is None:
            overrides = {}
        if not isinstance(overrides, dict) or not all(
                isinstance(p, str) and isinstance(c, str)
                for p, c in overrides.items()):
            fail("restore_overrides_invalid",
                 "file_overrides 必须是 path->content 字符串映射。",
                 task_id=task_id)
        for path in overrides:
            if path not in declared or not is_path_allowed(path, item["write_scope"]):
                fail("restore_override_path_invalid",
                     "file_overrides 路径必须是源版本已有文件且在写域内。",
                     task_id=task_id, path=path,
                     source_paths=sorted(declared))
        new_files = copy.deepcopy(source_files)
        override_records = []
        for path in sorted(overrides):
            try:
                raw = canonical_content_bytes(
                    Path(path), overrides[path].encode("utf-8"))
            except Exception as exc:
                fail("restore_override_content_invalid",
                     f"file_overrides 内容无法编码：{path}"
                     f"（{type(exc).__name__}）。",
                     task_id=task_id, path=path)
            new_sha = hashlib.sha256(raw).hexdigest()
            index = next(i for i, f in enumerate(new_files)
                         if f["path"] == path)
            new_files[index] = _svc().artifact_file(path, new_sha, raw)
            override_records.append({
                "path": path, "before_sha256": declared[path],
                "after_sha256": new_sha})
        restored = {"files": new_files}
        changes = _svc()._normalize_sys_artifact(
            session.tasks.get(item["source_task_id"]), bundle, restored, blob_store, session=session)
        declared_new = {f["path"]: f["sha256"] for f in new_files}
        bindings = copy.deepcopy(source.get("bindings") or [])
        new_version = len(versions) + 1

        checks = self._restore_deterministic_checks(
            session, bundle, group, item, new_files, bindings, new_version,
            published_plan=plan.get("published_plan"), restoring=True)
        failed = [c for c in checks if c["result"] != "PASS"]
        if failed:
            fail("restore_checks_failed",
                 "回退版本确定性检查未通过，拒绝恢复（未落新版本）。",
                 task_id=task_id, source_version=source.get("version"),
                 failed_checks=[{
                     "check_id": c["check_id"], "result": c["result"],
                     "detail": c.get("detail"),
                     **({"failed_checks": c["evidence"]["failed_checks"]}
                        if isinstance(c.get("evidence"), dict)
                        and c["evidence"].get("failed_checks") else {}),
                     **({"violations": c["evidence"]["violations"]}
                        if isinstance(c.get("evidence"), dict)
                        and c["evidence"].get("violations") else {}),
                 } for c in failed])
        carried_review = copy.deepcopy(reviews[-1])
        evidence = carried_review.get("evidence")
        if not isinstance(evidence, dict):
            evidence = {}
            carried_review["evidence"] = evidence
        evidence["carried_from_version"] = source.get("version")
        evidence["restore_audit_id"] = audit_id
        if override_records:
            evidence["override_paths"] = [r["path"] for r in override_records]
        checks.append(carried_review)

        restored_from = {
            "version": source.get("version"),
            "artifact_sha256": source.get("sha256"),
            "audit_id": audit_id, "reason": reason, "actor": actor,
            "review_carried_from_version": source.get("version"),
            "override_paths": [r["path"] for r in override_records],
            "overrides": override_records,
            "restored_at": _svc().utc_now_iso(),
        }
        if isinstance(source.get("restored_from"), dict):
            restored_from["previous_restored_from"] = copy.deepcopy(
                source["restored_from"])
        artifact = copy.deepcopy(source)
        if changes:
            artifact.setdefault("sys_input_normalizations", []).extend(changes)
        artifact.update(
            version=new_version,
            sha256=stable_json_sha256(declared_new),
            files=new_files, bindings=bindings, checks=checks,
            created_at=_svc().utc_now_iso(),
            input_sha256=artifact_input(group, item),
            generation=item.get("generation"),
            verification_mode="real",
            restored_from=restored_from,
        )
        item["versions"].append(artifact)
        item["claim"] = None
        item["autorun_retry_count"] = 0
        item["machine_failure_streak"] = 0
        item["failure_fingerprints"] = []
        item.pop("last_ai_error", None)
        active_block = (
            item.get("blocking")
            if isinstance(item.get("blocking"), dict)
            and not item["blocking"].get("resolved_at")
            else None
        )
        if active_block is not None:
            active_block.update(
                resolved_at=_svc().utc_now_iso(),
                disposition="RESTORE_VERSION",
                disposition_reason=reason,
                disposition_by=actor,
                restored_from_version=source.get("version"),
                restored_to_version=new_version,
                restore_audit_id=audit_id,
            )
            item.setdefault("blocking_history", []).append(dict(active_block))
            self._emit(db, key, group, "god_disposition", dict(active_block), actor=actor)
            if active_block.get("frozen_at"):
                self._emit(
                    db, key, group, "downstream_frozen",
                    {**active_block, "downstream_frozen": False},
                )
        if isinstance(group.get("blockers"), list):
            group["blockers"] = [tid for tid in group["blockers"] if tid != task_id]
        self._emit(db, key, group, "artifact_restored", {
            "task_id": task_id, "source_version": source.get("version"),
            "artifact_version": new_version,
            "artifact_sha256": artifact["sha256"],
            "source_artifact_sha256": source.get("sha256"),
            "audit_id": audit_id, "reason": reason, "actor": actor,
            "verification_mode": "real",
            "review_carried_from_version": source.get("version"),
            "override_paths": restored_from["override_paths"],
            "overrides": override_records,
            **({"resolved_waiting_disposition": True} if was_waiting_disposition else {}),
        }, actor=actor)
        self._transition(db, key, group, item, "SUBMITTED", actor,
                         restored_from_version=source.get("version"),
                         audit_id=audit_id)
        self._transition(db, key, group, item, "SCREENING", "execution")
        target = "PENDING_GOD" if human_review(item) else "APPROVED"
        self._transition(db, key, group, item, target, "execution",
                         checks=checks)
        group["state_revision"] += 1

    def _restore_deterministic_checks(self, session, bundle, group, item,
                                      files, bindings, new_version, *, published_plan=None, restoring=False):
        """restore 时对拷贝（及 override 后）文件重跑 submit 路径的非 AI 检查。

        与 _produce 同口径：非 derived 跑 L1（真实口径 is_mock_mode=False，
        SYS 补权威回放器）；derived/带 bindings 核落地引用仍指向当前
        已批版本；FILE.MANIFEST 核文件/sha/写域；INTEG-RUNTIME 加联调
        静态门。AI.REVIEW 不在此真调，由调用方携带源版本结果。
        """
        checks = []
        blob_store = getattr(self.remote, "blob_store", None)
        if not item.get("derived"):
            task = session.tasks.get(item["source_task_id"])
            if task is None:
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    "子项源任务不存在，无法重跑 L1 确定性检查。",
                    {"reason": "restore_task_missing",
                     "task_id": item["task_id"],
                     "source_task_id": item.get("source_task_id")})
            if is_integ_task(task.task_id):
                task = task.model_copy(update={"writable_paths": _integ_write_scope(
                    getattr(session.tech_profile, "engine_plugin_id", None))})
            declared = {f["path"]: f["sha256"] for f in files}
            manifest = ArtifactManifest(
                task_id=task.task_id, attempt=new_version,
                files=[ArtifactFile(path=path, sha256=sha)
                       for path, sha in declared.items()])
            with _safe_temp_dir(prefix="se-exec-restore-") as directory:
                root = Path(directory)
                for entry in files:
                    target = root / entry["path"]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(
                        _svc().artifact_bytes(entry, blob_store=blob_store))
                _svc()._stage_sys_scenarios(
                    session, bundle, task, root, published_plan=published_plan,
                    require_approved=restoring and self.integration_owner == "execution" and not self.force_mock)
                _svc().stage_l1_replay_harness(session, task, root)
                report = _svc().run_level1_checks_guarded(
                    session, bundle, task, manifest, root, list(declared),
                    is_mock_mode=False, published_plan=published_plan)
            checks.append({
                "check_id": f"{task.kind.value}.L1.v1",
                "result": "PASS" if report.passed
                and not report.manual_required else "FAIL",
                "detail": "共享编排 L1 确定性检查（restore 重跑）",
                "evidence": report.model_dump(mode="json"),
            })
        if item.get("derived") or bindings:
            errors = []
            if item.get("derived") and not bindings:
                errors.append("derived 子项源版本缺少落地引用 bindings")
            for binding in bindings:
                source_item = group["items"].get(
                    binding.get("source_task_id")) \
                    if isinstance(binding, dict) else None
                current = source_item["versions"][-1] \
                    if source_item and source_item.get("versions") else None
                current_files = {f["path"]: f["sha256"]
                                 for f in current["files"]} if current else {}
                if not current \
                        or current.get("version") != binding.get("source_version") \
                        or current.get("sha256") != binding.get("source_sha256") \
                        or not all(current_files.get(ref.get("path"))
                                   == ref.get("sha256")
                                   for ref in binding.get("references") or []):
                    errors.append(
                        "落地索引引用了过期产物："
                        f"{binding.get('source_task_id') if isinstance(binding, dict) else binding!r}")
            checks.append({
                "check_id": "SYS.LANDING.REF.v1",
                "result": "FAIL" if errors else "PASS",
                "detail": "；".join(errors) if errors
                else "已生成指向当前已批内容的运行时索引（restore 重核）",
                "evidence": bindings[0] if len(bindings) == 1 and not errors
                else {"bindings": bindings, "errors": errors},
            })
        checks.append({
            "check_id": "FILE.MANIFEST.v1", "result": "PASS",
            "detail": "已核对文件、SHA-256 与写域（restore 重跑）",
            "evidence": [{"path": f["path"], "sha256": f["sha256"]}
                         for f in files],
        })
        if is_integ_task(item.get("source_task_id")):
            static_files = []
            for entry in files:
                try:
                    text = _svc().artifact_bytes(
                        entry, blob_store=blob_store).decode("utf-8")
                except Exception:
                    text = entry.get("text")
                static_files.append({"path": entry["path"], "text": text})
            static_warnings: list = []
            violations = _integ_static_violations(
                static_files,
                system_declarations=_integ_system_declarations(session, bundle),
                engine=getattr(session.tech_profile, "engine_plugin_id", None),
                existing_paths=self._integ_existing_declaration_paths(session),
                existing_declaration_texts=self._integ_existing_declaration_texts(session),
                warnings=static_warnings,
            )
            checks.append({
                "check_id": "INTEG.RUNTIME.STATIC.v1",
                "result": "FAIL" if violations else "PASS",
                "detail": "；".join(violations) if violations else
                "联调静态门通过（必备文件/无残留/入口引用/写域/"
                "集成测试真实声明，restore 重跑）"
                + ("；告警：" + "；".join(static_warnings)
                   if static_warnings else ""),
                "evidence": {"violations": violations,
                             "warnings": static_warnings},
            })
        return checks

    def _rework_action(self, db, key, plan, group, session, action, body):
        revision = body.get("expected_revision")
        require(type(revision) is int and group["state_revision"] == revision, "执行组已变化，请刷新后重试。")
        reason = body.get("reason")
        require(isinstance(reason, str) and 0 < len(reason.strip()) <= 2000, "请填写原因或裁决说明（最多 2000 字）。")
        reason = reason.strip()
        if action in {"retryround", "abandongroup"}:
            task_id = body.get("task_id")
            item = group["items"].get(task_id) if isinstance(task_id, str) else None
            block = item.get("blocking") if item else None
            require(block and not block.get("resolved_at") and block["block_id"] == body.get("block_id"), "阻塞轮次已变化。")
            # retryround 可经显式授权自动重开（actor=auto_approver 并记录
            # 授权来源）；abandongroup 是人工裁决，auto 在此被拒绝。
            approval_mode, approval_source, approval_actor = self._approval_audit(body, action)
            # 收敛硬闸 / NO_VERDICT / 重试耗尽挂起只能人工裁决：approve_pending 的
            # auto retryround 不得自动重开，否则硬停车形同虚设、继续烧轮次。
            require(not (approval_mode == "auto"
                         and block.get("kind") in HARD_PARKED_KINDS),
                    "收敛硬闸/NO_VERDICT/重试耗尽挂起须人工裁决，自动审批不得重开。")
            guidance = ""
            override_model_id = ""
            override_record = None
            if action == "retryround":
                guidance = _validate_disposition_guidance(body)
                override_model_id = _validate_override_model_value(body)
                if override_model_id:
                    roster = self._roster(db, key[0])[1]
                    pool_entry = _model_pool_entry_for_id(
                        override_model_id,
                        state_root=getattr(self, "state_root", None),
                    )
                    override_record = validate_override_model_for_item(
                        roster, item.get("discipline") or "system",
                        override_model_id, pool_entry,
                    )
            block.update(resolved_at=_svc().utc_now_iso(), disposition="RETRY_ORIGINAL" if action == "retryround" else "ABANDON_TASK",
                         disposition_reason=reason, approval_mode=approval_mode,
                         approval_source=approval_source, disposition_by=approval_actor)
            if action == "retryround":
                block["disposition_guidance"] = guidance
                if override_model_id:
                    block["override_model"] = override_model_id
                    if override_record is not None:
                        block["override_audit"] = override_record
            item.setdefault("blocking_history", []).append(dict(block))
            self._emit(db, key, group, "god_disposition", block, actor=approval_actor)
            if block.get("frozen_at"):
                self._emit(db, key, group, "downstream_frozen", {**block, "downstream_frozen": False})
            if action == "retryround":
                existing_feedback = _feedback_list(item.get("feedback"))
                is_audit_reason = _is_default_retryround_audit_reason(reason)
                if not is_audit_reason:
                    # 自定义 reason 必须前置拼接，不得把原失败明细整条冲掉。
                    reason_entries = _feedback_list(reason)
                    feedback = reason_entries + [
                        entry for entry in existing_feedback if entry not in reason_entries
                    ]
                else:
                    feedback = [entry for entry in existing_feedback]
                if guidance:
                    guidance_marker = f"[人工补充指导] {guidance}"
                    if guidance_marker not in feedback:
                        feedback.append(guidance_marker)
                elif is_audit_reason and not feedback:
                    # 默认审计占位说明不得把有价值的失败体检 feedback 冲掉。
                    feedback = _feedback_list(reason)
                item.update(reject_round=block["round"] + 1, round_rejects=0,
                            claim=None, autorun_retry_count=0,
                            machine_failure_streak=0, failure_fingerprints=[])
                ledger_summary_parts = []
                if not is_audit_reason:
                    ledger_summary_parts.append(reason)
                if guidance:
                    ledger_summary_parts.append(guidance)
                _overwrite_item_feedback(
                    item,
                    feedback,
                    ledger_entry={
                        "kind": "human_retryround",
                        "failure_category": "human_retryround",
                        "failed_tests": [],
                        "passed_tests": _item_latest_passed_tests(item),
                        "assertion_summary": (
                            "\n".join(ledger_summary_parts).strip()
                            or "人工开启新一轮重做"
                        ),
                    },
                )
                if override_model_id:
                    item["next_round_model_override"] = override_model_id
                item.pop("last_ai_error", None)
                self._transition(db, key, group, item, "REJECTED_BY_GOD", approval_actor,
                                 new_round=item["reject_round"],
                                 approval_mode=approval_mode, approval_source=approval_source)
            else:
                group["abandoned"] = {"task_id": task_id, "block_id": block["block_id"], "reason": reason}
                self._invalidate_candidate(db, key, group)
                for entry in group["items"].values():
                    entry["claim"] = None
                    self._transition(db, key, group, entry, "ABANDONED", "human_director")
                self._emit(db, key, group, "task_abandoned", group["abandoned"], actor="human_director")
            group["state_revision"] += 1
            return

        candidate = group["candidate"]
        delivery = group["delivery"]
        require(candidate and candidate["candidate_id"] == body.get("candidate_id")
                and candidate["package_sha256"] == body.get("package_sha256"), "评审对象已变化。")
        # Legacy "orchestrator_merge" is accepted as an alias and recorded
        # under its new name "total_merge" (scheme §3.3).
        scope = normalize_scope(body.get("scope"))
        task_id, evidence = body.get("target_task_id"), body.get("evidence")
        require(evidence is None or isinstance(evidence, str) and len(evidence) <= 512, "证据引用格式无效。")
        require(scope in (None, "", *REWORK_SCOPES), "判责范围无效。")
        if scope == "item":
            require(isinstance(task_id, str) and task_id in candidate["items"], "候选包没有该子项。")
        else:
            task_id = None
        resolve_override_id = ""
        resolve_override_record = None
        if action == "resolve":
            resolve_override_id = _validate_override_model_value(body)
            if resolve_override_id:
                require(
                    scope == "item"
                    and isinstance(task_id, str)
                    and task_id in (group.get("items") or {}),
                    "override_model 只能用于单子项返工。",
                )
                override_item = group["items"][task_id]
                roster = self._roster(db, key[0])[1]
                pool_entry = _model_pool_entry_for_id(
                    resolve_override_id,
                    state_root=getattr(self, "state_root", None),
                )
                resolve_override_record = validate_override_model_for_item(
                    roster,
                    override_item.get("discipline") or "system",
                    resolve_override_id,
                    pool_entry,
                )
        if action == "resolve":
            pending = group.get("pending_review")
            require(pending and pending["review_id"] == body.get("review_id"), "待裁决的打回记录已变化。")
            require(scope in REWORK_SCOPES, "请明确裁定责任范围。")
            order = {**pending, "resolution_reason": reason, "confirmed_by": "human_director"}
            if resolve_override_id:
                order["override_model"] = resolve_override_id
                if resolve_override_record is not None:
                    order["override_audit"] = resolve_override_record
            group["pending_review"] = None
            decided = True
        else:
            require(not group.get("pending_review"), "已有待人工裁决的打回记录。")
            if action == "rejectpackage":
                require(not delivery, "任务包已完成终验。")
            elif action == "total_reject":
                # Internal action (not routed from command): the total merger
                # bounced this package; delivery is TECH_REJECTED and the
                # adjudication proposal was built from its failure evidence.
                require(delivery and delivery["status"] == "TECH_REJECTED", "总合流退回记录已变化。")
            else:
                require(delivery and delivery["status"] == "TECH_ACCEPTED" and not delivery.get("promotion_pending")
                        and delivery["candidate_commit"] == body.get("integration_commit")
                        and delivery["integration_base"] == body.get("integration_base"), "里程碑候选回执已变化。")
            payload = {"stage": action, "reason": reason, "candidate_id": candidate["candidate_id"],
                       "package_sha256": candidate["package_sha256"], "proposed_scope": scope,
                       "proposed_task_id": task_id, "proposed_evidence": evidence,
                       "integration_commit": (delivery or {}).get("candidate_commit")}
            if body.get("failure_code"):
                payload["failure_code"] = body["failure_code"]
            actor = str(body.get("actor") or "human_director") if action == "total_reject" else "human_director"
            review_id = self._emit(db, key, group, "review_rejected", payload, actor=actor)
            matched = _svc().evidence_catalog(group).get(evidence)
            confidence = 0.95 if scope and matched == (scope, task_id) else 0.4
            if isinstance(body.get("confidence"), (int, float)) and not isinstance(body.get("confidence"), bool):
                confidence = max(0.0, min(1.0, float(body["confidence"])))
            order = {**payload, "review_id": review_id, "confidence": confidence, "mode": "deterministic_mock"}
            decided = confidence >= _svc().CONFIDENCE_THRESHOLD

        verdict = {**order, "verdict_id": str(uuid4()), "scope": scope, "task_id": task_id,
                   "evidence_refs": [evidence] if evidence else [],
                   "action": "REWORK" if decided else "ASK_GOD"}
        if task_id:
            verdict["reviewed_artifact"] = candidate["items"][task_id]
        group.setdefault("dispatch_orders", []).append(verdict)
        self._emit(db, key, group, "dispatch_order", verdict, actor="human_director" if action == "resolve" else "deterministic_mock")
        if decided:
            # Decided rework (any scope): bind it to the release gate so a
            # same-head QA-FINAL from before cannot pass accept_total.
            plan["rework_generation"] = int(plan.get("rework_generation") or 0) + 1
            self._queue_total_rework_invalidation(key, reason)
        if not decided:
            group["pending_review"] = order
        elif scope == TOTAL_MERGE_SCOPE:
            # Total-merger connector problem (bindings/generated/checks):
            # Bump the package revision and re-run the merge. Production is not
            # bounced (scheme §6).  Distinct from merge_itself, which is the
            # in-package merge step; both re-package with a fresh digest.
            group["package_revision"] = group.get("package_revision", group.get("merge_revision", 0)) + 1
            self._emit(db, key, group, "total_merge_notice", verdict)
            self._invalidate_candidate(db, key, group)
        elif scope == "merge_itself":
            group["package_revision"] = group.get("package_revision", group.get("merge_revision", 0)) + 1
            self._invalidate_candidate(db, key, group)
        else:
            item = group["items"][task_id]
            is_total_reject = action == "total_reject"
            ledger_entry = None
            failure_fp = ""
            if is_total_reject:
                rejection = (
                    group.get("last_total_rejection")
                    if isinstance(group.get("last_total_rejection"), dict) else {}
                )
                failure = _normalize_group_rejection(rejection)
                if not failure:
                    failure = {
                        "code": str(order.get("failure_code") or "TOTAL_MERGE_REJECTED"),
                        "detail": str(order.get("reason") or ""),
                        "evidence": {},
                    }
                ledger_entry = total_rejection_constraint_entry(
                    failure,
                    fallback_reason=str(order.get("reason") or ""),
                    kind="total_reject",
                )
                failure_fp = str(ledger_entry.get("failure_fingerprint") or "")
            else:
                ledger_entry = {
                    "kind": str(action or "rework"),
                    "failure_category": str(
                        order.get("failure_code") or action or "rework"
                    ),
                    "failed_tests": [],
                    "passed_tests": _item_latest_passed_tests(item),
                    "assertion_summary": str(order.get("reason") or ""),
                }
            _overwrite_item_feedback(item, order["reason"], ledger_entry=ledger_entry)
            if not is_total_reject:
                item["autorun_retry_count"] = 0
            item.pop("last_ai_error", None)
            item["claim"] = None
            self._transition(db, key, group, item, "REJECTED_BY_GOD", "human_director", review_id=order["review_id"])
            self._invalidate_dependents(db, key, group, item)
            self._invalidate_candidate(db, key, group)
            self._record_human_reject(db, key, plan, group, session, item)
            if resolve_override_id:
                item["next_round_model_override"] = resolve_override_id
            if is_total_reject and failure_fp:
                history = item.setdefault("failure_fingerprints", [])
                versions = item.get("versions") if isinstance(item.get("versions"), list) else []
                artifact_sha = ""
                if versions and isinstance(versions[-1], dict):
                    artifact_sha = str(versions[-1].get("sha256") or "")
                history.append({
                    "fingerprint": failure_fp,
                    "artifact_sha256": artifact_sha,
                    "source": "total_reject",
                    "at": _svc().utc_now_iso(),
                })
                del history[:-8]
                gate = _svc().convergence_gate(
                    history,
                    threshold=_svc().CONVERGENCE_FINGERPRINT_THRESHOLD,
                )
                if gate:
                    self._park_item_for_human(
                        db, key, group, item,
                        kind="convergence_gate",
                        verdict=VERDICT_REJECT,
                        reason=(
                            f"总合流连续 {gate.get('threshold', 2)} 次同错误指纹"
                            f"（{gate.get('gate')}）未收敛，已硬停车挂起待人工裁决。"
                        ),
                        extra={"gate": gate},
                    )
        group["state_revision"] += 1

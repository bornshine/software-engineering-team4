"""Standalone L3 Execution Plane runtime and HTTP/SSE server (zero orchestrator imports)."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait as futures_wait
from contextlib import closing, nullcontext
import copy
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit
import uuid
import yaml

from se_contracts.budget import BudgetGuard
from se_contracts.check_registry import build_project_check_config
from se_contracts.contracts_builder import (
    build_asset_schemas_contract,
    build_state_events_contract,
    get_task_writable_paths,
    propose_tech_profile,
)
from se_contracts.handoff import load_handoff_bundle, resolve_project_display_name
from se_contracts.hashing import stable_json_sha256
from se_contracts.limits import GROUP_REVIEW_REASON_CHARS
from se_contracts.schemas import (
    SAFE_IDENTIFIER_RE,
    AssetSchemasContract,
    BudgetState,
    HandoffBundle,
    OrchestratorError,
    ProjectState,
    SessionState,
    StateEventsContract,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
)
from se_contracts.write_scope import get_scenario_dir, is_path_allowed

from ._merger_qa_final import (
    reset_qa_final_progress_callback,
    set_qa_final_progress_callback,
)
from ._service_produce import (
    reset_execution_stage_progress_callback,
    set_execution_stage_progress_callback,
)
from .config import load_templates
from .integ_runtime import build_task as _build_integ_runtime_task
from se_contracts.release_plan import runtime_task
from .rework import HARD_PARKED_KINDS
from .remote import ExecutionSpool, HttpProtocolRemote
from .service import ExecutionService

logger = logging.getLogger("execution_plane.server")
_DISCONNECT_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
_AUTORUN_LOCK_REGISTRY_GUARD = threading.Lock()
# R-01 跨组链式自动推进的默认终态/重放缓存上限（详见 docs/r01_autorun_chain.md）。
# 链式自动推进只把「已激活」视为可继续的终态；TECH_ACCEPTED / DELIVERED 仍处于
# 人工激活门或 L2 交接边界，TECH_REJECTED 是失败终态，均不可配置为可继续终态。
_AUTORUN_CHAIN_TERMINAL_STATUSES = ("MILESTONE_ACTIVE",)
_AUTORUN_CHAIN_REPLAY_LIMIT = 64
_AUTORUN_PAUSED_STOP_DETAIL = (
    "当前项目处于暂停态（paused），请先点击「▶ 恢复执行」后再推进或返工。"
)
_EVIDENCE_LOG_FILENAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.(?:log|txt)$"
)
_EVIDENCE_LOG_MAX_BYTES = 1 * 1024 * 1024
_VISUAL_EVIDENCE_FILENAME_RE = re.compile(
    r"^[A-Za-z0-9._-]+\.(?:png|jpg|jpeg|webp)$",
    re.IGNORECASE,
)
_VISUAL_EVIDENCE_MIME_TYPES: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _normalize_autorun_guidance(value: Any) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise OrchestratorError("ERR_SCHEMA_INVALID", "guidance 必须是字符串。")
    text = value.strip()
    if len(text) > 2000:
        raise OrchestratorError("ERR_SCHEMA_INVALID", "guidance 最多 2000 字符。")
    return text


def _normalize_autorun_override_model(value: Any) -> str:
    """Optional autorun/rework ``override_model`` (model_id string, <=256 chars)."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise OrchestratorError("ERR_SCHEMA_INVALID", "override_model 必须是模型 ID 字符串。")
    text = value.strip()
    if not text:
        return ""
    if len(text) > 256:
        raise OrchestratorError("ERR_SCHEMA_INVALID", "override_model 最多 256 字符。")
    return text

# ---- Customer-level diagnostic & model-override security helpers ----------

_DIAG_DROP_KEYS = {
    "token", "claim_token", "access_token", "id_token", "bearer_token",
    "authorization", "password", "secret", "passwd", "credential", "api_key",
    "apikey", "api-key", "cookie", "set_cookie", "auth",
}
_DIAG_DROP_KEY_PARTS = (
    "api_key", "apikey", "authorization", "password", "secret",
    "passwd", "credential",
)
_REDACT_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s\"',;]+")
_REDACT_KV_RE = re.compile(
    r"(?i)\b(?:api[_-]?key|claim_token|token|authorization|password|secret)\s*[=:]\s*[^\s\"',;]+"
)
_REDACT_KEY_EQ_RE = re.compile(r"(?i)\bkey\s*=\s*[^\s\"',;]+")


def _open_readonly_sqlite(db_path):
    """Open SQLite strictly read-only (no DDL/PRAGMA journal_mode writes)."""
    path = Path(db_path)
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
        try:
            db.execute("PRAGMA query_only=ON")
        except Exception:
            pass
        return db
    except Exception:
        db = sqlite3.connect(str(path), timeout=5.0)
        try:
            db.execute("PRAGMA query_only=ON")
        except Exception:
            pass
        return db


def scrub_diagnostic_value(value, *, redact_text=None):
    """Recursively scrub secrets from diagnostic payloads (keys + text patterns)."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            key_text = str(key)
            lowered = key_text.strip().lower().replace("-", "_")
            if (
                lowered in _DIAG_DROP_KEYS
                or lowered in {"api_key", "apikey"}
                or any(part in lowered for part in _DIAG_DROP_KEY_PARTS)
                or lowered.endswith(("_token", "_secret", "_password", "_passwd", "_credential"))
            ):
                continue
            out[key_text] = scrub_diagnostic_value(item, redact_text=redact_text)
        return out
    if isinstance(value, (list, tuple)):
        return [scrub_diagnostic_value(item, redact_text=redact_text) for item in value]
    if isinstance(value, str):
        text = value
        if callable(redact_text):
            try:
                text = redact_text(text)
            except Exception:
                pass
        text = _REDACT_BEARER_RE.sub("***REDACTED***", text)
        text = _REDACT_KV_RE.sub("***REDACTED***", text)
        text = _REDACT_KEY_EQ_RE.sub("key=***REDACTED***", text)
        return text
    return value


def _safe_model_settings(roster, discipline, *, revision=None, item=None) -> dict:
    """Secret-free model settings block for /diagnostic."""
    try:
        from .escalation import _model_family, effective_discipline

        disc = effective_discipline(discipline or "system")
    except Exception:
        disc = str(discipline or "system")

    def _slot(agent):
        if agent is None:
            return None
        model = str(getattr(agent, "model", "") or "")
        try:
            family = _model_family(model)
        except Exception:
            family = ""
        return {
            "provider": str(getattr(agent, "provider", "") or ""),
            "model": model,
            "adapter": str(getattr(agent, "adapter", "") or ""),
            "family": family,
            "timeout_sec": int(getattr(agent, "timeout_sec", 0) or 0),
            "max_attempts": int(getattr(agent, "max_attempts", 0) or 0),
        }

    producer = None
    for candidate in getattr(roster, "producers", []) or []:
        if str(getattr(candidate, "discipline", "") or "") == disc:
            producer = candidate
            break
    if producer is None:
        producers = list(getattr(roster, "producers", []) or [])
        producer = producers[0] if producers else None
    reviewer = None
    if hasattr(roster, "reviewer_for"):
        try:
            reviewer = roster.reviewer_for(disc)
        except Exception:
            reviewer = None
    settings = {
        "roster_revision": revision,
        "mode": str(getattr(roster, "mode", "") or ""),
        "effective_mode": (
            roster.effective_mode() if hasattr(roster, "effective_mode") else ""
        ),
        "discipline": disc,
        "producer": _slot(producer),
        "reviewer": _slot(reviewer),
        "total_qa": _slot(getattr(roster, "total_qa", None)),
        "visual_craft": _slot(getattr(roster, "visual_craft", None)),
    }
    if isinstance(item, dict) and item.get("next_round_model_override"):
        settings["next_round_model_override"] = str(item.get("next_round_model_override"))
    return settings


def _find_snapshot_item(snap, item_id):
    if not isinstance(snap, dict):
        return None, None
    groups = snap.get("groups") or {}
    if not isinstance(groups, dict):
        return None, None
    for gid, group in groups.items():
        if not isinstance(group, dict):
            continue
        items = group.get("items") or {}
        if isinstance(items, dict) and isinstance(items.get(item_id), dict):
            return str(gid), items[item_id]
    return None, None


def _fallback_get_snapshot(rt, project_id):
    if hasattr(rt, "get_snapshot"):
        try:
            return rt.get_snapshot(project_id)
        except Exception:
            pass
    if hasattr(rt, "get_live_status_snapshot"):
        return rt.get_live_status_snapshot(project_id)
    raise OrchestratorError("ERR_NOT_FOUND", f"无法读取项目快照: {project_id}")


def _fallback_item_model_options(rt, project_id, item_id):
    from .ai import Roster
    from ._service_review import (
        build_model_options_payload,
        load_local_model_pool_entries,
    )
    from .escalation import effective_discipline

    snap = _fallback_get_snapshot(rt, project_id)
    _gid, item = _find_snapshot_item(snap, item_id)
    if item is None:
        raise OrchestratorError("ERR_NOT_FOUND", f"未找到任务项: {item_id}")
    roster = Roster.defaults()
    revision = None
    effective_mode = ""
    if hasattr(rt, "ai_settings"):
        try:
            info = rt.ai_settings(project_id) or {}
            revision = info.get("revision")
            effective_mode = str(info.get("effective_mode") or "")
            if isinstance(info.get("roster"), dict):
                roster = Roster.model_validate(info["roster"])
        except Exception:
            pass
    discipline = str(item.get("discipline") or "")
    disc = effective_discipline(discipline or "system")
    producer = next(
        (p for p in getattr(roster, "producers", []) or []
         if str(getattr(p, "discipline", "") or "") == disc),
        None,
    )
    current_model = str(getattr(producer, "model", "") or "") if producer is not None else ""
    service = getattr(rt, "service", None)
    force_mock = bool(getattr(service, "force_mock", False)) or effective_mode == "mock"
    mock_mode = force_mock or (
        roster.effective_mode() == "mock" if hasattr(roster, "effective_mode") else False
    )
    state_root = getattr(rt, "state_root", None) or getattr(service, "state_root", None)
    base_dir = getattr(rt, "base_dir", None)
    entries = [] if mock_mode else load_local_model_pool_entries(
        state_root=state_root, base_dir=base_dir,
    )
    return build_model_options_payload(
        roster, discipline, current_model, mock_mode=mock_mode, pool_entries=entries,
    )


def _fallback_item_diagnostic(rt, project_id, item_id):
    from .ai import Roster
    from ._service_review import build_item_diagnostic_payload

    snap = _fallback_get_snapshot(rt, project_id)
    group_id, item = _find_snapshot_item(snap, item_id)
    if item is None:
        raise OrchestratorError("ERR_NOT_FOUND", f"未找到任务项: {item_id}")
    roster = Roster.defaults()
    revision = None
    if hasattr(rt, "ai_settings"):
        try:
            info = rt.ai_settings(project_id) or {}
            revision = info.get("revision")
            if isinstance(info.get("roster"), dict):
                roster = Roster.model_validate(info["roster"])
        except Exception:
            pass
    events = []
    if hasattr(rt, "list_events"):
        try:
            raw_events = rt.list_events(project_id) or []
            events = raw_events[-40:] if isinstance(raw_events, list) else []
        except Exception:
            events = []
    model_settings = _safe_model_settings(
        roster, item.get("discipline") or "", revision=revision, item=item,
    )
    payload = build_item_diagnostic_payload(
        item, group_id,
        project_id=project_id,
        project_name=str(snap.get("project_name") or project_id),
        spec_version=str(snap.get("spec_version") or ""),
        model_settings=model_settings,
        recent_events=events,
    )
    guard = getattr(rt, "guard", None) or getattr(getattr(rt, "service", None), "guard", None)
    redact = getattr(guard, "redact_text", None) if guard is not None else None
    return scrub_diagnostic_value(payload, redact_text=redact)
# 纯自动（AUTO）组在总合流被这些确定性构建/QA/接缝问题退回时，允许在有界预算内
# 自动打回 AI 返工重修，绝不打断人类；篡改/摘要异常（如 E8_ARTIFACT_DIGEST）、
# 需求缺陷挂起（SUSPENDED_REQ_DEFECT）与 RIGID 人工审美项仍立即停下。
_AUTO_REWORKABLE_TOTAL_CODES = frozenset({
    "E8_L2_QA_FAILED",
    "E8_BUILD_SMOKE_FAILED",
    "E8_UNIT_TEST_FAILED",
    "E8_SEAM_VERIFY_FAILED",
    "E8_BUILD_OVERWROTE_CANDIDATE",
    "E8_INTEG_RUNTIME_STATIC",
    "E8_L1_FAILED",
    "INTEG_L1_FAILED",
    "ERR_COMPILE",
    "BUILD.SMOKE",
    "CONTRACT.ID.CLOSED",
})
_DETERMINISTIC_TOTAL_REJECT_CODES = frozenset({
    "E8_BUILD_SMOKE_FAILED",
    "E8_UNIT_TEST_FAILED",
    "E8_BUILD_OVERWROTE_CANDIDATE",
    "E8_INTEG_RUNTIME_STATIC",
    "E8_L1_FAILED",
    "INTEG_L1_FAILED",
    "ERR_COMPILE",
    "BUILD.SMOKE",
    "CONTRACT.ID.CLOSED",
})
_DETERMINISTIC_TOTAL_REJECT_MARKERS = (
    "e8_build_smoke_failed",
    "e8_unit_test_failed",
    "e8_build_overwrote_candidate",
    "e8_integ_runtime_static",
    "e8_l1_failed",
    "integ_l1_failed",
    "syntaxerror",
    "referenceerror",
    "err_compile",
    "build.smoke",
    "parse error",
    "contract.id.closed",
)
_HUMAN_ONLY_TOTAL_REJECT_CODES = frozenset({
    "SUSPENDED_REQ_DEFECT",
    "E8_ARTIFACT_DIGEST",
})


def _extract_deterministic_rejection_code(
    pending_review: Optional[Dict[str, Any]],
    failure: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Return matching deterministic build/syntax/test rejection code if safe to auto-rework."""
    pr = pending_review if isinstance(pending_review, dict) else {}
    fail = failure if isinstance(failure, dict) else {}
    raw_code = str(pr.get("failure_code") or fail.get("code") or "").strip().upper()
    if raw_code in _HUMAN_ONLY_TOTAL_REJECT_CODES:
        return None
    if raw_code in _DETERMINISTIC_TOTAL_REJECT_CODES:
        return raw_code
    haystack_parts = [
        str(pr.get("reason") or ""),
        str(pr.get("proposed_evidence") or ""),
        str(fail.get("detail") or ""),
        str(fail.get("code") or ""),
    ]
    ev = fail.get("evidence")
    if isinstance(ev, (dict, list)):
        try:
            haystack_parts.append(json.dumps(ev, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    elif isinstance(ev, str):
        haystack_parts.append(ev)
    haystack = " ".join(haystack_parts).lower()
    for marker in _DETERMINISTIC_TOTAL_REJECT_MARKERS:
        if marker in haystack:
            return raw_code or marker.upper()
    return None


def _is_auto_reworkable_total_rejection(
    pending_review: Optional[Dict[str, Any]],
    failure: Optional[Dict[str, Any]] = None,
) -> bool:
    """True only when a total_reject pending_review is a deterministic build/syntax/test failure."""
    if not isinstance(pending_review, dict):
        return False
    if str(pending_review.get("stage") or "").strip() != "total_reject":
        return False
    return _extract_deterministic_rejection_code(pending_review, failure) is not None


def _is_req_defect_suspension(grp_obj: Optional[Dict[str, Any]]) -> bool:
    """True when a group is suspended due to a requirement defect (cannot be blindly reworked)."""
    if not isinstance(grp_obj, dict):
        return False
    pr = grp_obj.get("pending_review") if isinstance(grp_obj.get("pending_review"), dict) else {}
    deliv = grp_obj.get("delivery") if isinstance(grp_obj.get("delivery"), dict) else {}
    last_rej = grp_obj.get("last_total_rejection") if isinstance(grp_obj.get("last_total_rejection"), dict) else {}
    tokens = {
        str(pr.get("stage") or "").strip().upper(),
        str(pr.get("failure_code") or "").strip().upper(),
        str(deliv.get("status") or "").strip().upper(),
        str((deliv.get("failure") or {}).get("code") or "").strip().upper(),
        str(last_rej.get("status") or "").strip().upper(),
        str((last_rej.get("failure") or {}).get("code") or "").strip().upper(),
    }
    return "SUSPENDED_REQ_DEFECT" in tokens or "REQUIREMENT_DEFECT" in tokens


def _format_rework_failure_reason(
    pending_review: Optional[Dict[str, Any]],
    failure: Optional[Dict[str, Any]],
) -> str:
    """Build actionable rework feedback from pending_review / delivery failure evidence."""
    pr = pending_review if isinstance(pending_review, dict) else {}
    fail = failure if isinstance(failure, dict) else {}
    parts: List[str] = []
    code = str(pr.get("failure_code") or fail.get("code") or "").strip()
    if code:
        parts.append(code)
    reason = str(pr.get("reason") or "").strip()
    if reason:
        parts.append(reason)
    detail = str(fail.get("detail") or "").strip()
    if detail and detail not in reason:
        parts.append(detail)
    ev = fail.get("evidence")
    if isinstance(ev, dict):
        ev_reason = str(ev.get("reason") or "").strip()
        ev_path = str(ev.get("path") or "").strip()
        if ev_reason and ev_path:
            parts.append(f"{ev_reason}: {ev_path}")
        elif ev_reason:
            parts.append(ev_reason)
        elif ev_path:
            parts.append(ev_path)
    text = " | ".join(p for p in parts if p) or "总合流退回，人工触发返工重修。"
    return f"人工触发自动返工重修：{text}"[:1900]


def _infer_rework_target_task_ids(
    grp_obj: Dict[str, Any],
    pending_review: Optional[Dict[str, Any]] = None,
    failure: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Infer offending task IDs for rework; fall back to all non-derived items in the group."""
    items_map = grp_obj.get("items") or {}
    cand = grp_obj.get("candidate") or {}
    cand_items = cand.get("items") or {}
    pool_keys = [
        tid for tid in (cand_items if cand_items else items_map)
        if tid in items_map
    ]
    non_derived = [tid for tid in pool_keys if not str(tid).upper().startswith("SYS-LND-")]
    eligible = non_derived or pool_keys
    if not eligible:
        return []
    eligible_set = set(eligible)

    pr = pending_review if isinstance(pending_review, dict) else {}
    fail = failure if isinstance(failure, dict) else {}
    inferred: List[str] = []

    def _add(raw_tid: Any) -> None:
        if isinstance(raw_tid, str) and raw_tid in eligible_set and raw_tid not in inferred:
            inferred.append(raw_tid)

    _add(pr.get("proposed_task_id"))
    ev = fail.get("evidence")
    if isinstance(ev, dict):
        _add(ev.get("task_id"))
        _add(ev.get("item_id"))
        for list_key in ("failed_task_ids", "failed_items"):
            vals = ev.get(list_key)
            if isinstance(vals, list):
                for v in vals:
                    _add(v)
    reason_text = f"{pr.get('reason') or ''} {fail.get('detail') or ''}"
    for tid in eligible:
        if f"[{tid}]" in reason_text:
            _add(tid)
    if not inferred:
        ev_dict = ev if isinstance(ev, dict) else {}
        for tid in _resolve_rework_findings_target_ids(
            eligible,
            items_map,
            cand_items,
            ev_dict,
            proposed_evidence=pr.get("proposed_evidence"),
        ):
            _add(tid)

    return inferred if inferred else sorted(eligible)


_REWORK_REF_LINE_RE = re.compile(r":\d+(?::\d+)?$")


def _normalize_rework_evidence_path(value: Any) -> str:
    """Normalize finding paths: res:// -> game/, strip ./ ::symbol and :line suffixes."""
    text = str(value or "").strip().strip("`'\"")
    if not text:
        return ""
    had_res = text.lower().startswith("res://")
    if had_res:
        text = text[6:]
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if "::" in text:
        text = text.split("::", 1)[0]
    text = _REWORK_REF_LINE_RE.sub("", text)
    text = text.strip()
    if had_res and text and not text.startswith("game/"):
        text = "game/" + text
    return text


def _rework_item_scope_entries(item: Any, candidate_item: Any) -> List[str]:
    scopes: List[str] = []
    for source in (item, candidate_item):
        if not isinstance(source, dict):
            continue
        for key in ("write_scope", "writable_paths", "authorized_write_scope"):
            raw = source.get(key)
            if isinstance(raw, str) and raw.strip():
                vals = [raw]
            elif isinstance(raw, (list, tuple, set)):
                vals = [str(v) for v in raw if isinstance(v, str) and v.strip()]
            elif isinstance(raw, dict):
                vals = [str(k) for k in raw if str(k).strip()]
            else:
                vals = []
            for val in vals:
                normalized = val.replace("\\", "/").strip()
                if normalized and normalized not in scopes:
                    scopes.append(normalized)
    return scopes


def _rework_collect_known_files(raw: Any, out: set[str]) -> None:
    if isinstance(raw, dict):
        for key in raw:
            norm = _normalize_rework_evidence_path(key)
            if norm:
                out.add(norm)
    elif isinstance(raw, (list, tuple, set)):
        for entry in raw:
            if isinstance(entry, str):
                norm = _normalize_rework_evidence_path(entry)
            elif isinstance(entry, dict):
                norm = _normalize_rework_evidence_path(
                    entry.get("path") or entry.get("file") or entry.get("file_path") or ""
                )
            else:
                norm = ""
            if norm:
                out.add(norm)


def _rework_item_known_files(item: Any, candidate_item: Any) -> set[str]:
    files: set[str] = set()
    if isinstance(item, dict):
        _rework_collect_known_files(item.get("files"), files)
        for version in item.get("versions") or []:
            if isinstance(version, dict):
                _rework_collect_known_files(version.get("files"), files)
                _rework_collect_known_files(version.get("tree_files"), files)
    if isinstance(candidate_item, dict):
        _rework_collect_known_files(candidate_item.get("files"), files)
        _rework_collect_known_files(candidate_item.get("tree_files"), files)
    return files


def _rework_scope_prefix_score(path: str, scopes: List[str]) -> int:
    best = 0
    for raw_scope in scopes:
        scope = raw_scope.replace("\\", "/").strip()
        if not scope:
            continue
        if scope.lower().startswith("res://"):
            scope = _normalize_rework_evidence_path(scope)
        while scope.startswith("./"):
            scope = scope[2:]
        scope = scope.lstrip("/")
        if not scope:
            continue
        try:
            allowed = is_path_allowed(path, [scope])
        except Exception:
            allowed = False
        if not allowed:
            continue
        score = len(scope.rstrip("/")) * 2 + (1 if scope.endswith("/") else 2)
        if score > best:
            best = score
    return best


def _resolve_rework_findings_target_ids(
    eligible: List[str],
    items_map: Dict[str, Any],
    cand_items: Dict[str, Any],
    evidence: Dict[str, Any],
    proposed_evidence: Any = None,
) -> List[str]:
    """Match failure findings' paths to group items via write_scope / known files."""
    if not isinstance(evidence, dict):
        evidence = {}
    containers: List[Any] = [evidence.get("findings"), evidence.get("l2_findings")]
    if isinstance(proposed_evidence, dict):
        containers.extend(
            [proposed_evidence.get("findings"), proposed_evidence.get("l2_findings")]
        )
    findings: List[Dict[str, Any]] = []
    seen_findings: set[int] = set()
    for raw in containers:
        if not isinstance(raw, list):
            continue
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            marker = id(entry)
            if marker in seen_findings:
                continue
            seen_findings.add(marker)
            findings.append(entry)
    eligible_set = set(eligible)
    matched: List[str] = []

    def _add(tid: str) -> None:
        if tid in eligible_set and tid not in matched:
            matched.append(tid)

    for finding in findings:
        if str(finding.get("result") or "").strip().upper() in {"PASS", "PASSED", "OK"}:
            continue
        explicit_hit = False
        for key in ("task_id", "item_id", "target_task_id"):
            raw_tid = finding.get(key)
            if isinstance(raw_tid, str) and raw_tid in eligible_set:
                _add(raw_tid)
                explicit_hit = True
        if explicit_hit:
            continue
        norm_paths: List[str] = []
        for raw_path in (
            finding.get("failing_symbol_or_path"),
            finding.get("path"),
            finding.get("file"),
            finding.get("file_path"),
        ):
            norm = _normalize_rework_evidence_path(raw_path)
            if norm and norm not in norm_paths:
                norm_paths.append(norm)
        for norm_path in norm_paths:
            file_hits: List[str] = []
            scope_scores: List[tuple[int, str]] = []
            for tid in eligible:
                item = items_map.get(tid) if isinstance(items_map, dict) else None
                cand_item = cand_items.get(tid) if isinstance(cand_items, dict) else None
                if norm_path in _rework_item_known_files(item, cand_item):
                    file_hits.append(tid)
                score = _rework_scope_prefix_score(
                    norm_path, _rework_item_scope_entries(item, cand_item)
                )
                if score > 0:
                    scope_scores.append((score, tid))
            chosen: List[str] = []
            if file_hits:
                chosen = file_hits
            elif scope_scores:
                best_score = max(score for score, _tid in scope_scores)
                chosen = [tid for score, tid in scope_scores if score == best_score]
            for tid in chosen:
                _add(tid)
            if chosen:
                break
    return matched


def _autorun_chain_clock() -> float:
    """单调时钟（秒）。测试可替换本函数以验证时间预算。"""
    # perf_counter() has sub-microsecond resolution on Windows, whereas
    # time.monotonic() can stay on the same tick for consecutive calls and
    # make tiny positive budgets non-deterministic.
    return time.perf_counter()


_DISCIPLINE_ORDER = ("system", "narrative", "art", "audio", "tech")


def _infer_discipline_from_task_id(task_id: str) -> Optional[str]:
    tid = str(task_id or "").strip().upper()
    if tid.startswith("SYS-"):
        return "system"
    if tid.startswith(("NAR-", "SCN-")):
        return "narrative"
    if tid.startswith("ART-"):
        return "art"
    if tid.startswith(("AUD-", "SFX-")):
        return "audio"
    if tid.startswith("TECH-"):
        return "tech"
    return None


def _infer_group_discipline(
    grp: Optional[Dict[str, Any]],
    plan_entry: Optional[Dict[str, Any]] = None,
) -> str:
    """从 dispatched items、plan entry 或 task_ids 前缀提取组的主工种。"""
    if isinstance(grp, dict):
        counts: Dict[str, int] = {}
        fallback_counts: Dict[str, int] = {}
        for tid, item in (grp.get("items") or {}).items():
            if not isinstance(item, dict):
                continue
            disc = str(item.get("discipline") or "").strip().lower()
            if not disc:
                disc = _infer_discipline_from_task_id(tid) or ""
            if not disc:
                continue
            fallback_counts[disc] = fallback_counts.get(disc, 0) + 1
            if not str(tid).upper().startswith("SYS-LND-"):
                counts[disc] = counts.get(disc, 0) + 1
        chosen = counts or fallback_counts
        if chosen:
            return max(
                chosen.items(),
                key=lambda kv: (kv[1], -_DISCIPLINE_ORDER.index(kv[0]) if kv[0] in _DISCIPLINE_ORDER else -99),
            )[0]
    if isinstance(plan_entry, dict):
        for key in ("disciplines", "disciplines_present"):
            raw = plan_entry.get(key)
            if isinstance(raw, (list, tuple)):
                for item in raw:
                    disc = str(item or "").strip().lower()
                    if disc:
                        return disc
        for tid in plan_entry.get("task_ids") or []:
            disc = _infer_discipline_from_task_id(str(tid))
            if disc:
                return disc
    return "system"


#: 必须人工裁决、禁止自动 retryround 重开的挂起 kind 集合；唯一事实源在
#: ``execution_plane.rework.HARD_PARKED_KINDS``（含 total_rework_exhausted / internal_error）。
_HARD_PARKED_KINDS = HARD_PARKED_KINDS


def _is_item_retryable_failure(item: Dict[str, Any]) -> bool:
    """按 retryable 决定是否自动重试（清单第 11 项）：机器初审打回或 retryable AI 失败。"""
    state = item.get("state")
    if state == "SCREEN_REJECTED":
        return True
    last_error = item.get("last_ai_error")
    return (
        state in {"QUEUED", "REJECTED_BY_GOD"}
        and isinstance(last_error, dict)
        and bool(last_error.get("retryable"))
    )


def _item_eligible_for_rebuild_sys(item: Dict[str, Any], retries_used: int, max_item_retries: int) -> bool:
    """非 LND 的 SYS-* 子项在首次触达重试上限时保留 1 次 rebuild_sys 策略切换。"""
    task_id = str(item.get("task_id") or "")
    return (
        max_item_retries > 0
        and retries_used == max_item_retries
        and item.get("state") == "SCREEN_REJECTED"
        and item.get("discipline") == "system"
        and task_id.startswith("SYS-")
        and not task_id.startswith("SYS-LND-")
    )


def _is_item_retry_exhausted(item: Dict[str, Any], max_item_retries: int) -> bool:
    """判断子项是否已因硬挂起或自动重试耗尽而不可再由自动波次继续 claim。"""
    if not isinstance(item, dict):
        return False
    state = str(item.get("state") or "")
    if state == "WAITING_DISPOSITION":
        blk = item.get("blocking") if isinstance(item.get("blocking"), dict) else {}
        return blk.get("kind") in _HARD_PARKED_KINDS
    if not _is_item_retryable_failure(item):
        return False
    retries_used = int(item.get("autorun_retry_count") or 0)
    return retries_used >= max_item_retries and not _item_eligible_for_rebuild_sys(
        item, retries_used, max_item_retries
    )


def _is_dispatched_group_runnable(
    grp: Optional[Dict[str, Any]],
    approve_pending: bool = False,
    max_item_retries: int = 3,
) -> bool:
    """判断已派发组当前是否可继续自动推进（不把纯待人工审/硬挂起/重试耗尽组纳入自动波次）。"""
    if not isinstance(grp, dict) or not grp.get("mutable"):
        return False
    if isinstance(grp.get("pending_review"), dict):
        return False
    deliv = grp.get("delivery")
    if isinstance(deliv, dict) and deliv:
        return str(deliv.get("status") or "") == "DELIVERED"
    items_map = grp.get("items") or {}
    items = [it for it in items_map.values() if isinstance(it, dict)]
    if not items:
        return False
    if approve_pending:
        for it in items:
            st = str(it.get("state") or "")
            if st in ("EXECUTING", "PENDING_GOD"):
                return True
            if it.get("can_claim") and not _is_item_retry_exhausted(it, max_item_retries):
                return True
            if st == "WAITING_DISPOSITION":
                blk = it.get("blocking") or {}
                if blk and blk.get("kind") not in _HARD_PARKED_KINDS:
                    return True
        return all(str(it.get("state") or "") == "APPROVED" for it in items)
    for it in items:
        st = str(it.get("state") or "")
        if st == "EXECUTING":
            return True
        if it.get("can_claim") and not _is_item_retry_exhausted(it, max_item_retries):
            return True
    return all(str(it.get("state") or "") == "APPROVED" for it in items)


def _infer_group_remaining_disciplines(
    grp: Optional[Dict[str, Any]],
    plan_entry: Optional[Dict[str, Any]] = None,
) -> set[str]:
    """收集组内所有未通过（非 APPROVED）子项的工种集合；未派发组从 plan entry 提取全部工种。"""
    discs: set[str] = set()
    if isinstance(grp, dict) and isinstance(grp.get("items"), dict) and grp["items"]:
        for tid, item in grp["items"].items():
            if not isinstance(item, dict):
                continue
            if str(item.get("state") or "").strip().upper() == "APPROVED":
                continue
            disc = str(item.get("discipline") or "").strip().lower()
            if not disc:
                disc = _infer_discipline_from_task_id(tid) or ""
            if disc:
                discs.add(disc)
        return discs
    if isinstance(plan_entry, dict):
        for key in ("disciplines", "disciplines_present"):
            raw = plan_entry.get(key)
            if isinstance(raw, (list, tuple, set)):
                for item in raw:
                    disc = str(item or "").strip().lower()
                    if disc:
                        discs.add(disc)
        for tid in plan_entry.get("task_ids") or []:
            disc = _infer_discipline_from_task_id(str(tid))
            if disc:
                discs.add(disc)
        if discs:
            return discs
    return {_infer_group_discipline(grp, plan_entry)}


def _parse_byte_range(range_header: str, total: int) -> Tuple[str, Optional[Tuple[int, int]]]:
    """解析单段 HTTP Range: bytes=... 请求头。

    返回:
    - ("none", None): 无 Range 或非 bytes 单位 / 多段不支持（回退 200 整包）
    - ("ok", (start, end)): 合法且可满足的闭区间 [start, end]
    - ("unsatisfiable", None): 越界或空资源（应返回 416）
    """
    raw = str(range_header or "").strip()
    if not raw or not raw.lower().startswith("bytes="):
        return ("none", None)
    spec = raw[6:].strip()
    if not spec or "," in spec or "-" not in spec:
        return ("none", None)
    start_s, end_s = spec.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    if total <= 0:
        return ("unsatisfiable", None)
    if not start_s and not end_s:
        return ("unsatisfiable", None)
    try:
        if not start_s:
            suffix = int(end_s)
            if suffix <= 0:
                return ("unsatisfiable", None)
            start = max(0, total - suffix)
            end = total - 1
        elif not end_s:
            start = int(start_s)
            if start < 0 or start >= total:
                return ("unsatisfiable", None)
            end = total - 1
        else:
            start = int(start_s)
            end = int(end_s)
            if start < 0 or end < start or start >= total:
                return ("unsatisfiable", None)
            end = min(end, total - 1)
    except ValueError:
        return ("unsatisfiable", None)
    return ("ok", (start, end))


def _select_discipline_diverse_groups(
    candidates: List[Dict[str, Any]],
    limit: int,
    *,
    require_disjoint_disciplines: Optional[bool] = None,
) -> List[Dict[str, Any]]:
    """按工种轮询挑选多样化候选组。

    当候选携带 ``disciplines``（剩余未通过子项工种集合）或显式指定
    ``require_disjoint_disciplines=True`` 时，严格确保同波次选中组的工种集合互不重叠，
    防止混合工种组（如 ``{system, art}``）与单工种组（如 ``{art}``）并发抢锁。
    """
    if limit <= 0 or not candidates:
        return []
    enforce_disjoint = (
        any("disciplines" in c for c in candidates)
        if require_disjoint_disciplines is None
        else bool(require_disjoint_disciplines)
    )

    def _cand_discs(cand: Dict[str, Any]) -> set[str]:
        if "disciplines" in cand and cand["disciplines"] is not None:
            return {
                str(d).strip().lower()
                for d in cand["disciplines"]
                if str(d or "").strip()
            }
        primary = str(cand.get("discipline") or "system").strip().lower() or "system"
        return {primary}

    selected: List[Dict[str, Any]] = []
    selected_ids: set[str] = set()
    used_disciplines: set[str] = set()
    by_disc: Dict[str, List[Dict[str, Any]]] = {}
    for cand in candidates:
        disc = str(cand.get("discipline") or "system").strip().lower() or "system"
        by_disc.setdefault(disc, []).append(cand)
    disc_order = [d for d in _DISCIPLINE_ORDER if d in by_disc] + [
        d for d in by_disc if d not in _DISCIPLINE_ORDER
    ]
    round_idx = 0
    while len(selected) < limit:
        progressed = False
        for disc in disc_order:
            bucket = by_disc[disc]
            if round_idx < len(bucket):
                cand = bucket[round_idx]
                gid = str(cand.get("group_id") or "")
                if gid and gid not in selected_ids:
                    cdiscs = _cand_discs(cand)
                    if enforce_disjoint and (cdiscs & used_disciplines):
                        continue
                    selected.append(cand)
                    selected_ids.add(gid)
                    if enforce_disjoint:
                        used_disciplines.update(cdiscs)
                    progressed = True
                    if len(selected) >= limit:
                        break
        if not progressed:
            break
        round_idx += 1
    if len(selected) < limit:
        for cand in candidates:
            gid = str(cand.get("group_id") or "")
            if gid and gid not in selected_ids:
                cdiscs = _cand_discs(cand)
                if enforce_disjoint and (cdiscs & used_disciplines):
                    continue
                selected.append(cand)
                selected_ids.add(gid)
                if enforce_disjoint:
                    used_disciplines.update(cdiscs)
                if len(selected) >= limit:
                    break
    return selected


def _is_base_changed_error(exc: BaseException) -> bool:
    code = str(getattr(exc, "code", "") or "")
    if code == "ERR_BASE_CHANGED":
        return True
    details = getattr(exc, "details", None)
    if isinstance(details, dict) and str(details.get("code") or "") == "ERR_BASE_CHANGED":
        return True
    return "ERR_BASE_CHANGED" in str(exc)


def _is_sqlite_busy_error(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg
    return False


_TRANSIENT_LOCK_EXCLUSIONS = ("revision", "修订", "授权", "摘要", "digest", "hash", "领取凭证")


def _is_transient_lock_conflict(exc: BaseException) -> bool:
    """识别本地工种/资源临时忙引起的 ERR_EXEC_CONFLICT，排除永久契约/版本冲突。"""
    if not isinstance(exc, OrchestratorError) or exc.code != "ERR_EXEC_CONFLICT":
        return False
    msg = str(exc.message or "").lower()
    if any(hint in msg for hint in _TRANSIENT_LOCK_EXCLUSIONS):
        return False
    return ("正忙" in msg) or ("busy" in msg)

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
STATIC_MAP = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
    "/workflow_dag.js": "workflow_dag.js",
    "/execution.js": "execution.js",
    "/execution-checks.js": "execution-checks.js",
    "/screen.html": "screen.html",
    "/screen.js": "screen.js",
}


def is_local_operator(handler: BaseHTTPRequestHandler) -> bool:
    client = handler.client_address[0] if handler.client_address else ""
    if client not in LOCAL_HOSTS:
        return False
    origin = handler.headers.get("Origin")
    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme != "http" or parsed.hostname not in LOCAL_HOSTS:
            return False
    return True


def _force_rmtree(path: Path) -> None:
    """Windows 下先清只读位再安全递归删除（兼容 Python 3.11/3.12+）。"""
    if path.exists():
        def _on_exc(func: Any, target: str, exc: BaseException) -> None:
            try:
                os.chmod(target, 0o700)
                func(target)
            except Exception:
                pass

        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_on_exc)
        else:
            shutil.rmtree(path, onerror=lambda func, target, exc_info: _on_exc(func, target, exc_info[1]))


def _safe_delete_dir_within(root: Path, target: Path, warnings: List[str]) -> bool:
    """删除前强制校验目标在 root 内；文件占用等失败写入 warnings 不抛异常。"""
    root_resolved = Path(root).resolve()
    target_resolved = Path(target).resolve()
    if target_resolved == root_resolved or not target_resolved.is_relative_to(root_resolved):
        warnings.append(f"跳过越界删除路径: {target_resolved.as_posix()}")
        return False
    if not target_resolved.exists():
        return False
    try:
        _force_rmtree(target_resolved)
    except Exception as exc:
        warnings.append(f"清理目录失败 {target_resolved.as_posix()}: {exc}")
    if target_resolved.exists():
        warnings.append(f"目录仍残留，可能被文件占用: {target_resolved.as_posix()}")
    return True


def _build_local_session_from_bundle(
    bundle: HandoffBundle,
    handoff_dir: Path,
    config: Dict[str, Any],
    *,
    engine_plugin_id: Optional[str] = None,
    selection_source: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> SessionState:
    """Build a standalone L3 mirror SessionState directly from an immutable L1 handoff bundle."""
    if isinstance(engine_plugin_id, str):
        engine_plugin_id = engine_plugin_id.strip().lower() or None
    tasks: Dict[str, TaskRecord] = {}
    tasks["TECH-001"] = TaskRecord(
        task_id="TECH-001",
        title="技术定型与共享契约骨架",
        kind=TaskKind.TECH,
        dev_stage="DEV_STAGE_1",
        role="ROLE_TECH_LEAD",
        priority="P0",
        depends_on=[],
        writable_paths=get_task_writable_paths(TaskKind.TECH, engine_plugin_id=engine_plugin_id),
    )
    mod_children: Dict[str, List[str]] = {m.gdd_id: [] for m in bundle.gdd_index.modules}

    def _add(req_id: str, title: str, kind: TaskKind, role: str, gdd_ref: str, priority: str, reuse: Optional[str] = None) -> None:
        scopes = get_task_writable_paths(kind, req_id=req_id, engine_plugin_id=engine_plugin_id)
        tasks[req_id] = TaskRecord(
            task_id=req_id,
            title=title,
            kind=kind,
            dev_stage="DEV_STAGE_2",
            role=role,
            req_id=req_id,
            gdd_ref=gdd_ref,
            priority=priority,
            reuse_group=reuse,
            depends_on=["TECH-001"],
            writable_paths=scopes,
            scenario_paths=[f"{get_scenario_dir(req_id)}index.yaml"] if kind == TaskKind.SYS else [],
        )
        if gdd_ref in mod_children:
            mod_children[gdd_ref].append(req_id)

    for s in bundle.system_requirements.stage_deliverables:
        _add(s.req_id, s.title, TaskKind.SYS, "ROLE_SYS_DEV", s.linked_gdd_ref, s.priority)
    for n in bundle.narrative_requirements.stage_deliverables:
        _add(n.req_id, n.title, TaskKind.NAR, "ROLE_NARRATIVE", n.linked_gdd_ref, n.priority)
    for a in bundle.art_requirements.stage_deliverables:
        _add(a.req_id, a.title, TaskKind.ART, "ROLE_ART_2D", a.linked_gdd_ref, a.priority, a.reuse_group)
    for au in bundle.audio_requirements.stage_deliverables:
        _add(au.req_id, au.title, TaskKind.AUD, "ROLE_AUDIO", au.linked_gdd_ref, au.priority)

    integ_ids: List[str] = []
    seen_gdd_ids: set[str] = set()
    for mod in bundle.gdd_index.modules:
        if mod.gdd_id in seen_gdd_ids:
            continue
        seen_gdd_ids.add(mod.gdd_id)
        iid = f"INTEG-{mod.gdd_id}"
        tasks[iid] = TaskRecord(
            task_id=iid,
            title=f"{mod.title} · 模块联调",
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            gdd_ref=mod.gdd_id,
            priority=mod.priority,
            depends_on=list(dict.fromkeys(mod_children.get(mod.gdd_id) or [])) or ["TECH-001"],
            writable_paths=[f"game/src/modules/{mod.gdd_id.lower()}/", f"game/tests/integration/{mod.gdd_id.lower()}/"],
        )
        integ_ids.append(iid)
    # 正式运行时联调任务：依赖全部生产任务，TG-INTEG-RUNTIME 组承载；
    # INTEG-<module> 控制面节点保持原样（见 integ_runtime 模块说明）。
    production_ids = [tid for children in mod_children.values() for tid in children]
    if config.get("integration_owner") == "execution":
        task = runtime_task(production_ids, engine=engine_plugin_id)
        tasks[task.task_id] = task
        integ_ids.append(task.task_id)
    elif production_ids:
        integ_task = _build_integ_runtime_task(production_ids, engine=engine_plugin_id)
        tasks[integ_task.task_id] = integ_task
    tasks["QA-FINAL"] = TaskRecord(
        task_id="QA-FINAL",
        title="全链路封版终验",
        kind=TaskKind.QA_FINAL,
        dev_stage="DEV_STAGE_4",
        role="ROLE_QA_INTEG",
        priority="P0",
        depends_on=integ_ids or ["TECH-001"],
        writable_paths=[],
    )

    tech_profile = propose_tech_profile(
        bundle,
        engine_plugin_id=engine_plugin_id,
        selection_source=selection_source or ("l3_handoff_explicit" if engine_plugin_id else "l3_registry_default"),
    )
    se_contract, _ = build_state_events_contract(bundle)
    asset_contract = build_asset_schemas_contract()
    budget_cfg = config.get("budget", {})
    display_name = resolve_project_display_name(
        bundle.manifest.project_id,
        manifest=bundle.manifest,
        handoff_dir=handoff_dir,
        master_gdd_markdown=bundle.master_gdd_markdown,
        base_dir=base_dir,
    )
    return SessionState(
        project_id=bundle.manifest.project_id,
        project_name=display_name,
        spec_version=bundle.manifest.spec_version,
        parent_version=bundle.manifest.parent_version,
        scope_tier=bundle.manifest.scope_tier,
        lead_pillars=list(bundle.manifest.lead_pillars),
        handoff_dir=str(handoff_dir.resolve()),
        canonical_sha256=bundle.manifest.canonical_sha256,
        project_state=ProjectState.RUNNING,
        tech_profile=tech_profile,
        state_events=se_contract,
        asset_schemas=asset_contract,
        contract_sha256={
            "tech_profile.yaml": stable_json_sha256(tech_profile.model_dump(mode="json", exclude={"confirmed_at", "confirmed_by"})),
            "state_events.json": stable_json_sha256(se_contract.model_dump(mode="json")),
            "asset_schemas.json": stable_json_sha256(asset_contract.model_dump(mode="json")),
        },
        tasks=tasks,
        budget=BudgetState(
            cost_cap=float(budget_cfg.get("project_cost_cap", 50.0)),
            calls_cap=int(budget_cfg.get("project_call_cap", 2000)),
            per_attempt_call_cap=int(budget_cfg.get("per_attempt_call_cap", 40)),
        ),
    )


class StandaloneExecutionRuntime:
    """Self-contained L3 runtime process managing its own SQLite, AI Roster, and protocol spool."""

    def __init__(self, config: Dict[str, Any], *, base_dir: Path, force_mock: bool = False) -> None:
        self.base_dir = base_dir.resolve()
        self.config = dict(config or {})
        raw_state = Path(self.config.get("state_root", ".execution_plane/"))
        self.state_root = raw_state if raw_state.is_absolute() else (self.base_dir / raw_state).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.guard = BudgetGuard(self.config.get("safety", {}).get("redact_patterns"))

        template_paths = list(self.config.get("execution_templates") or [])
        if self.config.get("execution_demo"):
            default_tpl = str(self.base_dir / "examples" / "execution" / "template.yaml")
            if default_tpl not in template_paths and Path(default_tpl).is_file():
                template_paths.append(default_tpl)
        templates = load_templates(template_paths, self.base_dir) if template_paths else {}
        remote_cfg = self.config.get("execution_remote")
        if remote_cfg:
            remote = ExecutionSpool(remote_cfg, self.base_dir)
        elif self.config.get("execution_http_bridge"):
            raw_shared = str(self.config.get("shared_blob_dir") or os.environ.get("SE_SHARED_BLOB_DIR") or "").strip()
            if raw_shared:
                shared_path = Path(raw_shared)
                if not shared_path.is_absolute():
                    shared_path = (self.base_dir / shared_path).resolve()
                remote = HttpProtocolRemote(self.state_root, blob_root=shared_path, shared_blob_mode=True)
            else:
                remote = HttpProtocolRemote(self.state_root)
        else:
            remote = None

        self.integration_owner = self._integration_config()[0]
        self.total_merge_require_human_approval = self._integration_config()[1]
        self._pending_total_events: list = []
        total_merger = self._build_total_merger(remote)
        self.service = ExecutionService(
            self.state_root,
            workspace_mgr=None,
            templates=templates,
            freeze_hours=int(self.config.get("execution_freeze_hours", 72)),
            capacity=self.config.get("execution_capacity"),
            remote=remote,
            force_mock=bool(force_mock or self.config.get("test_mode", {}).get("all_workers_mock", False)),
            guard=self.guard,
            review_excerpt_limit=self._review_budget_config()["file_char_limit"],
            review_total_budget=self._review_budget_config()["total_char_limit"],
            repair_policy=self.config.get("execution_repair"),
            total_merger=total_merger,
            integration_owner=self.integration_owner,
            total_merge_require_human_approval=self.total_merge_require_human_approval,
            delegation_target_branch=self._delegation_target_branch(),
            # E12 调度压力可用工时（顶层配置键 schedule_available_hours；
            # 缺省 None 时 service 再看 SE_SCHEDULE_AVAILABLE_HOURS，
            # 都没有则状态报告保持旧式无压力字段）。
            schedule_available_hours=self.config.get("schedule_available_hours"),
            autorun_max_item_retries=self._autorun_max_item_retries(),
        )
        for event_args, event_kwargs in self._pending_total_events:
            self.service.record_total_event(*event_args, **event_kwargs)
        self._pending_total_events = []
        self._install_fast_sqlite_connections()
        self._lock = threading.RLock()
        self._autorun_locks: Dict[str, threading.Lock] = {}
        self._autorun_group_locks: Dict[Tuple[str, str], threading.Lock] = {}
        self._wave_discipline_sems: Dict[Tuple[str, str], Tuple[int, threading.Semaphore]] = {}
        self._total_merge_locks: Dict[str, threading.Lock] = {}
        self._dispatch_locks: Dict[str, threading.Lock] = {}
        self._model_failover_cooldowns: Dict[Tuple[str, str], float] = {}
        self._autorun_chain_replays: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._sessions: Dict[str, SessionState] = {}
        self._bundles: Dict[str, HandoffBundle] = {}
        self._snapshot_cache_lock = threading.Lock()
        self._snapshot_cache: Dict[Tuple[str, str], Tuple[Tuple[Any, ...], float, Any]] = {}
        self._snapshot_flight_locks: Dict[Tuple[str, str], threading.Lock] = {}
        self._snapshot_mutation_gen: Dict[str, int] = {}
        self._snapshot_global_gen: int = 0
        self._active_autoruns: Dict[str, int] = {}
        self._active_autorun_meta: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self._active_autorun_rev: int = 0
        self._state_clock: int = 0
        from .autorun_jobs import AutorunJobs
        self.autorun_jobs = AutorunJobs()
        self._snapshot_cache_ttl: float = 1.5
        self._default_roster_path = self.state_root / "_default_ai_roster.json"
        self._default_roster: Optional[Dict[str, Any]] = self._load_default_roster()
        self._loaded_projects_path = self.state_root / "_loaded_projects.json"
        # 第 10 项：启动恢复已加载项目时 load_handoff 内做启动对账；
        # 之后定期对账处理到期冻结与投影提升（间隔可配，0 关闭）。
        self._reconcile_stop = threading.Event()
        self._reconcile_thread: Optional[threading.Thread] = None
        self._restore_persisted_projects()
        self._start_periodic_reconcile()

    def _install_fast_sqlite_connections(self) -> None:
        """避免并发多组下每次 _connect() 重复执行 PRAGMA journal_mode=WAL / DDL 引起 Windows SQLite 互等。"""
        svc = getattr(self, "service", None)
        if svc is None:
            return
        orig_svc_connect = getattr(svc, "_connect_unlocked", None)
        db_path = getattr(svc, "database", None)
        if callable(orig_svc_connect) and db_path is not None:
            try:
                conn = orig_svc_connect()
                conn.close()

                def _fast_service_connect():
                    if not Path(db_path).exists():
                        return orig_svc_connect()
                    db = sqlite3.connect(db_path, timeout=30.0)
                    db.execute("PRAGMA busy_timeout=30000")
                    return db

                svc._connect_unlocked = _fast_service_connect
            except Exception as exc:
                logger.debug("fast service sqlite connector skipped: %s", exc)
        merger = getattr(svc, "_total_merger", None)
        store = getattr(merger, "store", None) if merger is not None else None
        orig_store_connect = getattr(store, "_connect", None) if store is not None else None
        store_db_path = getattr(store, "db_path", None) if store is not None else None
        if callable(orig_store_connect) and store_db_path is not None:
            try:
                conn = orig_store_connect()
                conn.close()

                def _fast_store_connect():
                    if not Path(store_db_path).exists():
                        return orig_store_connect()
                    db = sqlite3.connect(str(store_db_path), timeout=30.0)
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA busy_timeout=30000")
                    db.execute("PRAGMA synchronous=NORMAL")
                    return db

                store._connect = _fast_store_connect
                # Break AB-BA deadlocks between ExecutionService (holds SQLite BEGIN IMMEDIATE
                # then calls _snapshot -> merger.snapshot_projection -> merger._lock_for / store._lock)
                # and TotalMerger writers (hold merger._lock_for / store._lock then acquire SQLite
                # write lock). Both snapshot reads and TotalStore transactions are self-contained WAL ops.
                if hasattr(store, "_lock"):
                    store._lock = nullcontext()
            except Exception as exc:
                logger.debug("fast store sqlite connector skipped: %s", exc)
        if merger is not None and callable(getattr(merger, "_snapshot", None)):
            try:
                from se_contracts.integration import IntegrationSnapshot

                def _lockfree_snapshot_projection(project_id: str, spec_version: str) -> Dict[str, Any]:
                    if (
                        not isinstance(project_id, str)
                        or not isinstance(spec_version, str)
                        or ".." in project_id
                        or ".." in spec_version
                        or not SAFE_IDENTIFIER_RE.fullmatch(project_id)
                        or not SAFE_IDENTIFIER_RE.fullmatch(spec_version)
                    ):
                        return IntegrationSnapshot().to_projection()
                    return merger._snapshot(project_id, spec_version).to_projection()

                merger.snapshot_projection = _lockfree_snapshot_projection
            except Exception as exc:
                logger.debug("lockfree merger snapshot_projection skipped: %s", exc)

    def _reconcile_interval_seconds(self) -> float:
        raw = (self.config or {}).get("execution_reconcile_interval_seconds", 300)
        try:
            return float(raw)
        except (TypeError, ValueError):
            return 300.0

    def _start_periodic_reconcile(self) -> None:
        interval = self._reconcile_interval_seconds()
        if interval <= 0:
            return

        def _loop() -> None:
            while not self._reconcile_stop.wait(interval):
                try:
                    self.run_periodic_reconcile()
                except Exception:
                    logger.exception("periodic execution reconcile failed")

        self._reconcile_thread = threading.Thread(
            target=_loop, daemon=True, name="l3-periodic-reconcile")
        self._reconcile_thread.start()

    def run_periodic_reconcile(self) -> Dict[str, Any]:
        """One periodic tick: due freezes + merged-projection promotion.

        Heavy total-merger reconcile runs at startup (load_handoff); ticks
        only promote projections by package digest and freeze due items.
        """
        with self._lock:
            projects = [(self._sessions[pid], self._bundles[pid])
                        for pid in sorted(self._sessions) if pid in self._bundles]
        reconciled, errors = [], []
        for session, bundle in projects:
            try:
                self.service.reconcile(session, bundle, recovery_only=True,
                                       merger_reconcile=False)
                self.invalidate_snapshot_cache(session.project_id)
                reconciled.append(session.project_id)
            except Exception as exc:
                errors.append({"project_id": session.project_id,
                               "error": str(exc)})
                logger.warning("periodic reconcile failed [project=%s]: %s",
                               session.project_id, exc)
        return {"reconciled": reconciled, "errors": errors}

    def close(self) -> None:
        """Stop the periodic reconcile thread (daemon; safe to call twice)."""
        stop = getattr(self, "_reconcile_stop", None)
        if stop is not None:
            stop.set()

    def _restore_persisted_projects(self) -> None:
        if not self._loaded_projects_path.is_file():
            return
        try:
            raw = json.loads(self._loaded_projects_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        for _pid, meta in raw.items():
            if not isinstance(meta, dict):
                continue
            hdir_raw = meta.get("handoff_dir")
            if not isinstance(hdir_raw, str) or not hdir_raw.strip():
                continue
            hdir = Path(hdir_raw)
            if not hdir.is_dir() or not (hdir / "manifest.json").is_file():
                continue
            try:
                self.load_handoff(
                    hdir,
                    engine_plugin_id=meta.get("engine_plugin_id") or None,
                    selection_source=meta.get("selection_source") or None,
                    _persist=False,
                )
            except Exception:
                continue

    def _save_persisted_projects(self) -> None:
        try:
            data: Dict[str, Any] = {}
            if self._loaded_projects_path.is_file():
                existing = json.loads(self._loaded_projects_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    data.update(existing)
            for pid, sess in self._sessions.items():
                data[pid] = {
                    "handoff_dir": sess.handoff_dir,
                    "engine_plugin_id": sess.tech_profile.engine_plugin_id,
                    "selection_source": sess.tech_profile.engine_selection_source,
                }
            tmp = self._loaded_projects_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._loaded_projects_path)
        except Exception as exc:
            logger.warning("Failed to persist loaded_projects.json: %s", exc)

    def _integration_config(self) -> Tuple[str, bool]:
        """integration_owner / total_merge_require_human_approval from config.

        Top-level keys win; a nested ``total_integration`` mapping
        (``owner`` / ``require_human_approval``) is also accepted.
        Defaults: owner=execution, human approval off (scheme §2).
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        nested = cfg.get("total_integration") if isinstance(cfg.get("total_integration"), dict) else {}
        owner = str(cfg.get("integration_owner") or nested.get("owner") or "execution").strip().lower()
        if owner not in {"execution", "orchestrator"}:
            raise ValueError(f"integration_owner must be execution or orchestrator, got {owner!r}")
        require_human = cfg.get("total_merge_require_human_approval",
                                nested.get("require_human_approval", False))
        return owner, bool(require_human)

    def _delegation_target_branch(self):
        """Return the configured delegated target branch, if present.

        Config: top-level ``delegation_target_branch``, nested
        ``total_integration.delegation_target_branch`` or
        ``delegation.target_branch``; env SE_DELEGATION_TARGET_BRANCH
        is honoured by ExecutionService when this returns None.
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        nested = cfg.get("total_integration") if isinstance(cfg.get("total_integration"), dict) else {}
        delegation = cfg.get("delegation") if isinstance(cfg.get("delegation"), dict) else {}
        value = (
            cfg.get("delegation_target_branch")
            or nested.get("delegation_target_branch")
            or delegation.get("target_branch")
        )
        return str(value).strip() if value else None

    def _build_total_merger(self, remote):
        """Construct the total merger for injection into the service.

        Returns None while owner=orchestrator (legacy) or while
        ``execution_plane/total_merger.py`` has not landed yet; the service
        then records pending submissions and reports
        ``integration.available=False`` instead of failing construction.
        QA config / evidence / events delegate to the service once it exists
        (late binding), so roster edits take effect without a restart.
        """
        if self.integration_owner != "execution":
            return None
        try:
            from .total_merger import TotalMerger
        except ImportError:
            logger.warning("total_merger module not available yet; total merge pending")
            return None
        return TotalMerger(
            self.state_root,
            require_human_approval=self.total_merge_require_human_approval,
            qa_config_provider=self._total_qa_config,
            evidence_log_writer=self._write_total_evidence_log,
            blob_store=getattr(remote, "blob_store", None) if remote else None,
            event_sink=self._total_event_sink,
            release_contracts=self.config.get("total_release_contracts"),
            # 2a：线上与 ExecutionService 懒构造共享同一工厂方法，避免
            # deliverable_audit 在真实 QA-FINAL 阶段被静默跳过。
            deliverable_auditor=ExecutionService._deliverable_auditor(),
            release_plan_provider=lambda project, spec: self.service.release_plan(project, spec),
            require_published_plan=True,
            check_config_provider=lambda session, bundle: build_project_check_config(
                session, bundle, self.config, self.base_dir),
            # T5：接缝静态检查点真实执行 build+smoke（复用 WorkspaceManager.run_build_and_smoke），
            # 不再因未注入 runner 而跳过构建冒烟（AGENTS.md §8.2 fail-open）。
            seam_build_smoke_runner=self._seam_build_smoke_runner,
        )

    def _seam_build_smoke_runner(self, workdir) -> Dict[str, Any]:
        """SEAM.BUILD_AND_ENTRY_STATIC 使用的真实 build/smoke 执行器。

        从隔离 checkout 的 ``contracts/tech_profile.yaml`` 读取 ``runtime_harness``
        并复用 ``WorkspaceManager.run_build_and_smoke`` 实跑构建与冒烟（run_mode=REAL）；
        任何缺失/异常都返回 FAIL（不静默放行）。runner 签名仅接收 workdir，project/spec
        从 TotalMerger 的 total_integration 目录布局解析。
        """
        from types import SimpleNamespace

        from se_contracts.integration_workspace import WorkspaceManager
        from se_contracts.schemas import TechProfile

        try:
            workdir = Path(workdir)
            total_root = (self.state_root / "total_integration").resolve()
            rel_parts: Tuple[str, ...] = ()
            try:
                rel_parts = workdir.resolve().relative_to(total_root).parts
            except Exception:
                rel_parts = ()
            project_id = rel_parts[0] if len(rel_parts) > 0 else "seam-project"
            spec_version = rel_parts[1] if len(rel_parts) > 1 else "seam-spec"
            profile_path = workdir / "contracts" / "tech_profile.yaml"
            if not profile_path.is_file():
                return {"result": "FAIL", "run_mode": "NONE",
                        "reason": "seam build/smoke: 缺少 contracts/tech_profile.yaml"}
            raw_profile = yaml.safe_load(profile_path.read_text(encoding="utf-8")) or {}
            profile = TechProfile.model_validate(raw_profile)
            if not (profile.runtime_harness or {}).get("build") and not (
                    profile.runtime_harness or {}).get("smoke"):
                return {"result": "FAIL", "run_mode": "NONE",
                        "reason": "seam build/smoke: tech_profile.runtime_harness 未声明 build/smoke 命令"}
            sess = SimpleNamespace(
                project_id=project_id, spec_version=spec_version, tech_profile=profile)
            manager = WorkspaceManager(
                total_root, self.state_root, evidence_log_writer=self._write_total_evidence_log)
            ok, rec, log_path = manager.run_build_and_smoke(
                sess, target_dir=workdir, stage="SEAM", target_id="BUILD_ENTRY_STATIC",
                attempt=1, is_mock_mode=False, force_run=True, timeout_sec=180,
                # 接缝检查点覆盖总工程跨模块范围，没有单组 task 上下文，
                # 必须按全量作用域（smoke_req_ids=None）执行，不得套用单组隔离令牌。
                smoke_req_ids=None)
            result = str(getattr(rec, "result", "") or ("PASS" if ok else "FAIL")).upper()
            evidence = getattr(rec, "evidence", None)
            if not isinstance(evidence, dict):
                model_dump = getattr(rec, "model_dump", None)
                evidence = (model_dump(mode="json") if callable(model_dump) else {}).get("evidence") or {}
            return {
                "result": result if result in {"PASS", "FAIL"} else "FAIL",
                "run_mode": str(getattr(rec, "run_mode", "") or "NONE"),
                "reason": str(evidence.get("error") or evidence.get("reason") or ""),
                "command": str(evidence.get("build_and_smoke_commands") or ""),
                "log_path": log_path or "",
            }
        except Exception as exc:
            return {"result": "FAIL", "run_mode": "NONE",
                    "reason": f"seam build/smoke runner error: {exc}"}

    def _total_qa_config(self, *args, **kwargs) -> Dict[str, Any]:
        service = getattr(self, "service", None)
        if service is not None:
            return service.total_qa_config(*args, **kwargs)
        # Pre-service construction window only: never hand out a usable
        # mock config -- the merger refuses this blocked marker instead of
        # silently producing mock QA evidence.
        return {
            "role": "total_qa", "mode": "mock", "pool_mode": "live",
            "effective_mode": "mock", "adapter": "mock", "provider": "mock",
            "mock_blocked_in_live": True,
            "blocked_reason": "执行层服务尚未就绪，total_qa 配置不可用；拒绝回落 mock 证据。",
        }

    def _write_total_evidence_log(self, project_id, filename, log_text) -> str:
        service = getattr(self, "service", None)
        if service is not None:
            return service.write_total_evidence_log(project_id, filename, log_text)
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", str(project_id or "project")) or "project"
        safe_name = Path(str(filename or "evidence.log")).name or "evidence.log"
        dest = self.state_root / safe_project / "evidence" / "logs" / safe_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(self.guard.redact_text(str(log_text)), encoding="utf-8")
        return f"evidence/logs/{safe_name}"

    def _total_event_sink(self, *args, **kwargs):
        service = getattr(self, "service", None)
        if service is not None:
            return service.record_total_event(*args, **kwargs)
        self._pending_total_events.append((args, kwargs))
        return None

    def _load_default_roster(self) -> Optional[Dict[str, Any]]:
        if not self._default_roster_path.is_file():
            return None
        try:
            raw = json.loads(self._default_roster_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else None
        except Exception:
            return None

    def _autorun_max_item_retries(self) -> int:
        """读取 autorun 对同一子项连续失败的自动重试上限（默认 3，可用配置覆盖）。"""
        raw_cfg = getattr(self, "config", None)
        cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
        candidates: List[Any] = []
        for key in ("execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                candidates.extend([section.get("max_item_retries"), section.get("max_retries")])
        candidates.extend([cfg.get("execution_autorun_max_item_retries"), cfg.get("autorun_max_item_retries")])
        for raw in candidates:
            if raw is None:
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value >= 0:
                return value
        return 3

    def _autorun_auto_approve(self, approve_pending: Optional[bool]) -> Tuple[bool, Optional[str]]:
        """解析 autorun 是否可自动通过待批件/重开阻塞（清单第 12 项）。

        默认关闭：待批件保留待人工审批。只有显式授权才开启——
        1) 调用方显式传 approve_pending=True（HTTP body 同名字段，如前端
           「⚡ 自动通过」按钮），来源记 explicit_request:approve_pending；
        2) 未传（None）时查显式配置：execution_autorun.auto_approve_pending
           / autorun.auto_approve_pending / execution_autorun_auto_approve_pending
           / autorun_auto_approve_pending / 环境变量
           SE_EXEC_AUTORUN_AUTO_APPROVE_PENDING，来源记命中的配置键名。
        返回 (enabled, approval_source)；source 随 approve/retryround
        命令写入审计，区分 auto 与 human_director。
        """
        if approve_pending is not None:
            if not isinstance(approve_pending, bool):
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID", "approve_pending 必须是布尔值。")
            return approve_pending, ("explicit_request:approve_pending" if approve_pending else None)
        cfg = self.config if isinstance(self.config, dict) else {}
        candidates: List[Tuple[Any, str]] = []
        for key in ("execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                candidates.append((section.get("auto_approve_pending"),
                                   f"config:{key}.auto_approve_pending"))
        candidates.extend([
            (cfg.get("execution_autorun_auto_approve_pending"),
             "config:execution_autorun_auto_approve_pending"),
            (cfg.get("autorun_auto_approve_pending"),
             "config:autorun_auto_approve_pending"),
            (os.environ.get("SE_EXEC_AUTORUN_AUTO_APPROVE_PENDING"),
             "env:SE_EXEC_AUTORUN_AUTO_APPROVE_PENDING"),
        ])
        for raw, source in candidates:
            if raw is None:
                continue
            if isinstance(raw, bool):
                enabled = raw
            elif isinstance(raw, str):
                enabled = raw.strip().lower() in {"1", "true", "yes", "on"}
            elif isinstance(raw, (int, float)):
                enabled = raw != 0
            else:
                continue
            return enabled, (source if enabled else None)
        return False, None

    def _autorun_max_workers(self, override: Optional[Any] = None) -> int:
        """读取 autorun 并行 worker 数：显式参数 > 配置 > 环境变量 SE_EXEC_AUTORUN_WORKERS > 默认 4。"""
        cfg = self.config if isinstance(self.config, dict) else {}
        candidates: List[Any] = []
        if override is not None:
            candidates.append(override)
        for key in ("execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                candidates.extend([section.get("max_workers"), section.get("workers")])
        candidates.extend([
            cfg.get("execution_autorun_max_workers"),
            cfg.get("execution_autorun_workers"),
            cfg.get("autorun_max_workers"),
            cfg.get("autorun_workers"),
            os.environ.get("SE_EXEC_AUTORUN_WORKERS"),
        ])
        for raw in candidates:
            if raw is None or isinstance(raw, bool):
                continue
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if value >= 1:
                return min(value, 32)
        return 4

    def _autorun_chain_policy(
        self,
        *,
        max_groups: Optional[Any] = None,
        max_errors: Optional[Any] = None,
        max_duration_sec: Optional[Any] = None,
        approve_pending: Optional[bool] = None,
        max_workers: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """解析 R-01 跨组链式自动推进的保守策略（默认不越过任何人工门）。

        - max_groups（默认 3）：单次调用最多开始驱动多少个组（含失败组）。
        - max_errors（默认 1）：累计失败/错误熔断阈值；默认首个错误即停。
        - max_duration_sec（默认 1800；0 表示不限）：组间检查的总时长预算。
        - allowed_integration_owners（默认 execution/orchestrator）：不在其中则
          以 unsupported_owner 拒绝推进。
        - terminal_statuses（默认各 owner 仅 MILESTONE_ACTIVE）：只有到达本 owner
          允许终态的组才自动继续；TECH_REJECTED 永远熔断，不可配为终态。
        - approve_pending 复用 `_autorun_auto_approve`：默认关闭，仅显式请求、
          显式配置或环境变量授权时开启，并保留真实 approval_source 审计。

        配置读取顺序：显式参数 > config["execution_autorun_chain"][key] >
        config["execution_autorun_chain_<key>"] > 对应环境变量（仅数值项）> 默认。
        策略不合法时抛 OrchestratorError(ERR_SCHEMA_INVALID)，不会静默放宽。
        """
        cfg = self.config if isinstance(self.config, dict) else {}
        section = cfg.get("execution_autorun_chain")
        section = section if isinstance(section, dict) else {}

        def _pick(key: str, explicit: Any, env: Optional[str] = None) -> Any:
            if explicit is not None:
                return explicit
            raw = section.get(key)
            if raw is not None:
                return raw
            top = cfg.get(f"execution_autorun_chain_{key}")
            if top is not None:
                return top
            if env:
                env_raw = os.environ.get(env)
                if env_raw is not None:
                    return env_raw
            return None

        def _as_int(raw: Any, name: str, minimum: int) -> int:
            if isinstance(raw, bool) or raw is None:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须为整数（>= {minimum}）。")
            try:
                value = int(raw)
            except (TypeError, ValueError) as exc:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须为整数（>= {minimum}）。") from exc
            if isinstance(raw, float) and raw != value:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须为整数（>= {minimum}）。")
            if value < minimum:
                raise OrchestratorError("ERR_SCHEMA_INVALID", f"{name} 必须 >= {minimum}。")
            return value

        raw_groups = _pick("max_groups", max_groups, "SE_EXEC_AUTORUN_CHAIN_MAX_GROUPS")
        groups_value = 3 if raw_groups is None else _as_int(raw_groups, "max_groups", 1)
        raw_errors = _pick("max_errors", max_errors, "SE_EXEC_AUTORUN_CHAIN_MAX_ERRORS")
        errors_value = 1 if raw_errors is None else _as_int(raw_errors, "max_errors", 1)
        raw_duration = _pick("max_duration_sec", max_duration_sec, "SE_EXEC_AUTORUN_CHAIN_MAX_DURATION_SEC")
        if raw_duration is None:
            duration_value = 1800.0
        else:
            if isinstance(raw_duration, bool):
                raise OrchestratorError("ERR_SCHEMA_INVALID", "max_duration_sec 必须为 >= 0 的数值（0 表示不限）。")
            try:
                duration_value = float(raw_duration)
            except (TypeError, ValueError) as exc:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "max_duration_sec 必须为 >= 0 的数值（0 表示不限）。") from exc
            if not (duration_value == duration_value) or duration_value in (float("inf"), float("-inf")) or duration_value < 0:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "max_duration_sec 必须为 >= 0 的有限数值（0 表示不限）。")

        raw_owners = section.get(
            "allowed_integration_owners",
            cfg.get("execution_autorun_chain_allowed_integration_owners"),
        )
        if raw_owners is None:
            owners = ["execution", "orchestrator"]
        else:
            if isinstance(raw_owners, str):
                raw_owners = [part.strip() for part in raw_owners.split(",") if part.strip()]
            if not isinstance(raw_owners, (list, tuple)) or not raw_owners:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "allowed_integration_owners 必须为非空列表。")
            owners = []
            for item in raw_owners:
                if not isinstance(item, str) or item not in ("execution", "orchestrator"):
                    raise OrchestratorError(
                        "ERR_SCHEMA_INVALID", "allowed_integration_owners 仅支持 execution/orchestrator。")
                if item not in owners:
                    owners.append(item)

        default_terminal = {"execution": ["MILESTONE_ACTIVE"], "orchestrator": ["MILESTONE_ACTIVE"]}
        raw_terminal = section.get(
            "terminal_statuses",
            cfg.get("execution_autorun_chain_terminal_statuses"),
        )
        if raw_terminal is None:
            terminal = {key: list(value) for key, value in default_terminal.items()}
        elif isinstance(raw_terminal, (list, tuple)):
            terminal = {key: list(raw_terminal) for key in ("execution", "orchestrator")}
        elif isinstance(raw_terminal, dict):
            unknown_owners = [key for key in raw_terminal if key not in ("execution", "orchestrator")]
            if unknown_owners:
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID",
                    f"terminal_statuses 含未知 owner：{', '.join(map(str, unknown_owners))}。")
            terminal = {
                key: list(raw_terminal.get(key, default_terminal[key]))
                for key in ("execution", "orchestrator")
            }
        else:
            raise OrchestratorError(
                "ERR_SCHEMA_INVALID", "terminal_statuses 必须为 owner->状态列表 的映射或状态列表。")
        for owner_key, statuses in terminal.items():
            if not isinstance(statuses, (list, tuple)) or not statuses:
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID", f"terminal_statuses[{owner_key}] 必须为非空状态列表。")
            for status in statuses:
                if status not in _AUTORUN_CHAIN_TERMINAL_STATUSES:
                    raise OrchestratorError(
                        "ERR_SCHEMA_INVALID",
                        f"terminal_statuses[{owner_key}] 含不支持的状态 {status!r}；"
                        f"仅允许 {', '.join(_AUTORUN_CHAIN_TERMINAL_STATUSES)}（TECH_REJECTED 永远熔断）。")
            if len(set(statuses)) != len(statuses):
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID", f"terminal_statuses[{owner_key}] 不可含重复状态。")
            terminal[owner_key] = list(statuses)

        approved, approval_source = self._autorun_auto_approve(approve_pending)
        workers = self._autorun_max_workers(max_workers)
        return {
            "max_groups": groups_value,
            "max_errors": errors_value,
            "max_duration_sec": duration_value,
            "allowed_integration_owners": owners,
            "terminal_statuses": terminal,
            "approve_pending": approved,
            "approval_source": approval_source,
            "max_workers": workers,
        }

    def _autorun_discipline_caps(self, project_id: str, workers: int) -> Optional[Dict[str, int]]:
        """返回每个工种生产者池可并发 submit 的上限；无生产者锁约束（mock/假服务）时返回 None。

        ``ProjectWorkers.reserve`` 对同一工种的每个执行 AI 使用非阻塞锁，超出并发会被拒绝为
        ``ERR_EXEC_CONFLICT``。因此并行调度必须按 roster 中该工种生产者数量限流，避免自相冲突。
        """
        try:
            if getattr(self.apply_command, "__func__", None) is not StandaloneExecutionRuntime.apply_command:
                return None
            svc = getattr(self, "service", None)
            if not isinstance(svc, ExecutionService):
                return None
            if getattr(svc.execute_command, "__func__", None) is not ExecutionService.execute_command:
                return None
            if bool(getattr(svc, "force_mock", False)):
                return None
            with self._lock:
                session, _bundle = self._require_project(project_id)
            settings = svc.ai_settings(session)
            roster = settings.get("roster") if isinstance(settings, dict) else None
            if not isinstance(roster, dict):
                return None
            if str(roster.get("effective_mode") or "").strip().lower() != "live":
                return None
            counts: Dict[str, int] = {}
            for agent in roster.get("producers") or []:
                if not isinstance(agent, dict):
                    continue
                discipline = str(agent.get("discipline") or "").strip()
                if discipline:
                    counts[discipline] = counts.get(discipline, 0) + 1
            if not counts:
                return None
            return {disc: max(1, count) for disc, count in counts.items()}
        except Exception:
            return None

    @staticmethod
    def _autorun_slot_key(discipline: str, caps: Optional[Dict[str, int]]) -> str:
        if not caps:
            return "_all"
        if caps.get(discipline):
            return discipline
        if discipline == "tech" and caps.get("system"):
            # ProjectWorkers.reserve 在无 tech 生产者时回退到 system 生产者池。
            return "system"
        return discipline

    def _review_budget_config(self) -> Dict[str, int]:
        """AI.REVIEW.v1 文本摘录预算（默认 32000/文件、160000 总计，可通过 execution_review 或 execution_autorun 覆盖）。"""
        from .artifacts import REVIEW_FILE_TEXT_LIMIT, REVIEW_TOTAL_TEXT_BUDGET

        file_limit = REVIEW_FILE_TEXT_LIMIT
        total_limit = REVIEW_TOTAL_TEXT_BUDGET
        cfg = self.config if isinstance(self.config, dict) else {}
        sections = []
        for key in ("execution_review", "execution_autorun", "autorun"):
            section = cfg.get(key)
            if isinstance(section, dict):
                sections.append(section)
        candidates_file: List[Any] = []
        candidates_total: List[Any] = []
        for section in sections:
            candidates_file.extend([
                section.get("file_char_limit"),
                section.get("excerpt_chars"),
                section.get("review_file_char_limit"),
                section.get("review_excerpt_chars"),
            ])
            candidates_total.extend([
                section.get("total_char_limit"),
                section.get("total_budget"),
                section.get("review_total_char_limit"),
                section.get("review_total_budget"),
            ])
        candidates_file.extend([
            cfg.get("execution_review_file_chars"),
            cfg.get("review_excerpt_chars"),
        ])
        candidates_total.extend([
            cfg.get("execution_review_total_chars"),
            cfg.get("review_total_chars"),
        ])
        for raw, target in ((candidates_file, "file"), (candidates_total, "total")):
            for value in raw:
                if value is None:
                    continue
                try:
                    parsed = int(value)
                except (TypeError, ValueError):
                    continue
                if parsed < 1:
                    continue
                if target == "file":
                    file_limit = parsed
                else:
                    total_limit = parsed
                break
        return {"file_char_limit": file_limit, "total_char_limit": total_limit}

    @staticmethod
    def _roster_agent_is_mock(agent: Any) -> bool:
        if not isinstance(agent, dict):
            return False
        adapter = str(agent.get("adapter") or "").strip().lower()
        provider = str(agent.get("provider") or "").strip().lower()
        return adapter == "mock" or provider == "mock"

    @staticmethod
    def _roster_agent_signature(agent: Any) -> Tuple[Any, ...]:
        if not isinstance(agent, dict):
            return ()
        return tuple(
            agent.get(key)
            for key in (
                "adapter",
                "provider",
                "model",
                "api_base",
                "api_key_env",
                "fallback_model",
                "max_tokens",
                "timeout_sec",
                "max_attempts",
            )
        )

    @classmethod
    def _sync_roster_agent(cls, incoming: Any, existing: Any, previous_default: Any) -> Any:
        """Merge one role slot when syncing a pool-wide default roster.

        Rules (never clobber a project's live configuration with mock):
        1. Incoming mock must not overwrite an existing live role -> keep existing.
        2. A role that the user manually customized (differs from the previous
           default) is preserved across syncs.
        3. Otherwise the incoming role wins (mock -> live upgrades too).
        """
        if not isinstance(incoming, dict):
            return copy.deepcopy(existing) if isinstance(existing, dict) else copy.deepcopy(incoming)
        if not isinstance(existing, dict):
            return copy.deepcopy(incoming)
        if (
            not cls._roster_agent_is_mock(existing)
            and cls._roster_agent_is_mock(incoming)
        ):
            return copy.deepcopy(existing)
        if (
            isinstance(previous_default, dict)
            and cls._roster_agent_signature(existing)
            != cls._roster_agent_signature(previous_default)
        ):
            return copy.deepcopy(existing)
        return copy.deepcopy(incoming)

    @classmethod
    def _merge_roster_for_sync(
        cls,
        incoming: Dict[str, Any],
        existing: Dict[str, Any],
        previous_default: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        merged = copy.deepcopy(incoming)
        existing = existing if isinstance(existing, dict) else {}
        prev = previous_default if isinstance(previous_default, dict) else {}
        # producers: keyed by id
        prev_producers = {
            str(a.get("id")): a
            for a in (prev.get("producers") or [])
            if isinstance(a, dict) and a.get("id")
        }
        existing_producers = {
            str(a.get("id")): a
            for a in (existing.get("producers") or [])
            if isinstance(a, dict) and a.get("id")
        }
        merged_producers = []
        for agent in incoming.get("producers") or []:
            if not isinstance(agent, dict):
                continue
            aid = str(agent.get("id") or "")
            merged_producers.append(
                cls._sync_roster_agent(
                    agent, existing_producers.get(aid), prev_producers.get(aid)
                )
            )
        # Preserve existing producers that the incoming pool omitted.
        incoming_ids = {str(a.get("id") or "") for a in merged_producers}
        for aid, agent in existing_producers.items():
            if aid not in incoming_ids and aid not in prev_producers:
                merged_producers.append(copy.deepcopy(agent))
        if merged_producers:
            merged["producers"] = merged_producers
        # reviewers: keyed by discipline
        merged_reviewers = {}
        incoming_reviewers = incoming.get("reviewers") if isinstance(incoming.get("reviewers"), dict) else {}
        existing_reviewers = existing.get("reviewers") if isinstance(existing.get("reviewers"), dict) else {}
        prev_reviewers = prev.get("reviewers") if isinstance(prev.get("reviewers"), dict) else {}
        for kind, agent in incoming_reviewers.items():
            merged_reviewers[kind] = cls._sync_roster_agent(
                agent, existing_reviewers.get(kind), prev_reviewers.get(kind)
            )
        for kind, agent in existing_reviewers.items():
            if kind not in merged_reviewers and kind not in prev_reviewers:
                merged_reviewers[kind] = copy.deepcopy(agent)
        if merged_reviewers:
            merged["reviewers"] = merged_reviewers
        # dispatch / merge / total_qa
        for role in ("dispatch", "merge", "total_qa"):
            if isinstance(incoming.get(role), dict):
                merged[role] = cls._sync_roster_agent(
                    incoming.get(role), existing.get(role), prev.get(role)
                )
        # Unified mode: a still-live project is never forced into mock by a sync.
        def _norm_mode(value: Any) -> str:
            raw = str(value or "").strip().lower()
            return "mock" if raw == "mock" else "live"

        existing_mode = _norm_mode(existing.get("pool_mode") or existing.get("mode"))
        incoming_mode = _norm_mode(incoming.get("pool_mode") or incoming.get("mode"))
        merged_prod = [
            merged.get(role)
            for role in ("dispatch", "merge")
        ] + list(merged.get("producers") or []) + list((merged.get("reviewers") or {}).values())
        merged_has_mock = any(cls._roster_agent_is_mock(a) for a in merged_prod)
        if merged_has_mock:
            mode_value = "mock"
        elif incoming_mode == "mock" and existing_mode == "live":
            mode_value = "live"
        else:
            mode_value = incoming_mode
        merged["mode"] = "mock" if mode_value == "mock" else "api"
        merged["pool_mode"] = mode_value
        merged.pop("effective_mode", None)
        return merged

    def set_default_roster(
        self,
        roster: Dict[str, Any],
        *,
        actor: str = "system_pool_sync",
        reason: str = "sync_default_roster",
    ) -> Dict[str, Any]:
        incoming = copy.deepcopy(roster) if isinstance(roster, dict) else {}
        change_actor = str(actor or "system_pool_sync").strip() or "system_pool_sync"
        change_reason = str(reason or "sync_default_roster").strip() or "sync_default_roster"
        with self._lock:
            previous_default = (
                dict(self._default_roster) if isinstance(self._default_roster, dict) else None
            )
            self._default_roster = dict(incoming)
            self._default_roster_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._default_roster_path.with_name(
                f"{self._default_roster_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
            )
            tmp.write_text(json.dumps(self._default_roster, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self._default_roster_path)
            updated: List[str] = []
            for pid in list(self._sessions.keys()):
                try:
                    cur = self.ai_settings(pid)
                    cur_roster = cur.get("roster") if isinstance(cur.get("roster"), dict) else {}
                    if int(cur.get("revision") or 0) == 0 or bool(getattr(self.service, "force_mock", False)):
                        merged = copy.deepcopy(incoming)
                    else:
                        merged = self._merge_roster_for_sync(incoming, cur_roster, previous_default)
                    if merged == cur_roster:
                        continue
                    self.ai_settings(
                        pid,
                        {
                            "revision": cur["revision"],
                            "roster": merged,
                            "actor": change_actor,
                            "reason": change_reason,
                        },
                    )
                    updated.append(pid)
                except Exception as exc:
                    logger.warning("Failed to propagate default roster [project=%s]: %s", pid, exc)
            raw_mode = str(
                self._default_roster.get("pool_mode") or self._default_roster.get("mode") or "live"
            ).strip().lower()
            self.invalidate_snapshot_cache()
            return {"updated_projects": updated, "mode": "mock" if raw_mode == "mock" else "live"}

    def effective_mode(self) -> str:
        """Effective L3 mode for status output: 'mock' | 'live' | 'mixed'."""
        if self.service.force_mock:
            return "mock"
        with self._lock:
            pids = sorted(self._sessions.keys())
            default_roster = dict(self._default_roster) if isinstance(self._default_roster, dict) else None
        modes: set[str] = set()
        for pid in pids:
            try:
                mode = str(self.ai_settings(pid).get("effective_mode") or "").strip().lower()
                if mode in ("live", "mock"):
                    modes.add(mode)
            except Exception:
                continue
        if not modes:
            raw = str(
                (default_roster or {}).get("pool_mode")
                or (default_roster or {}).get("mode")
                or "live"
            ).strip().lower()
            modes.add("mock" if raw == "mock" else "live")
        if modes == {"mock"}:
            return "mock"
        if modes == {"live"}:
            return "live"
        return "mixed"

    def load_handoff(
        self,
        handoff_dir: Path,
        *,
        engine_plugin_id: Optional[str] = None,
        selection_source: Optional[str] = None,
        _persist: bool = True,
    ) -> SessionState:
        from se_contracts.contract_validator import validate_handoff_for_execution

        auxiliary_mode = str((self.config or {}).get("ingest", {}).get("auxiliary_files", "compat"))
        bundle = validate_handoff_for_execution(handoff_dir.resolve(), auxiliary_mode=auxiliary_mode)
        with self._lock:
            session = _build_local_session_from_bundle(
                bundle,
                handoff_dir,
                self.config,
                engine_plugin_id=engine_plugin_id,
                selection_source=selection_source,
                base_dir=self.base_dir,
            )
            self._bundles[session.project_id] = bundle
            self._sessions[session.project_id] = session
            if _persist:
                self._save_persisted_projects()
            if self._default_roster is not None and not self.service.force_mock:
                try:
                    cur = self.service.ai_settings(session)
                    if cur.get("revision", 0) == 0:
                        self.service.ai_settings(
                            session,
                            {
                                "revision": cur["revision"],
                                "roster": self._default_roster,
                                "actor": "system_pool_sync",
                                "reason": "default_roster_on_load",
                            },
                        )
                except Exception as exc:
                    logger.warning("Failed to apply default roster on load [project=%s]: %s", session.project_id, exc)
            # 第 10 项启动对账：合流成功后、状态投影写入前中断的，
            # 按交付包摘要恢复投影且不重复合流；到期冻结一并处理。
            # 无已落盘计划时 service.reconcile 直接返回，不误建总工程。
            try:
                self.service.reconcile(session, bundle, recovery_only=True)
            except Exception:
                logger.exception(
                    "startup execution reconcile failed [project=%s]",
                    session.project_id)
            self.invalidate_snapshot_cache(session.project_id)
            return session

    def reload_project_binding(
        self,
        project_id: str,
        *,
        handoff_dir: str,
        engine_plugin_id: str,
        plan_sha256: str = "",
    ) -> Dict[str, Any]:
        """Safely reload a project's handoff & engine binding ONLY when 0 packages are merged."""
        if not project_id or not isinstance(project_id, str):
            raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少有效的 project_id。")
        raw_hdir = str(handoff_dir or "").strip()
        if not raw_hdir:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
        req_engine = str(engine_plugin_id or "").strip().lower()
        if not req_engine:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 engine_plugin_id 参数。")
        target = Path(raw_hdir).expanduser()
        if not target.is_absolute():
            target = self.base_dir / target
        target = target.resolve()
        if not target.is_dir() or not (target / "manifest.json").is_file():
            raise OrchestratorError("ERR_HANDOFF_NOT_FOUND", "handoff_dir 不存在或缺少 manifest.json。")

        # Heavy handoff validation & engine profile checks run outside self._lock so
        # healthchecks / live-status / unrelated projects are never blocked by disk I/O.
        from se_contracts.contract_validator import validate_handoff_for_execution

        auxiliary_mode = str((self.config or {}).get("ingest", {}).get("auxiliary_files", "compat"))
        validated_bundle = validate_handoff_for_execution(target, auxiliary_mode=auxiliary_mode)
        if validated_bundle.manifest.project_id != project_id:
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                f"reload_project_binding 的 handoff 项目 ID ({validated_bundle.manifest.project_id}) 与目标 ({project_id}) 不一致。",
            )
        propose_tech_profile(
            validated_bundle,
            engine_plugin_id=req_engine,
            selection_source="engine_switch_reload",
        )

        merged_count = 0
        with self._lock:
            db_path = Path(self.service.database)
            if db_path.is_file():
                with closing(sqlite3.connect(str(db_path), timeout=30.0)) as db:
                    db.execute("PRAGMA busy_timeout=30000")
                    has_tp = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='total_packages'"
                    ).fetchone()
                    if has_tp:
                        row = db.execute(
                            "SELECT COUNT(*) FROM total_packages "
                            "WHERE project_id=? AND status IN ('MERGED', 'ACCEPTED', 'MILESTONE_ACTIVE', 'ACTIVE')",
                            (project_id,),
                        ).fetchone()
                        merged_count = int(row[0] or 0) if row else 0
            if merged_count > 0:
                raise OrchestratorError(
                    "ERR_EXEC_CONFLICT",
                    f"项目 {project_id} 已有 {merged_count} 个已合流包，禁止切换引擎重载绑定。",
                    {"merged_packages": merged_count, "project_id": project_id},
                )
            if db_path.is_file():
                with closing(sqlite3.connect(str(db_path), timeout=30.0)) as db, db:
                    db.execute("PRAGMA busy_timeout=30000")
                    has_ep = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_plans'"
                    ).fetchone()
                    if has_ep:
                        db.execute("DELETE FROM execution_plans WHERE project_id=?", (project_id,))
                    has_ti = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='total_integration'"
                    ).fetchone()
                    if has_ti:
                        db.execute(
                            "DELETE FROM total_integration WHERE project_id=? AND (head_commit IS NULL OR head_commit='')",
                            (project_id,),
                        )
            sess = self.load_handoff(
                target,
                engine_plugin_id=req_engine,
                selection_source="engine_switch_reload",
                _persist=True,
            )
            save_gens = getattr(self.service, "_save_gens", None)
            if isinstance(save_gens, dict):
                for k in [key for key in save_gens if key[0] == project_id]:
                    save_gens.pop(k, None)
            self.invalidate_snapshot_cache(project_id)
            return {
                "ok": True,
                "project_id": sess.project_id,
                "spec_version": sess.spec_version,
                "engine_plugin_id": sess.tech_profile.engine_plugin_id if sess.tech_profile else req_engine,
                "engine_selection_source": sess.tech_profile.engine_selection_source if sess.tech_profile else "engine_switch_reload",
                "handoff_dir": sess.handoff_dir,
                "merged_packages": 0,
                "previous_plan_sha256": str(plan_sha256 or "").strip(),
                "plan_sha256_reset": True,
            }

    def list_projects(self) -> List[str]:
        with self._lock:
            return sorted(self._sessions.keys())

    def project_busy_state(self, project_id: str) -> Dict[str, Any]:
        """汇总 L3 运行态（active_autoruns / 在途 EXECUTING / AI 在途预留）。"""
        self._ensure_snapshot_cache_state()
        with self._snapshot_cache_lock:
            active_count = int(self._active_autoruns.get(project_id, 0) or 0)
        active_runs = self.active_autoruns_for(project_id)
        executing: List[Dict[str, Any]] = []
        db_path = Path(self.service.database)
        if db_path.is_file():
            try:
                with closing(self.service._connect()) as db:
                    try:
                        rows = db.execute(
                            "SELECT spec_version, state FROM execution_plans WHERE project_id=?",
                            (project_id,),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    for spec_version, raw_state in rows:
                        try:
                            plan = json.loads(raw_state)
                        except Exception:
                            continue
                        if not isinstance(plan, dict):
                            continue
                        for gid, group in (plan.get("dispatched") or {}).items():
                            if not isinstance(group, dict):
                                continue
                            for tid, item in (group.get("items") or {}).items():
                                if isinstance(item, dict) and str(item.get("state") or "") == "EXECUTING":
                                    executing.append(
                                        {
                                            "spec_version": spec_version,
                                            "group_id": gid,
                                            "task_id": tid,
                                            "state": "EXECUTING",
                                        }
                                    )
            except Exception as exc:
                logger.debug("project_busy_state DB scan failed [project=%s]: %s", project_id, exc)
        ai_inflight: List[Dict[str, Any]] = []
        ai_runner = getattr(self.service, "ai_runner", None)
        if ai_runner is not None and hasattr(ai_runner, "_lock"):
            with ai_runner._lock:
                for key in list(getattr(ai_runner, "_inflight", {}).keys()):
                    if isinstance(key, tuple) and key and key[0] == project_id:
                        ai_inflight.append(
                            {
                                "action": key[1] if len(key) > 1 else None,
                                "group_id": key[2] if len(key) > 2 else None,
                                "task_id": key[3] if len(key) > 3 else None,
                            }
                        )
        return {
            "busy": bool(active_count > 0 or active_runs or executing or ai_inflight),
            "active_autorun_count": active_count,
            "active_autoruns": active_runs,
            "executing": executing,
            "ai_inflight": ai_inflight,
        }

    def is_project_busy(self, project_id: str) -> bool:
        return bool(self.project_busy_state(project_id).get("busy"))

    def _remove_loaded_project_entry(self, project_id: str, warnings: List[str]) -> bool:
        try:
            path = Path(self._loaded_projects_path)
            if not path.is_file():
                return False
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or project_id not in data:
                return False
            data.pop(project_id, None)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(path)
            return True
        except Exception as exc:
            warnings.append(f"更新已加载项目索引失败: {exc}")
            return False

    def delete_project(self, project_id: str) -> Dict[str, Any]:
        """安全删除 L3 项目：运行态保护 → SQLite/内存清理 → 目录清理（幂等）。"""
        pid = str(project_id or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", pid) or ".." in pid:
            raise OrchestratorError(
                "ERR_SCHEMA_INVALID",
                f"非法 project_id: {project_id!r}",
                {"project_id": pid},
            )
        busy = self.project_busy_state(pid)
        if busy.get("busy"):
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                "该项目当前有任务正在运行，请先停止或暂停后再删除。",
                {"project_id": pid, **busy},
            )
        warnings: List[str] = []
        with self._lock:
            session = self._sessions.get(pid)
            project_tags = set(session.tasks.keys()) if session is not None else set()
            state_dir = Path(self.state_root) / pid
            total_root = Path(self.state_root) / "total_integration"
            total_dir = total_root / pid
            loaded_entry = False
            try:
                path = Path(self._loaded_projects_path)
                if path.is_file():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    loaded_entry = isinstance(data, dict) and pid in data
            except Exception:
                loaded_entry = False
            existed = bool(
                pid in self._sessions
                or pid in self._bundles
                or loaded_entry
                or state_dir.exists()
                or total_dir.exists()
            )
            service_result = self.service.delete_project(pid, project_tags=project_tags)
            existed = bool(existed or service_result.get("existed_in_db"))
            self._sessions.pop(pid, None)
            self._bundles.pop(pid, None)
            self.invalidate_snapshot_cache(pid)
            self._ensure_snapshot_cache_state()
            with self._snapshot_cache_lock:
                self._snapshot_mutation_gen.pop(pid, None)
                for key in [k for k in self._snapshot_flight_locks if k[0] == pid]:
                    self._snapshot_flight_locks.pop(key, None)
                self._active_autoruns.pop(pid, None)
                self._active_autorun_meta.pop(pid, None)
                self._active_autorun_rev = int(getattr(self, "_active_autorun_rev", 0) or 0) + 1
            for attr in (
                "_autorun_locks",
                "_total_merge_locks",
                "_dispatch_locks",
            ):
                mapping = getattr(self, attr, None)
                if isinstance(mapping, dict):
                    mapping.pop(pid, None)
            for attr in ("_autorun_group_locks", "_wave_discipline_sems"):
                mapping = getattr(self, attr, None)
                if isinstance(mapping, dict):
                    for key in [k for k in mapping if isinstance(k, tuple) and k and k[0] == pid]:
                        mapping.pop(key, None)
            chain_cache = getattr(self, "_autorun_chain_replays", None)
            if isinstance(chain_cache, dict):
                for key in [k for k in chain_cache if isinstance(k, tuple) and k and k[0] == pid]:
                    chain_cache.pop(key, None)
            jobs_reg = getattr(self, "autorun_jobs", None)
            if jobs_reg is not None and hasattr(jobs_reg, "purge_project"):
                jobs_reg.purge_project(pid)
            if self._remove_loaded_project_entry(pid, warnings):
                existed = True
            if _safe_delete_dir_within(Path(self.state_root), state_dir, warnings):
                existed = True
            if _safe_delete_dir_within(total_root, total_dir, warnings):
                existed = True
            return {
                "ok": True,
                "project_id": pid,
                "deleted": bool(existed),
                "warnings": warnings,
                "deleted_rows": service_result.get("deleted_rows", {}),
            }

    def list_project_items(self) -> List[Dict[str, str]]:
        with self._lock:
            items: List[Dict[str, str]] = []
            for pid in sorted(self._sessions.keys()):
                sess = self._sessions[pid]
                name = str(getattr(sess, "project_name", "") or "").strip()
                if not name or name == pid:
                    name = resolve_project_display_name(
                        pid,
                        handoff_dir=Path(sess.handoff_dir) if getattr(sess, "handoff_dir", None) else None,
                        base_dir=self.base_dir,
                    )
                    if name:
                        sess.project_name = name
                items.append({"project_id": pid, "project_name": name or pid})
            return items

    def _require_project(self, project_id: str) -> Tuple[SessionState, HandoffBundle]:
        session = self._sessions.get(project_id)
        bundle = self._bundles.get(project_id)
        if session is None or bundle is None:
            raise OrchestratorError("ERR_PROJECT_NOT_FOUND", f"执行层未加载项目: {project_id}")
        return session, bundle

    def _project_refs(self, project_id: str) -> Tuple[SessionState, HandoffBundle]:
        """F9：短暂持锁取引用；只读调用在锁外执行，不被 autorun 写路径阻塞。"""
        with self._lock:
            return self._require_project(project_id)

    def _ensure_snapshot_cache_state(self) -> None:
        if not hasattr(self, "_snapshot_cache_lock"):
            self._snapshot_cache_lock = threading.Lock()
            self._snapshot_cache = {}
            self._snapshot_flight_locks = {}
            self._snapshot_mutation_gen = {}
            self._snapshot_global_gen = 0
            self._active_autoruns = {}
            self._active_autorun_meta = {}
            self._active_autorun_rev = 0
            self._state_clock = 0
            self._snapshot_cache_ttl = 1.5
        else:
            if not hasattr(self, "_active_autorun_meta"):
                self._active_autorun_meta = {}
            if not hasattr(self, "_active_autoruns"):
                self._active_autoruns = {}
            if not hasattr(self, "_active_autorun_rev"):
                self._active_autorun_rev = 0
            if not hasattr(self, "_state_clock"):
                self._state_clock = 0

    def invalidate_snapshot_cache(self, project_id: Optional[str] = None) -> None:
        self._ensure_snapshot_cache_state()
        now_ms = int(time.time() * 1000)
        with self._snapshot_cache_lock:
            prev_clock = int(getattr(self, "_state_clock", 0) or 0)
            self._state_clock = max(now_ms, prev_clock + 1)
            if project_id is None:
                self._snapshot_global_gen += 1
                self._snapshot_cache.clear()
            else:
                self._snapshot_mutation_gen[project_id] = self._snapshot_mutation_gen.get(project_id, 0) + 1
                for k in [k for k in self._snapshot_cache if k[0] == project_id]:
                    self._snapshot_cache.pop(k, None)

    def state_clock(self) -> int:
        """Monotonic per-process state clock (wall-clock ms, never decreases)."""
        self._ensure_snapshot_cache_state()
        now_ms = int(time.time() * 1000)
        with self._snapshot_cache_lock:
            prev = int(getattr(self, "_state_clock", 0) or 0)
            val = max(now_ms, prev + 1)
            self._state_clock = val
            return val

    def active_autorun_rev(self) -> int:
        """Monotonic revision bumped on every autorun enter/update/exit."""
        self._ensure_snapshot_cache_state()
        with self._snapshot_cache_lock:
            return int(getattr(self, "_active_autorun_rev", 0) or 0)

    def _snapshot_flight_lock(self, project_id: str, variant: str) -> threading.Lock:
        self._ensure_snapshot_cache_state()
        key = (project_id, variant)
        with self._snapshot_cache_lock:
            lock = self._snapshot_flight_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._snapshot_flight_locks[key] = lock
            return lock

    def _snapshot_cache_key(self, project_id: str, session: SessionState) -> Optional[Tuple[Any, ...]]:
        self._ensure_snapshot_cache_state()
        svc = getattr(self, "service", None)
        if svc is None or not hasattr(svc, "database") or not hasattr(svc, "_connect"):
            return None
        db_path = getattr(svc, "database", None)
        if db_path is None or not Path(db_path).exists():
            return None
        spec = session.spec_version
        key = (project_id, spec)
        try:
            with closing(svc._connect()) as db:
                ev_row = db.execute(
                    "SELECT COALESCE(MAX(seq), 0), COUNT(*) FROM execution_events "
                    "WHERE project_id=? AND spec_version=?",
                    key,
                ).fetchone()
                ev_seq, ev_cnt = int(ev_row[0] or 0), int(ev_row[1] or 0)
                usage_row = db.execute(
                    "SELECT COALESCE(SUM(calls_used), 0), COALESCE(SUM(cost_used), 0), "
                    "COALESCE(MAX(updated_at), 0) FROM execution_usage "
                    "WHERE project_id=? AND spec_version=?",
                    key,
                ).fetchone()
                calls_u = int(usage_row[0] or 0)
                cost_u = round(float(usage_row[1] or 0.0), 6)
                usage_ts = float(usage_row[2] or 0.0)
                ai_row = db.execute(
                    "SELECT COALESCE(revision, 0) FROM execution_ai_settings WHERE project_id=?",
                    (project_id,),
                ).fetchone()
                ai_rev = int(ai_row[0] or 0) if ai_row else 0
                try:
                    ti_row = db.execute(
                        "SELECT state_revision, updated_at, state, head_commit, rework_generation "
                        "FROM total_integration WHERE project_id=? AND spec_version=?",
                        key,
                    ).fetchone()
                    ti_sig = tuple(ti_row) if ti_row else ()
                except sqlite3.OperationalError:
                    ti_sig = ()
                try:
                    te_row = db.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM total_events "
                        "WHERE project_id=? AND spec_version=?",
                        key,
                    ).fetchone()
                    te_max = int(te_row[0] or 0) if te_row else 0
                except sqlite3.OperationalError:
                    te_max = 0
                try:
                    tp_row = db.execute(
                        "SELECT COUNT(*) FROM total_packages "
                        "WHERE project_id=? AND spec_version=?",
                        key,
                    ).fetchone()
                    tp_cnt = int(tp_row[0] or 0) if tp_row else 0
                except sqlite3.OperationalError:
                    tp_cnt = 0
            save_gens = getattr(svc, "_save_gens", None)
            save_gen = int(save_gens.get(key, 0)) if isinstance(save_gens, dict) else 0
            jobs_reg = getattr(self, "autorun_jobs", None)
            active_jobs_sig: Tuple[Any, ...] = ()
            if jobs_reg is not None and hasattr(jobs_reg, "active_jobs_for"):
                try:
                    active_jobs = jobs_reg.active_jobs_for(project_id)
                    active_jobs_sig = tuple(sorted(
                        (
                            str(j.get("job_id") or ""),
                            str(j.get("job_kind") or j.get("kind") or ""),
                            str(j.get("group_id") or ""),
                            str(j.get("status") or ""),
                            str(j.get("stage") or ""),
                            str(j.get("stage_label") or ""),
                            bool(j.get("meta_exited")),
                        )
                        for j in active_jobs
                    ))
                except Exception:
                    active_jobs_sig = ()
            with self._snapshot_cache_lock:
                global_gen = self._snapshot_global_gen
                mut_gen = self._snapshot_mutation_gen.get(project_id, 0)
                active_ar = self._active_autoruns.get(project_id, 0)
                autorun_rev = int(getattr(self, "_active_autorun_rev", 0) or 0)
            return (
                global_gen,
                mut_gen,
                save_gen,
                active_ar,
                autorun_rev,
                active_jobs_sig,
                spec,
                str(getattr(session, "project_state", "")),
                bool(getattr(svc, "force_mock", False)),
                ev_seq,
                ev_cnt,
                calls_u,
                cost_u,
                usage_ts,
                ai_rev,
                ti_sig,
                te_max,
                tp_cnt,
            )
        except Exception:
            return None

    def _get_cached_snapshot(self, project_id: str, variant: str, session: SessionState, builder):
        self._ensure_snapshot_cache_state()
        cache_slot = (project_id, variant)
        ttl = float(getattr(self, "_snapshot_cache_ttl", 1.5))
        ck = self._snapshot_cache_key(project_id, session)
        if ck is None:
            return builder()
        now = time.monotonic()
        with self._snapshot_cache_lock:
            entry = self._snapshot_cache.get(cache_slot)
            if entry is not None and entry[0] == ck and (now - entry[1]) < ttl:
                return entry[2]
        flight = self._snapshot_flight_lock(project_id, variant)
        with flight:
            ck = self._snapshot_cache_key(project_id, session)
            if ck is None:
                return builder()
            now = time.monotonic()
            with self._snapshot_cache_lock:
                entry = self._snapshot_cache.get(cache_slot)
                if entry is not None and entry[0] == ck and (now - entry[1]) < ttl:
                    return entry[2]
            value = builder()
            after_ck = self._snapshot_cache_key(project_id, session)
            if after_ck == ck:
                with self._snapshot_cache_lock:
                    self._snapshot_cache[cache_slot] = (ck, time.monotonic(), value)
            return value

    def _build_light_snapshot(self, session: SessionState, bundle: HandoffBundle) -> Dict[str, Any]:
        try:
            snap = self.service.snapshot(session, bundle, include_heavy=False)
        except TypeError:
            snap = self.service.snapshot(session, bundle)
        # The lightweight integration projection carries only state/counts/packages;
        # enrich the small scalar fields so /live-status reports the same compact
        # integration summary whether it served a light or full snapshot.
        integ = snap.get("integration") if isinstance(snap, dict) else None
        if isinstance(integ, dict) and integ.get("available"):
            try:
                getter = getattr(self.service, "_get_total_merger", None)
                merger = getter() if callable(getter) else None
                light_fn = getattr(merger, "light_integration_projection", None)
                if callable(light_fn):
                    light = light_fn(session.project_id, session.spec_version)
                    if isinstance(light, dict):
                        for key in ("head_commit", "head_commit_short", "qa_final", "final_delivery"):
                            if integ.get(key) is None and key in light:
                                integ[key] = light[key]
            except Exception as exc:
                logger.warning(
                    "Failed to enrich light integration projection [project=%s spec=%s]: %s",
                    session.project_id, session.spec_version, exc,
                )
        if isinstance(snap, dict):
            snap["state_clock"] = self.state_clock()
            snap["active_autorun_rev"] = self.active_autorun_rev()
        return snap

    def get_snapshot(self, project_id: str) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        return self._attach_busy_state(project_id, self.service.snapshot(session, bundle))

    def get_live_status_snapshot(self, project_id: str) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        return self._get_cached_snapshot(
            project_id,
            "light",
            session,
            lambda: self._build_light_snapshot(session, bundle),
        )

    def get_snapshot_json(self, project_id: str) -> bytes:
        session, bundle = self._project_refs(project_id)
        return self._get_cached_snapshot(
            project_id,
            "full_json",
            session,
            lambda: (json.dumps(self._attach_busy_state(project_id, self.service.snapshot(session, bundle)), ensure_ascii=False) + "\n").encode("utf-8"),
        )

    def get_screen(self, project_id: str) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        return self.service.screen_snapshot(session, bundle)

    def get_check_index(self, project_id: str) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        cfg = build_project_check_config(session, bundle, self.config, self.base_dir)
        return {"production": False, "config": cfg}

    def ai_settings(self, project_id: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        session, _ = self._project_refs(project_id)
        if body is None:  # 只读不拿写锁
            return self.service.ai_settings(session, None)
        with self._lock:  # 写 roster 仍串行化
            try:
                return self.service.ai_settings(session, body)
            finally:
                self.invalidate_snapshot_cache(project_id)

    def health_snapshot(self) -> Dict[str, Any]:
        """F9：/api/health 快路径——不拿 _lock、不查 DB、不逐项目读 roster。

        autorun 长生产/总合流期间 health 必须秒回；mode 用默认 roster
        口径近似（精确 effective_mode 仍可经状态接口查）。
        """
        projects = sorted(list(self._sessions.keys()))
        if self.service.force_mock:
            mode = "mock"
        else:
            raw = str((self._default_roster or {}).get("pool_mode")
                      or (self._default_roster or {}).get("mode")
                      or "live").strip().lower() \
                if isinstance(self._default_roster, dict) else "live"
            mode = "mock" if raw == "mock" else "live"
        return {"projects": projects, "mode": mode}

    def test_ai_connection(self, project_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self._require_project(project_id)
        return self.service.ai_runner.test_connection(body, force_mock=self.service.force_mock)

    def _require_live_total_qa(self, project_id: str, action: str) -> None:
        """Refuse live production/merge/QA actions while total_qa is a mock placeholder.

        An explicit mock process/roster is still allowed (offline tests/demos); only
        a live roster with a mock total_qa is blocked, because mock QA evidence can
        never release and running the pipeline would silently waste real API calls.
        """
        svc = getattr(self, "service", None)
        if svc is None or bool(getattr(svc, "force_mock", False)):
            return
        with self._lock:
            session = self._sessions.get(project_id)
        if session is None:
            return
        try:
            settings = svc.ai_settings(session)
        except Exception:
            return
        roster = settings.get("roster") if isinstance(settings, dict) else None
        if not isinstance(roster, dict):
            return
        if str(settings.get("effective_mode") or "").strip().lower() == "mock":
            return
        if str(roster.get("pool_mode") or roster.get("mode") or "").strip().lower() == "mock":
            return
        qa = roster.get("total_qa") if isinstance(roster.get("total_qa"), dict) else {}
        adapter = str(qa.get("adapter") or "").strip().lower()
        provider = str(qa.get("provider") or "").strip().lower()
        model = str(qa.get("model") or "").strip()
        if adapter == "mock" or provider == "mock" or not model:
            raise OrchestratorError(
                "ERR_EXEC_AI_CONFIG",
                "执行层处于真实模型模式，但总合流独立 QA（total_qa）仍为 mock 占位，"
                "不能开始真实生产/合流/终检（mock 验收证据不可发布）。"
                "请到模型中心为 total_qa 配置真实 API（或本地 CLI）模型并应用，"
                "或显式切换为 mock 模式后再操作。",
                {
                    "reason": "total_qa_mock_in_live",
                    "action": action,
                    "role": "total_qa",
                    "adapter": adapter or "mock",
                    "provider": provider or "mock",
                },
            )

    def _gate_bypass_depth(self) -> int:
        local = getattr(self, "_gate_bypass_local", None)
        if local is None:
            local = threading.local()
            self._gate_bypass_local = local
        return int(getattr(local, "depth", 0) or 0)

    def _gate_bypass_enter(self) -> None:
        local = getattr(self, "_gate_bypass_local", None)
        if local is None:
            local = threading.local()
            self._gate_bypass_local = local
        local.depth = int(getattr(local, "depth", 0) or 0) + 1

    def _gate_bypass_exit(self) -> None:
        local = getattr(self, "_gate_bypass_local", None)
        if local is None:
            return
        local.depth = max(0, int(getattr(local, "depth", 0) or 0) - 1)

    _LIVE_TOTAL_QA_GATED_ACTIONS = frozenset({
        # Gate actions that actually run the total merger / QA-FINAL / final
        # acceptance against the total_qa slot. Pure setup/submission actions
        # (dispatch/deliver) don't spend total_qa and stay usable for
        # per-task production and hot-swap workflows; autorun_wave/chain are
        # gated at their own entry below.
        "receive",
        "activate",
        "run_qa_final",
        "declare_complete",
        "accept_total",
    })

    _TRACKED_BUSY_COMMAND_LABELS: Dict[str, str] = {
        "run_qa_final": "正在运行终检（QA-FINAL）",
        "declare_complete": "正在宣布全部交完",
        "accept_total": "正在执行总验收与正式发布",
        "reject_total": "正在按组打回返工",
        "receive": "正在执行总合流验证与合入",
        "activate": "正在激活合流里程碑",
        "submit": "正在提交任务产出",
    }

    _TOTAL_LEVEL_BUSY_ACTIONS = frozenset({
        "run_qa_final",
        "declare_complete",
        "accept_total",
        "reject_total",
    })

    def _emit_execution_stage_event(
        self,
        session: SessionState,
        event_type: str,
        payload: Dict[str, Any],
    ) -> None:
        """Persist a lightweight progress event into execution_events immediately."""
        key = (session.project_id, session.spec_version)
        try:
            with closing(self.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self.service._emit(
                    db,
                    key,
                    None,
                    event_type,
                    dict(payload),
                    source="execution",
                    actor="execution",
                )
        except Exception as exc:
            logger.debug("emit execution stage event failed (%s/%s): %s", session.project_id, event_type, exc)
        self.invalidate_snapshot_cache(session.project_id)

    def apply_command(
        self,
        project_id: str,
        action: str,
        body: Dict[str, Any],
        *,
        allow_live: bool = True,
        _qa_progress_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            session, bundle = self._require_project(project_id)
        if action in self._LIVE_TOTAL_QA_GATED_ACTIONS and self._gate_bypass_depth() == 0:
            self._require_live_total_qa(project_id, action)

        def _on_usage(calls: int, cost: float) -> None:
            with self._lock:
                self.service.record_usage(
                    session, calls=calls, cost=cost,
                    authorization_id=body.get("authorization_id"),
                )
            self.invalidate_snapshot_cache(project_id)

        busy_token: Optional[str] = None
        cb_token = None
        stage_cb_token = None
        tracked_label = self._TRACKED_BUSY_COMMAND_LABELS.get(action)
        if tracked_label is not None:
            raw_gid = str(body.get("group_id") or "").strip() if isinstance(body, dict) else ""
            busy_gid = raw_gid or ("__total__" if action in self._TOTAL_LEVEL_BUSY_ACTIONS else None)
            busy_token = self._autorun_enter(
                project_id,
                group_id=busy_gid,
                label=tracked_label,
                action=action,
                kind="action",
                stage=action,
                stage_label=tracked_label,
            )
            if action in ("submit", "receive", "activate", "run_qa_final", "accept_total"):
                def _on_stage_progress(ev: Dict[str, Any]) -> None:
                    if busy_token is None:
                        return
                    fields: Dict[str, Any] = {
                        "stage": str(ev.get("stage") or "").strip() or None,
                        "stage_label": str(
                            ev.get("stage_label") or ev.get("label") or ""
                        ).strip() or None,
                        "current_group_id": ev.get("current_group_id"),
                        "current_task_id": ev.get("current_task_id"),
                        "current_task_title": ev.get("current_task_title"),
                    }
                    if "current" in ev:
                        fields["current"] = ev.get("current")
                    if "total" in ev:
                        fields["total"] = ev.get("total")
                    if ev.get("stage_group_id") is not None:
                        fields["stage_group_id"] = ev.get("stage_group_id")
                    self._autorun_update(project_id, busy_token, **fields)

                stage_cb_token = set_execution_stage_progress_callback(_on_stage_progress)
            if action == "run_qa_final":
                def _on_qa_progress(ev: Dict[str, Any]) -> None:
                    stage = str(ev.get("stage") or "").strip()
                    stage_label = str(ev.get("label") or "").strip()
                    status_val = str(ev.get("status") or "running").strip()
                    current_val = ev.get("current")
                    total_val = ev.get("total")
                    stage_gid = str(ev.get("group_id") or "").strip()
                    combined_label = (
                        f"{tracked_label}：{stage_label}" if stage_label else tracked_label
                    )
                    if busy_token is not None:
                        self._autorun_update(
                            project_id,
                            busy_token,
                            label=combined_label,
                            stage=stage or None,
                            stage_label=stage_label or None,
                            current=current_val,
                            total=total_val,
                            stage_group_id=stage_gid or None,
                        )
                    self._emit_execution_stage_event(
                        session,
                        "qa_final_stage",
                        {
                            "stage": stage,
                            "label": stage_label,
                            "current": current_val,
                            "total": total_val,
                            "group_id": stage_gid,
                            "status": status_val,
                        },
                    )
                    if callable(_qa_progress_hook):
                        try:
                            _qa_progress_hook(dict(ev))
                        except Exception as hook_exc:
                            logger.debug("qa_final job progress hook failed: %s", hook_exc)

                cb_token = set_qa_final_progress_callback(_on_qa_progress)

        try:
            return self.service.execute_command(session, bundle, action, body, allow_live=allow_live, on_usage=_on_usage)
        finally:
            if cb_token is not None:
                reset_qa_final_progress_callback(cb_token)
            if stage_cb_token is not None:
                reset_execution_stage_progress_callback(stage_cb_token)
            if busy_token is not None:
                self._autorun_exit(project_id, busy_token)
            self.invalidate_snapshot_cache(project_id)

    def submit_qa_final_job(
        self,
        project_id: str,
        body: Dict[str, Any],
        *,
        allow_live: bool = True,
        jobs_reg: Any = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """Submit ``run_qa_final`` as a deduplicated background job returning HTTP 202."""
        with self._lock:
            self._require_project(project_id)
        reg = jobs_reg if jobs_reg is not None else getattr(self, "autorun_jobs", None)
        if reg is None:
            from .autorun_jobs import AutorunJobs

            reg = AutorunJobs()
            self.autorun_jobs = reg

        clean_body = {k: v for k, v in (body or {}).items() if k != "async"}
        quoted_pid = quote(project_id, safe="")

        with reg.lock:
            for existing in reg.jobs.values():
                if (
                    existing.get("project_id") == project_id
                    and existing.get("action") == "run_qa_final"
                    and existing.get("status") in ("queued", "running")
                ):
                    exist_id = str(existing["job_id"])
                    return 202, {
                        "ok": True,
                        "accepted": True,
                        "deduped": True,
                        "action": "run_qa_final",
                        "project_id": project_id,
                        "job_id": exist_id,
                        "status": str(existing.get("status") or "running"),
                        "stage": existing.get("stage"),
                        "stage_label": existing.get("stage_label"),
                        "job_url": str(
                            existing.get("job_url")
                            or f"/api/projects/{quoted_pid}/execution/jobs/{exist_id}"
                        ),
                    }
            if len(reg.jobs) >= 64:
                oldest = next(
                    (
                        k for k, j in reg.jobs.items()
                        if j.get("status") not in ("queued", "running")
                    ),
                    None,
                )
                if oldest is not None:
                    del reg.jobs[oldest]
            job_id = uuid.uuid4().hex
            started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            started_mono = time.monotonic()
            job_url = f"/api/projects/{quoted_pid}/execution/jobs/{job_id}"
            base_ticket: Dict[str, Any] = {
                "project_id": project_id,
                "job_id": job_id,
                "action": "run_qa_final",
                "job_kind": "qa_final",
                "group_id": "__total__",
                "status": "queued",
                "stage": "queued",
                "stage_label": "正在运行终检（QA-FINAL）：已排队，即将启动",
                "current": None,
                "total": None,
                "stage_group_id": "",
                "progress": None,
                "started_at": started_at,
                "started_monotonic": started_mono,
                "job_url": job_url,
                "result": None,
                "error": None,
            }
            reg.jobs[job_id] = dict(base_ticket)

        def _update_job(**fields: Any) -> None:
            with reg.lock:
                cur = reg.jobs.get(job_id)
                if cur is None:
                    return
                updated = dict(cur)
                updated.update(fields)
                reg.jobs[job_id] = updated

        def _on_job_progress(ev: Dict[str, Any]) -> None:
            stage = str(ev.get("stage") or "").strip()
            stage_label = str(ev.get("label") or "").strip()
            _update_job(
                status="running",
                stage=stage or "running",
                stage_label=stage_label or "正在运行终检（QA-FINAL）",
                current=ev.get("current"),
                total=ev.get("total"),
                stage_group_id=str(ev.get("group_id") or "").strip(),
                progress={
                    "stage": stage,
                    "status": str(ev.get("status") or "running").strip(),
                    "label": stage_label,
                    "current": ev.get("current"),
                    "total": ev.get("total"),
                    "group_id": str(ev.get("group_id") or "").strip(),
                },
            )

        def _worker() -> None:
            _update_job(
                status="running",
                stage="starting",
                stage_label="正在运行终检（QA-FINAL）",
            )
            try:
                res = self.apply_command(
                    project_id,
                    "run_qa_final",
                    clean_body,
                    allow_live=allow_live,
                    _qa_progress_hook=_on_job_progress,
                )
                is_qa_failed = (
                    isinstance(res, dict)
                    and (
                        res.get("status") == "FAILED"
                        or (
                            isinstance(res.get("integration_action"), dict)
                            and res["integration_action"].get("status") == "FAILED"
                        )
                    )
                )
                _update_job(
                    status="succeeded",
                    stage="completed",
                    stage_label="终检已完成" if not is_qa_failed else "终检已完成（未通过）",
                    http_status=422 if is_qa_failed else 200,
                    qa_passed=not is_qa_failed,
                    finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    result=res,
                    error=None,
                )
            except Exception as exc:
                err_code = (
                    exc.code if isinstance(exc, OrchestratorError)
                    else getattr(exc, "code", None) or "ERR_QA_FINAL_FAILED"
                )
                err_msg = (
                    exc.message if isinstance(exc, OrchestratorError)
                    else str(exc)
                )
                err_details = (
                    dict(exc.details) if isinstance(exc, OrchestratorError) and isinstance(exc.details, dict)
                    else (dict(exc.evidence) if isinstance(getattr(exc, "evidence", None), dict) else {})
                )
                _update_job(
                    status="failed",
                    stage="failed",
                    stage_label=f"终检执行出错：{err_msg[:120]}",
                    error_code=err_code,
                    finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    error={
                        "error_code": err_code,
                        "message": err_msg,
                        "details": err_details,
                    },
                )
            finally:
                self.invalidate_snapshot_cache(project_id)

        try:
            threading.Thread(target=_worker, daemon=True, name="l3-qa-final-job").start()
        except RuntimeError:
            with reg.lock:
                reg.jobs.pop(job_id, None)
            raise
        self.invalidate_snapshot_cache(project_id)
        return 202, {
            "ok": True,
            "accepted": True,
            "action": "run_qa_final",
            "project_id": project_id,
            "job_id": job_id,
            "status": "queued",
            "stage": "queued",
            "stage_label": "终检已入队，正在启动…",
            "job_url": job_url,
        }

    def _autorun_project_lock(self, project_id: str) -> threading.Lock:
        """同一项目同一时刻只允许一个 autorun 驱动，避免并发 claim/重复提交。"""
        guard = getattr(self, "_lock", None) or _AUTORUN_LOCK_REGISTRY_GUARD
        with guard:
            locks = getattr(self, "_autorun_locks", None)
            if locks is None:
                locks = {}
                self._autorun_locks = locks
            lock = locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                locks[project_id] = lock
            return lock

    def _autorun_group_lock(self, project_id: str, group_id: str) -> threading.Lock:
        """同一 (project_id, group_id) 互斥，允许不同独立组真正并行生产。"""
        guard = getattr(self, "_lock", None) or _AUTORUN_LOCK_REGISTRY_GUARD
        key = (project_id, group_id)
        with guard:
            locks = getattr(self, "_autorun_group_locks", None)
            if locks is None:
                locks = {}
                self._autorun_group_locks = locks
            lock = locks.get(key)
            if lock is None:
                lock = threading.Lock()
                locks[key] = lock
            return lock

    def _total_merge_lock(self, project_id: str) -> threading.Lock:
        """串行化同一项目总工程 Git 合流（receive），避免并发撞 HEAD。"""
        guard = getattr(self, "_lock", None) or _AUTORUN_LOCK_REGISTRY_GUARD
        with guard:
            locks = getattr(self, "_total_merge_locks", None)
            if locks is None:
                locks = {}
                self._total_merge_locks = locks
            lock = locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                locks[project_id] = lock
            return lock

    def _dispatch_lock(self, project_id: str) -> threading.Lock:
        """串行化同一项目派发（dispatch），避免并发争抢 plan.revision_seq。"""
        guard = getattr(self, "_lock", None) or _AUTORUN_LOCK_REGISTRY_GUARD
        with guard:
            locks = getattr(self, "_dispatch_locks", None)
            if locks is None:
                locks = {}
                self._dispatch_locks = locks
            lock = locks.get(project_id)
            if lock is None:
                lock = threading.Lock()
                locks[project_id] = lock
            return lock

    def _wave_discipline_sem(self, project_id: str, discipline: str, cap: int) -> threading.Semaphore:
        """项目级共享工种信号量：仅在单次 submit 调用期间 acquire/release，防止跨组并行抢爆同工种锁。"""
        guard = getattr(self, "_lock", None) or _AUTORUN_LOCK_REGISTRY_GUARD
        target_cap = max(1, int(cap or 1))
        key = (project_id, str(discipline or "_all"))
        with guard:
            sems = getattr(self, "_wave_discipline_sems", None)
            if sems is None:
                sems = {}
                self._wave_discipline_sems = sems
            existing = sems.get(key)
            if existing is not None and existing[0] == target_cap:
                return existing[1]
            sem = threading.Semaphore(target_cap)
            sems[key] = (target_cap, sem)
            return sem

    def _autorun_enter(
        self,
        project_id: str,
        group_id: Optional[str] = None,
        label: Optional[str] = None,
        *,
        action: Optional[str] = None,
        job_id: Optional[str] = None,
        kind: Optional[str] = None,
        stage: Optional[str] = None,
        stage_label: Optional[str] = None,
        current_group_id: Optional[str] = None,
        current_task_id: Optional[str] = None,
        current_task_title: Optional[str] = None,
        active_group_ids: Optional[List[str]] = None,
    ) -> str:
        from uuid import uuid4

        self._ensure_snapshot_cache_state()
        token = uuid4().hex
        gid = str(group_id).strip() if group_id else ""
        lbl = str(label).strip() if label else (f"正在执行 {gid}" if gid else "正在执行任务组")
        started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        started_mono = time.monotonic()
        resolved_stage = (
            str(stage).strip() if stage
            else (str(action).strip() if action else "running")
        )
        resolved_stage_label = str(stage_label).strip() if stage_label else lbl
        resolved_kind = (
            str(kind).strip() if kind
            else ("action" if action else ("group" if gid else "project"))
        )
        resolved_current_gid = str(current_group_id).strip() if current_group_id else (gid or None)
        entry: Dict[str, Any] = {
            "token": token,
            "kind": resolved_kind,
            "group_id": gid or None,
            "label": lbl,
            "started_at": started_at,
            "started_monotonic": started_mono,
            "stage": resolved_stage,
            "stage_label": resolved_stage_label,
            "stage_started_at": started_at,
            "stage_started_monotonic": started_mono,
        }
        if action:
            entry["action"] = str(action).strip()
        if job_id:
            entry["job_id"] = str(job_id).strip()
        if resolved_current_gid:
            entry["current_group_id"] = resolved_current_gid
        if current_task_id:
            entry["current_task_id"] = str(current_task_id).strip()
        if current_task_title:
            entry["current_task_title"] = str(current_task_title).strip()
        if active_group_ids is not None:
            entry["active_group_ids"] = [str(g) for g in active_group_ids if str(g).strip()]
        with self._snapshot_cache_lock:
            self._active_autoruns[project_id] = self._active_autoruns.get(project_id, 0) + 1
            runs = self._active_autorun_meta.setdefault(project_id, {})
            runs[token] = entry
            self._active_autorun_rev = int(getattr(self, "_active_autorun_rev", 0) or 0) + 1
        self.invalidate_snapshot_cache(project_id)
        return token

    def _autorun_update(
        self,
        project_id: str,
        token: str,
        **fields: Any,
    ) -> None:
        self._ensure_snapshot_cache_state()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        now_mono = time.monotonic()
        with self._snapshot_cache_lock:
            self._active_autorun_rev = int(getattr(self, "_active_autorun_rev", 0) or 0) + 1
            runs = self._active_autorun_meta.get(project_id)
            entry = runs.get(token) if runs and token in runs else None
            if entry is not None:
                updates = dict(fields)
                if "active_group_ids" in updates and updates["active_group_ids"] is not None:
                    updates["active_group_ids"] = [
                        str(g) for g in (updates["active_group_ids"] or []) if str(g).strip()
                    ]
                prev_stage = entry.get("stage")
                prev_stage_label = entry.get("stage_label")
                new_stage = updates.get("stage", prev_stage)
                new_stage_label = updates.get("stage_label", prev_stage_label)
                if (
                    "stage_started_at" not in updates
                    and (
                        new_stage != prev_stage
                        or new_stage_label != prev_stage_label
                        or not entry.get("stage_started_at")
                    )
                ):
                    entry["stage_started_at"] = now_iso
                    entry["stage_started_monotonic"] = now_mono
                for k, v in updates.items():
                    if v is None:
                        entry.pop(k, None)
                    else:
                        entry[k] = v
        self.invalidate_snapshot_cache(project_id)

    def _autorun_exit(self, project_id: str, token: Optional[str] = None) -> None:
        self._ensure_snapshot_cache_state()
        exited_job_id: Optional[str] = None
        with self._snapshot_cache_lock:
            self._active_autorun_rev = int(getattr(self, "_active_autorun_rev", 0) or 0) + 1
            cur = self._active_autoruns.get(project_id, 0)
            if cur <= 1:
                self._active_autoruns.pop(project_id, None)
            else:
                self._active_autoruns[project_id] = cur - 1
            runs = self._active_autorun_meta.get(project_id)
            if runs is not None:
                removed: Optional[Dict[str, Any]] = None
                if token is not None:
                    removed = runs.pop(token, None)
                elif runs:
                    oldest_key = next(iter(runs))
                    removed = runs.pop(oldest_key, None)
                if isinstance(removed, dict):
                    raw_job_id = removed.get("job_id")
                    if raw_job_id:
                        exited_job_id = str(raw_job_id)
                if not runs:
                    self._active_autorun_meta.pop(project_id, None)
        if exited_job_id:
            jobs_reg = getattr(self, "autorun_jobs", None)
            mark_fn = getattr(jobs_reg, "mark_meta_exited", None) if jobs_reg is not None else None
            if callable(mark_fn):
                try:
                    mark_fn(exited_job_id)
                except Exception as exc:
                    logger.debug("mark_meta_exited failed [job=%s]: %s", exited_job_id, exc)
        self.invalidate_snapshot_cache(project_id)

    def active_autoruns_for(self, project_id: str) -> List[Dict[str, Any]]:
        self._ensure_snapshot_cache_state()
        now_mono = time.monotonic()
        meta_job_ids: set[str] = set()
        with self._snapshot_cache_lock:
            runs = self._active_autorun_meta.get(project_id) or {}
            out: List[Dict[str, Any]] = []
            seen_group_ids: set[str] = set()
            has_project_level_run = False
            for token_key, entry in runs.items():
                started_mono = float(entry.get("started_monotonic") or now_mono)
                gid = entry.get("group_id")
                if gid:
                    seen_group_ids.add(str(gid))
                else:
                    has_project_level_run = True
                meta_job_id = str(entry.get("job_id") or "").strip()
                if meta_job_id:
                    meta_job_ids.add(meta_job_id)
                item: Dict[str, Any] = {
                    "token": str(entry.get("token") or token_key),
                    "kind": str(entry.get("kind") or ("group" if gid else "project")),
                    "group_id": gid,
                    "label": entry.get("label") or "正在执行任务组",
                    "started_at": entry.get("started_at"),
                    "elapsed_sec": round(max(0.0, now_mono - started_mono), 1),
                    "stage": str(entry.get("stage") or ""),
                    "stage_label": str(entry.get("stage_label") or ""),
                    "current": entry.get("current"),
                    "total": entry.get("total"),
                }
                for extra_key in (
                    "action",
                    "job_id",
                    "stage_group_id",
                    "current_group_id",
                    "current_task_id",
                    "current_task_title",
                    "active_group_ids",
                    "stage_started_at",
                ):
                    if extra_key in entry and entry.get(extra_key) is not None:
                        item[extra_key] = entry[extra_key]
                if item.get("active_group_ids") is not None:
                    item["active_group_ids"] = [str(g) for g in item["active_group_ids"]]
                out.append(item)
        jobs_reg = getattr(self, "autorun_jobs", None)
        if jobs_reg is not None and hasattr(jobs_reg, "active_jobs_for"):
            seen_job_ids: set[str] = set()
            for raw_job in jobs_reg.active_jobs_for(project_id):
                j = dict(raw_job)
                jid = str(j.get("job_id") or j.get("token") or "")
                if jid and jid in meta_job_ids:
                    continue
                if j.get("meta_exited"):
                    # ``_autorun_exit`` already removed the detailed meta; this
                    # job's terminal status write is imminent. Never flash a
                    # generic synthetic placeholder in that micro-window.
                    continue
                if jid and jid in seen_job_ids:
                    continue
                if jid:
                    seen_job_ids.add(jid)
                gid = j.get("group_id")
                if gid and str(gid) in seen_group_ids:
                    continue
                if not gid and has_project_level_run:
                    continue
                if j.get("job_kind") == "qa_final":
                    raw_job = jobs_reg.get(project_id, jid) if jid else None
                    j = dict(j)
                    j["action"] = "run_qa_final"
                    if isinstance(raw_job, dict):
                        j["label"] = str(raw_job.get("stage_label") or "正在运行终检（QA-FINAL）")
                        for extra_key in ("stage", "stage_label", "current", "total", "stage_group_id"):
                            if raw_job.get(extra_key) is not None:
                                j[extra_key] = raw_job[extra_key]
                    else:
                        j["label"] = "正在运行终检（QA-FINAL）"
                j["token"] = str(j.get("token") or jid or "")
                j["kind"] = str(j.get("kind") or j.get("job_kind") or "project")
                j["stage"] = str(
                    j.get("stage") or ("queued" if str(j.get("status") or "") == "queued" else "running")
                )
                j["stage_label"] = str(j.get("stage_label") or j.get("label") or "")
                j.setdefault("current", None)
                j.setdefault("total", None)
                if gid and j.get("current_group_id") is None:
                    j["current_group_id"] = str(gid)
                out.append(j)
        return out

    def _attach_busy_state(self, project_id: str, snap: Dict[str, Any]) -> Dict[str, Any]:
        active_runs = self.active_autoruns_for(project_id)
        has_exec = any(
            isinstance(it, dict) and str(it.get("state") or "") == "EXECUTING"
            for g in (snap.get("groups") or {}).values() if isinstance(g, dict)
            for it in (g.get("items") or {}).values()
        )
        out = dict(snap)
        out["busy"] = bool(active_runs or has_exec)
        out["active_autoruns"] = active_runs
        out["autorun_max_item_retries"] = self._autorun_max_item_retries()
        out["state_clock"] = self.state_clock()
        out["active_autorun_rev"] = self.active_autorun_rev()
        return out

    def _park_retry_exhausted(
        self,
        project_id: str,
        group_id: str,
        task_id: str,
        *,
        max_item_retries: int,
        reason: str,
    ) -> bool:
        """将自动重试耗尽子项正式落库挂起为 WAITING_DISPOSITION（kind=retry_exhausted）。"""
        service = getattr(self, "service", None)
        if service is None or not hasattr(service, "park_retry_exhausted_item"):
            return False
        with self._lock:
            session, _bundle = self._require_project(project_id)
            parked = service.park_retry_exhausted_item(
                session,
                group_id,
                task_id,
                max_item_retries=max_item_retries,
                reason=reason,
            )
        if parked:
            self.invalidate_snapshot_cache(project_id)
        return parked

    def _reset_group_autorun_retries(
        self,
        project_id: str,
        group_id: Optional[str],
        reason: str = "",
        override_model: str = "",
    ) -> int:
        """Unified reset path: invoke ``_service_review._reset_autorun_retries``."""
        reset_reason = str(reason or "").strip()[:2000] or "显式重置自动重试计数"
        override_id = _normalize_autorun_override_model(override_model)
        reset_count = 0
        with self._lock:
            session, _bundle = self._require_project(project_id)
            key = (session.project_id, session.spec_version)
            with closing(self.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = self.service._load(db, key)
                if not plan:
                    return 0
                dispatched = plan.get("dispatched") or {}
                targets = (
                    [dispatched[group_id]]
                    if (group_id and group_id in dispatched)
                    else list(dispatched.values())
                )
                for grp in targets:
                    if not isinstance(grp, dict):
                        continue
                    if grp.get("delivery") or grp.get("pending_review"):
                        continue
                    for tid in list((grp.get("items") or {}).keys()):
                        item = (grp.get("items") or {}).get(tid)
                        if not isinstance(item, dict) or item.get("claim"):
                            continue
                        state = item.get("state")
                        blocking = (
                            item.get("blocking")
                            if isinstance(item.get("blocking"), dict)
                            else {}
                        )
                        parked = (
                            state == "WAITING_DISPOSITION"
                            and blocking.get("kind") in ("no_verdict", "retry_exhausted")
                        )
                        count = int(item.get("autorun_retry_count") or 0)
                        streak = int(item.get("machine_failure_streak") or 0)
                        if state not in {"QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"} and not parked:
                            continue
                        if not parked and count <= 0 and streak <= 0:
                            continue
                        body = {
                            "expected_revision": grp.get("state_revision"),
                            "task_id": tid,
                            "reason": reset_reason,
                        }
                        if override_id:
                            body["override_model"] = override_id
                        try:
                            self.service._reset_autorun_retries(db, key, grp, body)
                            reset_count += 1
                        except OrchestratorError as exc:
                            if (
                                override_id
                                and str((exc.details or {}).get("reason") or "")
                                == "override_model_rejected"
                            ):
                                raise
                            continue
                if reset_count:
                    self.service._save(db, key, plan)
        return reset_count

    def get_item_model_options(self, project_id: str, item_id: str) -> Dict[str, Any]:
        """Read-only healthy/independent model candidates for an item's next round."""
        with self._lock:
            session, _bundle = self._require_project(project_id)
        from .ai import Roster
        from .escalation import effective_discipline
        from ._service_review import (
            build_model_options_payload,
            load_local_model_pool_entries,
        )

        key = (session.project_id, session.spec_version)
        plan = None
        roster = Roster.defaults()
        revision = None
        db_path = getattr(getattr(self, "service", None), "database", None)
        if db_path is not None and Path(db_path).is_file():
            try:
                with closing(_open_readonly_sqlite(db_path)) as db:
                    row = db.execute(
                        "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                        key,
                    ).fetchone()
                    if row and row[0]:
                        plan = json.loads(row[0])
                    rrow = db.execute(
                        "SELECT revision, roster FROM execution_ai_settings WHERE project_id=?",
                        (key[0],),
                    ).fetchone()
                    if rrow:
                        revision = int(rrow[0] or 0)
                        try:
                            roster = Roster.model_validate_json(rrow[1])
                        except Exception:
                            roster = Roster.defaults()
            except Exception:
                if plan is None:
                    raise OrchestratorError("ERR_EXEC_CONFIG", "读取执行计划失败。")
        if not isinstance(plan, dict):
            raise OrchestratorError("ERR_NOT_FOUND", f"未找到任务项: {item_id}")
        item = None
        for _gid, grp in (plan.get("dispatched") or {}).items():
            if isinstance(grp, dict) and isinstance((grp.get("items") or {}).get(item_id), dict):
                item = grp["items"][item_id]
                break
        if item is None:
            raise OrchestratorError("ERR_NOT_FOUND", f"未找到任务项: {item_id}")
        discipline = str(item.get("discipline") or "")
        disc = effective_discipline(discipline or "system")
        producer = next(
            (p for p in getattr(roster, "producers", []) or []
             if str(getattr(p, "discipline", "") or "") == disc),
            None,
        )
        if producer is None:
            producer = next(
                (p for p in getattr(roster, "producers", []) or []
                 if str(getattr(p, "discipline", "") or "") == discipline),
                None,
            )
        current_model = str(getattr(producer, "model", "") or "") if producer is not None else ""
        mock_mode = bool(getattr(self.service, "force_mock", False)) or (
            roster.effective_mode() == "mock" if hasattr(roster, "effective_mode") else False
        )
        entries = [] if mock_mode else load_local_model_pool_entries(
            state_root=self.state_root, base_dir=self.base_dir,
        )
        return build_model_options_payload(
            roster, discipline, current_model,
            mock_mode=mock_mode, pool_entries=entries,
        )

    def build_item_diagnostic(self, project_id: str, item_id: str) -> Dict[str, Any]:
        """Pure read-only in-memory diagnostic pack for one item (scrubbed)."""
        with self._lock:
            session, _bundle = self._require_project(project_id)
        from .ai import Roster
        from ._service_review import build_item_diagnostic_payload

        key = (session.project_id, session.spec_version)
        plan = None
        roster = None
        revision = None
        events = []
        db_path = getattr(getattr(self, "service", None), "database", None)
        if db_path is not None and Path(db_path).is_file():
            try:
                with closing(_open_readonly_sqlite(db_path)) as db:
                    row = db.execute(
                        "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                        key,
                    ).fetchone()
                    if row and row[0]:
                        plan = json.loads(row[0])
                    rrow = db.execute(
                        "SELECT revision, roster FROM execution_ai_settings WHERE project_id=?",
                        (key[0],),
                    ).fetchone()
                    if rrow:
                        revision = int(rrow[0] or 0)
                        try:
                            roster = Roster.model_validate_json(rrow[1])
                        except Exception:
                            roster = None
                    ev_rows = db.execute(
                        "SELECT seq, event FROM execution_events "
                        "WHERE project_id=? AND spec_version=? ORDER BY seq DESC LIMIT 40",
                        key,
                    ).fetchall()
                    for seq, raw_ev in reversed(ev_rows):
                        try:
                            ev_obj = json.loads(raw_ev)
                        except Exception:
                            continue
                        if isinstance(ev_obj, dict):
                            events.append({"seq": seq, **ev_obj})
            except Exception:
                pass
        if not isinstance(plan, dict):
            raise OrchestratorError("ERR_NOT_FOUND", f"未找到任务项: {item_id}")
        item = None
        group_id = None
        for gid, grp in (plan.get("dispatched") or {}).items():
            if isinstance(grp, dict) and isinstance((grp.get("items") or {}).get(item_id), dict):
                item = grp["items"][item_id]
                group_id = gid
                break
        if item is None:
            raise OrchestratorError("ERR_NOT_FOUND", f"未找到任务项: {item_id}")
        if roster is None:
            roster = Roster.defaults()
        project_name = str(getattr(session, "project_name", "") or "").strip() or project_id
        model_settings = _safe_model_settings(
            roster, item.get("discipline") or "", revision=revision, item=item,
        )
        payload = build_item_diagnostic_payload(
            item, group_id,
            project_id=session.project_id,
            project_name=project_name,
            spec_version=session.spec_version,
            model_settings=model_settings,
            recent_events=events,
        )
        redact = getattr(getattr(self, "guard", None), "redact_text", None)
        return scrub_diagnostic_value(payload, redact_text=redact)

    def _validate_autorun_override_for_items(
        self,
        project_id: str,
        task_ids: List[str],
        items_map: Dict[str, Any],
        override_model: str,
    ) -> Dict[str, Any]:
        """Fail-closed validation of an autorun/force-rework per-item model override.

        Reuses the same healthy-pool whitelist and independence rules as the
        retryround/reset override path; never mutates roster slots.
        """
        override_id = _normalize_autorun_override_model(override_model)
        if not override_id:
            return {}
        from .ai import Roster
        from ._service_review import (
            _model_pool_entry_for_id,
            validate_override_model_for_item,
        )

        settings = self.ai_settings(project_id)
        roster_raw = settings.get("roster") if isinstance(settings, dict) else None
        try:
            roster = Roster.model_validate(roster_raw or {})
        except Exception as exc:
            raise OrchestratorError(
                "ERR_EXEC_CONFLICT",
                f"无法校验 override_model：当前执行模型配置无效（{exc}）。",
                {"reason": "override_model_roster_invalid"},
            ) from exc
        pool_entry = _model_pool_entry_for_id(
            override_id,
            state_root=getattr(self.service, "state_root", self.state_root),
            base_dir=self.base_dir,
        )
        summaries: Dict[str, Any] = {}
        for tid in task_ids:
            item = items_map.get(str(tid)) if isinstance(items_map, dict) else None
            discipline = str((item or {}).get("discipline") or "system")
            summaries[str(tid)] = validate_override_model_for_item(
                roster, discipline, override_id, pool_entry
            )
        return summaries

    def _force_rework_group_items(
        self,
        project_id: str,
        group_id: str,
        task_ids: List[str],
        reason: str,
        *,
        clear_delivery: bool = False,
        override_model: str = "",
    ) -> List[str]:
        """Resolve a rejected group into item rework, reset retry counters, and emit events."""
        reworked: List[str] = []
        if not task_ids and not clear_delivery:
            return reworked
        from contextlib import closing

        with self._lock:
            session, _bundle = self._require_project(project_id)
            key = (session.project_id, session.spec_version)
            with closing(self.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = self.service._load(db, key)
                if not plan:
                    return reworked
                group = (plan.get("dispatched") or {}).get(group_id)
                if not isinstance(group, dict):
                    return reworked
                items_map = group.get("items") or {}
                for tid in task_ids:
                    item = items_map.get(tid)
                    if not isinstance(item, dict):
                        continue
                    item["feedback"] = [reason[:2000]] if reason else []
                    item["autorun_retry_count"] = 0
                    item["machine_failure_streak"] = 0
                    item["failure_fingerprints"] = []
                    item.pop("last_ai_error", None)
                    item.pop("blocking", None)
                    item["claim"] = None
                    if override_model:
                        item["next_round_model_override"] = override_model
                    self.service._transition(
                        db, key, group, item, "REJECTED_BY_GOD", "human_director",
                        reason="human_triggered_rework",
                    )
                    self.service._invalidate_dependents(db, key, group, item)
                    reworked.append(tid)
                if clear_delivery:
                    group["pending_review"] = None
                    if group.get("candidate"):
                        self.service._invalidate_candidate(db, key, group)
                    if group.get("delivery"):
                        group["delivery"] = None
                    plan["rework_generation"] = int(plan.get("rework_generation") or 0) + 1
                    self.service._queue_total_rework_invalidation(key, reason[:500])
                if reworked or clear_delivery:
                    self.service._emit(
                        db, key, group, "human_triggered_rework",
                        {
                            "group_id": group_id,
                            "task_ids": reworked,
                            "reason": reason[:500],
                            **({"override_model": override_model} if override_model else {}),
                        },
                        actor="human_director",
                    )
                    group["state_revision"] = int(group.get("state_revision") or 0) + 1
                    self.service._save(db, key, plan)
        self.invalidate_snapshot_cache(project_id)
        return reworked

    def autorun_group(
        self,
        project_id: str,
        *,
        group_id: Optional[str] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        reset_retries: bool = False,
        force_rework_pending: bool = False,
        guidance: str = "",
        override_model: str = "",
        _job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        explicit_gid = str(group_id).strip() if group_id else ""
        lock = (
            self._autorun_group_lock(project_id, explicit_gid)
            if explicit_gid
            else self._autorun_project_lock(project_id)
        )
        label = f"正在执行 {explicit_gid}" if explicit_gid else "正在自动推进任务组"
        token = self._autorun_enter(
            project_id,
            group_id=explicit_gid or None,
            label=label,
            job_id=_job_id,
            kind="group" if explicit_gid else "project",
            stage="waiting_lock",
            stage_label="排队等待组执行锁",
        )
        try:
            with lock:
                self._autorun_update(
                    project_id,
                    token,
                    stage="running",
                    stage_label="正在推进任务组",
                )
                self._gate_bypass_enter()
                try:
                    return self._autorun_group_impl(
                        project_id,
                        group_id=explicit_gid or None,
                        approve_pending=approve_pending,
                        allow_live=allow_live,
                        max_workers=max_workers,
                        reset_retries=reset_retries,
                        force_rework_pending=force_rework_pending,
                        guidance=guidance,
                        override_model=override_model,
                    )
                finally:
                    self._gate_bypass_exit()
        finally:
            self._autorun_exit(project_id, token)

    def autorun_wave(
        self,
        project_id: str,
        *,
        group_ids: Optional[List[str]] = None,
        max_parallel_groups: int = 4,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers_per_group: int = 2,
        reset_retries: bool = False,
        _job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """并行推进一批互不依赖的可运行组（按工种轮询挑选，总合流与派发按项目串行）。"""
        self._require_live_total_qa(project_id, "autorun_wave")
        wave_token = self._autorun_enter(
            project_id,
            group_id=None,
            label="正在并行推进任务波次",
            job_id=_job_id,
            kind="wave",
            stage="running",
            stage_label="正在并行推进任务波次",
        )
        self._gate_bypass_enter()
        try:
            return self._autorun_wave_impl(
                project_id,
                group_ids=group_ids,
                max_parallel_groups=max_parallel_groups,
                approve_pending=approve_pending,
                allow_live=allow_live,
                max_workers_per_group=max_workers_per_group,
                reset_retries=reset_retries,
                _wave_token=wave_token,
            )
        finally:
            self._gate_bypass_exit()
            self._autorun_exit(project_id, wave_token)

    def _wave_waiting_disposition_view(
        self, snap: Optional[Dict[str, Any]]
    ) -> Tuple[List[str], List[Dict[str, Any]]]:
        """Compact waiting-disposition projection shared with /live-status."""
        groups_map = (snap or {}).get("groups") or {}
        if not isinstance(groups_map, dict):
            return [], []
        try:
            max_retries = int(self._autorun_max_item_retries())
        except Exception:
            max_retries = 3
        try:
            from ._service_review import build_item_diagnostic_summary
        except Exception:  # pragma: no cover - defensive
            build_item_diagnostic_summary = None  # type: ignore[assignment]

        def _diag(it_obj: Any, group_obj: Any) -> Dict[str, Any]:
            if not isinstance(it_obj, dict):
                return {}
            cached = it_obj.get("diagnostic_summary")
            if isinstance(cached, dict) and cached.get("category"):
                return cached
            if build_item_diagnostic_summary is None:
                return {}
            try:
                group_rejection = (
                    group_obj.get("last_total_rejection")
                    if isinstance(group_obj, dict) else None
                )
                return build_item_diagnostic_summary(
                    it_obj, max_highlights=3, group_rejection=group_rejection
                )
            except Exception:
                return {}

        waiting_group_ids: set[str] = set()
        waiting_items: List[Dict[str, Any]] = []
        for gid, g in groups_map.items():
            if not isinstance(g, dict):
                continue
            if g.get("delivery") or g.get("pending_review"):
                continue
            for tid, it in (g.get("items") or {}).items():
                if not isinstance(it, dict):
                    continue
                st = str(it.get("state") or "")
                blk = it.get("blocking") if isinstance(it.get("blocking"), dict) else {}
                if st == "WAITING_DISPOSITION":
                    waiting_group_ids.add(str(gid))
                    waiting_items.append({
                        "group_id": gid,
                        "task_id": tid,
                        "title": str(it.get("title") or tid),
                        "discipline": str(it.get("discipline") or ""),
                        "block_id": blk.get("block_id"),
                        "kind": blk.get("kind"),
                        "reason": str(blk.get("reason") or "")[:240],
                        "group_state_revision": g.get("state_revision"),
                        "disposition_kind": "waiting_disposition",
                        "diagnostic_summary": _diag(it, g),
                    })
                elif (
                    st in {"SCREEN_REJECTED", "QUEUED", "REJECTED_BY_GOD"}
                    and _is_item_retry_exhausted(it, max_retries)
                ):
                    retry_count = int(it.get("autorun_retry_count") or 0)
                    waiting_group_ids.add(str(gid))
                    waiting_items.append({
                        "group_id": gid,
                        "task_id": tid,
                        "title": str(it.get("title") or tid),
                        "discipline": str(it.get("discipline") or ""),
                        "block_id": blk.get("block_id"),
                        "kind": blk.get("kind") or "retry_exhausted",
                        "reason": str(
                            blk.get("reason")
                            or f"自动重试已达上限（{retry_count} 次），待人工重置或开启新一轮重做。"
                        )[:240],
                        "group_state_revision": g.get("state_revision"),
                        "disposition_kind": "retry_exhausted",
                        "diagnostic_summary": _diag(it, g),
                    })
        return sorted(waiting_group_ids), waiting_items

    def _autorun_wave_impl(
        self,
        project_id: str,
        *,
        group_ids: Optional[List[str]] = None,
        max_parallel_groups: int = 4,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers_per_group: int = 2,
        reset_retries: bool = False,
        _wave_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        from uuid import uuid4

        approve_resolved, _approval_source = self._autorun_auto_approve(approve_pending)
        snap = self.get_snapshot(project_id)
        if snap.get("paused"):
            wait_groups, wait_items = self._wave_waiting_disposition_view(snap)
            return {
                "project_id": project_id,
                "wave_groups": [],
                "results": {},
                "delivered_groups": [],
                "pending_review_groups": [],
                "failed_groups": [],
                "steps": [],
                "errors": [],
                "delivered": False,
                "paused_for_human": False,
                "stop_category": "noop",
                "stopped_reason": "paused",
                "stop_detail": _AUTORUN_PAUSED_STOP_DETAIL,
                "waiting_disposition_groups": wait_groups,
                "waiting_disposition_items": wait_items,
                "snapshot": snap,
            }
        if snap.get("authorization_revoked"):
            wait_groups, wait_items = self._wave_waiting_disposition_view(snap)
            return {
                "project_id": project_id,
                "wave_groups": [],
                "results": {},
                "delivered_groups": [],
                "pending_review_groups": [],
                "failed_groups": [],
                "steps": [],
                "errors": [],
                "delivered": False,
                "paused_for_human": False,
                "stop_category": "noop",
                "stopped_reason": "authorization_revoked",
                "waiting_disposition_groups": wait_groups,
                "waiting_disposition_items": wait_items,
                "snapshot": snap,
            }

        max_parallel = max(1, min(6, int(max_parallel_groups or 4)))
        groups_map = snap.get("groups") or {}
        plan_entries = (snap.get("plan") or {}).get("groups") or []
        plan_by_gid = {
            str(e.get("group_id")): e
            for e in plan_entries
            if isinstance(e, dict) and e.get("group_id")
        }

        if group_ids:
            dedup: List[str] = []
            for raw_gid in group_ids:
                gid = str(raw_gid or "").strip()
                if gid and gid not in dedup:
                    dedup.append(gid)
            selected_gids = dedup[:max_parallel]
        else:
            candidates: List[Dict[str, Any]] = []
            seen_cands: set[str] = set()
            wave_max_retries = self._autorun_max_item_retries()
            for gid, grp in groups_map.items():
                if not _is_dispatched_group_runnable(
                    grp, approve_resolved, max_item_retries=wave_max_retries
                ):
                    continue
                if gid in seen_cands:
                    continue
                seen_cands.add(gid)
                candidates.append({
                    "group_id": gid,
                    "discipline": _infer_group_discipline(grp, plan_by_gid.get(gid)),
                    "disciplines": _infer_group_remaining_disciplines(grp, plan_by_gid.get(gid)),
                })
            for entry in plan_entries:
                if not isinstance(entry, dict) or not entry.get("can_dispatch"):
                    continue
                gid = str(entry.get("group_id") or "")
                if not gid or gid in groups_map or gid in seen_cands:
                    continue
                seen_cands.add(gid)
                candidates.append({
                    "group_id": gid,
                    "discipline": _infer_group_discipline(None, entry),
                    "disciplines": _infer_group_remaining_disciplines(None, entry),
                })
            chosen = _select_discipline_diverse_groups(
                candidates,
                max_parallel,
                require_disjoint_disciplines=not bool(getattr(self.service, "force_mock", False)),
            )
            selected_gids = [str(c["group_id"]) for c in chosen]

        if _wave_token:
            self._autorun_update(
                project_id,
                _wave_token,
                active_group_ids=[str(g) for g in selected_gids],
            )

        if not selected_gids:
            wait_groups, wait_items = self._wave_waiting_disposition_view(snap)
            return {
                "project_id": project_id,
                "wave_groups": [],
                "results": {},
                "delivered_groups": [],
                "pending_review_groups": [],
                "failed_groups": [],
                "steps": [],
                "errors": [],
                "delivered": False,
                "paused_for_human": False,
                "stop_category": "noop",
                "stopped_reason": "no_runnable_groups",
                "waiting_disposition_groups": wait_groups,
                "waiting_disposition_items": wait_items,
                "snapshot": snap,
            }

        results: Dict[str, Any] = {}
        delivered_groups: List[str] = []
        pending_review_groups: List[str] = []
        failed_groups: List[str] = []
        all_steps: List[Dict[str, Any]] = []
        all_errors: List[Dict[str, Any]] = []
        to_run: List[str] = []

        # 派发未授权但就绪的选中组：按项目串行获取最新 plan.revision_seq 后再并行 fan-out。
        for gid in selected_gids:
            if gid in (snap.get("groups") or {}):
                to_run.append(gid)
                continue
            with self._dispatch_lock(project_id):
                snap = self.get_snapshot(project_id)
                if gid in (snap.get("groups") or {}):
                    to_run.append(gid)
                    continue
                plan_entry = next(
                    (
                        e for e in ((snap.get("plan") or {}).get("groups") or [])
                        if isinstance(e, dict) and str(e.get("group_id") or "") == gid
                    ),
                    None,
                )
                if not plan_entry or not plan_entry.get("can_dispatch"):
                    err_entry = {
                        "group_id": gid,
                        "action": "dispatch",
                        "error_code": "ERR_EXEC_CONFLICT",
                        "message": f"组 {gid} 当前不可派发。",
                    }
                    all_errors.append(err_entry)
                    failed_groups.append(gid)
                    results[gid] = {
                        "group_id": gid,
                        "delivered": False,
                        "steps": [],
                        "errors": [err_entry],
                        "stopped_reason": err_entry["message"],
                    }
                    continue
                try:
                    snap = self.apply_command(
                        project_id,
                        "dispatch",
                        {
                            "spec_version": snap["spec_version"],
                            "group_id": gid,
                            "plan_revision": snap["plan"]["revision_seq"],
                            "command_id": str(uuid4()),
                        },
                        allow_live=allow_live,
                    )
                    all_steps.append({"action": "dispatch", "group_id": gid})
                    to_run.append(gid)
                except Exception as exc:
                    err_code = exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__
                    err_msg = exc.message if isinstance(exc, OrchestratorError) else str(exc)
                    err_entry = {
                        "group_id": gid,
                        "action": "dispatch",
                        "error_code": err_code,
                        "message": err_msg,
                    }
                    all_errors.append(err_entry)
                    failed_groups.append(gid)
                    results[gid] = {
                        "group_id": gid,
                        "delivered": False,
                        "steps": [],
                        "errors": [err_entry],
                        "stopped_reason": f"派发失败：{err_msg}",
                    }

        def _run_one(gid: str) -> Dict[str, Any]:
            token = self._autorun_enter(
                project_id,
                group_id=gid,
                label=f"正在执行 {gid}",
                kind="group",
                stage="waiting_lock",
                stage_label="排队等待组执行锁",
            )
            try:
                with self._autorun_group_lock(project_id, gid):
                    self._autorun_update(
                        project_id,
                        token,
                        stage="running",
                        stage_label="正在推进任务组",
                    )
                    self._gate_bypass_enter()
                    try:
                        return self._autorun_group_impl(
                            project_id,
                            group_id=gid,
                            approve_pending=approve_pending,
                            allow_live=allow_live,
                            max_workers=max_workers_per_group,
                            reset_retries=reset_retries,
                        )
                    finally:
                        self._gate_bypass_exit()
            finally:
                self._autorun_exit(project_id, token)

        raw_results: Dict[str, Any] = {}
        if to_run:
            with ThreadPoolExecutor(max_workers=len(to_run), thread_name_prefix="l3-wave") as pool:
                future_map = {pool.submit(_run_one, gid): gid for gid in to_run}
                for fut, gid in list(future_map.items()):
                    try:
                        raw_results[gid] = fut.result()
                    except Exception as exc:
                        err_code = exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__
                        err_msg = exc.message if isinstance(exc, OrchestratorError) else str(exc)
                        raw_results[gid] = {
                            "group_id": gid,
                            "delivered": False,
                            "steps": [],
                            "errors": [{
                                "group_id": gid,
                                "action": "autorun_wave",
                                "error_code": err_code,
                                "message": err_msg,
                            }],
                            "stopped_reason": f"并行执行异常：{err_msg}",
                        }

        final_snap = self.get_snapshot(project_id)
        wait_groups, wait_items = self._wave_waiting_disposition_view(final_snap)
        final_groups = final_snap.get("groups") or {}

        for gid in to_run:
            res = raw_results.get(gid) or {}
            compact = {k: v for k, v in res.items() if k != "snapshot"}
            compact.setdefault("group_id", gid)
            results[gid] = compact
            for st in compact.get("steps") or []:
                st_copy = dict(st)
                st_copy.setdefault("group_id", gid)
                all_steps.append(st_copy)
            grp_errors = []
            for er in compact.get("errors") or []:
                er_copy = dict(er)
                er_copy.setdefault("group_id", gid)
                grp_errors.append(er_copy)
                all_errors.append(er_copy)
            grp_obj = final_groups.get(gid) or {}
            deliv_status = str((grp_obj.get("delivery") or {}).get("status") or "")
            items_obj = grp_obj.get("items") or {}
            has_pending_human = any(
                isinstance(it, dict) and (
                    str(it.get("state") or "") == "PENDING_GOD"
                    or (str(it.get("state") or "") == "WAITING_DISPOSITION" and it.get("blocking"))
                )
                for it in items_obj.values()
            )
            stop_txt = str(compact.get("stopped_reason") or "")
            if grp_errors or deliv_status == "TECH_REJECTED":
                failed_groups.append(gid)
            elif compact.get("delivered") or deliv_status in ("MILESTONE_ACTIVE", "TECH_ACCEPTED", "DELIVERED"):
                delivered_groups.append(gid)
            elif (
                compact.get("paused_for_human")
                or has_pending_human
                or any(k in stop_txt for k in ("待人工", "PENDING_GOD", "WAITING_DISPOSITION", "待审批", "人工裁决"))
            ):
                pending_review_groups.append(gid)
            else:
                failed_groups.append(gid)

        stopped_reason: Optional[str] = None
        if failed_groups and not delivered_groups and not pending_review_groups:
            stopped_reason = "failed"
        elif failed_groups:
            stopped_reason = "partial_failed"
        elif pending_review_groups:
            stopped_reason = "pending_review"

        wave_stop_category = "delivered"
        if all_errors or (failed_groups and not delivered_groups and not pending_review_groups):
            wave_stop_category = "error"
        elif pending_review_groups:
            pending_cats = {
                str((results.get(g) or {}).get("stop_category") or "")
                for g in pending_review_groups
            }
            if "retry_exhausted" in pending_cats:
                wave_stop_category = "retry_exhausted"
            elif "human_disposition" in pending_cats:
                wave_stop_category = "human_disposition"
            else:
                wave_stop_category = "human_review"
        elif not delivered_groups:
            wave_stop_category = "noop"

        return {
            "project_id": project_id,
            "wave_groups": selected_gids,
            "results": results,
            "delivered_groups": delivered_groups,
            "pending_review_groups": pending_review_groups,
            "failed_groups": failed_groups,
            "steps": all_steps,
            "errors": all_errors,
            "delivered": bool(delivered_groups),
            "paused_for_human": bool(pending_review_groups),
            "stop_category": wave_stop_category,
            "stopped_reason": stopped_reason,
            "waiting_disposition_groups": wait_groups,
            "waiting_disposition_items": wait_items,
            "snapshot": final_snap,
        }

    def autorun_chain(
        self,
        project_id: str,
        *,
        max_groups: Optional[Any] = None,
        max_errors: Optional[Any] = None,
        max_duration_sec: Optional[Any] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        command_id: Optional[str] = None,
        _job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """R-01：显式、可审计、可停止的跨组链式自动推进（opt-in）。

        与 `autorun_group` 的区别：按执行计划顺序，从第一个已授权/就绪组开始，
        收尾后继续驱动下一可推进组，直到所有计划组到达允许终态或触发停因。
        单组 `autorun_group` 的默认行为不变；本方法只编排既有单组实现，不重写
        单组执行，也不越过 L2 人工抽检/激活门。同一项目同一时刻只允许一个
        驱动（复用项目锁），故一次只有一个组处于活动推进。

        幂等：提供 command_id 时，同一 (project_id, command_id) 重送返回首次
        结果（replayed=True）且不重复授权/交付；不提供时仅依赖状态幂等——
        已到终态的组、待人工门/激活/拒收/暂停/撤销状态不会产生新的授权或交付。
        重放缓存仅驻留进程内（最多 64 条）；进程重启后用新 command_id 重试即可，
        状态幂等仍保证不会重复授权或交付。策略与返回结构见 docs/r01_autorun_chain.md。
        """
        if command_id is not None:
            if not isinstance(command_id, str) or not command_id.strip() or len(command_id) > 200:
                raise OrchestratorError("ERR_SCHEMA_INVALID", "command_id 必须为非空字符串（<=200 字符）。")
            command_id = command_id.strip()
        self._require_live_total_qa(project_id, "autorun_chain")
        with self._autorun_project_lock(project_id):
            token = self._autorun_enter(
                project_id,
                group_id=None,
                label="正在链式推进任务组",
                job_id=_job_id,
                kind="chain",
                stage="running",
                stage_label="正在链式推进任务组",
            )
            self._gate_bypass_enter()
            try:
                return self._autorun_chain_impl(
                    project_id,
                    max_groups=max_groups,
                    max_errors=max_errors,
                    max_duration_sec=max_duration_sec,
                    approve_pending=approve_pending,
                    allow_live=allow_live,
                    max_workers=max_workers,
                    command_id=command_id,
                )
            finally:
                self._gate_bypass_exit()
                self._autorun_exit(project_id, token)

    def _model_failover_allow_cross_adapter(self, override: Optional[bool] = None) -> bool:
        """Whether cross-adapter failover is explicitly opted in (default False)."""
        if override is not None:
            return bool(override)
        cfg = self.config if isinstance(self.config, dict) else {}
        section = cfg.get("auto_model_failover")
        section = section if isinstance(section, dict) else {}
        return bool(
            section.get(
                "allow_cross_adapter_failover",
                cfg.get("allow_cross_adapter_failover", False),
            )
        )

    def _model_failover_cooldown_table(self) -> Dict[Tuple[str, str], float]:
        table = getattr(self, "_model_failover_cooldowns", None)
        if not isinstance(table, dict):
            table = {}
            self._model_failover_cooldowns = table
        return table

    @staticmethod
    def _model_failover_cooldown_identity(model: Any, provider: Any = "") -> str:
        from se_contracts.model_pool import normalize_model_bare_name

        bare = str(normalize_model_bare_name(str(model or "").strip()) or "").strip().lower()
        prov = str(provider or "").strip().lower()
        if bare:
            return f"{prov}::{bare}" if prov else bare
        return str(model or "").strip().lower()

    def _prune_model_failover_cooldowns(self, now_ts: Optional[float] = None) -> None:
        from se_contracts.limits import MODEL_FAILOVER_COOLDOWN_MAX_ENTRIES

        table = self._model_failover_cooldown_table()
        now = time.time() if now_ts is None else float(now_ts)
        for key, until in list(table.items()):
            if not isinstance(until, (int, float)) or until <= now:
                table.pop(key, None)
        max_entries = max(1, int(MODEL_FAILOVER_COOLDOWN_MAX_ENTRIES))
        if len(table) > max_entries:
            for key, _until in sorted(table.items(), key=lambda item: item[1])[: len(table) - max_entries]:
                table.pop(key, None)

    def _record_model_failover_cooldown(
        self, project_id: str, model: Any, provider: Any = ""
    ) -> Dict[str, Any]:
        from se_contracts.limits import MODEL_FAILOVER_COOLDOWN_SEC

        now = time.time()
        self._prune_model_failover_cooldowns(now)
        identity = self._model_failover_cooldown_identity(model, provider)
        key = (str(project_id), identity)
        cooldown_sec = int(MODEL_FAILOVER_COOLDOWN_SEC)
        until = now + float(cooldown_sec)
        self._model_failover_cooldown_table()[key] = until
        self._prune_model_failover_cooldowns(now)
        return {
            "project_id": str(project_id),
            "model_identity": identity,
            "cooldown_until": until,
            "cooldown_sec": cooldown_sec,
        }

    def _model_failover_cooldown_until(
        self, project_id: str, model: Any, provider: Any = ""
    ) -> float:
        now = time.time()
        self._prune_model_failover_cooldowns(now)
        identity = self._model_failover_cooldown_identity(model, provider)
        until = self._model_failover_cooldown_table().get((str(project_id), identity))
        if isinstance(until, (int, float)) and until > now:
            return float(until)
        return 0.0

    def _emit_auto_failover_event(
        self, project_id: str, event_type: str, payload: Dict[str, Any]
    ) -> None:
        try:
            sessions = getattr(self, "_sessions", None)
            session = sessions.get(project_id) if isinstance(sessions, dict) else None
            if session is None:
                return
            self._emit_execution_stage_event(session, event_type, payload)
        except Exception as exc:
            logger.debug(
                "emit auto failover event failed (%s/%s): %s",
                project_id,
                event_type,
                exc,
            )

    def _try_pool_model_failover(
        self,
        project_id: str,
        exc: BaseException,
        *,
        task_id: str = "",
        discipline: str = "system",
        allow_live: bool = True,
        group_id: Optional[str] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        allow_cross_adapter_failover: Optional[bool] = None,
    ) -> bool:
        """Fail over a project's failing producer discipline slot to a verified heterogeneous pool model.

        Never mutates ``_default_ai_roster.json`` or claims success without re-reading the project's
        persisted SQLite ``execution_ai_settings`` to verify the target slot actually switched.
        Refuses any candidate colliding (same normalized provider+model or same model family) with
        the same-discipline reviewer or ``total_qa``, or matching the failed/current model.
        Also refuses to rotate the producer slot when the failing call was not a producer call
        (reviewer/dispatch/merge failures are recorded with ``call_role``) or when the failed
        model/provider does not match the current producer slot.
        """
        service = getattr(self, "service", None)
        if not allow_live or service is None or getattr(service, "force_mock", False):
            return False
        err_code = str(getattr(exc, "code", "") or "")
        if err_code not in ("ERR_EXEC_AI_PROVIDER", "ERR_EXEC_AI_RESPONSE"):
            return False

        from .ai import Roster
        from .escalation import _model_family, effective_discipline
        from ._service_review import (
            _model_pool_store_path,
            _normalize_provider_name,
            _override_model_rejection_reason,
        )
        from se_contracts.model_pool import find_model_pool_path, normalize_model_bare_name

        # Honor explicit SE_MODEL_POOL_PATH / isolated state_root pool while keeping
        # random TemporaryDirectory unit tests isolated from repo's live pool.
        env_pool = str(os.environ.get("SE_MODEL_POOL_PATH") or "").strip()
        pool_path: Optional[Path] = _model_pool_store_path(
            state_root=self.state_root, base_dir=self.base_dir
        )
        if pool_path is None or not pool_path.is_file():
            pool_path = None
            if not env_pool:
                try:
                    if Path(service.state_root).resolve().is_relative_to(Path(self.base_dir).resolve()):
                        pool_path = find_model_pool_path(self.base_dir, self.state_root)
                except Exception:
                    pool_path = None
        if pool_path is None or not pool_path.is_file():
            return False
        if not env_pool:
            try:
                sr_res = Path(service.state_root).resolve()
                base_res = Path(self.base_dir).resolve()
                pp_res = pool_path.resolve()
                if not sr_res.is_relative_to(base_res):
                    allowed_root = (
                        sr_res.parent.parent
                        if (sr_res.name == "state" and sr_res.parent.name == "execution")
                        else sr_res
                    )
                    if not pp_res.is_relative_to(allowed_root):
                        return False
            except Exception:
                return False

        disc = effective_discipline(discipline or "system")
        details = getattr(exc, "details", None) if isinstance(getattr(exc, "details", None), dict) else {}
        call_role = str(details.get("call_role") or "").strip().lower()
        if call_role not in {
            "producer",
            "producer_repair",
            "repair_producer",
            "producer_escalated",
        }:
            logger.warning(
                "L3 auto model failover skipped: failing call role=%s is not the producer slot "
                "[project=%s group=%s task=%s disc=%s failed_model=%s]",
                call_role,
                project_id,
                group_id,
                task_id,
                disc,
                str(details.get("model") or "-"),
            )
            if not call_role:
                self._emit_auto_failover_event(
                    project_id,
                    "auto_model_failover_skipped",
                    {
                        "reason": "missing_call_role",
                        "project_id": project_id,
                        "group_id": group_id,
                        "task_id": task_id,
                        "discipline": disc,
                        "failed_model": str(details.get("model") or ""),
                    },
                )
            return False
        allow_cross_adapter = self._model_failover_allow_cross_adapter(
            allow_cross_adapter_failover
        )

        try:
            from model_library import ModelPoolStore, _to_execution_model_spec, resolve_all_layer_routing

            pool_store = ModelPoolStore(pool_path, auto_discover=False)
            pool_snap = pool_store.get_snapshot(refresh=False)
            pool_entries = [dict(m) for m in (pool_snap.get("models") or []) if isinstance(m, dict)]
        except Exception as fo_exc:
            logger.warning(
                "L3 auto model failover skipped (failed to load model pool) [project=%s task=%s disc=%s]: %s",
                project_id, task_id, disc, fo_exc,
            )
            return False

        with self._lock:
            try:
                cur_settings = self.ai_settings(project_id)
            except Exception as fo_exc:
                logger.warning(
                    "L3 auto model failover skipped (failed to read ai_settings) [project=%s task=%s disc=%s]: %s",
                    project_id, task_id, disc, fo_exc,
                )
                return False

            cur_rev = cur_settings.get("revision")
            cur_ro = copy.deepcopy(cur_settings.get("roster") or {})
            if (
                str(cur_settings.get("effective_mode") or "").strip().lower() == "mock"
                or str(cur_ro.get("mode") or cur_ro.get("pool_mode") or "").strip().lower() == "mock"
            ):
                return False

            producers = cur_ro.get("producers") if isinstance(cur_ro.get("producers"), list) else []
            target_indices = [
                idx for idx, prod in enumerate(producers)
                if isinstance(prod, dict) and str(prod.get("discipline") or "").strip() == disc
            ]
            if not target_indices:
                return False

            cur_prod = producers[target_indices[0]]
            cur_prod_model = str(cur_prod.get("model") or "").strip()
            cur_prod_provider = _normalize_provider_name(cur_prod.get("provider") or "")
            failed_model = str(details.get("model") or cur_prod_model).strip()
            failed_provider = _normalize_provider_name(details.get("provider") or cur_prod_provider)
            if not failed_model:
                return False

            failed_bare = normalize_model_bare_name(failed_model)
            cur_prod_bare = normalize_model_bare_name(cur_prod_model)
            if cur_prod_bare and failed_bare and failed_bare != cur_prod_bare:
                logger.warning(
                    "L3 auto model failover skipped: failed model does not match current producer slot "
                    "[project=%s group=%s task=%s disc=%s failed=%s/%s slot=%s/%s]",
                    project_id,
                    group_id,
                    task_id,
                    disc,
                    failed_provider or cur_prod_provider,
                    failed_model,
                    cur_prod_provider,
                    cur_prod_model,
                )
                return False
            if (
                details.get("provider")
                and cur_prod_provider
                and failed_provider
                and failed_provider != cur_prod_provider
            ):
                logger.warning(
                    "L3 auto model failover skipped: failed provider does not match current producer slot "
                    "[project=%s group=%s task=%s disc=%s failed=%s/%s slot=%s/%s]",
                    project_id,
                    group_id,
                    task_id,
                    disc,
                    failed_provider,
                    failed_model,
                    cur_prod_provider,
                    cur_prod_model,
                )
                return False

            current_adapter = str(cur_prod.get("adapter") or "").strip().lower() or "api"
            cooldown_info = self._record_model_failover_cooldown(
                project_id,
                failed_model,
                failed_provider or cur_prod_provider,
            )
            self._emit_auto_failover_event(
                project_id,
                "auto_model_failover_cooldown_recorded",
                {
                    "project_id": project_id,
                    "group_id": group_id,
                    "task_id": task_id,
                    "discipline": disc,
                    "failed_model": failed_model,
                    "failed_provider": failed_provider or cur_prod_provider,
                    "current_adapter": current_adapter,
                    **cooldown_info,
                },
            )

            try:
                roster_obj = Roster.model_validate(cur_ro)
            except Exception as fo_exc:
                logger.warning(
                    "L3 auto model failover skipped (invalid current project roster) [project=%s task=%s disc=%s]: %s",
                    project_id, task_id, disc, fo_exc,
                )
                return False

            # Explicit avoidance sets: same-discipline reviewer + total_qa (normalized provider+model & family).
            avoid_identities: set[Tuple[str, str]] = set()
            avoid_families: set[str] = set()
            for other in (roster_obj.reviewer_for(disc), getattr(roster_obj, "total_qa", None)):
                if other is None or str(getattr(other, "adapter", "") or "").strip().lower() == "mock":
                    continue
                other_model = str(getattr(other, "model", "") or "").strip()
                if not other_model:
                    continue
                other_prov = _normalize_provider_name(getattr(other, "provider", ""))
                other_bare = normalize_model_bare_name(other_model)
                if other_prov and other_bare:
                    avoid_identities.add((other_prov, other_bare))
                other_fam = _model_family(other_model)
                if other_fam:
                    avoid_families.add(other_fam)

            # Filter pool entries: must be healthy, provider-compatible, strictly heterogeneous, and != failed/current.
            eligible: List[Dict[str, Any]] = []
            cross_adapter_candidates: List[str] = []
            cooldown_skipped_candidates: List[Dict[str, Any]] = []
            for entry in pool_entries:
                eid = str(entry.get("id") or "").strip()
                if not eid:
                    continue
                cand_model = str(entry.get("model") or "").strip()
                cand_bare = normalize_model_bare_name(cand_model)
                cand_prov = _normalize_provider_name(entry.get("provider") or "")
                if not cand_bare:
                    continue
                if failed_bare and cand_bare == failed_bare:
                    continue
                if cur_prod_bare and cand_bare == cur_prod_bare and (
                    not cur_prod_provider or cand_prov == cur_prod_provider
                ):
                    continue
                if _override_model_rejection_reason(roster_obj, disc, eid, entry) is not None:
                    continue
                try:
                    spec = _to_execution_model_spec(entry)
                except Exception:
                    continue
                spec_adapter = str(spec.get("adapter") or "").strip().lower()
                if not allow_cross_adapter and spec_adapter != current_adapter:
                    cross_adapter_candidates.append(eid)
                    continue
                cooldown_until = self._model_failover_cooldown_until(
                    project_id, cand_model, cand_prov
                )
                if cooldown_until:
                    cooldown_skipped_candidates.append(
                        {
                            "model_id": eid,
                            "model": cand_model,
                            "cooldown_until": cooldown_until,
                        }
                    )
                    continue
                spec_prov = _normalize_provider_name(spec.get("provider") or "")
                spec_bare = normalize_model_bare_name(spec.get("model") or "")
                spec_fam = _model_family(spec.get("model") or "")
                if not spec_prov or not spec_bare:
                    continue
                if (spec_prov, spec_bare) in avoid_identities:
                    continue
                if spec_fam and spec_fam in avoid_families:
                    continue
                if failed_bare and spec_bare == failed_bare:
                    continue
                eligible.append(entry)

            if not eligible:
                skip_reason = (
                    "no_same_adapter_candidate"
                    if cross_adapter_candidates and not allow_cross_adapter
                    else (
                        "no_eligible_candidate_after_project_cooldown"
                        if cooldown_skipped_candidates
                        else "no_eligible_candidate"
                    )
                )
                self._emit_auto_failover_event(
                    project_id,
                    "auto_model_failover_skipped",
                    {
                        "reason": skip_reason,
                        "project_id": project_id,
                        "group_id": group_id,
                        "task_id": task_id,
                        "discipline": disc,
                        "failed_model": failed_model,
                        "failed_provider": failed_provider or cur_prod_provider,
                        "current_adapter": current_adapter,
                        "allow_cross_adapter_failover": allow_cross_adapter,
                        "cross_adapter_candidates": cross_adapter_candidates,
                        "cooldown_skipped_candidates": cooldown_skipped_candidates,
                        "project_cooldown": cooldown_info,
                    },
                )
                logger.warning(
                    "L3 auto model failover unavailable: %s "
                    "[project=%s group=%s task=%s disc=%s failed=%s/%s adapter=%s cross_allowed=%s]",
                    skip_reason,
                    project_id, group_id, task_id, disc, failed_provider or cur_prod_provider, failed_model,
                    current_adapter, allow_cross_adapter,
                )
                return False

            winner: Optional[Dict[str, Any]] = None
            eligible_by_id = {str(e.get("id") or ""): e for e in eligible}
            try:
                routing, _diag = resolve_all_layer_routing(
                    eligible,
                    strategy=getattr(pool_store, "strategy", "free_diverse"),
                    single_model_id="",
                    overrides={},
                )
                target_role_key = f"exec::producer:{disc}"
                picked_row = next(
                    (
                        r for r in routing
                        if r.get("key") == target_role_key
                        or r.get("role_id") == f"producer:{disc}"
                    ),
                    None,
                )
                picked_id = str((picked_row or {}).get("model_id") or "")
                if picked_id and picked_id in eligible_by_id:
                    winner = eligible_by_id[picked_id]
            except Exception:
                winner = None
            if winner is None:
                eligible.sort(
                    key=lambda m: (
                        1 if str(m.get("adapter") or "").strip().lower() == "api" else 0,
                        1 if "code" in (m.get("tags") or []) else 0,
                        1 if m.get("free_priority") else 0,
                        str(m.get("id") or ""),
                    ),
                    reverse=True,
                )
                winner = eligible[0]

            winner_id = str(winner.get("id") or "").strip()
            new_spec = _to_execution_model_spec(winner)
            target_adapter = str(new_spec.get("adapter") or "").strip().lower()
            target_provider = _normalize_provider_name(new_spec.get("provider") or "")
            target_model = str(new_spec.get("model") or "").strip()
            target_bare = normalize_model_bare_name(target_model)

            updated_roster = copy.deepcopy(cur_ro)
            updated_producers = list(updated_roster.get("producers") or [])
            for idx in target_indices:
                old_slot = dict(updated_producers[idx])
                new_slot: Dict[str, Any] = {
                    "id": str(old_slot.get("id") or disc),
                    "discipline": disc,
                    "adapter": new_spec["adapter"],
                    "provider": new_spec["provider"],
                    "model": new_spec["model"],
                    "api_base": new_spec.get("api_base", ""),
                    "api_key_env": new_spec.get("api_key_env", "OPENAI_API_KEY"),
                    "fallback_model": "",
                    "reasoning_effort": "",
                }
                if new_spec.get("api_key"):
                    new_slot["api_key"] = new_spec["api_key"]
                for keep_key in (
                    "timeout_sec",
                    "max_attempts",
                    "retry_backoff_sec",
                    "retry_max_backoff_sec",
                    "max_tokens",
                ):
                    if keep_key in old_slot and old_slot[keep_key] is not None:
                        new_slot[keep_key] = old_slot[keep_key]
                updated_producers[idx] = new_slot
            updated_roster["producers"] = updated_producers

            try:
                self.ai_settings(
                    project_id,
                    {
                        "revision": cur_rev,
                        "roster": updated_roster,
                        "force": True,
                        "actor": "auto_model_failover",
                        "reason": f"auto_model_failover:{disc}:{failed_model}->{target_model}",
                    },
                )
            except Exception as write_exc:
                logger.warning(
                    "L3 auto model failover failed to persist project ai_settings "
                    "[project=%s group=%s task=%s disc=%s %s -> %s]: %s",
                    project_id, group_id, task_id, disc, failed_model, target_model, write_exc,
                )
                return False

            # Mandatory post-write verification: re-read project ai_settings to confirm the slot actually switched.
            try:
                verified = self.ai_settings(project_id)
            except Exception as read_exc:
                logger.warning(
                    "L3 auto model failover verification read failed [project=%s task=%s disc=%s]: %s",
                    project_id, task_id, disc, read_exc,
                )
                return False

            v_roster = verified.get("roster") if isinstance(verified, dict) else {}
            v_producers = v_roster.get("producers") if isinstance(v_roster, dict) else []
            v_slot = next(
                (
                    p for p in (v_producers or [])
                    if isinstance(p, dict) and str(p.get("discipline") or "").strip() == disc
                ),
                None,
            )
            if not isinstance(v_slot, dict):
                logger.warning(
                    "L3 auto model failover verification failed: producer slot missing [project=%s disc=%s]",
                    project_id, disc,
                )
                return False

            v_adapter = str(v_slot.get("adapter") or "").strip().lower()
            v_provider = _normalize_provider_name(v_slot.get("provider") or "")
            v_model = str(v_slot.get("model") or "").strip()
            v_bare = normalize_model_bare_name(v_model)
            if v_adapter != target_adapter or v_provider != target_provider or v_bare != target_bare:
                logger.warning(
                    "L3 auto model failover verification mismatch "
                    "[project=%s group=%s task=%s disc=%s expected=%s/%s/%s actual=%s/%s/%s]",
                    project_id, group_id, task_id, disc,
                    target_adapter, target_provider, target_model,
                    v_adapter, v_provider, v_model,
                )
                return False

        if steps is not None:
            steps.append({
                "action": "auto_model_failover",
                "task_id": task_id,
                "discipline": disc,
                "slot": f"producer:{disc}",
                "call_role": call_role or "producer",
                "from_adapter": current_adapter,
                "from_provider": failed_provider or cur_prod_provider,
                "from_model": failed_model,
                "to_adapter": target_adapter,
                "to_provider": v_slot.get("provider"),
                "to_model": v_model,
                "to_model_id": winner_id,
                "allow_cross_adapter_failover": allow_cross_adapter,
                "project_cooldown": cooldown_info,
            })
        self._emit_auto_failover_event(
            project_id,
            "auto_model_failover_applied",
            {
                "project_id": project_id,
                "group_id": group_id,
                "task_id": task_id,
                "discipline": disc,
                "slot": f"producer:{disc}",
                "call_role": call_role,
                "from_adapter": current_adapter,
                "from_provider": failed_provider or cur_prod_provider,
                "from_model": failed_model,
                "to_adapter": target_adapter,
                "to_provider": v_slot.get("provider"),
                "to_model": v_model,
                "to_model_id": winner_id,
                "allow_cross_adapter_failover": allow_cross_adapter,
                "project_cooldown": cooldown_info,
            },
        )
        logger.warning(
            "L3 auto model failover [project=%s group=%s task=%s disc=%s %s/%s -> %s/%s]",
            project_id, group_id, task_id, disc,
            failed_provider or cur_prod_provider, failed_model,
            v_slot.get("provider"), v_model,
        )
        return True

    def _autorun_group_impl(
        self,
        project_id: str,
        *,
        group_id: Optional[str] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        reset_retries: bool = False,
        force_rework_pending: bool = False,
        guidance: str = "",
        override_model: str = "",
        _auto_total_rework_depth: int = 0,
    ) -> Dict[str, Any]:
        """自动驱动已授权组走完 claim -> submit -> (可选 approve) -> candidate -> deliver -> 总合流 receive。

        owner=execution 且总合流器可用时，deliver 后自动 receive 到
        MERGED / TECH_ACCEPTED(待人工批准) / TECH_REJECTED(判责) 为止；
        机器类失败保持 DELIVERED，下一次 autorun 可重试 receive。

        approve_pending 缺省 None：自动通过待批件/重开阻塞默认关闭，
        待批件保留待人工审批；只有显式传 True 或显式配置
        execution_autorun.auto_approve_pending 等开启时才自动审批，
        且审计记 auto_approver + 授权来源（见 _autorun_auto_approve）。
        """
        from uuid import uuid4

        approve_pending, approval_source = self._autorun_auto_approve(approve_pending)
        guidance = _normalize_autorun_guidance(guidance)
        override_model = _normalize_autorun_override_model(override_model)
        workers = self._autorun_max_workers(max_workers)
        errors: List[Dict[str, Any]] = []
        failed_tasks: set[str] = set()
        stopped_reason: Optional[str] = None
        max_item_retries = self._autorun_max_item_retries()
        state_lock = threading.RLock()
        pool_failovers_used = 0
        max_pool_failovers = 2

        def _try_pool_model_failover(exc: BaseException, task_id: str, discipline: str) -> bool:
            nonlocal pool_failovers_used
            with state_lock:
                if pool_failovers_used >= max_pool_failovers:
                    return False
                switched = self._try_pool_model_failover(
                    project_id,
                    exc,
                    task_id=task_id,
                    discipline=discipline,
                    allow_live=allow_live,
                    group_id=target_gid,
                    steps=steps,
                )
                if switched:
                    pool_failovers_used += 1
                return switched

        def _rebuild_sys(item, retries_used):
            return _item_eligible_for_rebuild_sys(item, retries_used, max_item_retries)

        def _is_retryable_failure(item: Dict[str, Any]) -> bool:
            return _is_item_retryable_failure(item)

        def _capture_error(action_name: str, exc: BaseException, task_id: Optional[str] = None) -> None:
            error_code = exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__
            message = exc.message if isinstance(exc, OrchestratorError) else str(exc)
            entry: Dict[str, Any] = {"action": action_name, "error_code": error_code, "message": message}
            if task_id:
                entry["task_id"] = task_id
            if isinstance(exc, OrchestratorError) and exc.details:
                entry["details"] = exc.details
            with state_lock:
                errors.append(entry)
            logger.warning(
                "L3 autorun step failed [project=%s group=%s action=%s task=%s error=%s]: %s",
                project_id,
                group_id,
                action_name,
                task_id,
                error_code,
                message[:300],
            )

        snap = self.get_snapshot(project_id)
        if snap.get("paused"):
            # 暂停闸门与 wave/chain 对齐：项目被编排器暂停时不得派发/接单/推进任何步骤，
            # 立即早退返回 paused，避免空转 0 步后落入泛化 noop 误报。
            return {
                "snapshot": snap,
                "steps": [],
                "group_id": group_id,
                "delivered": False,
                "errors": [],
                "paused_for_human": False,
                "stop_category": "noop",
                "stopped_reason": "paused",
                "stop_detail": _AUTORUN_PAUSED_STOP_DETAIL,
            }
        spec_version = snap["spec_version"]
        target_gid = group_id
        if not target_gid:
            # 优先选取尚未交付且当前可自动推进的已授权组（排除已挂起/重试耗尽/纯待人工审组）
            for gid, grp in (snap.get("groups") or {}).items():
                if _is_dispatched_group_runnable(
                    grp, approve_pending, max_item_retries=max_item_retries
                ):
                    target_gid = gid
                    break
        if not target_gid:
            # 若暂无可推进的已授权组但有可本地派发的组，尝试先 dispatch（按项目串行化 plan.revision_seq）
            with self._dispatch_lock(project_id):
                snap = self.get_snapshot(project_id)
                ready_entry = next((g for g in (snap.get("plan", {}).get("groups") or []) if g.get("can_dispatch")), None)
                if ready_entry:
                    try:
                        snap = self.apply_command(
                            project_id,
                            "dispatch",
                            {
                                "spec_version": spec_version,
                                "group_id": ready_entry["group_id"],
                                "plan_revision": snap["plan"]["revision_seq"],
                                "command_id": str(uuid4()),
                            },
                            allow_live=allow_live,
                        )
                    except Exception as exc:
                        _capture_error("dispatch", exc)
                        return {
                            "snapshot": snap,
                            "steps": [],
                            "group_id": ready_entry["group_id"],
                            "delivered": False,
                            "errors": errors,
                            "paused_for_human": False,
                            "stop_category": "error",
                            "stopped_reason": stopped_reason,
                        }
                    target_gid = ready_entry["group_id"]
        if not target_gid:
            # 最后兜底：若存在未交付且可变的已授权组（如待人工审批或已挂起），回传其精确 stopped_reason
            for gid, grp in (snap.get("groups") or {}).items():
                if grp.get("mutable") and not grp.get("delivery"):
                    target_gid = gid
                    break
        if not target_gid or target_gid not in (snap.get("groups") or {}):
            return {
                "snapshot": snap,
                "steps": [],
                "group_id": target_gid,
                "delivered": False,
                "errors": errors,
                "paused_for_human": False,
                "stop_category": "noop",
                "stopped_reason": stopped_reason,
            }

        if reset_retries:
            self._reset_group_autorun_retries(
                project_id, target_gid, "autorun 显式重置自动重试计数",
                override_model=override_model,
            )
            self.invalidate_snapshot_cache(project_id)
            snap = self.get_snapshot(project_id)

        steps: List[Dict[str, Any]] = []

        max_auto_total_rework = min(2, max(1, max_item_retries)) if max_item_retries > 0 else 0

        def _auto_rework_code_for(grp_obj: Dict[str, Any]) -> Optional[str]:
            if _auto_total_rework_depth >= max_auto_total_rework:
                return None
            if not grp_obj.get("mutable") or grp_obj.get("candidate"):
                return None
            deliv_status = str((grp_obj.get("delivery") or {}).get("status") or "")
            if deliv_status not in ("", "TECH_REJECTED"):
                return None
            last_rej = grp_obj.get("last_total_rejection")
            if not isinstance(last_rej, dict):
                return None
            code = str((last_rej.get("failure") or {}).get("code") or "").strip().upper()
            if code not in _AUTO_REWORKABLE_TOTAL_CODES:
                return None
            rej_items = [
                it for it in (grp_obj.get("items") or {}).values()
                if isinstance(it, dict) and it.get("state") == "REJECTED_BY_GOD"
            ]
            if not rej_items:
                return None
            for it in rej_items:
                if it.get("rigidity") == "RIGID" or it.get("sampled") or not it.get("can_claim"):
                    return None
            return code

        def _resolve_deterministic_pending_review(grp_obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            if _auto_total_rework_depth >= max_auto_total_rework:
                return None
            pr = grp_obj.get("pending_review")
            if not isinstance(pr, dict):
                return None
            last_rej = grp_obj.get("last_total_rejection")
            failure = last_rej.get("failure") if isinstance(last_rej, dict) else None
            if not _is_auto_reworkable_total_rejection(pr, failure):
                return None
            code = _extract_deterministic_rejection_code(pr, failure) or "DETERMINISTIC_BUILD_FAILURE"
            items_map = grp_obj.get("items") or {}
            cand = grp_obj.get("candidate") or {}
            cand_items = cand.get("items") or {}
            if not cand.get("candidate_id") or not cand.get("package_sha256") or not pr.get("review_id"):
                return None
            proposed_scope = str(pr.get("proposed_scope") or "").strip().lower()
            chosen_scope: Optional[str] = None
            chosen_tid: Optional[str] = None
            if proposed_scope in ("total_merge", "merge_itself", "orchestrator_merge"):
                chosen_scope = "total_merge" if proposed_scope == "orchestrator_merge" else proposed_scope
            else:
                prop_tid = pr.get("proposed_task_id")
                if isinstance(prop_tid, str) and prop_tid in items_map and prop_tid in cand_items:
                    it = items_map[prop_tid]
                    if isinstance(it, dict) and it.get("rigidity") != "RIGID" and not it.get("sampled"):
                        chosen_scope = "item"
                        chosen_tid = prop_tid
                if chosen_scope is None:
                    reason_text = str(pr.get("reason") or "")
                    for tid in cand_items:
                        it = items_map.get(tid)
                        if (
                            f"[{tid}]" in reason_text
                            and isinstance(it, dict)
                            and it.get("rigidity") != "RIGID"
                            and not it.get("sampled")
                        ):
                            chosen_scope = "item"
                            chosen_tid = tid
                            break
                if chosen_scope is None:
                    for tid in cand_items:
                        it = items_map.get(tid)
                        if isinstance(it, dict) and it.get("rigidity") != "RIGID" and not it.get("sampled"):
                            chosen_scope = "item"
                            chosen_tid = tid
                            break
            if chosen_scope is None:
                return None
            return {
                "code": code,
                "review_id": pr["review_id"],
                "candidate_id": cand["candidate_id"],
                "package_sha256": cand["package_sha256"],
                "scope": chosen_scope,
                "target_task_id": chosen_tid,
                "evidence": pr.get("proposed_evidence"),
                "reason": str(pr.get("reason") or code),
            }

        def _maybe_auto_rework_total(record_step) -> None:
            nonlocal snap, stopped_reason
            cur_grp = (snap.get("groups") or {}).get(target_gid) or {}
            resolved_plan = _resolve_deterministic_pending_review(cur_grp)
            if resolved_plan is not None:
                auth_id_val = (cur_grp.get("manifest") or {}).get("authorization_id")
                resolve_body: Dict[str, Any] = {
                    "spec_version": spec_version,
                    "group_id": target_gid,
                    "authorization_id": auth_id_val,
                    "expected_revision": cur_grp["state_revision"],
                    "review_id": resolved_plan["review_id"],
                    "candidate_id": resolved_plan["candidate_id"],
                    "package_sha256": resolved_plan["package_sha256"],
                    "scope": resolved_plan["scope"],
                    "reason": f"自动打回确定性构建/语法错误并重修：{resolved_plan['reason'][:1600]}",
                    "command_id": str(uuid4()),
                }
                if resolved_plan.get("target_task_id"):
                    resolve_body["target_task_id"] = resolved_plan["target_task_id"]
                if resolved_plan.get("evidence"):
                    resolve_body["evidence"] = resolved_plan["evidence"]
                try:
                    snap = self.apply_command(project_id, "resolve", resolve_body, allow_live=allow_live)
                except Exception as exc:
                    _capture_error("auto_resolve_total_reject", exc, resolved_plan.get("target_task_id"))
                    return
                record_step({
                    "action": "auto_resolve_total_reject",
                    "group_id": target_gid,
                    "attempt": _auto_total_rework_depth + 1,
                    "scope": resolved_plan["scope"],
                    "target_task_id": resolved_plan.get("target_task_id"),
                    "code": resolved_plan["code"],
                })
                stopped_reason = None
                sub = self._autorun_group_impl(
                    project_id,
                    group_id=target_gid,
                    approve_pending=approve_pending,
                    allow_live=allow_live,
                    max_workers=max_workers,
                    reset_retries=False,
                    _auto_total_rework_depth=_auto_total_rework_depth + 1,
                )
                snap = sub["snapshot"]
                for s_item in sub.get("steps") or []:
                    record_step(s_item)
                errors.extend(sub.get("errors") or [])
                stopped_reason = sub.get("stopped_reason")
                return
            code = _auto_rework_code_for(cur_grp)
            if not code:
                return
            record_step({
                "action": "auto_total_rework",
                "group_id": target_gid,
                "attempt": _auto_total_rework_depth + 1,
                "code": code,
            })
            stopped_reason = None
            sub = self._autorun_group_impl(
                project_id,
                group_id=target_gid,
                approve_pending=approve_pending,
                allow_live=allow_live,
                max_workers=max_workers,
                reset_retries=False,
                _auto_total_rework_depth=_auto_total_rework_depth + 1,
            )
            snap = sub["snapshot"]
            for s_item in sub.get("steps") or []:
                record_step(s_item)
            errors.extend(sub.get("errors") or [])
            stopped_reason = sub.get("stopped_reason")

        def _apply_deliver_locked(grp_obj: Dict[str, Any], auth_id_val: str) -> Dict[str, Any]:
            last_exc: Optional[BaseException] = None
            with self._total_merge_lock(project_id):
                for _attempt in range(3):
                    try:
                        return self.apply_command(
                            project_id,
                            "deliver",
                            {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id_val,
                                "expected_revision": grp_obj["state_revision"],
                                "candidate_id": grp_obj["candidate"]["candidate_id"],
                                "package_sha256": grp_obj["candidate"]["package_sha256"],
                                "command_id": str(uuid4()),
                            },
                            allow_live=allow_live,
                        )
                    except Exception as exc:
                        last_exc = exc
                        if _attempt < 2 and _is_sqlite_busy_error(exc):
                            time.sleep(0.15 * (_attempt + 1))
                            fresh = self.get_snapshot(project_id)
                            fresh_grp = (fresh.get("groups") or {}).get(target_gid) or {}
                            if fresh_grp.get("delivery"):
                                return fresh
                            if fresh_grp.get("candidate"):
                                grp_obj = fresh_grp
                            continue
                        raise
            assert last_exc is not None
            raise last_exc

        def _autorun_total_merge(record_step) -> None:
            nonlocal snap, stopped_reason
            service = getattr(self, "service", None)
            if service is None or getattr(service, "integration_owner", None) != "execution":
                return
            try:
                if not service.total_merger_available():
                    return
            except Exception:
                return
            receive_ok = False
            base_retried = False
            busy_retries = 0
            with self._total_merge_lock(project_id):
                while True:
                    snap = self.get_snapshot(project_id)
                    grp = (snap.get("groups") or {}).get(target_gid) or {}
                    delivery = grp.get("delivery") or {}
                    dirty = False
                    if delivery.get("status") == "MILESTONE_ACTIVE" and grp.get("candidate"):
                        merger = service._get_total_merger()
                        dirty = bool(
                            merger is not None
                            and hasattr(merger, "package_status")
                            and merger.package_status(
                                project_id, spec_version, target_gid, grp["candidate"]["package_sha256"]
                            ) == "DIRTY"
                        )
                    if (delivery.get("status") != "DELIVERED" and not dirty) or not grp.get("candidate"):
                        return
                    try:
                        snap = self.apply_command(
                            project_id,
                            "receive",
                            {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": grp["manifest"]["authorization_id"],
                                "expected_revision": grp["state_revision"],
                                "candidate_id": grp["candidate"]["candidate_id"],
                                "package_sha256": grp["candidate"]["package_sha256"],
                                "command_id": str(uuid4()),
                            },
                            allow_live=allow_live,
                        )
                        record_step({"action": "receive", "group_id": target_gid})
                        receive_ok = True
                        break
                    except Exception as exc:
                        if not base_retried and _is_base_changed_error(exc):
                            base_retried = True
                            logger.info(
                                "Retrying total merge receive after ERR_BASE_CHANGED [project=%s group=%s]",
                                project_id, target_gid,
                            )
                            continue
                        if busy_retries < 2 and _is_sqlite_busy_error(exc):
                            busy_retries += 1
                            time.sleep(0.15 * busy_retries)
                            continue
                        _capture_error("receive", exc)
                        snap = self.get_snapshot(project_id)
                        return
            if not receive_ok:
                return
            grp = (snap.get("groups") or {}).get(target_gid) or {}
            status = (grp.get("delivery") or {}).get("status")
            if status == "TECH_REJECTED":
                stopped_reason = "总合流退回，已生成判责提案，等待返工或上帝裁决。"
                _maybe_auto_rework_total(record_step)
            elif not status and isinstance(grp.get("last_total_rejection"), dict):
                _maybe_auto_rework_total(record_step)
            elif status == "TECH_ACCEPTED":
                stopped_reason = "总合流验证通过，等待人工批准生效（activate）。"

        _initial_grp = (snap.get("groups") or {}).get(target_gid) or {}
        _initial_deliv_status = str((_initial_grp.get("delivery") or {}).get("status") or "")
        if force_rework_pending and (
            isinstance(_initial_grp.get("pending_review"), dict)
            or _initial_deliv_status == "TECH_REJECTED"
            or _is_req_defect_suspension(_initial_grp)
        ):
            if _is_req_defect_suspension(_initial_grp):
                stopped_reason = (
                    "该组因需求缺陷挂起（SUSPENDED_REQ_DEFECT），"
                    "需修改需求或走需求变更，不能盲目自动返工。"
                )
                return {
                    "snapshot": snap,
                    "steps": steps,
                    "group_id": target_gid,
                    "delivered": bool(_initial_grp.get("delivery")),
                    "errors": errors,
                    "stopped_reason": stopped_reason,
                }
            pr_obj = _initial_grp.get("pending_review") if isinstance(_initial_grp.get("pending_review"), dict) else None
            last_rej_obj = _initial_grp.get("last_total_rejection") if isinstance(_initial_grp.get("last_total_rejection"), dict) else {}
            deliv_obj = _initial_grp.get("delivery") if isinstance(_initial_grp.get("delivery"), dict) else {}
            failure_obj = (
                last_rej_obj.get("failure")
                if isinstance(last_rej_obj.get("failure"), dict)
                else (deliv_obj.get("failure") if isinstance(deliv_obj.get("failure"), dict) else None)
            )
            rework_reason = _format_rework_failure_reason(pr_obj, failure_obj)
            if guidance:
                guidance_marker = f"[人工补充指导] {guidance}"
                if guidance_marker not in rework_reason:
                    rework_reason = (
                        f"{rework_reason}\n{guidance_marker}" if rework_reason else guidance_marker
                    )
                rework_reason = rework_reason[:GROUP_REVIEW_REASON_CHARS]
            target_ids = _infer_rework_target_task_ids(_initial_grp, pr_obj, failure_obj)
            if not target_ids:
                stopped_reason = f"组 {target_gid} 没有可返工的任务子项。"
                return {
                    "snapshot": snap,
                    "steps": steps,
                    "group_id": target_gid,
                    "delivered": bool(_initial_grp.get("delivery")),
                    "errors": errors,
                    "stopped_reason": stopped_reason,
                }
            override_audits: Dict[str, Any] = {}
            if override_model:
                # Fail-closed BEFORE any state mutation: invalid/unhealthy or
                # reviewer-colliding models are rejected and the pending box stays.
                override_audits = self._validate_autorun_override_for_items(
                    project_id,
                    target_ids,
                    _initial_grp.get("items") or {},
                    override_model,
                )
            cand_obj = _initial_grp.get("candidate") or {}
            cand_items = cand_obj.get("items") or {}
            can_use_resolve = bool(
                pr_obj
                and pr_obj.get("review_id")
                and cand_obj.get("candidate_id")
                and cand_obj.get("package_sha256")
                and target_ids[0] in cand_items
            )
            reworked_ids: List[str] = []
            if can_use_resolve and len(target_ids) == 1:
                assert pr_obj is not None
                auth_id_val = (_initial_grp.get("manifest") or {}).get("authorization_id")
                resolve_body: Dict[str, Any] = {
                    "spec_version": spec_version,
                    "group_id": target_gid,
                    "authorization_id": auth_id_val,
                    "expected_revision": _initial_grp["state_revision"],
                    "review_id": pr_obj["review_id"],
                    "candidate_id": cand_obj["candidate_id"],
                    "package_sha256": cand_obj["package_sha256"],
                    "scope": "item",
                    "target_task_id": target_ids[0],
                    "reason": rework_reason[:GROUP_REVIEW_REASON_CHARS],
                    "command_id": str(uuid4()),
                }
                if pr_obj.get("proposed_evidence"):
                    resolve_body["evidence"] = pr_obj["proposed_evidence"]
                if override_model:
                    resolve_body["override_model"] = override_model
                try:
                    snap = self.apply_command(project_id, "resolve", resolve_body, allow_live=allow_live)
                    reworked_ids.append(target_ids[0])
                except Exception as exc:
                    _capture_error("human_triggered_rework", exc, target_ids[0])
                    return {
                        "snapshot": self.get_snapshot(project_id),
                        "steps": steps,
                        "group_id": target_gid,
                        "delivered": bool((self.get_snapshot(project_id).get("groups") or {}).get(target_gid, {}).get("delivery")),
                        "errors": errors,
                        "stopped_reason": f"触发返工失败：{exc}",
                    }
            else:
                # Reopen multiple items atomically in one DB transaction so a failure
                # mid-way cannot leave half the group reopened and half stuck in old state.
                reworked_ids = self._force_rework_group_items(
                    project_id, target_gid, target_ids, rework_reason, clear_delivery=True,
                    override_model=override_model,
                )
            self._reset_group_autorun_retries(
                project_id, target_gid, "人工触发返工重排，重置自动重试计数",
            )
            self.invalidate_snapshot_cache(project_id)
            steps.append({
                "action": "human_triggered_rework",
                "group_id": target_gid,
                "task_ids": reworked_ids,
                "reason": rework_reason[:400],
                **({"override_model": override_model, "override_audits": override_audits} if override_model else {}),
            })
            sub = self._autorun_group_impl(
                project_id,
                group_id=target_gid,
                approve_pending=approve_pending,
                allow_live=allow_live,
                max_workers=max_workers,
                reset_retries=False,
                force_rework_pending=False,
                _auto_total_rework_depth=_auto_total_rework_depth + 1,
            )
            steps.extend(sub.get("steps") or [])
            errors.extend(sub.get("errors") or [])
            return {
                "snapshot": sub["snapshot"],
                "steps": steps,
                "group_id": target_gid,
                "delivered": bool(sub.get("delivered")),
                "errors": errors,
                "paused_for_human": bool(sub.get("paused_for_human")),
                "stop_category": sub.get("stop_category") or ("error" if errors else ("delivered" if sub.get("delivered") else "noop")),
                "pending_review_tasks": list(sub.get("pending_review_tasks") or []),
                "waiting_disposition_tasks": list(sub.get("waiting_disposition_tasks") or []),
                "stopped_reason": sub.get("stopped_reason"),
            }

        if isinstance(_initial_grp.get("pending_review"), dict):
            _maybe_auto_rework_total(lambda step: steps.append(step))
            final_grp_pr = (snap.get("groups") or {}).get(target_gid) or {}
            if isinstance(final_grp_pr.get("pending_review"), dict):
                if stopped_reason is None:
                    stopped_reason = "总合流退回待人工裁决，已停止自动推进。"
                return {
                    "snapshot": snap,
                    "steps": steps,
                    "group_id": target_gid,
                    "delivered": bool(final_grp_pr.get("delivery")),
                    "errors": errors,
                    "paused_for_human": not bool(errors),
                    "stop_category": "error" if errors else "human_disposition",
                    "stopped_reason": stopped_reason,
                }
            pr_delivered = bool(final_grp_pr.get("delivery"))
            return {
                "snapshot": snap,
                "steps": steps,
                "group_id": target_gid,
                "delivered": pr_delivered,
                "errors": errors,
                "paused_for_human": False,
                "stop_category": "error" if errors else ("delivered" if pr_delivered else "noop"),
                "stopped_reason": stopped_reason,
            }
        if (_initial_grp.get("delivery") or {}).get("status") in ("DELIVERED", "MILESTONE_ACTIVE"):
            _autorun_total_merge(lambda step: steps.append(step))
            delivered = bool((snap.get("groups") or {}).get(target_gid, {}).get("delivery"))
            return {
                "snapshot": snap,
                "steps": steps,
                "group_id": target_gid,
                "delivered": delivered,
                "errors": errors,
                "paused_for_human": False,
                "stop_category": "error" if errors else ("delivered" if delivered else "noop"),
                "stopped_reason": stopped_reason,
            }
        def _submit_with_discipline_limit(
            task_id: str,
            discipline: str,
            submit_body: Dict[str, Any],
            auth_id: str,
            *,
            slot_caps: Optional[Dict[str, int]],
        ) -> Dict[str, Any]:
            sem: Optional[threading.Semaphore] = None
            if slot_caps:
                slot = self._autorun_slot_key(discipline, slot_caps)
                cap = max(1, int(slot_caps.get(slot, 1)))
                sem = self._wave_discipline_sem(project_id, slot, cap)
            retry_delays = (0.5, 1.0)
            current_submit_body = submit_body
            last_exc: Optional[BaseException] = None
            for attempt in range(len(retry_delays) + 1):
                if sem is not None:
                    sem.acquire()
                try:
                    return self.apply_command(project_id, "submit", current_submit_body, allow_live=allow_live)
                except Exception as exc:
                    last_exc = exc
                    if attempt >= len(retry_delays) or not _is_transient_lock_conflict(exc):
                        raise
                finally:
                    if sem is not None:
                        sem.release()
                delay = retry_delays[attempt]
                logger.info(
                    "L3 autorun transient lock conflict, backing off %.1fs (%d/%d) [project=%s group=%s task=%s]: %s",
                    delay, attempt + 1, len(retry_delays), project_id, target_gid, task_id, last_exc,
                )
                time.sleep(delay)
                try:
                    fresh_snap = self.get_snapshot(project_id)
                    fresh_item = ((fresh_snap.get("groups") or {}).get(target_gid) or {}).get("items", {}).get(task_id)
                    if isinstance(fresh_item, dict):
                        if fresh_item.get("state") == "EXECUTING" and fresh_item.get("claim"):
                            current_submit_body = {
                                **current_submit_body,
                                "expected_revision": fresh_item["state_revision"],
                                "generation": fresh_item["claim"]["generation"],
                                "claim_token": fresh_item["claim"]["token"],
                                "command_id": str(uuid4()),
                            }
                        elif fresh_item.get("can_claim"):
                            reclaim_snap = self.apply_command(
                                project_id,
                                "claim",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": task_id,
                                    "expected_revision": fresh_item["state_revision"],
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            reclaim_item = ((reclaim_snap.get("groups") or {}).get(target_gid) or {}).get("items", {}).get(task_id)
                            if not (
                                isinstance(reclaim_item, dict)
                                and reclaim_item.get("state") == "EXECUTING"
                                and reclaim_item.get("claim")
                            ):
                                raise last_exc
                            current_submit_body = {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "task_id": task_id,
                                "expected_revision": reclaim_item["state_revision"],
                                "generation": reclaim_item["claim"]["generation"],
                                "claim_token": reclaim_item["claim"]["token"],
                                "command_id": str(uuid4()),
                            }
                except OrchestratorError:
                    raise last_exc
                except Exception:
                    pass
            assert last_exc is not None
            raise last_exc

        if workers <= 1:
            serial_discipline_caps = self._autorun_discipline_caps(project_id, workers)
            # 兼容旧行为：SE_EXEC_AUTORUN_WORKERS=1 或 max_workers=1 时保持逐项串行。
            for _round in range(120):
                grp = snap["groups"].get(target_gid)
                if not grp or not grp.get("mutable") or grp.get("delivery"):
                    break
                auth_id = grp["manifest"]["authorization_id"]
                progressed = False

                for tid, item in grp["items"].items():
                    if tid in failed_tasks:
                        continue
                    if approve_pending and item.get("state") == "WAITING_DISPOSITION" and item.get("blocking") \
                            and item["blocking"].get("kind") not in _HARD_PARKED_KINDS:
                        try:
                            snap = self.apply_command(
                                project_id,
                                "retryround",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": tid,
                                    "expected_revision": grp["state_revision"],
                                    "block_id": item["blocking"]["block_id"],
                                    "reason": "用户触发自动通过并交付，开启新一轮重做",
                                    "approval_mode": "auto",
                                    "approval_source": approval_source,
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            steps.append({"action": "retryround", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                        except Exception as exc:
                            _capture_error("retryround", exc, tid)
                            failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break
                    if item.get("can_claim"):
                        retry_failure = _is_retryable_failure(item)
                        retries_used = int(item.get("autorun_retry_count") or 0)
                        if retry_failure and retries_used >= max_item_retries and not _rebuild_sys(item, retries_used):
                            park_reason = (
                                f"子项 {tid} 连续失败已达自动重试上限 {max_item_retries}，"
                                "已正式挂起为待人工裁决（WAITING_DISPOSITION），停止自动 claim。"
                            )
                            stopped_reason = park_reason
                            parked = False
                            if max_item_retries > 0:
                                parked = self._park_retry_exhausted(
                                    project_id,
                                    target_gid,
                                    tid,
                                    max_item_retries=max_item_retries,
                                    reason=park_reason,
                                )
                            if parked:
                                steps.append({"action": "park_retry_exhausted", "task_id": tid})
                                snap = self.get_snapshot(project_id)
                            else:
                                failed_tasks.add(tid)
                            logger.warning(
                                "L3 autorun parked retry-exhausted item [project=%s group=%s task=%s retries=%s parked=%s]",
                                project_id, target_gid, tid, retries_used, parked,
                            )
                            if parked:
                                progressed = True
                                break
                            continue
                        claim_body: Dict[str, Any] = {
                            "spec_version": spec_version,
                            "group_id": target_gid,
                            "authorization_id": auth_id,
                            "task_id": tid,
                            "expected_revision": item["state_revision"],
                            "command_id": str(uuid4()),
                        }
                        if retry_failure:
                            claim_body["autorun_retry"] = True
                            if _rebuild_sys(item, retries_used):
                                claim_body["rebuild_sys"] = True
                        try:
                            snap = self.apply_command(
                                project_id,
                                "claim",
                                claim_body,
                                allow_live=allow_live,
                            )
                            steps.append({"action": "claim", "task_id": tid})
                        except Exception as exc:
                            _capture_error("claim", exc, tid)
                            failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break
                    if item.get("state") == "EXECUTING" and item.get("claim"):
                        disc_for_fo = str(item.get("discipline") or "system")
                        try:
                            snap = _submit_with_discipline_limit(
                                tid,
                                disc_for_fo,
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": tid,
                                    "expected_revision": item["state_revision"],
                                    "generation": item["claim"]["generation"],
                                    "claim_token": item["claim"]["token"],
                                    "command_id": str(uuid4()),
                                },
                                auth_id,
                                slot_caps=serial_discipline_caps,
                            )
                            steps.append({"action": "submit", "task_id": tid})
                        except Exception as exc:
                            if not _try_pool_model_failover(exc, tid, disc_for_fo):
                                _capture_error("submit", exc, tid)
                                failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break
                    if approve_pending and item.get("state") == "PENDING_GOD" and item.get("artifact"):
                        try:
                            snap = self.apply_command(
                                project_id,
                                "approve",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": tid,
                                    "expected_revision": item["state_revision"],
                                    "artifact_version": item["artifact"]["version"],
                                    "sha256": item["artifact"]["sha256"],
                                    "reason": "一键自动推进审核通过",
                                    "approval_mode": "auto",
                                    "approval_source": approval_source,
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            steps.append({"action": "approve", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                        except Exception as exc:
                            _capture_error("approve", exc, tid)
                            failed_tasks.add(tid)
                            snap = self.get_snapshot(project_id)
                        progressed = True
                        break

                if progressed:
                    continue

                if not grp.get("candidate") and not grp.get("blockers"):
                    try:
                        snap = self.apply_command(
                            project_id,
                            "candidate",
                            {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "expected_revision": grp["state_revision"],
                                "command_id": str(uuid4()),
                            },
                            allow_live=allow_live,
                        )
                        steps.append({"action": "candidate", "group_id": target_gid})
                    except Exception as exc:
                        _capture_error("candidate", exc)
                        break
                    continue

                if grp.get("candidate") and not grp.get("delivery"):
                    try:
                        snap = _apply_deliver_locked(grp, auth_id)
                        steps.append({"action": "deliver", "group_id": target_gid})
                        _autorun_total_merge(lambda step: steps.append(step))
                    except Exception as exc:
                        _capture_error("deliver", exc)
                    break

                break
        else:
            # 依赖感知并行：主循环扫描可 claim 子项，claim+submit(+approve) 在 worker 线程执行；
            # 每次有任务完成后重新扫描（submit/approve 可能解锁下游依赖）。
            def _record_step(step: Dict[str, Any]) -> None:
                with state_lock:
                    steps.append(step)

            def _mark_failed(task_id: str) -> None:
                with state_lock:
                    failed_tasks.add(task_id)

            def _run_item(
                task_id: str,
                claim_body: Optional[Dict[str, Any]],
                submit_body: Optional[Dict[str, Any]],
                auth_id: str,
            ) -> None:
                try:
                    snap_local: Optional[Dict[str, Any]] = None
                    if claim_body is not None:
                        try:
                            snap_local = self.apply_command(project_id, "claim", claim_body, allow_live=allow_live)
                            _record_step({"action": "claim", "task_id": task_id})
                        except Exception as exc:
                            _capture_error("claim", exc, task_id)
                            _mark_failed(task_id)
                            return
                        grp_local = (snap_local.get("groups") or {}).get(target_gid) or {}
                        item = (grp_local.get("items") or {}).get(task_id)
                        if not item or item.get("state") != "EXECUTING" or not item.get("claim"):
                            return
                        submit_body = {
                            "spec_version": spec_version,
                            "group_id": target_gid,
                            "authorization_id": auth_id,
                            "task_id": task_id,
                            "expected_revision": item["state_revision"],
                            "generation": item["claim"]["generation"],
                            "claim_token": item["claim"]["token"],
                            "command_id": str(uuid4()),
                        }
                    if submit_body is None:
                        return
                    disc_for_fo = str(((snap.get("groups") or {}).get(target_gid, {}).get("items", {}).get(task_id) or {}).get("discipline") or "system")
                    try:
                        snap_local = _submit_with_discipline_limit(
                            task_id,
                            disc_for_fo,
                            submit_body,
                            auth_id,
                            slot_caps=discipline_caps,
                        )
                        _record_step({"action": "submit", "task_id": task_id})
                    except Exception as exc:
                        if _try_pool_model_failover(exc, task_id, disc_for_fo):
                            return
                        _capture_error("submit", exc, task_id)
                        _mark_failed(task_id)
                        return
                    if not approve_pending:
                        return
                    grp_local = (snap_local.get("groups") or {}).get(target_gid) or {}
                    item = (grp_local.get("items") or {}).get(task_id)
                    if item and item.get("state") == "PENDING_GOD" and item.get("artifact"):
                        try:
                            self.apply_command(
                                project_id,
                                "approve",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "task_id": task_id,
                                    "expected_revision": item["state_revision"],
                                    "artifact_version": item["artifact"]["version"],
                                    "sha256": item["artifact"]["sha256"],
                                    "reason": "一键自动推进审核通过",
                                    "approval_mode": "auto",
                                    "approval_source": approval_source,
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            _record_step({"action": "approve", "task_id": task_id, "approval_mode": "auto", "approval_source": approval_source})
                        except Exception as exc:
                            _capture_error("approve", exc, task_id)
                            _mark_failed(task_id)
                except Exception as exc:  # pragma: no cover - 兜底：worker 异常不拖垮其他在途子项
                    _capture_error("submit", exc, task_id)
                    _mark_failed(task_id)

            discipline_caps = self._autorun_discipline_caps(project_id, workers)
            in_flight: Dict[str, Tuple[Future, str]] = {}
            slot_in_flight: Dict[str, int] = {}
            max_rounds = max(240, 60 * workers)

            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="l3-autorun") as pool:
                for _round in range(max_rounds):
                    # 回收已完成任务，释放 worker/工种槽位
                    for task_id in list(in_flight):
                        fut, slot = in_flight[task_id]
                        if not fut.done():
                            continue
                        del in_flight[task_id]
                        slot_in_flight[slot] = max(0, slot_in_flight.get(slot, 0) - 1)
                        try:
                            fut.result()
                        except Exception as exc:  # pragma: no cover - worker 已自行捕获
                            _capture_error("submit", exc, task_id)
                            _mark_failed(task_id)

                    snap = self.get_snapshot(project_id)
                    grp = snap["groups"].get(target_gid)
                    if not grp or not grp.get("mutable") or grp.get("delivery"):
                        break
                    auth_id = grp["manifest"]["authorization_id"]
                    with state_lock:
                        failed_now = set(failed_tasks)

                    # 1) 待批件快速 approve / WAITING_DISPOSITION 自动开启新轮（不触发模型调用，主线程串行即可）
                    approved_any = False
                    if approve_pending:
                        for tid, item in list(grp["items"].items()):
                            if tid in in_flight or tid in failed_now:
                                continue
                            if item.get("state") == "WAITING_DISPOSITION" and item.get("blocking") \
                                    and item["blocking"].get("kind") not in _HARD_PARKED_KINDS:
                                try:
                                    self.apply_command(
                                        project_id,
                                        "retryround",
                                        {
                                            "spec_version": spec_version,
                                            "group_id": target_gid,
                                            "authorization_id": auth_id,
                                            "task_id": tid,
                                            "expected_revision": grp["state_revision"],
                                            "block_id": item["blocking"]["block_id"],
                                            "reason": "用户触发自动通过并交付，开启新一轮重做",
                                            "approval_mode": "auto",
                                            "approval_source": approval_source,
                                            "command_id": str(uuid4()),
                                        },
                                        allow_live=allow_live,
                                    )
                                    _record_step({"action": "retryround", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                                except Exception as exc:
                                    _capture_error("retryround", exc, tid)
                                    _mark_failed(tid)
                                approved_any = True
                                break
                            if item.get("state") == "PENDING_GOD" and item.get("artifact"):
                                try:
                                    self.apply_command(
                                        project_id,
                                        "approve",
                                        {
                                            "spec_version": spec_version,
                                            "group_id": target_gid,
                                            "authorization_id": auth_id,
                                            "task_id": tid,
                                            "expected_revision": item["state_revision"],
                                            "artifact_version": item["artifact"]["version"],
                                            "sha256": item["artifact"]["sha256"],
                                            "reason": "一键自动推进审核通过",
                                            "approval_mode": "auto",
                                            "approval_source": approval_source,
                                            "command_id": str(uuid4()),
                                        },
                                        allow_live=allow_live,
                                    )
                                    _record_step({"action": "approve", "task_id": tid, "approval_mode": "auto", "approval_source": approval_source})
                                except Exception as exc:
                                    _capture_error("approve", exc, tid)
                                    _mark_failed(tid)
                                approved_any = True
                                break
                    if approved_any:
                        continue

                    # 2) 扫描可 claim / 已在执行中的子项，按 worker 与工种生产者上限派发任务
                    for tid, item in list(grp["items"].items()):
                        if len(in_flight) >= workers:
                            break
                        if tid in in_flight or tid in failed_now:
                            continue
                        discipline = str(item.get("discipline") or "system")
                        slot = self._autorun_slot_key(discipline, discipline_caps)
                        slot_cap = workers if discipline_caps is None else max(1, int(discipline_caps.get(slot, 1)))
                        if slot_in_flight.get(slot, 0) >= slot_cap:
                            continue
                        if item.get("can_claim"):
                            retry_failure = _is_retryable_failure(item)
                            retries_used = int(item.get("autorun_retry_count") or 0)
                            if retry_failure and retries_used >= max_item_retries and not _rebuild_sys(item, retries_used):
                                park_reason = (
                                    f"子项 {tid} 连续失败已达自动重试上限 {max_item_retries}，"
                                    "已正式挂起为待人工裁决（WAITING_DISPOSITION），停止自动 claim。"
                                )
                                parked = False
                                if max_item_retries > 0:
                                    parked = self._park_retry_exhausted(
                                        project_id,
                                        target_gid,
                                        tid,
                                        max_item_retries=max_item_retries,
                                        reason=park_reason,
                                    )
                                with state_lock:
                                    stopped_reason = park_reason
                                    if parked:
                                        steps.append({"action": "park_retry_exhausted", "task_id": tid})
                                    else:
                                        failed_tasks.add(tid)
                                logger.warning(
                                    "L3 autorun parked retry-exhausted item [project=%s group=%s task=%s retries=%s parked=%s]",
                                    project_id, target_gid, tid, retries_used, parked,
                                )
                                continue
                            claim_body: Dict[str, Any] = {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "task_id": tid,
                                "expected_revision": item["state_revision"],
                                "command_id": str(uuid4()),
                            }
                            if retry_failure:
                                claim_body["autorun_retry"] = True
                                if _rebuild_sys(item, retries_used):
                                    claim_body["rebuild_sys"] = True
                            fut = pool.submit(_run_item, tid, claim_body, None, auth_id)
                            in_flight[tid] = (fut, slot)
                            slot_in_flight[slot] = slot_in_flight.get(slot, 0) + 1
                            continue
                        if item.get("state") == "EXECUTING" and item.get("claim"):
                            submit_body = {
                                "spec_version": spec_version,
                                "group_id": target_gid,
                                "authorization_id": auth_id,
                                "task_id": tid,
                                "expected_revision": item["state_revision"],
                                "generation": item["claim"]["generation"],
                                "claim_token": item["claim"]["token"],
                                "command_id": str(uuid4()),
                            }
                            fut = pool.submit(_run_item, tid, None, submit_body, auth_id)
                            in_flight[tid] = (fut, slot)
                            slot_in_flight[slot] = slot_in_flight.get(slot, 0) + 1

                    if in_flight:
                        futures_wait(
                            [fut for fut, _slot in in_flight.values()],
                            return_when=FIRST_COMPLETED,
                        )
                        continue

                    # 3) 无在途任务且无可派发子项：尝试合流 / 交付
                    if not grp.get("candidate") and not grp.get("blockers"):
                        try:
                            self.apply_command(
                                project_id,
                                "candidate",
                                {
                                    "spec_version": spec_version,
                                    "group_id": target_gid,
                                    "authorization_id": auth_id,
                                    "expected_revision": grp["state_revision"],
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                            _record_step({"action": "candidate", "group_id": target_gid})
                        except Exception as exc:
                            _capture_error("candidate", exc)
                            break
                        continue

                    if grp.get("candidate") and not grp.get("delivery"):
                        try:
                            _apply_deliver_locked(grp, auth_id)
                            _record_step({"action": "deliver", "group_id": target_gid})
                            _autorun_total_merge(_record_step)
                        except Exception as exc:
                            _capture_error("deliver", exc)
                        break
                    break

            snap = self.get_snapshot(project_id)

        final_grp_end = (snap.get("groups") or {}).get(target_gid) or {}
        final_items_end = final_grp_end.get("items") or {}
        pending_god_ids = sorted(
            tid for tid, it in final_items_end.items()
            if isinstance(it, dict) and it.get("state") == "PENDING_GOD"
        )
        waiting_disp_pairs = sorted(
            (tid, str((it.get("blocking") or {}).get("kind") or ""))
            for tid, it in final_items_end.items()
            if isinstance(it, dict) and it.get("state") == "WAITING_DISPOSITION" and it.get("blocking")
        )
        waiting_disp_ids = [tid for tid, _ in waiting_disp_pairs]
        has_retry_exhausted_park = any(kind == "retry_exhausted" for _, kind in waiting_disp_pairs)
        has_group_pending_review = isinstance(final_grp_end.get("pending_review"), dict)

        if stopped_reason is None:
            parked = [
                tid for tid, kind in waiting_disp_pairs
                if kind in _HARD_PARKED_KINDS
            ]
            if parked:
                stopped_reason = (
                    f"收敛硬闸/NO_VERDICT/重试耗尽挂起待人工裁决：{', '.join(parked)}"
                    "（自动审批不得重开，已停止自动推进该子项）。"
                )
        if not approve_pending and stopped_reason is None:
            pending = sorted(set(pending_god_ids) | set(waiting_disp_ids))
            if pending:
                stopped_reason = (
                    f"待人工审批/处置：{', '.join(pending)}"
                    "（自动审批未显式开启，approve_pending/config 均未授权）。"
                )
        delivered = bool(final_grp_end.get("delivery"))
        if errors:
            stop_category = "error"
            paused_for_human = False
        elif delivered:
            stop_category = "delivered"
            paused_for_human = False
        elif has_retry_exhausted_park:
            stop_category = "retry_exhausted"
            paused_for_human = True
        elif waiting_disp_ids or has_group_pending_review:
            stop_category = "human_disposition"
            paused_for_human = True
        elif pending_god_ids:
            stop_category = "human_review"
            paused_for_human = True
        elif not steps:
            stop_category = "noop"
            paused_for_human = False
        else:
            stop_category = "error"
            paused_for_human = False
        return {
            "snapshot": snap,
            "steps": steps,
            "group_id": target_gid,
            "delivered": delivered,
            "errors": errors,
            "paused_for_human": paused_for_human,
            "stop_category": stop_category,
            "pending_review_tasks": pending_god_ids,
            "waiting_disposition_tasks": waiting_disp_ids,
            "stopped_reason": stopped_reason,
        }

    def _autorun_chain_impl(
        self,
        project_id: str,
        *,
        max_groups: Optional[Any] = None,
        max_errors: Optional[Any] = None,
        max_duration_sec: Optional[Any] = None,
        approve_pending: Optional[bool] = None,
        allow_live: bool = True,
        max_workers: Optional[int] = None,
        command_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """R-01 链式自动推进实现；调用方必须已持有 `_autorun_project_lock`。

        只编排既有 `_autorun_group_impl`：每个组仍走 dispatch -> claim -> submit
        -> (可选 approve) -> candidate -> deliver -> receive 的原路径与全部安全
        控制（暂停/撤销闸门、幂等 command_id、写域、审计）。本函数仅负责：
        组间预算/错误熔断、按 owner 终态决定是否继续、遇到人工门/激活门/拒收
        立即停止，以及把结果整理成可恢复的结构化记录。
        """
        from uuid import uuid4

        cache = getattr(self, "_autorun_chain_replays", None)
        replay_key = (project_id, command_id) if command_id else None
        if replay_key is not None and isinstance(cache, dict) and replay_key in cache:
            cached = cache[replay_key]
            return {**json.loads(json.dumps(cached)), "replayed": True}

        policy = self._autorun_chain_policy(
            max_groups=max_groups,
            max_errors=max_errors,
            max_duration_sec=max_duration_sec,
            approve_pending=approve_pending,
            max_workers=max_workers,
        )
        limit_groups = policy["max_groups"]
        limit_errors = policy["max_errors"]
        limit_duration = policy["max_duration_sec"]
        allowed_owners = policy["allowed_integration_owners"]
        terminal_map = policy["terminal_statuses"]
        workers = policy["max_workers"]
        started_wall = time.time()
        started_clock = _autorun_chain_clock()
        groups_out: List[Dict[str, Any]] = []
        all_steps: List[Dict[str, Any]] = []
        all_errors: List[Dict[str, Any]] = []
        attempted: set[str] = set()
        groups_driven = 0
        error_count = 0
        stop_code: Optional[str] = None
        stop_detail: Optional[str] = None
        owner: Optional[str] = None
        snap: Optional[Dict[str, Any]] = None

        def _iso(ts: float) -> str:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

        def _stop(code: str, detail: str) -> None:
            nonlocal stop_code, stop_detail
            if stop_code is None:
                stop_code, stop_detail = code, detail

        def _exc_entry(action_name: str, exc: BaseException, gid: Optional[str]) -> Dict[str, Any]:
            error_code = exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__
            message = exc.message if isinstance(exc, OrchestratorError) else str(exc)
            entry: Dict[str, Any] = {"action": action_name, "error_code": error_code, "message": message}
            if gid:
                entry["group_id"] = gid
            if isinstance(exc, OrchestratorError) and exc.details:
                entry["details"] = exc.details
            return entry

        def _ids(values: Any) -> List[str]:
            out: List[str] = []
            for value in values or []:
                if isinstance(value, dict):
                    for key in ("group_id", "milestone_id", "block_id", "task_id", "reason", "code", "message"):
                        if value.get(key):
                            out.append(str(value[key]))
                            break
                    else:
                        out.append(json.dumps(value, ensure_ascii=False, sort_keys=True)[:80])
                else:
                    out.append(str(value))
            return out

        def _pending_items(grp: Dict[str, Any]) -> List[str]:
            return sorted(
                tid for tid, item in (grp.get("items") or {}).items()
                if item.get("state") == "PENDING_GOD"
                or (item.get("state") == "WAITING_DISPOSITION" and item.get("blocking"))
            )

        def _delivery_gate(grp: Dict[str, Any], owner_name: str) -> Tuple[str, Optional[str], Optional[str]]:
            """按 owner/终态策略判定一个已派发组能否继续（R-01 策略核心）。"""
            gid = grp.get("group_id")
            status = (grp.get("delivery") or {}).get("status")
            terminal = terminal_map.get(owner_name, [])
            if status in terminal:
                return "completed", None, None
            if status == "TECH_REJECTED":
                return "tech_rejected", "tech_rejected", (
                    f"组 {gid} 总合流退回 TECH_REJECTED；链式立即熔断，不再派发后续组，等待返工或人工裁决。")
            if status == "TECH_ACCEPTED":
                return "waiting_activation", "waiting_activation", (
                    f"组 {gid} 技术验收通过（TECH_ACCEPTED）但尚未激活为 MILESTONE_ACTIVE，"
                    "等待人工批准/激活门；链式不自动过门，也不派发依赖其激活的下游组。")
            if status == "MILESTONE_ACTIVE":
                return "terminal_status_not_allowed", "terminal_status_not_allowed", (
                    f"组 {gid} 已达到 MILESTONE_ACTIVE，但当前策略 terminal_statuses 未允许继续推进。")
            if status == "DELIVERED":
                if owner_name == "execution":
                    if grp.get("mutable"):
                        return "resumable", None, None
                    return "error", "error", (
                        f"组 {gid} 已交付（DELIVERED）但未到达允许终态且已不可变，无法继续推进。")
                return "waiting_activation", "waiting_activation", (
                    f"组 {gid} 已交付（DELIVERED）；integration_owner={owner_name} 时由编排层/L2 负责合流与激活，"
                    "链式在 L2 激活门/跨层边界停下，不伪造跨组闭环。")
            if status:
                return "error", "error", f"组 {gid} 交付状态 {status} 未被链式策略识别，停止。"
            # 总合流退回（TECH_REJECTED）后服务端会清空 delivery/candidate 并把子项置为
            # REJECTED_BY_GOD 等待返工/上帝裁决；拒收事实保留在 last_total_rejection。
            # 这是显式的失败终态，链式必须熔断，不能把空 delivery 当作“未开始”继续空转。
            last_rejection = grp.get("last_total_rejection")
            if isinstance(last_rejection, dict) and not grp.get("candidate") and not status:
                failure = last_rejection.get("failure") if isinstance(last_rejection.get("failure"), dict) else {}
                reason = str(failure.get("detail") or last_rejection.get("status") or "等待返工或人工裁决")
                code = str(failure.get("code") or "TOTAL_MERGE_REJECTED")
                return "tech_rejected", "tech_rejected", (
                    f"组 {gid} 总合流退回 TECH_REJECTED（{code}：{reason}）；"
                    "链式立即熔断，不再派发后续组，等待返工或人工裁决。")
            pending = _pending_items(grp)
            if pending:
                return "waiting_manual_approval", "waiting_manual_approval", (
                    f"组 {gid} 存在待人工审批/处置子项：{', '.join(pending)}"
                    "（自动审批未显式授权）；链式停住，不越过人工门。")
            return "incomplete", None, None

        try:
            while True:
                snap = self.get_snapshot(project_id)
                owner = snap.get("integration_owner") or getattr(getattr(self, "service", None), "integration_owner", None)
                plan = snap.get("plan") or {}
                entries = plan.get("groups") or []
                groups = snap.get("groups") or {}

                # 0) 安全闸门：暂停/撤销/未授权 owner 在每次驱动前都检查（含组间）。
                if snap.get("paused"):
                    _stop("paused", "项目已被暂停（paused_by_orchestrator），链式停止；恢复后可用新的 command_id 继续。")
                    break
                if snap.get("authorization_revoked"):
                    _stop("authorization_revoked", "项目授权已被撤销（revoked），链式立即停止；不自动重新授权或派发。")
                    break
                if owner not in allowed_owners:
                    _stop(
                        "unsupported_owner",
                        f"integration_owner={owner!r} 不在 allowed_integration_owners={allowed_owners} 中，链式拒绝推进。",
                    )
                    break

                # 1) 预检已派发组：允许终态跳过；遇到拒收/激活门/不允许终态/错误则停。
                gate_stop: Optional[Tuple[str, str]] = None
                resumable_gid: Optional[str] = None
                for entry in entries:
                    gid = entry.get("group_id")
                    grp = groups.get(gid)
                    if not grp:
                        continue
                    outcome, code, detail = _delivery_gate(grp, owner)
                    if outcome in ("completed", "incomplete"):
                        continue
                    if outcome == "resumable":
                        if resumable_gid is None:
                            resumable_gid = gid
                        continue
                    gate_stop = (code or "error", detail or f"组 {gid} 状态异常。")
                    break
                if gate_stop is not None:
                    _stop(*gate_stop)
                    break

                # 2) 选下一组：先续跑遗留 DELIVERED（execution owner 的 receive 重试），
                #    再按计划顺序选第一个 can_dispatch 的未派发就绪组；一次只推进一个组。
                candidate_gid: Optional[str] = None
                candidate_mode: Optional[str] = None
                if resumable_gid is not None and resumable_gid not in attempted:
                    candidate_gid, candidate_mode = resumable_gid, "resume"
                if candidate_gid is None:
                    chain_max_retries = self._autorun_max_item_retries()
                    for entry in entries:
                        gid = entry.get("group_id")
                        if not gid or gid in attempted:
                            continue
                        grp = groups.get(gid)
                        if grp is None:
                            if entry.get("can_dispatch"):
                                candidate_gid, candidate_mode = gid, "dispatch"
                                break
                            continue
                        # Groups already dispatched by L2/in a previous wave
                        # must still be drivable by autorun_chain when they are
                        # currently runnable (same predicate as autorun_wave).
                        if _is_dispatched_group_runnable(
                            grp,
                            approve_pending=bool(policy["approve_pending"]),
                            max_item_retries=chain_max_retries,
                        ):
                            candidate_gid, candidate_mode = gid, "resume"
                            break
                if candidate_gid is None:
                    if resumable_gid is not None and resumable_gid in attempted:
                        _stop(
                            "error",
                            f"组 {resumable_gid} 本次已重试总合流但仍停留在 DELIVERED，链式停止以免死循环。",
                        )
                    break

                # 3) 预算（组间检查）：时间预算与组数预算都只在还有可推进组时触发。
                if limit_duration > 0 and (_autorun_chain_clock() - started_clock) >= limit_duration:
                    _stop(
                        "budget_exhausted",
                        f"已达到时长预算 max_duration_sec={limit_duration}，下一候选组 {candidate_gid} 未推进；"
                        "可用新的 command_id 继续。",
                    )
                    break
                if groups_driven >= limit_groups:
                    _stop(
                        "max_groups_exceeded",
                        f"已达到组数预算 max_groups={limit_groups}，下一候选组 {candidate_gid} 未推进；"
                        "可用新的 command_id 或提高预算继续。",
                    )
                    break

                gid = candidate_gid
                attempted.add(gid)
                groups_driven += 1
                group_record: Dict[str, Any] = {
                    "sequence": len(groups_out) + 1,
                    "group_id": gid,
                    "mode": candidate_mode,
                    "outcome": "error",
                    "delivery_status": None,
                    "steps": [],
                    "errors": [],
                    "stopped_reason": None,
                    "delivered": False,
                }
                res: Dict[str, Any] = {"steps": [], "errors": [], "stopped_reason": None, "delivered": False}
                dispatch_failed = False
                if candidate_mode == "dispatch":
                    try:
                        with self._dispatch_lock(project_id):
                            fresh_snap = self.get_snapshot(project_id)
                            self.apply_command(
                                project_id,
                                "dispatch",
                                {
                                    "spec_version": fresh_snap["spec_version"],
                                    "group_id": gid,
                                    "plan_revision": fresh_snap["plan"]["revision_seq"],
                                    "command_id": str(uuid4()),
                                },
                                allow_live=allow_live,
                            )
                    except Exception as exc:
                        entry_err = _exc_entry("dispatch", exc, gid)
                        res = {"steps": [], "errors": [entry_err], "stopped_reason": f"派发失败：{entry_err['message']}",
                               "delivered": False}
                        dispatch_failed = True
                if not dispatch_failed:
                    try:
                        # 原样传 approve_pending，让单组实现重新解析并保留真实 approval_source 审计。
                        res = self._autorun_group_impl(
                            project_id,
                            group_id=gid,
                            approve_pending=approve_pending,
                            allow_live=allow_live,
                            max_workers=workers,
                            reset_retries=False,
                        )
                    except Exception as exc:
                        entry_err = _exc_entry("autorun_group", exc, gid)
                        res = {"steps": [], "errors": [entry_err],
                               "stopped_reason": f"执行组异常：{entry_err['message']}", "delivered": False}

                # 以权威快照重新读取该组终态，不信任单组返回的 delivered 布尔（拒收也 delivered=True）。
                snap = self.get_snapshot(project_id)
                grp = (snap.get("groups") or {}).get(gid) or {}
                raw_steps = list(res.get("steps") or [])
                for st in raw_steps:
                    item = dict(st)
                    item.setdefault("group_id", gid)
                    group_record["steps"].append(item)
                    all_steps.append(item)
                raw_errors: List[Dict[str, Any]] = []
                for err_item in res.get("errors") or []:
                    item = dict(err_item)
                    item.setdefault("group_id", gid)
                    raw_errors.append(item)
                all_errors.extend(raw_errors)
                group_record["errors"] = raw_errors
                legacy_stop = res.get("stopped_reason")
                group_record["stopped_reason"] = legacy_stop
                group_record["delivered"] = bool(res.get("delivered"))
                delivery_status = ((grp.get("delivery") or {}).get("status")) if grp else None
                group_record["delivery_status"] = delivery_status

                if grp:
                    outcome, code, detail = _delivery_gate(grp, owner)
                else:
                    outcome, code, detail = "error", "error", f"组 {gid} 未出现在执行计划中（dispatch 可能失败）。"
                if outcome == "resumable":
                    outcome, code, detail = "error", "error", (
                        f"组 {gid} 仍停留在 DELIVERED，未能在本次调用内完成总合流，链式停止。")
                if outcome == "incomplete":
                    if raw_errors:
                        outcome, code, detail = "error", "error", (
                            f"组 {gid} 未完成交付：{legacy_stop or '存在执行错误'}（errors={len(raw_errors)}）。")
                    elif legacy_stop:
                        # 例如子项连续失败达到自动重试上限（等待人工/G2 介入）——按错误熔断，
                        # 不伪称人工审批门；待批件已由 _delivery_gate 归为 waiting_manual_approval。
                        outcome, code, detail = "error", "error", f"组 {gid} 未完成交付：{legacy_stop}"
                    else:
                        outcome, code, detail = "error", "error", f"组 {gid} 未完成交付且无明确停因，链式停止以免空转。"

                error_count += len(raw_errors)
                if outcome == "error" and not raw_errors:
                    error_count += 1
                group_record["outcome"] = outcome
                if outcome == "tech_rejected" and isinstance(grp.get("last_total_rejection"), dict):
                    # 结构化保留拒收原因（code/detail/evidence/package_sha256），便于调用方恢复与审计。
                    group_record["rejection"] = grp["last_total_rejection"]
                if outcome != "completed" and not group_record["stopped_reason"]:
                    group_record["stopped_reason"] = detail
                groups_out.append(group_record)

                if outcome == "error":
                    if error_count >= limit_errors:
                        _stop(
                            "error",
                            f"累计错误达到熔断阈值 max_errors={limit_errors}（累计 {error_count} 个）；"
                            f"最后错误组 {gid}：{detail}",
                        )
                        break
                    continue
                if outcome != "completed":
                    _stop(code or outcome, detail or f"组 {gid} 停在 {outcome}。")
                    break
                # 组到达允许终态；若过程中累计错误已达阈值，先熔断再考虑下一组。
                if error_count >= limit_errors:
                    _stop(
                        "error",
                        f"组 {gid} 已到允许终态，但累计错误达到熔断阈值 max_errors={limit_errors}"
                        f"（累计 {error_count} 个），停止推进下一组。",
                    )
                    break
        except Exception as exc:
            entry_err = _exc_entry("autorun_chain", exc, None)
            all_errors.append(entry_err)
            error_count += 1
            _stop("error", f"链式推进异常中止：{entry_err['message']}")

        try:
            snap = self.get_snapshot(project_id)
        except Exception as exc:
            if stop_code is None:
                entry_err = _exc_entry("snapshot", exc, None)
                all_errors.append(entry_err)
                error_count += 1
                _stop("error", f"无法读取最终快照：{entry_err['message']}")
            if snap is None:
                snap = {"project_id": project_id, "spec_version": "", "groups": {}, "plan": {"groups": []}}

        if stop_code is None:
            entries = (snap.get("plan") or {}).get("groups") or []
            groups = snap.get("groups") or {}
            owner_now = snap.get("integration_owner") or owner
            owner_terminal = set(terminal_map.get(owner_now or "", []))
            remaining: List[Dict[str, Any]] = []
            for entry in entries:
                gid = entry.get("group_id")
                grp = groups.get(gid)
                if grp is None:
                    remaining.append({"group_id": gid, "entry": entry})
                    continue
                status = (grp.get("delivery") or {}).get("status")
                if status in owner_terminal or status == "TECH_REJECTED":
                    continue
                remaining.append({"group_id": gid, "entry": entry, "grp": grp})
            error_records = [rec for rec in groups_out if rec.get("outcome") == "error"]
            if not entries and not groups:
                plan_error = (snap.get("plan") or {}).get("error")
                _stop(
                    "dependency_blocked",
                    "没有可推进的执行计划（plan 为空" + (f"：{plan_error}" if plan_error else "") + "）。",
                )
            elif not remaining:
                if error_records:
                    last_err = error_records[-1]
                    _stop(
                        "error",
                        f"链式推进结束：前面组出现错误（最后错误组 {last_err.get('group_id')}），详见 errors/groups。",
                    )
                else:
                    _stop(
                        "completed",
                        f"链式推进完成：共驱动 {groups_driven} 组、累计 {len(all_steps)} 步，"
                        "所有计划组均已达到允许终态。",
                    )
            elif error_records:
                last_err = error_records[-1]
                _stop(
                    "error",
                    f"链式推进结束：存在错误组（最后错误组 {last_err.get('group_id')}），"
                    f"且仍有 {len(remaining)} 个组未推进。",
                )
            else:
                parts: List[str] = []
                for item in remaining:
                    gid = item["group_id"]
                    entry = item["entry"]
                    grp = item.get("grp") or {}
                    bits: List[str] = []
                    blockers = entry.get("blockers") or grp.get("blockers") or []
                    if blockers:
                        bits.append("blockers=" + ",".join(_ids(blockers)))
                    if entry.get("freeze_reasons"):
                        bits.append("freeze=" + ",".join(_ids(entry.get("freeze_reasons"))))
                    if entry.get("capacity_wait"):
                        bits.append("capacity_wait=" + ",".join(_ids(entry.get("capacity_wait"))))
                    if entry.get("ownership_blocker"):
                        bits.append("ownership_blocked")
                    if grp.get("delivery") and not bits:
                        bits.append(f"delivery={((grp.get('delivery') or {}).get('status'))}")
                    if not bits:
                        bits.append(f"status={entry.get('status')}")
                    parts.append(f"{gid}[{'; '.join(bits)}]")
                dispatch_blocker_text = snap.get("dispatch_blocker")
                if isinstance(dispatch_blocker_text, dict):
                    parts.append("dispatch_blocker=" + str(
                        dispatch_blocker_text.get("message") or dispatch_blocker_text.get("code") or dispatch_blocker_text))
                elif dispatch_blocker_text:
                    parts.append(f"dispatch_blocker={dispatch_blocker_text}")
                _stop(
                    "dependency_blocked",
                    "剩余组暂不可推进（依赖未解锁/被冻结/容量或归属受阻）：" + "；".join(parts),
                )

        finished_wall = time.time()
        elapsed = max(0.0, _autorun_chain_clock() - started_clock)
        chain_paused_for_human = stop_code in {
            "waiting_manual_approval",
            "awaiting_human_review",
            "awaiting_review",
            "waiting_human_review",
            "manual_gate",
            "approval_required",
            "paused_for_review",
            "waiting_activation",
        }
        if stop_code == "completed":
            chain_stop_category = "delivered"
        elif chain_paused_for_human:
            chain_stop_category = "human_review"
        elif stop_code in {
            "no_ready_groups", "no_runnable_groups", "dependency_blocked",
            "paused", "authorization_revoked",
        }:
            chain_stop_category = "noop"
        else:
            chain_stop_category = "error"
        result: Dict[str, Any] = {
            "project_id": project_id,
            "command_id": command_id,
            "status": stop_code,
            "completed": stop_code == "completed",
            "paused_for_human": chain_paused_for_human,
            "stop_category": chain_stop_category,
            "stopped_reason": stop_code,
            "stop_detail": stop_detail,
            "policy": policy,
            "budget": {
                "max_groups": limit_groups,
                "groups_driven": groups_driven,
                "max_errors": limit_errors,
                "errors": error_count,
                "max_duration_sec": limit_duration,
                "elapsed_sec": round(elapsed, 3),
            },
            "groups": groups_out,
            "steps": all_steps,
            "errors": all_errors,
            # 整链语义：只有所有已派发组都到达允许终态（status=completed）才为 True；
            # 中途被人工门/激活门/拒收/错误/预算截停时，即使前面的组已交付也为 False。
            "delivered": stop_code == "completed",
            "replayed": False,
            "started_at": _iso(started_wall),
            "finished_at": _iso(finished_wall),
            "snapshot": snap,
        }
        if replay_key is not None:
            if not isinstance(cache, dict):
                cache = {}
                self._autorun_chain_replays = cache
            cache[replay_key] = json.loads(json.dumps(result))
            while len(cache) > _AUTORUN_CHAIN_REPLAY_LIMIT:
                oldest = next(iter(cache))
                if oldest == replay_key:
                    break
                cache.pop(oldest, None)
        return result

    def list_events(self, project_id: str, since_seq: int = 0) -> List[Dict[str, Any]]:
        session, _ = self._project_refs(project_id)
        return self.service.read_events(session, since_seq)

    def get_artifact_file(
        self,
        project_id: str,
        *,
        group_id: str,
        task_id: str,
        rel_path: str,
        version: Optional[int] = None,
    ) -> Tuple[bytes, str]:
        session, _ = self._project_refs(project_id)
        return self.service.read_artifact_file(
            session,
            group_id=group_id,
            task_id=task_id,
            rel_path=rel_path,
            version=version,
        )

    def emit_status_report(
        self,
        project_id: str,
        available_hours: Any = None,
        note: Any = None,
        force: Any = False,
    ) -> Dict[str, Any]:
        """Trigger an E12 status report; return a summary of what was sent.

        ``available_hours`` / ``note`` / ``force`` come from the request
        body.  Type errors raise ``ERR_SCHEMA_INVALID`` (HTTP 400);
        a missing ``available_hours`` falls back to the service config.
        """
        if note is not None and not isinstance(note, str):
            raise OrchestratorError("ERR_SCHEMA_INVALID", "note 必须是字符串。")
        if not isinstance(force, bool):
            raise OrchestratorError("ERR_SCHEMA_INVALID", "force 必须是布尔值。")
        with self._lock:
            session, bundle = self._require_project(project_id)
            try:
                report = self.service.emit_status_report(
                    session, bundle,
                    available_hours=available_hours, note=note, force=force,
                )
            except ValueError as exc:
                raise OrchestratorError("ERR_SCHEMA_INVALID", str(exc)) from exc
            finally:
                self.invalidate_snapshot_cache(project_id)
        summary: Dict[str, Any] = {
            "project_id": report["project_id"],
            "spec_version": report["spec_version"],
            "reported_at": report["reported_at"],
            "capacity": report["capacity"],
            "paused": report["paused"],
            "active_freezes": report["active_freezes"],
            "pressure_included": report["pressure_included"],
            "pressure_suppressed": report["pressure_suppressed"],
        }
        if report["pressure_included"]:
            summary.update(
                available_hours=report["available_hours"],
                estimated_remaining_hours=report["estimated_remaining_hours"],
                item_states=report["item_states"],
                velocity=report["velocity"],
                note=report["note"],
            )
        return summary

    def poll_protocol(self, project_id: str, after_seq: int = 0, limit: int = 100) -> Dict[str, Any]:
        session, bundle = self._project_refs(project_id)
        return self.service.poll_protocol_events(session, after_seq=after_seq, limit=limit)

    def reject_protocol(self, project_id: str, event_id: Any, reason: Any = "") -> Dict[str, Any]:
        with self._lock:
            session, _bundle = self._require_project(project_id)
            try:
                return self.service.reject_protocol_event(session, event_id, str(reason or ""))
            finally:
                self.invalidate_snapshot_cache(project_id)

    def resolve_allowed_handoff_dir(
        self,
        raw_hdir: str,
        *,
        error_message: str = "handoff_dir 超出允许的根目录范围。",
    ) -> Path:
        """解析 handoff 目录并强制校验根目录白名单。

        统一收敛 receive_protocol（E1 派单附件）与 HTTP /api/projects/load、
        /api/projects/<id>/reload-binding 三处重复的路径拼接与越界拦截逻辑。
        任何不在 <base_dir>/handoff、<base_dir>/fixtures/handoff、
        config.handoff_root、config.server.allowed_handoff_roots 内或其子目录
        的路径都会抛出 ERR_PATH_NOT_ALLOWED。
        """
        hpath = Path(str(raw_hdir)).expanduser()
        if not hpath.is_absolute():
            hpath = self.base_dir / hpath
        hpath = hpath.resolve()
        allowed_roots = [
            (self.base_dir / "handoff").resolve(),
            (self.base_dir / "fixtures" / "handoff").resolve(),
        ]
        cfg = self.config if isinstance(self.config, dict) else {}
        server_cfg = cfg.get("server") if isinstance(cfg.get("server"), dict) else {}
        for raw_root in [cfg.get("handoff_root"), *(server_cfg.get("allowed_handoff_roots") or [])]:
            if not raw_root:
                continue
            root_path = Path(str(raw_root)).expanduser()
            if not root_path.is_absolute():
                root_path = self.base_dir / root_path
            allowed_roots.append(root_path.resolve())
        if not any(hpath.is_relative_to(root) for root in allowed_roots):
            raise OrchestratorError("ERR_PATH_NOT_ALLOWED", error_message)
        return hpath

    def receive_protocol(self, project_id: str, event: Any, attachment: Any) -> Dict[str, Any]:
        with self._lock:
            existing = self._sessions.get(project_id)
            ev_spec = event.get("spec_version") if isinstance(event, dict) else None
            if (existing is None or (ev_spec and existing.spec_version != ev_spec)) and isinstance(attachment, dict):
                raw_hdir = attachment.get("handoff_dir")
                if isinstance(raw_hdir, str) and raw_hdir.strip():
                    hpath = self.resolve_allowed_handoff_dir(
                        raw_hdir,
                        error_message="E1 派单附件 handoff_dir 超出允许的根目录范围。",
                    )
                    if hpath.is_dir() and (hpath / "manifest.json").is_file():
                        loaded = self.load_handoff(
                            hpath,
                            engine_plugin_id=(
                                attachment.get("engine_plugin_id")
                                or (event.get("payload", {}) if isinstance(event, dict) else {}).get("engine_plugin_id")
                            ),
                            selection_source=(
                                attachment.get("engine_selection_source")
                                or ("l3_e1_attachment" if attachment.get("engine_plugin_id") else None)
                            ),
                        )
                        if loaded.project_id != project_id:
                            raise OrchestratorError(
                                "ERR_EXEC_CONFLICT",
                                f"E1 派单附带的 handoff 项目 ID ({loaded.project_id}) 与目标项目 ({project_id}) 不一致。",
                            )
        session, bundle = self._project_refs(project_id)
        # F9：receive 可能跨总合流/模型长调用，锁外执行；并发由 service
        # 侧 DB 事务与协议序号校验串行化，只读接口不再被它阻塞。
        try:
            return self.service.receive_protocol_event(session, bundle, event, attachment)
        finally:
            self.invalidate_snapshot_cache(project_id)

    def ack_protocol(self, project_id: str, event_id: Any) -> Dict[str, Any]:
        with self._lock:
            session, _bundle = self._require_project(project_id)
            try:
                return self.service.ack_protocol_event(session, event_id)
            finally:
                self.invalidate_snapshot_cache(project_id)


class ExecutionHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        runtime: StandaloneExecutionRuntime,
        frontend_dir: Path,
    ) -> None:
        from .autorun_jobs import AutorunJobs
        existing_jobs = getattr(runtime, "autorun_jobs", None)
        if existing_jobs is None:
            existing_jobs = AutorunJobs()
            runtime.autorun_jobs = existing_jobs
        self.autorun_jobs = existing_jobs
        self.runtime = runtime
        self.frontend_dir = frontend_dir.resolve()
        super().__init__(server_address, ExecutionRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """客户端中途断开（keep-alive RST / 浏览器关闭）属正常现象，不污染错误日志。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, _DISCONNECT_ERRORS):
            logger.debug("execution client disconnected %s: %s", client_address, exc)
            return
        super().handle_error(request, client_address)


class ExecutionRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json_bytes(self, code: int, body: bytes) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except _DISCONNECT_ERRORS as exc:
            # 只捕获客户端断连异常，不改变正常响应行为。
            logger.debug("execution client disconnected while sending json: %s", exc)

    def _send_json(self, code: int, data: Any) -> None:
        body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        self._send_json_bytes(code, body)

    def _send_error_json(self, code: int, err_code: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        try:
            from se_contracts.error_catalog import error_payload_fields

            payload = {"error_code": err_code, "message": message, "details": details or {}}
            payload.update(error_payload_fields(err_code, message, details or {}))
            self._send_json(code, payload)
        except _DISCONNECT_ERRORS as exc:
            logger.debug("execution client disconnected while sending error json: %s", exc)

    # ---- 只读证据日志接口（Item44 E-01 / INV-8） -------------------------

    @staticmethod
    def _evidence_log_redact_text(rt: Any, handler_self: Any, text: str) -> str:
        guard = (
            getattr(rt, "guard", None)
            or getattr(getattr(rt, "service", None), "guard", None)
            or getattr(handler_self, "guard", None)
        )
        redact = getattr(guard, "redact_text", None) if guard is not None else None
        return str(scrub_diagnostic_value(text, redact_text=redact) or "")

    def _evidence_logs_dir(self, project_id: str) -> Optional[Path]:
        if not isinstance(project_id, str) or not SAFE_IDENTIFIER_RE.fullmatch(project_id):
            return None
        rt = getattr(self.server, "runtime", None)
        state_root = (
            getattr(rt, "state_root", None)
            or getattr(getattr(rt, "service", None), "state_root", None)
            or getattr(self, "state_root", None)
        )
        if not state_root:
            return None
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", project_id) or "project"
        return Path(state_root) / safe_project / "evidence" / "logs"

    def _list_evidence_logs(self, project_id: str) -> None:
        logs_dir = self._evidence_logs_dir(project_id)
        if logs_dir is None:
            self._send_error_json(400, "ERR_INVALID_PROJECT_ID", "非法 project_id。")
            return
        entries: List[Dict[str, Any]] = []
        try:
            if logs_dir.is_symlink():
                self._send_error_json(400, "ERR_INVALID_PATH", "证据日志目录不得为符号链接。")
                return
            if logs_dir.is_dir():
                root_resolved = logs_dir.resolve()
                for child in sorted(logs_dir.iterdir(), key=lambda p: p.name):
                    if child.is_symlink() or not child.is_file():
                        continue
                    if not _EVIDENCE_LOG_FILENAME_RE.fullmatch(child.name):
                        continue
                    try:
                        resolved = child.resolve()
                        if not resolved.is_relative_to(root_resolved):
                            continue
                        stat = child.stat()
                    except OSError:
                        continue
                    entries.append({
                        "name": child.name,
                        "size_bytes": int(stat.st_size),
                        "modified_at": int(stat.st_mtime),
                    })
        except OSError as exc:
            self._send_error_json(500, "ERR_EVIDENCE_LOG_LIST", f"列出证据日志失败：{exc}")
            return
        self._send_json(200, {
            "project_id": project_id,
            "logs": entries,
            "max_bytes": _EVIDENCE_LOG_MAX_BYTES,
        })

    def _read_evidence_log(self, project_id: str, filename: str, *, raw: bool = False) -> None:
        logs_dir = self._evidence_logs_dir(project_id)
        if logs_dir is None:
            self._send_error_json(400, "ERR_INVALID_PROJECT_ID", "非法 project_id。")
            return
        name = str(filename or "")
        if (
            not name
            or name != Path(name).name
            or "/" in name
            or "\\" in name
            or ".." in name
            or "\x00" in name
            or not _EVIDENCE_LOG_FILENAME_RE.fullmatch(name)
        ):
            self._send_error_json(400, "ERR_INVALID_PATH", "非法证据日志文件名。")
            return
        try:
            if logs_dir.is_symlink():
                self._send_error_json(400, "ERR_INVALID_PATH", "证据日志目录不得为符号链接。")
                return
            if not logs_dir.is_dir():
                self._send_error_json(404, "ERR_EVIDENCE_LOG_NOT_FOUND", "证据日志不存在。")
                return
            root_resolved = logs_dir.resolve()
            candidate = logs_dir / name
            if candidate.is_symlink():
                self._send_error_json(400, "ERR_INVALID_PATH", "证据日志不得为符号链接。")
                return
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root_resolved):
                self._send_error_json(400, "ERR_INVALID_PATH", "证据日志路径越界。")
                return
            if not resolved.is_file():
                self._send_error_json(404, "ERR_EVIDENCE_LOG_NOT_FOUND", "证据日志不存在。")
                return
            size = resolved.stat().st_size
            if size > _EVIDENCE_LOG_MAX_BYTES:
                self._send_error_json(
                    413,
                    "ERR_EVIDENCE_LOG_TOO_LARGE",
                    f"证据日志超过大小上限（{size} > {_EVIDENCE_LOG_MAX_BYTES} 字节）。",
                    {"size_bytes": size, "max_bytes": _EVIDENCE_LOG_MAX_BYTES},
                )
                return
            with resolved.open("rb") as stream:
                raw_bytes = stream.read(_EVIDENCE_LOG_MAX_BYTES + 1)
            if len(raw_bytes) > _EVIDENCE_LOG_MAX_BYTES:
                self._send_error_json(
                    413,
                    "ERR_EVIDENCE_LOG_TOO_LARGE",
                    f"证据日志超过大小上限（{_EVIDENCE_LOG_MAX_BYTES} 字节）。",
                    {"max_bytes": _EVIDENCE_LOG_MAX_BYTES},
                )
                return
            text = raw_bytes.decode("utf-8", errors="replace")
            rt = getattr(self.server, "runtime", None)
            text = self._evidence_log_redact_text(rt, self, text)
        except OSError as exc:
            self._send_error_json(500, "ERR_EVIDENCE_LOG_READ", f"读取证据日志失败：{exc}")
            return
        if raw:
            payload = text.encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)
            except _DISCONNECT_ERRORS as exc:
                logger.debug("execution client disconnected while sending evidence log: %s", exc)
            return
        self._send_json(200, {
            "project_id": project_id,
            "filename": name,
            "size_bytes": len(raw_bytes),
            "content": text,
            "redacted": True,
        })

    def _visual_evidence_dir(self, project_id: str) -> Optional[Path]:
        if not isinstance(project_id, str) or not SAFE_IDENTIFIER_RE.fullmatch(project_id):
            return None
        rt = getattr(self.server, "runtime", None)
        state_root = (
            getattr(rt, "state_root", None)
            or getattr(getattr(rt, "service", None), "state_root", None)
            or getattr(self, "state_root", None)
        )
        if not state_root:
            return None
        safe_project = re.sub(r"[^A-Za-z0-9._-]", "_", project_id) or "project"
        return Path(state_root) / safe_project / "evidence" / "visual"

    def _serve_visual_evidence(self, project_id: str, filename: str) -> None:
        from se_contracts import limits as _limits

        vis_dir = self._visual_evidence_dir(project_id)
        if vis_dir is None:
            self._send_error_json(400, "ERR_INVALID_PROJECT_ID", "非法 project_id。")
            return
        name = str(filename or "")
        max_name = int(_limits.VISUAL_EVIDENCE_MAX_FILENAME_CHARS)
        max_bytes = int(_limits.VISUAL_EVIDENCE_MAX_BYTES)
        if (
            not name
            or len(name) > max_name
            or name != Path(name).name
            or "/" in name
            or "\\" in name
            or ".." in name
            or "\x00" in name
            or not _VISUAL_EVIDENCE_FILENAME_RE.fullmatch(name)
        ):
            self._send_error_json(400, "ERR_INVALID_PATH", "非法视觉证据截图文件名。")
            return
        try:
            if vis_dir.is_symlink():
                self._send_error_json(400, "ERR_INVALID_PATH", "视觉证据目录不得为符号链接。")
                return
            if not vis_dir.is_dir():
                self._send_error_json(404, "ERR_VISUAL_EVIDENCE_NOT_FOUND", "视觉证据截图不存在。")
                return
            root_resolved = vis_dir.resolve()
            candidate = vis_dir / name
            if candidate.is_symlink():
                self._send_error_json(400, "ERR_INVALID_PATH", "视觉证据截图不得为符号链接。")
                return
            resolved = candidate.resolve()
            if not resolved.is_relative_to(root_resolved):
                self._send_error_json(400, "ERR_INVALID_PATH", "视觉证据路径越界。")
                return
            if not resolved.is_file():
                self._send_error_json(404, "ERR_VISUAL_EVIDENCE_NOT_FOUND", "视觉证据截图不存在。")
                return
            size = resolved.stat().st_size
            if size > max_bytes:
                self._send_error_json(
                    413,
                    "ERR_VISUAL_EVIDENCE_TOO_LARGE",
                    f"视觉证据截图超过大小上限（{size} > {max_bytes} 字节）。",
                    {"size_bytes": size, "max_bytes": max_bytes},
                )
                return
            with resolved.open("rb") as stream:
                raw_bytes = stream.read(max_bytes + 1)
            if len(raw_bytes) > max_bytes:
                self._send_error_json(
                    413,
                    "ERR_VISUAL_EVIDENCE_TOO_LARGE",
                    f"视觉证据截图超过大小上限（{max_bytes} 字节）。",
                    {"max_bytes": max_bytes},
                )
                return
        except OSError as exc:
            self._send_error_json(500, "ERR_VISUAL_EVIDENCE_NOT_FOUND", f"读取视觉证据截图失败：{exc}")
            return
        mime = _VISUAL_EVIDENCE_MIME_TYPES.get(resolved.suffix.lower(), "application/octet-stream")
        try:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw_bytes)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "private, max-age=300")
            self.end_headers()
            self.wfile.write(raw_bytes)
        except _DISCONNECT_ERRORS as exc:
            logger.debug("execution client disconnected while sending visual evidence: %s", exc)

    def _qa_final_history(self, project_id: str, qs: Dict[str, List[str]]) -> None:
        """受控只读接口：返回项目 QA-FINAL 多轮不可变报告历史（不含内部其他数据）。"""
        try:
            from ._merger_qa_final import (
                _QA_FINAL_HISTORY_LIMIT_DEFAULT,
                read_qa_final_history,
            )
        except Exception:
            read_qa_final_history = None  # type: ignore[assignment]
            _QA_FINAL_HISTORY_LIMIT_DEFAULT = 50  # type: ignore[assignment]
        if not isinstance(project_id, str) or not SAFE_IDENTIFIER_RE.fullmatch(project_id):
            self._send_error_json(400, "ERR_INVALID_PROJECT_ID", "非法 project_id。")
            return
        rt = getattr(self.server, "runtime", None)
        raw_limit = (qs.get("limit") or [str(_QA_FINAL_HISTORY_LIMIT_DEFAULT)])[0]
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            self._send_error_json(400, "ERR_SCHEMA_INVALID", "limit 必须为整数。")
            return
        try:
            snap = rt.get_snapshot(project_id)
            spec_version = str((qs.get("spec_version") or [""])[0] or snap.get("spec_version") or "")
        except Exception as exc:
            self._send_error_json(404, "ERR_PROJECT_NOT_FOUND", f"执行层未加载项目 {project_id}: {exc}")
            return
        merger = None
        service = getattr(rt, "service", None)
        if service is not None:
            try:
                merger = getattr(service, "total_merger", None) or service._get_total_merger()
            except Exception:
                merger = None
        history: List[Dict[str, Any]] = []
        if merger is not None and read_qa_final_history is not None:
            try:
                history = merger.qa_final_history(
                    project_id, spec_version, limit=limit, include_report=True
                )
            except Exception as exc:
                self._send_error_json(400, "ERR_QA_FINAL_HISTORY", f"读取 QA-FINAL 历史失败：{exc}")
                return
        guard = getattr(rt, "guard", None) or getattr(service, "guard", None)
        redact = getattr(guard, "redact_text", None) if guard is not None else None
        self._send_json(200, scrub_diagnostic_value({
            "project_id": project_id,
            "spec_version": spec_version,
            "history": history,
        }, redact_text=redact))


    def _read_json_body(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except (TypeError, ValueError) as exc:
            raise OrchestratorError("ERR_SCHEMA_INVALID", f"Content-Length 非法: {exc}") from exc
        if length < 0:
            raise OrchestratorError("ERR_SCHEMA_INVALID", "Content-Length 不可为负数")
        if length > 16 * 1024 * 1024:
            raise OrchestratorError("ERR_REQUEST_TOO_LARGE", "请求体超过 16MiB 上限")
        if length == 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw.strip():
            return {}
        try:
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise OrchestratorError("ERR_SCHEMA_INVALID", f"JSON 解析失败: {exc}") from exc

    def _validated_path(self, raw_path: str) -> str:
        if "\\" in raw_path or ":" in raw_path or any(ord(ch) < 32 for ch in raw_path):
            raise OrchestratorError("ERR_INVALID_PATH", "请求路径包含非法字符。")
        parts = raw_path.split("/")
        if any(part in (".", "..") for part in parts):
            raise OrchestratorError("ERR_INVALID_PATH", "请求路径禁止包含 . 或 .. 段。")
        m_pid = re.match(r"^/api/projects/([^/]+)", raw_path)
        if m_pid and not SAFE_IDENTIFIER_RE.fullmatch(m_pid.group(1)):
            raise OrchestratorError("ERR_INVALID_PROJECT_ID", "非法 project_id。")
        return raw_path

    def _strip_prefix(self, path: str) -> Tuple[str, bool]:
        if path == "/execution":
            return "/", False
        if path.startswith("/execution/"):
            return path[len("/execution") :], False
        if path == "/screen" or path.startswith("/screen/"):
            return path, True
        return path, False

    def _serve_static(self, rel: str, is_screen: bool) -> bool:
        if is_screen and rel in ("/screen", "/screen/"):
            fname = "screen.html"
        elif is_screen and rel.startswith("/screen/"):
            fname = STATIC_MAP.get("/" + rel[len("/screen/") :])
        else:
            fname = STATIC_MAP.get(rel)
        if not fname:
            return False
        fpath = self.server.frontend_dir / fname  # type: ignore[attr-defined]
        if not fpath.is_file():
            self._send_error_json(404, "ERR_NOT_FOUND", f"静态资源不存在: {fname}")
            return True
        data = fpath.read_bytes()
        ctype, _ = mimetypes.guess_type(fpath.name)
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype or 'text/plain'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except _DISCONNECT_ERRORS as exc:
            logger.debug("execution client disconnected while serving static: %s", exc)
        return True

    def _live_status(self, project_id: str) -> None:
        from urllib.parse import quote

        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]
        try:
            if hasattr(rt, "get_live_status_snapshot"):
                snap = rt.get_live_status_snapshot(project_id)
            else:
                snap = rt.get_snapshot(project_id)
        except Exception as exc:
            self._send_error_json(404, "ERR_PROJECT_NOT_FOUND", f"执行层未加载项目 {project_id}: {exc}")
            return

        groups_map = snap.get("groups") or {}
        plan_groups = (snap.get("plan") or {}).get("groups") or []
        total_groups = len(plan_groups) or len(groups_map)
        integ = snap.get("integration") or {}
        integ_counts = integ.get("counts") or {}
        capacity_compact: Dict[str, Any] = {
            "budget": {
                "blocked": False,
                "reason": "",
                "cost_used": 0.0,
                "cost_cap": 0.0,
                "calls_used": 0,
                "calls_cap": 0,
            }
        }
        try:
            cap_raw = snap.get("capacity") if isinstance(snap.get("capacity"), dict) else {}
            budget_raw = cap_raw.get("budget") if isinstance(cap_raw.get("budget"), dict) else {}
            if budget_raw:
                capacity_compact["budget"] = {
                    "blocked": bool(budget_raw.get("blocked", False)),
                    "reason": str(budget_raw.get("reason") or ""),
                    "cost_used": float(budget_raw.get("cost_used") or 0.0),
                    "cost_cap": float(budget_raw.get("cost_cap") or 0.0),
                    "calls_used": int(budget_raw.get("calls_used") or 0),
                    "calls_cap": int(budget_raw.get("calls_cap") or 0),
                }
        except Exception:
            pass
        merged_groups = int(integ_counts.get("merged") or 0)
        if merged_groups == 0:
            merged_groups = sum(
                1 for g in groups_map.values()
                if isinstance(g, dict) and str((g.get("delivery") or {}).get("status") or "") in ("MILESTONE_ACTIVE", "MERGED")
            )

        total_tasks = 0
        approved_tasks = 0
        executing: List[Dict[str, Any]] = []
        pending_reviews: List[Dict[str, Any]] = []
        waiting_dispositions: List[Dict[str, Any]] = []
        pending_group_reviews: List[Dict[str, Any]] = []
        ai_errors: List[Dict[str, Any]] = []
        item_states: Dict[str, Dict[str, str]] = {}
        next_runnable: Optional[Dict[str, Any]] = None
        live_max_retries = (
            rt._autorun_max_item_retries()
            if hasattr(rt, "_autorun_max_item_retries")
            else int(snap.get("autorun_max_item_retries") or 3)
        )
        from ._service_review import build_item_diagnostic_summary

        def _diagnostic_summary_for(it_obj, group_obj):
            cached = it_obj.get("diagnostic_summary") if isinstance(it_obj, dict) else None
            if isinstance(cached, dict) and cached.get("category"):
                return cached
            return build_item_diagnostic_summary(
                it_obj,
                max_highlights=3,
                group_rejection=(
                    group_obj.get("last_total_rejection")
                    if isinstance(group_obj, dict) else None
                ),
            )

        for gid, g in groups_map.items():
            if not isinstance(g, dict):
                continue
            items_map = g.get("items") or {}
            grp_item_states: Dict[str, str] = {}
            item_states[gid] = grp_item_states
            first_title = next((str(it.get("title") or "") for it in items_map.values() if isinstance(it, dict) and it.get("title")), gid)
            deliv = g.get("delivery")
            pr = g.get("pending_review")
            if isinstance(pr, dict):
                pending_group_reviews.append({
                    "group_id": gid,
                    "title": first_title,
                    "reason": str(pr.get("reason") or "需要人工裁决"),
                    "stage": str(pr.get("stage") or ""),
                })
            if next_runnable is None and _is_dispatched_group_runnable(
                g, approve_pending=False, max_item_retries=live_max_retries
            ):
                has_rigid = any(
                    isinstance(it, dict) and (it.get("rigidity") == "RIGID" or it.get("sampled"))
                    for it in items_map.values()
                )
                next_runnable = {
                    "group_id": gid,
                    "title": first_title,
                    "has_rigid": has_rigid,
                }
            group_is_executing = any(
                isinstance(it, dict) and str(it.get("state") or "") == "EXECUTING"
                for it in items_map.values()
            )
            group_ai_err_added = False
            for tid, it in items_map.items():
                if not isinstance(it, dict):
                    continue
                total_tasks += 1
                st = str(it.get("state") or "")
                grp_item_states[str(tid)] = st
                if st == "APPROVED":
                    approved_tasks += 1
                elif st == "EXECUTING":
                    executing.append({
                        "group_id": gid,
                        "task_id": tid,
                        "title": str(it.get("title") or tid),
                        "discipline": str(it.get("discipline") or ""),
                    })
                elif st == "PENDING_GOD" and not deliv and not pr:
                    art = it.get("artifact") or {}
                    checks = art.get("checks") or []
                    ai_rev = next((c for c in checks if isinstance(c, dict) and c.get("check_id") == "AI.REVIEW.v1"), None)
                    files_out = []
                    for f in (art.get("files") or []):
                        if isinstance(f, dict) and f.get("path"):
                            files_out.append({"path": f["path"], "kind": f.get("kind")})
                    pending_reviews.append({
                        "group_id": gid,
                        "task_id": tid,
                        "title": str(it.get("title") or tid),
                        "discipline": str(it.get("discipline") or ""),
                        "rigidity": str(it.get("rigidity") or ""),
                        "state_revision": it.get("state_revision"),
                        "group_state_revision": g.get("state_revision"),
                        "authorization_id": (g.get("manifest") or {}).get("authorization_id"),
                        "spec_version": snap.get("spec_version"),
                        "version": art.get("version"),
                        "artifact_sha256": art.get("sha256"),
                        "files": files_out,
                        "acceptance_criteria": it.get("acceptance_criteria") or [],
                        "ai_review_summary": str((ai_rev or {}).get("detail") or (ai_rev or {}).get("message") or "")[:240],
                    })
                elif st == "WAITING_DISPOSITION" and not deliv and not pr:
                    blk = it.get("blocking") if isinstance(it.get("blocking"), dict) else {}
                    waiting_dispositions.append({
                        "group_id": gid,
                        "task_id": tid,
                        "title": str(it.get("title") or tid),
                        "discipline": str(it.get("discipline") or ""),
                        "block_id": blk.get("block_id"),
                        "kind": blk.get("kind"),
                        "reason": str(blk.get("reason") or "")[:240],
                        "group_state_revision": g.get("state_revision"),
                        "disposition_kind": "waiting_disposition",
                        "diagnostic_summary": _diagnostic_summary_for(it, g),
                    })
                elif (
                    st in {"SCREEN_REJECTED", "QUEUED", "REJECTED_BY_GOD"}
                    and not deliv
                    and not pr
                    and _is_item_retry_exhausted(it, live_max_retries)
                ):
                    blk = it.get("blocking") if isinstance(it.get("blocking"), dict) else {}
                    retry_count = int(it.get("autorun_retry_count") or 0)
                    waiting_dispositions.append({
                        "group_id": gid,
                        "task_id": tid,
                        "title": str(it.get("title") or tid),
                        "discipline": str(it.get("discipline") or ""),
                        "block_id": blk.get("block_id"),
                        "kind": blk.get("kind") or "retry_exhausted",
                        "reason": str(
                            blk.get("reason")
                            or f"自动重试已达上限（{retry_count} 次），待人工重置或开启新一轮重做。"
                        )[:240],
                        "group_state_revision": g.get("state_revision"),
                        "disposition_kind": "retry_exhausted",
                        "diagnostic_summary": _diagnostic_summary_for(it, g),
                    })
                ae = it.get("last_ai_error")
                if isinstance(ae, dict) and not it.get("artifact") and not deliv and not group_is_executing and not group_ai_err_added:
                    group_ai_err_added = True
                    ai_errors.append({
                        "group_id": gid,
                        "task_id": tid,
                        "title": str(it.get("title") or tid),
                        "discipline": str(it.get("discipline") or ""),
                        "model": str(ae.get("model") or (ae.get("details") or {}).get("model") or ""),
                        "message": str(ae.get("message") or ae.get("error_code") or "模型调用失败")[:180],
                    })

        rejected_packages: List[Dict[str, Any]] = []

        def _compact_requirement_defects(pkg: Dict[str, Any], fail: Dict[str, Any], ev: Dict[str, Any]) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []

            def _add(entry: Any) -> None:
                if len(out) >= 5 or not isinstance(entry, dict):
                    return
                finding = entry.get("finding") if isinstance(entry.get("finding"), dict) else entry
                if not isinstance(finding, dict):
                    return
                item = {
                    "ac_id": finding.get("ac_id"),
                    "defect_type": finding.get("defect_type"),
                    "evidence": finding.get("evidence"),
                    "failing_symbol_or_path": finding.get("failing_symbol_or_path"),
                    "fix_hint": finding.get("fix_hint"),
                    "requirement_quote": finding.get("requirement_quote"),
                }
                if not any(item.get(k) for k in item):
                    return
                if item not in out:
                    out.append(item)

            for src in (pkg.get("requirement_defects"), ev.get("requirement_defects")):
                if isinstance(src, list):
                    for entry in src:
                        _add(entry)
            for src in (ev.get("findings"), pkg.get("findings")):
                if isinstance(src, list):
                    for entry in src:
                        if not isinstance(entry, dict):
                            continue
                        finding = entry.get("finding") if isinstance(entry.get("finding"), dict) else entry
                        if isinstance(finding, dict) and str(finding.get("defect_type") or "").upper() == "REQUIREMENT_DEFECT":
                            _add(entry)
            for src in (pkg.get("failure"), fail):
                if not isinstance(src, dict):
                    continue
                finding = src.get("finding") if isinstance(src.get("finding"), dict) else src
                if isinstance(finding, dict) and str(finding.get("defect_type") or "").upper() == "REQUIREMENT_DEFECT":
                    _add(src)
            return out[:5]

        waiting_group_ids = {
            str(w.get("group_id") or "")
            for w in waiting_dispositions
            if isinstance(w, dict) and w.get("group_id")
        }
        for p in (integ.get("packages") or []):
            if not isinstance(p, dict):
                continue
            pst = str(p.get("status") or "")
            if pst in ("REJECTED", "SUSPENDED_REQ_DEFECT"):
                gid = str(p.get("group_id") or "")
                if gid and gid in waiting_group_ids:
                    # 该组已进入 waiting_dispositions 人工裁决卡，不再重复弹出陈旧 rejected_pkg。
                    continue
                g_obj = groups_map.get(gid) or {}
                first_title = next((str(it.get("title") or "") for it in (g_obj.get("items") or {}).values() if isinstance(it, dict) and it.get("title")), gid)
                fail = p.get("failure") if isinstance(p.get("failure"), dict) else {}
                ev = fail.get("evidence") if isinstance(fail.get("evidence"), dict) else {}
                rejected_packages.append({
                    "group_id": gid,
                    "title": first_title,
                    "status": pst,
                    "code": str(fail.get("code") or pst),
                    "raw_detail": str(fail.get("detail") or "")[:1200],
                    "finding_count": len(ev.get("findings") or []) if isinstance(ev.get("findings"), list) else 0,
                    "requirement_defects": _compact_requirement_defects(p, fail, ev),
                    "cross_scope_upstream_findings": list(
                        ev.get("cross_scope_upstream_findings")
                        or p.get("cross_scope_upstream_findings")
                        or []
                    ),
                })

        # 检测是否存在实时总工程试玩入口
        live_preview_url: Optional[str] = None
        try:
            tm = getattr(rt.service, "total_merger", None)
            ti_root = Path(tm.total_root).resolve() if (tm is not None and getattr(tm, "total_root", None)) else (Path(getattr(rt.service, "state_root", Path(".execution_plane"))) / "total_integration").resolve()
            proj_dir = (ti_root / project_id).resolve()
            spec_ver = str(snap.get("spec_version") or "")
            if proj_dir.is_relative_to(ti_root) and proj_dir.is_dir():
                cands = [proj_dir / spec_ver / "repo"] if spec_ver else []
                for ch in sorted(proj_dir.iterdir(), reverse=True):
                    if ch.is_dir() and (ch / "repo").is_dir() and (ch / "repo") not in cands:
                        cands.append(ch / "repo")
                repo_root = next((c for c in cands if c.is_dir()), None)
                if repo_root is not None:
                    found = next((e for e in ("game/index.html", "index.html") if (repo_root / e).is_file()), None)
                    if found:
                        live_preview_url = f"/execution/api/projects/{quote(project_id, safe='')}/live-preview/{found}"
        except Exception:
            live_preview_url = None

        plan_by_gid = {
            str(e.get("group_id")): e
            for e in plan_groups
            if isinstance(e, dict) and e.get("group_id")
        }
        runnable_candidates: List[Dict[str, Any]] = []
        seen_runnable: set[str] = set()
        for gid, g in groups_map.items():
            if not isinstance(g, dict):
                continue
            items_map = g.get("items") or {}
            first_title = next((str(it.get("title") or "") for it in items_map.values() if isinstance(it, dict) and it.get("title")), gid)
            if _is_dispatched_group_runnable(
                g, approve_pending=False, max_item_retries=live_max_retries
            ) and gid not in seen_runnable:
                seen_runnable.add(gid)
                has_rigid = any(
                    isinstance(it, dict) and (it.get("rigidity") == "RIGID" or it.get("sampled"))
                    for it in items_map.values()
                )
                runnable_candidates.append({
                    "group_id": gid,
                    "title": first_title,
                    "discipline": _infer_group_discipline(g, plan_by_gid.get(gid)),
                    "has_rigid": has_rigid,
                })
        for entry in plan_groups:
            if not isinstance(entry, dict) or not entry.get("can_dispatch"):
                continue
            gid = str(entry.get("group_id") or "")
            if not gid or gid in groups_map or gid in seen_runnable:
                continue
            seen_runnable.add(gid)
            title = str(entry.get("title") or entry.get("checkpoint") or gid)
            policies = entry.get("item_policies") if isinstance(entry.get("item_policies"), dict) else {}
            has_rigid = any(
                isinstance(pol, dict) and str(pol.get("rigidity") or "").upper() == "RIGID"
                for pol in policies.values()
            )
            runnable_candidates.append({
                "group_id": gid,
                "title": title,
                "discipline": _infer_group_discipline(None, entry),
                "has_rigid": has_rigid,
            })
        runnable_groups = _select_discipline_diverse_groups(runnable_candidates, 8)
        active_autoruns = rt.active_autoruns_for(project_id) if hasattr(rt, "active_autoruns_for") else []
        if not executing and active_autoruns:
            for ar in active_autoruns:
                gid_ar = str(ar.get("group_id") or "")
                executing.append({
                    "group_id": gid_ar,
                    "task_id": str(ar.get("action") or gid_ar or "autorun"),
                    "title": str(ar.get("label") or ar.get("stage_label") or (f"正在执行 {gid_ar}" if gid_ar else "正在执行任务组")),
                    "discipline": _infer_group_discipline(groups_map.get(gid_ar), plan_by_gid.get(gid_ar)) if gid_ar else "",
                    "status": "RUNNING",
                })

        integration_summary: Optional[Dict[str, Any]] = None
        try:
            if isinstance(integ, dict) and integ:
                qa_raw = integ.get("qa_final") if isinstance(integ.get("qa_final"), dict) else None
                qa_compact: Optional[Dict[str, Any]] = None
                if qa_raw is not None:
                    qa_status = qa_raw.get("status")
                    if not qa_status:
                        if qa_raw.get("passed") is True:
                            qa_status = "PASSED"
                        elif qa_raw.get("verdict"):
                            qa_status = str(qa_raw.get("verdict"))
                    # Keep the compact projection faithful to the full snapshot:
                    # L2's WorkflowDag reads qa_final.passed / release_eligible /
                    # verification_mode to render the final-validation node.
                    qa_compact = {}
                    for qa_key in (
                        "verdict", "status", "passed", "release_eligible",
                        "verification_mode", "verdict_reason", "stale",
                    ):
                        if qa_key == "status":
                            qa_compact["status"] = qa_status
                        elif qa_key in qa_raw and qa_raw.get(qa_key) is not None:
                            qa_compact[qa_key] = qa_raw.get(qa_key)

                    def _compact_reason_list(val: Any) -> List[str]:
                        out: List[str] = []
                        if isinstance(val, str):
                            if val.strip():
                                out.append(val.strip())
                            return out
                        if isinstance(val, (list, tuple)):
                            for entry in val:
                                if isinstance(entry, dict):
                                    txt = (
                                        entry.get("reason") or entry.get("detail")
                                        or entry.get("message") or entry.get("code")
                                        or json.dumps(entry, ensure_ascii=False)
                                    )
                                else:
                                    txt = entry
                                if txt is None:
                                    continue
                                txt = str(txt).strip()
                                if txt:
                                    out.append(txt)
                        return out[:20]

                    def _compact_error_text(val: Any) -> Optional[str]:
                        if val is None:
                            return None
                        if isinstance(val, str):
                            return val.strip() or None
                        if isinstance(val, dict):
                            parts: List[str] = []
                            for key in ("reason", "code", "message", "detail", "error"):
                                piece = val.get(key)
                                if isinstance(piece, str) and piece.strip() and piece.strip() not in parts:
                                    parts.append(piece.strip())
                            if parts:
                                return " — ".join(parts)[:1000]
                            try:
                                return json.dumps(val, ensure_ascii=False)[:1000]
                            except Exception:
                                return str(val)[:1000]
                        return str(val)[:1000]

                    qa_compact["blocking_reasons"] = _compact_reason_list(qa_raw.get("blocking_reasons"))
                    qa_compact["release_blockers"] = _compact_reason_list(qa_raw.get("release_blockers"))
                    qa_compact["l2_error"] = _compact_error_text(qa_raw.get("l2_error"))
                    qa_compact["release_gate_error"] = _compact_error_text(qa_raw.get("release_gate_error"))
                    qa_compact["reviewer_model"] = qa_raw.get("reviewer_model")
                    qa_compact["l2_decision"] = qa_raw.get("l2_decision")
                    l2_summary_val = qa_raw.get("l2_summary")
                    qa_compact["l2_summary"] = str(l2_summary_val)[:600] if l2_summary_val is not None else ""
                    l2_notes_raw = qa_raw.get("l2_notes")
                    qa_compact["l2_notes"] = (
                        [str(x)[:300] for x in l2_notes_raw[:10] if str(x or "").strip()]
                        if isinstance(l2_notes_raw, list)
                        else []
                    )
                    l2_findings_raw = qa_raw.get("l2_findings")
                    qa_compact["l2_findings"] = (
                        [dict(f) for f in l2_findings_raw[:25] if isinstance(f, dict)]
                        if isinstance(l2_findings_raw, list)
                        else []
                    )
                    suggested_raw = qa_raw.get("suggested_reject_groups")
                    qa_compact["suggested_reject_groups"] = (
                        [str(g).strip() for g in suggested_raw if str(g or "").strip()]
                        if isinstance(suggested_raw, list)
                        else []
                    )
                fd_raw = integ.get("final_delivery") if isinstance(integ.get("final_delivery"), dict) else None
                fd_compact: Optional[Dict[str, Any]] = None
                if fd_raw is not None:
                    fd_compact = {
                        "release_tag": fd_raw.get("release_tag"),
                        "delivered_at": fd_raw.get("delivered_at") or fd_raw.get("accepted_at"),
                    }
                head_commit = str(integ.get("head_commit") or "")
                head_short = integ.get("head_commit_short") or (head_commit[:12] if head_commit else None)
                release_tag = integ.get("release_tag") or (fd_compact.get("release_tag") if fd_compact else None)
                integration_summary = {
                    "state": integ.get("state"),
                    "head_commit_short": head_short,
                    "release_tag": release_tag,
                    "qa_final": qa_compact,
                    "final_delivery": fd_compact,
                    "counts": integ.get("counts"),
                }
        except Exception as exc:
            logger.warning("Failed to build compact integration summary [project=%s]: %s", project_id, exc)
            integration_summary = None

        live_state_clock = None
        clock_getter = getattr(rt, "state_clock", None)
        if callable(clock_getter):
            try:
                live_state_clock = int(clock_getter())
            except Exception:
                live_state_clock = None
        if live_state_clock is None:
            try:
                # Legacy/test runtime doubles without ``state_clock()``: derive
                # a deterministic, snapshot-derived int so full/light payloads
                # built from the same snapshot state stay byte-identical.
                live_state_clock = int(snap.get("last_event_seq") or 0)
            except Exception:
                live_state_clock = 0
        live_autorun_rev = None
        rev_getter = getattr(rt, "active_autorun_rev", None)
        if callable(rev_getter):
            try:
                live_autorun_rev = int(rev_getter())
            except Exception:
                live_autorun_rev = None
        if live_autorun_rev is None:
            live_autorun_rev = 0

        self._send_json(200, {
            "project_id": project_id,
            "project_name": snap.get("project_name") or project_id,
            "spec_version": snap.get("spec_version"),
            "paused": bool(snap.get("paused")),
            "pause_reason": (
                str(snap.get("pause_reason"))
                if snap.get("pause_reason") not in (None, "")
                else None
            ),
            "paused_by_cancel_inflight": bool(snap.get("paused_by_cancel_inflight")),
            "authorization_revoked": bool(snap.get("authorization_revoked")),
            "autorun_max_item_retries": live_max_retries,
            "busy": bool(active_autoruns or executing),
            "active_autoruns": active_autoruns,
            "total_groups": total_groups,
            "merged_groups": merged_groups,
            "total_tasks": total_tasks,
            "approved_tasks": approved_tasks,
            "executing": executing,
            "pending_reviews": pending_reviews,
            "waiting_dispositions": waiting_dispositions,
            "pending_group_reviews": pending_group_reviews,
            "rejected_packages": rejected_packages,
            "ai_errors": ai_errors,
            "next_runnable": next_runnable,
            "runnable_groups": runnable_groups,
            "live_preview_available": bool(live_preview_url),
            "live_preview_url": live_preview_url,
            "last_event_seq": snap.get("last_event_seq"),
            "state_clock": live_state_clock,
            "active_autorun_rev": live_autorun_rev,
            "integration": integration_summary,
            "item_states": item_states,
            "capacity": capacity_compact,
        })

    def _live_preview(self, project_id: str, relative: str) -> None:
        import mimetypes
        import shutil
        from urllib.parse import quote

        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]
        tm = getattr(rt.service, "total_merger", None)
        if tm is not None and getattr(tm, "total_root", None):
            ti_root = Path(tm.total_root).resolve()
        else:
            ti_root = (Path(getattr(rt.service, "state_root", Path(".execution_plane"))) / "total_integration").resolve()
        proj_dir = (ti_root / project_id).resolve()
        if not proj_dir.is_relative_to(ti_root) or not proj_dir.is_dir():
            self._send_json(200, {"available": False, "entry_url": None}) if not relative else self._send_error_json(404, "ERR_LIVE_PREVIEW", "暂无可试玩总工程")
            return
        spec_ver = ""
        try:
            sess = rt._sessions.get(project_id)
            if sess is not None:
                spec_ver = str(getattr(sess, "spec_version", "") or "")
        except Exception:
            spec_ver = ""
        candidates = []
        if spec_ver:
            candidates.append(proj_dir / spec_ver / "repo")
        for child in sorted(proj_dir.iterdir(), reverse=True):
            if child.is_dir():
                repo = child / "repo"
                if repo.is_dir() and repo not in candidates:
                    candidates.append(repo)
        repo_root = next((c.resolve() for c in candidates if c.is_dir()), None)
        if repo_root is None:
            self._send_json(200, {"available": False, "entry_url": None}) if not relative else self._send_error_json(404, "ERR_LIVE_PREVIEW", "暂无可试玩总工程")
            return
        if not relative:
            entry_candidates = ("game/index.html", "index.html")
            found = next((e for e in entry_candidates if (repo_root / e).is_file()), None)
            self._send_json(200, {
                "available": bool(found),
                "entry_url": f"/api/projects/{quote(project_id, safe='')}/live-preview/{found}" if found else None,
            })
            return
        rel_clean = relative.lstrip("/").replace("\\", "/")
        target = (repo_root / rel_clean).resolve()
        if not target.is_relative_to(repo_root) or not target.is_file():
            self._send_error_json(404, "ERR_LIVE_PREVIEW_FILE", "试玩文件不存在")
            return
        suffix = target.suffix.lower()
        mime_overrides = {
            ".mjs": "application/javascript; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".html": "text/html; charset=utf-8",
            ".htm": "text/html; charset=utf-8",
            ".svg": "image/svg+xml; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".wasm": "application/wasm",
        }
        mime = mime_overrides.get(suffix) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        with target.open("rb") as stream:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(target.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile)

    def _playwindow(self, path: str, *, project_id: Optional[str] = None) -> None:
        from .playwindow import discover_packages, resolve_file
        import shutil

        if path == "/api/playwindow/packages":
            packages = discover_packages(project_id=project_id)
            self._send_json(200, {"packages": [p.metadata() for p in packages.values()]})
            return
        packages = discover_packages()
        package_id, _, relative = path[len("/playwindow/"):].partition("/")
        try:
            package = packages[package_id]
            file, mime = resolve_file(package, relative)
            stream = file.open("rb")
        except (KeyError, ValueError, OSError, RuntimeError):
            self._send_error_json(404, "ERR_PLAYWINDOW_FILE", "试玩文件不存在")
            return
        with stream:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(file.stat().st_size))
            self.send_header("Cache-Control", "no-store")
            if package.kind == "godot-web":
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")
                self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
            elif self.headers.get("Origin") == "null":
                # Sandbox without allow-same-origin uses an opaque origin for ES modules.
                self.send_header("Access-Control-Allow-Origin", "null")
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path)
        qs = parse_qs(parsed.query)
        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]

        try:
            play_path, _ = self._strip_prefix(raw_path)
            if play_path == "/api/playwindow/packages" or play_path.startswith("/playwindow/"):
                project_id = (qs.get("project_id") or [None])[0]
                self._playwindow(play_path, project_id=project_id)
                return
            m_ls = re.fullmatch(r"/api/projects/([^/]+)/live-status", play_path)
            if m_ls:
                self._live_status(m_ls.group(1))
                return
            m_el_list = re.fullmatch(r"/api/projects/([^/]+)/evidence-logs", play_path)
            if m_el_list:
                self._list_evidence_logs(m_el_list.group(1))
                return
            m_el = re.fullmatch(r"/api/projects/([^/]+)/evidence-logs/(.+)", play_path)
            if m_el:
                raw_query = qs.get("raw") or ["0"]
                self._read_evidence_log(
                    m_el.group(1), m_el.group(2),
                    raw=str(raw_query[0]).strip().lower() in ("1", "true", "yes"),
                )
                return
            m_ve = re.fullmatch(r"/api/projects/([^/]+)/visual-evidence/(.+)", play_path)
            if m_ve:
                self._serve_visual_evidence(m_ve.group(1), m_ve.group(2))
                return
            m_qfh = re.fullmatch(r"/api/projects/([^/]+)/qa-final-history", play_path)
            if m_qfh:
                self._qa_final_history(m_qfh.group(1), qs)
                return
            m_lp = re.fullmatch(r"/api/projects/([^/]+)/live-preview(?:/(.*))?", play_path)
            if m_lp:
                self._live_preview(m_lp.group(1), m_lp.group(2) or "")
                return
            raw_path = self._validated_path(raw_path)
            m = re.fullmatch(r"/api/projects/([^/]+)/execution/jobs/([a-f0-9]{32})", self._strip_prefix(raw_path)[0])
            if m:
                job = self.server.autorun_jobs.get(*m.groups())
                if job is None:
                    self._send_error_json(404, "ERR_JOB_NOT_FOUND", "任务不存在或已过期。")
                else:
                    job_payload = {k: v for k, v in job.items() if k != "started_monotonic"}
                    self._send_json(200, job_payload)
                return
            if raw_path == "/api/health":
                remote = rt.service.remote
                force_mock = bool(rt.service.force_mock)
                health = rt.health_snapshot()
                effective_mode = health["mode"]
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "layer": "execution_plane",
                        "projects": health["projects"],
                        "force_mock": force_mock,
                        "mode": effective_mode,
                        "effective_mode": effective_mode,
                        "shared_blob_mode": bool(getattr(remote, "shared_blob_mode", False)),
                        "blob_root": str(remote.blob_store.root) if getattr(remote, "blob_store", None) else None,
                    },
                )
                return
            if raw_path in ("/", "/execution", "/screen"):
                self.send_response(302)
                self.send_header("Location", "/screen/" if raw_path == "/screen" else "/execution/")
                self.end_headers()
                return

            path, is_screen = self._strip_prefix(raw_path)

            m = re.fullmatch(r"/api/projects/([^/]+)/items/([^/]+)/model-options", path)
            if m:
                item_id = m.group(2)
                if not SAFE_IDENTIFIER_RE.fullmatch(item_id) or ".." in item_id:
                    raise OrchestratorError("ERR_INVALID_PATH", "非法 item_id。")
                if hasattr(rt, "get_item_model_options"):
                    data = rt.get_item_model_options(m.group(1), item_id)
                else:
                    data = _fallback_item_model_options(rt, m.group(1), item_id)
                guard = getattr(rt, "guard", None) or getattr(
                    getattr(rt, "service", None), "guard", None,
                )
                redact = getattr(guard, "redact_text", None) if guard is not None else None
                self._send_json(200, scrub_diagnostic_value(data, redact_text=redact))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/items/([^/]+)/diagnostic", path)
            if m:
                item_id = m.group(2)
                if not SAFE_IDENTIFIER_RE.fullmatch(item_id) or ".." in item_id:
                    raise OrchestratorError("ERR_INVALID_PATH", "非法 item_id。")
                if hasattr(rt, "build_item_diagnostic"):
                    data = rt.build_item_diagnostic(m.group(1), item_id)
                else:
                    data = _fallback_item_diagnostic(rt, m.group(1), item_id)
                guard = getattr(rt, "guard", None) or getattr(
                    getattr(rt, "service", None), "guard", None,
                )
                redact = getattr(guard, "redact_text", None) if guard is not None else None
                self._send_json(200, scrub_diagnostic_value(data, redact_text=redact))
                return

            if path == "/screen/api/projects" or path == "/api/screen/projects":
                self._send_json(200, {"projects": rt.list_projects(), "project_items": rt.list_project_items()})
                return
            m = re.fullmatch(r"(?:/screen)?/api/screen/projects/([^/]+)", path) or re.fullmatch(
                r"/screen/api/projects/([^/]+)", path
            )
            if m:
                self._send_json(200, rt.get_screen(m.group(1)))
                return

            if path == "/api/projects":
                self._send_json(200, {"projects": rt.list_project_items()})
                return

            if path == "/api/error-catalog":
                from se_contracts.error_catalog import list_error_catalog

                self._send_json(200, list_error_catalog())
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution", path)
            if m:
                pid = m.group(1)
                if hasattr(rt, "get_snapshot_json"):
                    self._send_json_bytes(200, rt.get_snapshot_json(pid))
                else:
                    self._send_json(200, rt.get_snapshot(pid))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings", path)
            if m:
                self._send_json(200, rt.ai_settings(m.group(1)))
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/artifact-file", path)
            if m:
                gid = (qs.get("group_id") or [""])[0]
                tid = (qs.get("task_id") or [""])[0]
                rel_file = (qs.get("path") or [""])[0]
                ver_raw = (qs.get("version") or [""])[0]
                ver = int(ver_raw) if ver_raw.isdigit() else None
                if not gid or not tid or not rel_file:
                    self._send_error_json(400, "ERR_SCHEMA_INVALID", "缺少 group_id / task_id / path 参数。")
                    return
                raw, mime = rt.get_artifact_file(
                    m.group(1),
                    group_id=gid,
                    task_id=tid,
                    rel_path=rel_file,
                    version=ver,
                )
                total = len(raw)
                range_status, byte_range = _parse_byte_range(self.headers.get("Range", ""), total)
                try:
                    if range_status == "unsatisfiable":
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", "0")
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        return
                    if range_status == "ok" and byte_range is not None:
                        start, end = byte_range
                        payload = raw[start : end + 1]
                        self.send_response(HTTPStatus.PARTIAL_CONTENT)
                        self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    else:
                        payload = raw
                        self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Accept-Ranges", "bytes")
                    if mime.startswith("image/svg+xml"):
                        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; img-src data:")
                    elif mime.startswith("text/html"):
                        self.send_header("Content-Security-Policy", "sandbox allow-scripts")
                    self.end_headers()
                    self.wfile.write(payload)
                except _DISCONNECT_ERRORS as exc:
                    logger.debug("execution client disconnected while sending artifact: %s", exc)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/checks", path)
            if m:
                self._send_json(200, rt.get_check_index(m.group(1)))
                return

            def _parse_query_int(raw_val: Any, name: str, default: int = 0, minimum: int = 0) -> int:
                s = str(raw_val if raw_val is not None else "").strip()
                if not s:
                    return default
                try:
                    val = int(s)
                except ValueError as exc:
                    raise OrchestratorError(
                        "ERR_SCHEMA_INVALID",
                        f"查询参数 {name} 必须为整数。",
                        {"param": name, "value": s},
                    ) from exc
                if val < minimum:
                    raise OrchestratorError(
                        "ERR_SCHEMA_INVALID",
                        f"查询参数 {name} 不能小于 {minimum}。",
                        {"param": name, "value": val},
                    )
                return val

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/events/stream", path)
            if m:
                pid = m.group(1)
                since = _parse_query_int(
                    self.headers.get("Last-Event-ID") or (qs.get("since_seq") or ["0"])[0],
                    "since_seq",
                    default=0,
                    minimum=0,
                )
                rt._require_project(pid)
                self.close_connection = True
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                cursor = since
                try:
                    for _ in range(120):
                        evs = rt.list_events(pid, since_seq=cursor)
                        if evs:
                            for ev in evs:
                                seq = int(ev.get("seq", cursor))
                                cursor = max(cursor, seq)
                                chunk = f"id: {seq}\nevent: execution\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                                self.wfile.write(chunk.encode("utf-8"))
                            self.wfile.flush()
                        else:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        time.sleep(1.5)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/events", path)
            if m:
                since = _parse_query_int((qs.get("since_seq") or ["0"])[0], "since_seq", default=0, minimum=0)
                self._send_json(200, {"events": rt.list_events(m.group(1), since_seq=since)})
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/protocol/poll", path)
            if m:
                if not is_local_operator(self):
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机编排器轮询执行层协议消息。")
                    return
                after_seq = _parse_query_int((qs.get("after_seq") or ["0"])[0], "after_seq", default=0, minimum=0)
                limit = _parse_query_int((qs.get("limit") or ["100"])[0], "limit", default=100, minimum=1)
                self._send_json(200, rt.poll_protocol(m.group(1), after_seq=after_seq, limit=limit))
                return

            if self._serve_static(path, is_screen):
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到执行层接口: {raw_path}")
        except OrchestratorError as exc:
            status = (
                404 if exc.code == "ERR_PROJECT_NOT_FOUND"
                else 409 if exc.code == "ERR_EXEC_CONFLICT"
                else 413 if exc.code in ("ERR_REQUEST_TOO_LARGE", "ERR_PAYLOAD_TOO_LARGE")
                else 403 if exc.code in ("ERR_PATH_NOT_ALLOWED", "ERR_FORBIDDEN")
                else 400
            )
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path)
        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]

        if raw_path == "/screen" or raw_path.startswith("/screen/"):
            # Drain request body before replying 405 to prevent TCP RST (WinError 10053) on Windows
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                if length > 0:
                    self.rfile.read(min(length, 1024 * 1024))
            except Exception:
                pass
            self._send_error_json(405, "ERR_READ_ONLY", "执行大屏为只读入口。")
            return

        path, _ = self._strip_prefix(raw_path)
        try:
            raw_path = self._validated_path(raw_path)
            path, _ = self._strip_prefix(raw_path)
            body = self._read_json_body()
            if path == "/api/ai-settings/default":
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求修改默认执行层 AI 配置。")
                    return
                roster = body.get("roster")
                if not isinstance(roster, dict):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 roster 参数。")
                self._send_json(
                    200,
                    rt.set_default_roster(
                        roster,
                        actor=str(body.get("actor") or "system_pool_sync"),
                        reason=str(body.get("reason") or "http_default_roster"),
                    ),
                )
                return

            if path == "/api/projects/load":
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求加载交接包。")
                    return
                hdir = body.get("handoff_dir")
                if not hdir or not isinstance(hdir, str):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
                target = rt.resolve_allowed_handoff_dir(
                    hdir,
                    error_message="handoff_dir 超出允许的根目录范围。",
                )
                if not target.is_dir() or not (target / "manifest.json").is_file():
                    raise OrchestratorError("ERR_HANDOFF_NOT_FOUND", "handoff_dir 不存在或缺少 manifest.json。")
                req_engine = str(body.get("engine_plugin_id") or "").strip().lower() or None
                sel_source = str(body.get("engine_selection_source") or "").strip() or None
                sess = rt.load_handoff(
                    target,
                    engine_plugin_id=req_engine,
                    selection_source=sel_source,
                )
                self._send_json(
                    200,
                    {
                        "project_id": sess.project_id,
                        "spec_version": sess.spec_version,
                        "engine_plugin_id": sess.tech_profile.engine_plugin_id if sess.tech_profile else None,
                        "engine_selection_source": sess.tech_profile.engine_selection_source if sess.tech_profile else None,
                    },
                )
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/reload-binding", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求重载项目绑定。")
                    return
                hdir = body.get("handoff_dir")
                if not hdir or not isinstance(hdir, str):
                    raise OrchestratorError("ERR_SCHEMA_INVALID", "缺少 handoff_dir 参数。")
                target = rt.resolve_allowed_handoff_dir(
                    hdir,
                    error_message="handoff_dir 超出允许的根目录范围。",
                )
                req_engine = str(body.get("engine_plugin_id") or "").strip().lower()
                res = rt.reload_project_binding(
                    m.group(1),
                    handoff_dir=str(target),
                    engine_plugin_id=req_engine,
                    plan_sha256=str(body.get("plan_sha256") or ""),
                )
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/autorun", path)
            if m:
                try:
                    _paused_snap = rt.get_snapshot(m.group(1))
                except Exception:
                    _paused_snap = None
                if isinstance(_paused_snap, dict) and _paused_snap.get("paused") is True:
                    self._send_error_json(
                        409,
                        "ERR_EXEC_PAUSED",
                        "当前项目处于暂停态，请先点击「▶ 恢复执行」后再继续。",
                        {"reason": "paused"},
                    )
                    return
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                raw_gid = body.get("group_id")
                gid_str = str(raw_gid).strip() if raw_gid else ""
                autorun_guidance = _normalize_autorun_guidance(body.get("guidance"))
                autorun_override_model = _normalize_autorun_override_model(
                    body.get("override_model")
                )
                status, res = self.server.autorun_jobs.submit(
                    rt.autorun_group,
                    m.group(1),
                    group_id=gid_str or None,
                    approve_pending=body.get("approve_pending"),
                    allow_live=allow_live,
                    max_workers=body.get("max_workers"),
                    reset_retries=bool(body.get("reset_retries", False)),
                    force_rework_pending=bool(body.get("force_rework_pending", False)),
                    guidance=autorun_guidance,
                    override_model=autorun_override_model,
                    _job_kind="group" if gid_str else "project",
                    _job_group_id=gid_str or None,
                    _inject_job_id=True,
                )
                if status == 202:
                    rt.invalidate_snapshot_cache(m.group(1))
                self._send_json(status, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/autorun_wave", path)
            if m:
                try:
                    _paused_snap = rt.get_snapshot(m.group(1))
                except Exception:
                    _paused_snap = None
                if isinstance(_paused_snap, dict) and _paused_snap.get("paused") is True:
                    self._send_error_json(
                        409,
                        "ERR_EXEC_PAUSED",
                        "当前项目处于暂停态，请先点击「▶ 恢复执行」后再继续。",
                        {"reason": "paused"},
                    )
                    return
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                status, res = self.server.autorun_jobs.submit(
                    rt.autorun_wave,
                    m.group(1),
                    group_ids=body.get("group_ids"),
                    max_parallel_groups=body.get("max_parallel_groups", 4),
                    approve_pending=body.get("approve_pending"),
                    allow_live=allow_live,
                    max_workers_per_group=body.get("max_workers_per_group", 2),
                    reset_retries=bool(body.get("reset_retries", False)),
                    _job_kind="wave",
                    _inject_job_id=True,
                )
                if status == 202:
                    rt.invalidate_snapshot_cache(m.group(1))
                self._send_json(status, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/autorun_chain", path)
            if m:
                try:
                    _paused_snap = rt.get_snapshot(m.group(1))
                except Exception:
                    _paused_snap = None
                if isinstance(_paused_snap, dict) and _paused_snap.get("paused") is True:
                    self._send_error_json(
                        409,
                        "ERR_EXEC_PAUSED",
                        "当前项目处于暂停态，请先点击「▶ 恢复执行」后再继续。",
                        {"reason": "paused"},
                    )
                    return
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                status, res = self.server.autorun_jobs.submit(
                    rt.autorun_chain,
                    m.group(1),
                    max_groups=body.get("max_groups"),
                    max_errors=body.get("max_errors"),
                    max_duration_sec=body.get("max_duration_sec"),
                    approve_pending=body.get("approve_pending"),
                    allow_live=allow_live,
                    max_workers=body.get("max_workers"),
                    command_id=body.get("command_id"),
                    _job_kind="chain",
                    _inject_job_id=True,
                )
                if status == 202:
                    rt.invalidate_snapshot_cache(m.group(1))
                self._send_json(status, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/protocol/(send|ack|reject)", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 协议桥请求。")
                    return
                if m.group(2) == "send":
                    if not isinstance(body.get("event"), dict) or not isinstance(body.get("attachment"), dict):
                        raise OrchestratorError("ERR_SCHEMA_INVALID", "协议消息缺少 event/attachment。")
                    res = rt.receive_protocol(m.group(1), body["event"], body["attachment"])
                elif m.group(2) == "reject":
                    res = rt.reject_protocol(m.group(1), body.get("event_id"), body.get("reason", ""))
                else:
                    res = rt.ack_protocol(m.group(1), body.get("event_id"))
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/ai-settings(/test)?", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求修改执行层 AI 配置。")
                    return
                res = rt.test_ai_connection(m.group(1), body) if m.group(2) else rt.ai_settings(m.group(1), body)
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/status-report", path)
            if m:
                if not is_local_operator(self) or self.headers.get_content_type() != "application/json":
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求触发状态报告。")
                    return
                # body 可选字段：available_hours（>0 数值，缺省用 service
                # 配置）、note（字符串）、force（布尔，绕 1h 节流不绕
                # 60s 同签名去重）。空 body = 旧行为。
                res = rt.emit_status_report(
                    m.group(1),
                    available_hours=body.get("available_hours"),
                    note=body.get("note"),
                    force=body.get("force", False),
                )
                self._send_json(200, res)
                return

            m = re.fullmatch(r"/api/projects/([^/]+)/execution/([a-z_]+)", path)
            if m:
                action_name = m.group(2)
                if (
                    action_name == "action"
                    and isinstance(body, dict)
                    and body.get("action") in {"retryround", "reset_autorun_retries", "abandongroup"}
                ):
                    action_name = str(body["action"])
                if (
                    isinstance(body, dict)
                    and not body.get("task_id")
                    and body.get("item_id")
                ):
                    body["task_id"] = body["item_id"]
                allow_live = is_local_operator(self) and self.headers.get_content_type() == "application/json"
                if action_name in {"dead_letters", "replay_dead_letter"} and not allow_live:
                    self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源 JSON 请求。")
                    return
                if action_name == "run_qa_final" and isinstance(body, dict) and bool(body.get("async")):
                    status, res = rt.submit_qa_final_job(
                        m.group(1),
                        body,
                        allow_live=allow_live,
                        jobs_reg=self.server.autorun_jobs,
                    )
                    self._send_json(status, res)
                    return
                if action_name == "dispatch":
                    with rt._dispatch_lock(m.group(1)):
                        res = rt.apply_command(m.group(1), action_name, body, allow_live=allow_live)
                else:
                    res = rt.apply_command(m.group(1), action_name, body, allow_live=allow_live)
                is_qa_failed = (
                    action_name == "run_qa_final"
                    and isinstance(res, dict)
                    and (
                        res.get("status") == "FAILED"
                        or (
                            isinstance(res.get("integration_action"), dict)
                            and res["integration_action"].get("status") == "FAILED"
                        )
                    )
                )
                self._send_json(422 if (isinstance(res, dict) and (res.get("degraded") or is_qa_failed)) else 200, res)
                return

            self._send_error_json(404, "ERR_NOT_FOUND", f"未找到执行层接口: {raw_path}")
        except OrchestratorError as exc:
            status = (
                404 if exc.code == "ERR_PROJECT_NOT_FOUND"
                else 409 if exc.code == "ERR_EXEC_CONFLICT"
                else 413 if exc.code in ("ERR_REQUEST_TOO_LARGE", "ERR_PAYLOAD_TOO_LARGE")
                else 403 if exc.code in ("ERR_PATH_NOT_ALLOWED", "ERR_FORBIDDEN")
                else 400
            )
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        raw_path = unquote(parsed.path)
        rt: StandaloneExecutionRuntime = self.server.runtime  # type: ignore[attr-defined]
        try:
            if raw_path == "/screen" or raw_path.startswith("/screen/"):
                self._send_error_json(405, "ERR_READ_ONLY", "执行大屏为只读入口。")
                return
            if not is_local_operator(self):
                self._send_error_json(403, "ERR_FORBIDDEN", "仅允许本机同源请求删除项目。")
                return
            path, _ = self._strip_prefix(raw_path)
            m = re.fullmatch(r"/api/projects/(.+)", path)
            if not m:
                self._send_error_json(404, "ERR_NOT_FOUND", f"未找到执行层接口: {raw_path}")
                return
            project_id = m.group(1)
            if "\\" in project_id or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", project_id) or ".." in project_id:
                self._send_error_json(400, "ERR_SCHEMA_INVALID", f"非法 project_id: {project_id!r}")
                return
            self._send_json(200, rt.delete_project(project_id))
        except OrchestratorError as exc:
            status = (
                404 if exc.code == "ERR_PROJECT_NOT_FOUND"
                else 409 if exc.code == "ERR_EXEC_CONFLICT"
                else 413 if exc.code in ("ERR_REQUEST_TOO_LARGE", "ERR_PAYLOAD_TOO_LARGE")
                else 403 if exc.code in ("ERR_PATH_NOT_ALLOWED", "ERR_FORBIDDEN")
                else 400
            )
            self._send_error_json(status, exc.code, exc.message, exc.details)
        except Exception as exc:
            self._send_error_json(500, "ERR_INTERNAL", str(exc))

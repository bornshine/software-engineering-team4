"""Pure helper functions, constants, and facade resolver for TotalMerger."""

from __future__ import annotations

import re
import sys
from typing import Any, Dict, Optional, Sequence, Set

from se_contracts.hashing import stable_json_sha256
from se_contracts.context import CONTRACT_ID_PATTERN
from se_contracts.integration import (
    ERR_TOTAL_STATE_CONFLICT,
    MACHINE_FAILURE_CODES,
    IntegrationError,
)
from se_contracts.schemas import SAFE_IDENTIFIER_RE, HandoffBundle, SessionState

from .total_adapter import contract_symbol_regex


def _tm():
    """Resolve the facade module dynamically so mock.patch('execution_plane.total_merger.X') takes effect."""
    mod = sys.modules.get("execution_plane.total_merger")
    if mod is None:
        import execution_plane.total_merger as mod
    return mod


_SHA_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$")
_BLOCKING_STATUSES = ("QUEUED", "VERIFYING", "REJECTED", "SUSPENDED_REQ_DEFECT", "DIRTY")


def _validate_id(value: str, field: str) -> str:
    if not isinstance(value, str) or not SAFE_IDENTIFIER_RE.fullmatch(value) or ".." in value:
        raise IntegrationError(
            ERR_TOTAL_STATE_CONFLICT, f"{field} 非法标识符：{value!r}", {"field": field, "value": value}
        )
    return value


def _validate_sha(value: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise IntegrationError(
            ERR_TOTAL_STATE_CONFLICT, f"package_sha256 非法：{value!r}", {"value": value}
        )
    return value


def _coerce_session(value: Any) -> Optional[SessionState]:
    if value is None or isinstance(value, SessionState):
        return value
    if isinstance(value, dict):
        return SessionState.model_validate(value)
    return None


def _coerce_bundle(value: Any) -> Optional[HandoffBundle]:
    if value is None or isinstance(value, HandoffBundle):
        return value
    if isinstance(value, dict):
        return HandoffBundle.model_validate(value)
    return None


def scenario_replay_outcomes(check_records):
    """QA-FINAL 场景回放判定：返回 (blocking_reasons, notes)。

    无 SYS 时 level1 给 NOT_APPLICABLE/NONE——不适用而非失败，只记 note；
    有 SYS 时 NOT_RUN/FAIL/非 REAL 仍是 blocking（mock 模式下调用方再
    降级为 release_blocker）。PASS/REAL 不产生任何条目。
    """
    blocking, notes = [], []
    for rec in check_records:
        if not str(rec.check_id).endswith("SCENARIO.REPLAY"):
            continue
        if rec.result == "NOT_APPLICABLE":
            notes.append(f"scenario_replay_not_applicable:{rec.check_id}")
        elif rec.run_mode != "REAL" or rec.result != "PASS":
            blocking.append(
                f"scenario_replay_not_real:{rec.check_id}:{rec.result}/{rec.run_mode}")
    return blocking, notes


# ---------------------------------------------------------------------------
# QA-FINAL verdict three-state (F19 / P0-4)
# ---------------------------------------------------------------------------
# PASS       -- QA-FINAL actually ran and passed.
# REJECT     -- QA-FINAL actually ran and judged the product not passing
#               (genuine L1/build/L2-QA failure): rework is warranted.
# NO_VERDICT -- QA-FINAL could not produce a verdict: prerequisites failed
#               before L2 QA executed (release_gate_error), or the QA model
#               call failed in transport (disconnect/timeout/429/5xx).
#               NO_VERDICT is retryable / resumable and must never be
#               recorded as ``l2_qa_not_passed`` or bounced to producers
#               as a product defect.  ``passed``/``blocking_reasons`` keep
#               their legacy meaning for backward compatibility.

QA_VERDICT_PASS = "PASS"
QA_VERDICT_REJECT = "REJECT"
QA_VERDICT_NO_VERDICT = "NO_VERDICT"

_TRANSPORT_REASONS = frozenset({
    "timeout", "connection_error", "transport_error", "qa_transport_error",
    "rate_limited", "rate_limit", "too_many_requests",
    # Item44 TrackC: 截断/格式/响应结构类机器失败同样没有产生有效语义判定，
    # 必须走既有 NO_VERDICT/机器失败重试与熔断路径，不得当成产品 REJECT。
    "length", "empty_content", "invalid_model_json", "invalid_findings",
    "response_error", "evidence_incomplete",
})
_TRANSPORT_MARKERS = (
    "timeout", "timed out", "connection", "disconnect", "transport",
    "rate limit", "rate_limit", "too many requests", "429",
    "断连", "超时", "限流", "连接失败", "连接重置",
)


def is_qa_transport_error(error: Any) -> bool:
    """True when a QA model failure is transport-class (P0-4).

    Accepts the ``l2_error`` dict recorded by QA-FINAL, an exception, or a
    plain message.  Structured signals win: ``details.reason`` in the
    transport/format set, ``details.error_type == 'qa_transport_error'`` or
    ``details.verdict == 'NO_VERDICT'``, or ``details.upstream_status``
    429/5xx (mirroring ``se_llm.http_client.is_retryable_http_error``).
    Truncated output (``length`` / ``empty_content``) and exhausted format
    repair (``invalid_model_json`` / ``invalid_findings``) are machine-class
    failures with no domain verdict: they retry through the existing bounded
    machine-failure/NO_VERDICT path and never count as a product rejection.
    Non-429/5xx HTTP errors (400/401) remain non-transport.
    """
    if error is None:
        return False
    if isinstance(error, (TimeoutError, ConnectionError)):
        return True
    details: Dict[str, Any] = {}
    message = ""
    if isinstance(error, dict):
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
        message = str(error.get("message") or "")
        code = str(error.get("error_code") or "")
    else:
        details = getattr(error, "details", None) or {}
        if not isinstance(details, dict):
            details = {}
        message = str(getattr(error, "message", "") or error)
        code = str(getattr(error, "code", "") or "")
    reason = str(details.get("reason") or "").strip().lower()
    if reason in _TRANSPORT_REASONS:
        return True
    status = details.get("upstream_status", details.get("status_code"))
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_int = None
    if status_int is not None:
        return status_int == 429 or 500 <= status_int < 600
    error_type = str(details.get("error_type") or "").strip().lower()
    verdict = str(details.get("verdict") or "").strip().upper()
    if error_type == "qa_transport_error" or verdict == "NO_VERDICT":
        return True
    if reason == "http_error":
        return False  # non-429/5xx HTTP errors are not transport retries
    haystack = f"{code} {message}".lower()
    if any(marker in haystack for marker in _TRANSPORT_MARKERS):
        return True
    return bool(re.search(r"\bhttp 5\d\d\b", haystack))


def _backfill_outcome_is_machine_failure(outcome: Any) -> bool:
    """audit_backfill 复验 outcome 是否机器类失败（NO_VERDICT/传输），可重试。

    只认结构化信号：failure.code 在 MACHINE_FAILURE_CODES 内、failure
    标记 machine_failure/retryable、或 evidence 明示 verdict=NO_VERDICT。
    语义 TECH_REJECTED 一律不重试——其 failure 文本含哈希/数值子串
    （如 502/429）曾被旧 transportish 文本匹配误判，连重试 5 次白烧
    真 API 且拆掉已激活组（2026-12-21 resume3b 现场）。
    """
    failure = getattr(outcome, "failure", None)
    if failure is None:
        return False
    if isinstance(failure, dict):
        code = str(failure.get("code") or "")
        evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
        if evidence.get("retryable") is False:
            return False
        return bool(
            code in MACHINE_FAILURE_CODES
            or failure.get("machine_failure")
            or failure.get("retryable")
            or str(evidence.get("verdict") or "").upper() == QA_VERDICT_NO_VERDICT
        )
    evidence = getattr(failure, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    if evidence.get("retryable") is False:
        return False
    return bool(
        str(getattr(failure, "code", "") or "") in MACHINE_FAILURE_CODES
        or getattr(failure, "machine_failure", False)
        or getattr(failure, "retryable", False)
        or str(evidence.get("verdict") or "").upper() == QA_VERDICT_NO_VERDICT
    )


def _backfill_exception_is_machine_failure(exc: BaseException) -> bool:
    """audit_backfill 复验抛出的异常是否机器类失败（NO_VERDICT/传输）。

    verify_package 对机器失败抛 IntegrationError（code 在
    MACHINE_FAILURE_CODES）；QA 模型传输失败经 OrchestratorError
    ERR_L2_QA_MODEL_FAILED + is_qa_transport_error 结构化判定；
    原生连接/超时异常按类型判定。禁止再对异常文本做数字子串匹配。
    """
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    code = str(getattr(exc, "code", "") or "")
    details = getattr(exc, "evidence", None) or getattr(exc, "details", None) or {}
    if details.get("retryable") is False:
        return False
    if code in MACHINE_FAILURE_CODES:
        return True
    if code == "ERR_L2_QA_MODEL_FAILED":
        return is_qa_transport_error(exc)
    return False


_EVIDENCE_DRIFT_ERRORS = {
    "verification_evidence.checks 与回执 verification_summary.checks 不一致",
    "evidence_sha256 与 verification_evidence 摘要不一致",
}


def _delegated_evidence_ref_drift_only(
    audit_errors: Any, delegated: Any, verification_evidence: Any,
) -> bool:
    """委托回执证据是否仅 evidence_ref 漂移（dirty 复验覆盖证据所致）。

    旧批次 dirty 复验曾把新 verification_evidence 覆盖进回执而委托
    回执不重签：checks 的 name/status 全同、全 PASS，仅 evidence_ref
    （含本次运行摘要）变化，evidence_sha256 随之不一致。此形态下
    回执的身份绑定（授权/候选/manifest/commit/tree）仍可全验，
    且须有原生 release_receipt 全验兜底才可兼容（调用方保证）；
    任一 check 增删、改名、状态变化或其它校验错误一律不兼容。
    """
    if not isinstance(audit_errors, (list, tuple)) or not audit_errors:
        return False
    if not set(audit_errors) <= _EVIDENCE_DRIFT_ERRORS:
        return False
    if not isinstance(delegated, dict) or not isinstance(verification_evidence, dict):
        return False
    summary_checks = ((delegated.get("verification_summary") or {}).get("checks")
                      if isinstance(delegated.get("verification_summary"), dict) else None)
    current_checks = verification_evidence.get("checks")
    if not isinstance(summary_checks, list) or not isinstance(current_checks, list):
        return False
    if len(summary_checks) != len(current_checks) or not summary_checks:
        return False
    for old, new in zip(summary_checks, current_checks):
        if not isinstance(old, dict) or not isinstance(new, dict):
            return False
        if old.get("name") != new.get("name") or old.get("status") != "PASS" \
                or new.get("status") != "PASS":
            return False
        if {k: v for k, v in old.items() if k != "evidence_ref"} != \
                {k: v for k, v in new.items() if k != "evidence_ref"}:
            return False
    return True


def qa_final_verdict(
    *, passed: bool, blocking_reasons: Sequence[str],
    release_gate_error: Optional[Dict[str, Any]] = None,
    l2_error: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Derive the three-state QA-FINAL verdict from legacy report fields.

    A not-executed prerequisite or a transport failure means QA-FINAL
    issued no judgement at all, so the verdict is NO_VERDICT even when
    other blockers (e.g. L1) are also recorded -- they stay in
    ``blocking_reasons`` for the resumed run to re-judge.  REJECT is
    reserved for a QA-FINAL that actually executed and judged not-pass.
    """
    transport = is_qa_transport_error(l2_error) if l2_error else False
    prerequisites_failed = bool(release_gate_error)
    l2_executed = not prerequisites_failed and not transport and not (
        l2_error and str(l2_error.get("error_code") or "") == "ERR_TOTAL_QA_PREREQUISITES")
    if passed:
        return {"verdict": QA_VERDICT_PASS, "retryable": False,
                "l2_qa_executed": True, "verdict_reason": "qa_final_passed"}
    if prerequisites_failed or transport:
        return {
            "verdict": QA_VERDICT_NO_VERDICT, "retryable": True,
            "l2_qa_executed": False,
            "verdict_reason": ("qa_prerequisites_not_executed"
                               if prerequisites_failed else "l2_qa_transport_failed"),
        }
    return {"verdict": QA_VERDICT_REJECT, "retryable": False,
            "l2_qa_executed": l2_executed,
            "verdict_reason": "qa_final_rejected"}


# ---------------------------------------------------------------------------
# TECH revision early cutoff (P0-5 minimal)
# ---------------------------------------------------------------------------
# When a bootstrap/TECH package is revised, downstream merged groups were
# unconditionally dirtied (and, at the service layer, their deliveries
# cleared for re-production).  Minimal early cutoff: if the revision's
# *interface surface* -- contract/generated/registry/binding/harness files
# plus the ST_/EVT_/IN_ symbol set declared in artifact texts -- is
# byte-identical to the superseded package's, downstream groups keep
# MERGED (delivery preserved, no re-production, no re-verify).  Any
# interface change, or an unknown surface (blob-only artifacts without
# text), falls back to the conservative DIRTY + reverify-only path.
# Boundary: non-interface runtime changes inside TECH are not re-verified
# per downstream group under cutoff; QA-FINAL still verifies the whole
# tree before release, so the release gate is not weakened.

_INTERFACE_PATH_MARKERS = (
    "contracts/", "game/src/generated/", "game/tests/scenarios/",
    "tech_profile", "state_events", "asset_schemas", "modules_registry",
    "module_binding", "_system.json", "replay_harness", "scenario_replay",
)
_SYMBOL_RE = contract_symbol_regex(CONTRACT_ID_PATTERN)


def interface_surface(payload: Any) -> Optional[Dict[str, Any]]:
    """Interface surface of a stored package payload, or None if unknown."""
    artifacts = (payload or {}).get("artifacts") if isinstance(payload, dict) else None
    if not isinstance(artifacts, dict) or not artifacts:
        return None
    files: Dict[str, str] = {}
    symbols: Set[str] = set()
    saw_text = False
    for artifact in artifacts.values():
        if not isinstance(artifact, dict):
            return None
        for entry in artifact.get("files") or []:
            if not isinstance(entry, dict) or not entry.get("path"):
                return None
            path = str(entry["path"]).replace("\\", "/")
            if any(marker in path for marker in _INTERFACE_PATH_MARKERS):
                files[path] = str(entry.get("sha256") or "")
            text = entry.get("text")
            if isinstance(text, str):
                saw_text = True
                symbols.update(_SYMBOL_RE.findall(text))
    if not saw_text and not files:
        return None  # blob-only package: surface unknown, stay conservative
    surface = {"files": files, "symbols": sorted(symbols)}
    surface["sha256"] = stable_json_sha256(surface)
    return surface


def early_cutoff_decision(old_payload: Any, new_payload: Any) -> Dict[str, Any]:
    """P0-5: may downstream groups skip dirtying for this TECH revision?"""
    old = interface_surface(old_payload)
    new = interface_surface(new_payload)
    if old is None or new is None:
        return {"cutoff": False, "reason": "interface_surface_unknown",
                "old_interface_sha256": (old or {}).get("sha256"),
                "new_interface_sha256": (new or {}).get("sha256")}
    if old["sha256"] == new["sha256"]:
        return {"cutoff": True, "reason": "interface_surface_unchanged",
                "old_interface_sha256": old["sha256"],
                "new_interface_sha256": new["sha256"]}
    changed_symbols = sorted(set(old["symbols"]) ^ set(new["symbols"]))
    changed_files = sorted(
        p for p in {*old["files"], *new["files"]}
        if old["files"].get(p) != new["files"].get(p))
    return {"cutoff": False, "reason": "interface_surface_changed",
            "old_interface_sha256": old["sha256"],
            "new_interface_sha256": new["sha256"],
            "changed_symbols": changed_symbols[:20],
            "changed_interface_files": changed_files[:20]}

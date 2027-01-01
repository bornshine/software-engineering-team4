"""Bounded cross-round rework constraint ledger (INV-5 / Item44 B-01).

Pure, bounded helpers shared by L3 production / review / total services. A
ledger lives on any item or group dict under ``REWORK_LEDGER_KEY`` and keeps
the latest few rejection rounds plus the latest known passed-test list. All
size limits are named constants; this module must not import
``execution_plane`` runtime objects.
"""

from __future__ import annotations

import json as _json
import re as _re

from se_contracts.limits import clip_head_tail

REWORK_LEDGER_KEY = "rework_constraint_ledger"
REWORK_LEDGER_SCHEMA = "rework_constraint_ledger/v1"
REWORK_LEDGER_MAX_ROUNDS = 4
REWORK_LEDGER_MAX_CHARS = 6000
REWORK_LEDGER_SUMMARY_MAX_CHARS = 600
REWORK_LEDGER_FAILED_TESTS_MAX = 12
REWORK_LEDGER_PASSED_TESTS_MAX = 30
REWORK_LEDGER_TEST_NAME_MAX_CHARS = 200
REWORK_LEDGER_CATEGORY_MAX_CHARS = 120
REWORK_LEDGER_KIND_MAX_CHARS = 64
REWORK_LEDGER_FINGERPRINT_MAX_CHARS = 64
REWORK_LEDGER_FINGERPRINT_MESSAGE_MAX_CHARS = 400
REWORK_LEDGER_RENDER_MAX_CHARS = 8000
REWORK_LEDGER_HISTORY_TITLE = "【历史已修约束（严禁回归，含上一轮已通过的测试清单）】"
REWORK_LEDGER_CURRENT_TITLE = "【本轮新失败（必须修复，含完整失败断言）】"
REWORK_LEDGER_LEGACY_ROUND_KIND = "legacy_feedback"

_MARKER = "…"
_FAILED_RESULT_TOKENS = frozenset({"FAIL", "FAILED", "ERROR", "REJECTED"})
_PASSED_RESULT_TOKENS = frozenset({"PASS", "PASSED", "OK"})
_FAILURE_LINE_TOKENS = (
    "✖", "✗", "×", "FAIL", "FAILED", "ERROR", "ASSERT", "AssertionError",
    "Error:", "Expected", "expected", "actual", "failed", "失败", "断言",
)
_TEST_PATH_RE = _re.compile(
    r"[A-Za-z0-9_./\\-]+\.(?:test\.m?(?:j|t)s|spec\.[A-Za-z0-9]+|gd)\b"
)


def _normalize_name_list(values, limit, *, max_chars=REWORK_LEDGER_TEST_NAME_MAX_CHARS):
    if isinstance(values, str):
        values = [values]
    out = []
    for raw in values or []:
        if isinstance(raw, dict):
            name = (
                raw.get("file") or raw.get("path") or raw.get("name")
                or raw.get("test") or raw.get("check_id") or raw.get("id")
                or raw.get("scenario_id") or ""
            )
        else:
            name = raw
        text = str(name or "").strip()
        if not text:
            continue
        text = clip_head_tail(text, max_chars)
        if text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _entry_failed(entry):
    if not isinstance(entry, dict):
        return False
    if "passed" in entry:
        return entry.get("passed") is False
    if "ok" in entry:
        return entry.get("ok") is False
    if entry.get("failing") is True:
        return True
    result = str(entry.get("result") or entry.get("status") or "").strip().upper()
    if result in _FAILED_RESULT_TOKENS:
        return True
    exit_code = entry.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return exit_code != 0
    return False


def _entry_passed(entry):
    if not isinstance(entry, dict):
        return False
    if "passed" in entry:
        return entry.get("passed") is True
    if "ok" in entry:
        return entry.get("ok") is True
    result = str(entry.get("result") or entry.get("status") or "").strip().upper()
    if result in _PASSED_RESULT_TOKENS:
        return True
    exit_code = entry.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        return exit_code == 0
    return False


def _append_line(lines, value, *, limit=300):
    text = str(value or "").strip()
    if not text:
        return
    text = clip_head_tail(text, limit)
    if text not in lines:
        lines.append(text)


def _iter_dict_nodes(obj, depth=0, counter=None, *, max_depth=5, max_nodes=300):
    if counter is None:
        counter = [0]
    if counter[0] >= max_nodes or depth > max_depth:
        return
    if isinstance(obj, dict):
        counter[0] += 1
        yield obj
        for value in obj.values():
            if isinstance(value, (dict, list)):
                yield from _iter_dict_nodes(
                    value, depth + 1, counter, max_depth=max_depth, max_nodes=max_nodes
                )
    elif isinstance(obj, list):
        for entry in obj[:60]:
            if isinstance(entry, (dict, list)):
                yield from _iter_dict_nodes(
                    entry, depth + 1, counter, max_depth=max_depth, max_nodes=max_nodes
                )


def _iter_json_payloads(text, *, max_candidates=12, max_length=200000):
    if not isinstance(text, str) or "{" not in text:
        return
    candidates = []
    stripped = text.strip()
    if stripped.startswith(("{", "[")):
        candidates.append(stripped)
    for line in text.splitlines():
        token = line.strip()
        if (
            (token.startswith("{") and token.endswith("}"))
            or (token.startswith("[") and token.endswith("]"))
        ) and token not in candidates:
            candidates.append(token)
        if len(candidates) >= max_candidates:
            break
    for candidate in candidates:
        if len(candidate) > max_length:
            continue
        try:
            value = _json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, (dict, list)):
            yield value


def _collect_test_entry(entry, failed, passed, lines):
    if not isinstance(entry, dict):
        return
    name = (
        entry.get("file") or entry.get("path") or entry.get("name")
        or entry.get("scenario_id") or entry.get("test") or entry.get("id") or ""
    )
    name = str(name or "").strip().replace("\\", "/").lstrip("./")
    has_errors = bool(entry.get("errors"))
    if name and (entry.get("passed") is True or (not _entry_failed(entry) and not has_errors and _entry_passed(entry))):
        passed.append(name)
        return
    if not name:
        return
    if _entry_failed(entry) or has_errors:
        failed.append(name)
        for key in ("error", "detail", "message", "output"):
            if entry.get(key):
                _append_line(lines, entry.get(key))
        for err in entry.get("errors") or []:
            if isinstance(err, str):
                _append_line(lines, err)
                for match in _TEST_PATH_RE.findall(err):
                    failed.append(match.replace("\\", "/").lstrip("./"))


def _collect_check_entry(entry, failed, passed, lines):
    if not isinstance(entry, dict):
        return
    cid = str(entry.get("check_id") or entry.get("id") or "").strip()
    if not cid and not ("result" in entry or "status" in entry):
        return
    result = str(entry.get("result") or entry.get("status") or "").strip().upper()
    if result in _PASSED_RESULT_TOKENS:
        if cid:
            passed.append(cid)
        return
    if result in _FAILED_RESULT_TOKENS or entry.get("passed") is False or entry.get("failing") is True:
        if cid:
            failed.append(cid)
        detail = entry.get("detail") or entry.get("message") or ""
        if detail:
            _append_line(lines, detail)
        evidence = entry.get("evidence") if isinstance(entry.get("evidence"), dict) else {}
        for key in ("error", "last_detail"):
            if evidence.get(key):
                _append_line(lines, evidence.get(key))
        for err in evidence.get("failed_checks") or []:
            if isinstance(err, str):
                _append_line(lines, err)
        for err in evidence.get("errors") or []:
            if isinstance(err, str):
                _append_line(lines, err)


def _is_cross_scope_finding(value):
    return isinstance(value, dict) and bool(
        value.get("cross_scope_upstream") or value.get("non_blocking_cross_scope")
    )


def _collect_finding(entry, failed, lines):
    if isinstance(entry, dict) and isinstance(entry.get("finding"), dict):
        if _is_cross_scope_finding(entry) or _is_cross_scope_finding(entry.get("finding")):
            return
        entry = entry["finding"]
    if not isinstance(entry, dict) or _is_cross_scope_finding(entry):
        return
    result = str(entry.get("result") or entry.get("verdict") or "").strip().upper()
    if result in _PASSED_RESULT_TOKENS:
        return
    ac_id = str(entry.get("ac_id") or entry.get("acceptance_id") or entry.get("ac") or "").strip()
    category = str(
        entry.get("category") or entry.get("failure_category")
        or entry.get("defect_type") or ""
    ).strip()
    path = str(
        entry.get("path") or entry.get("failing_symbol_or_path")
        or entry.get("file") or entry.get("symbol") or ""
    ).strip()
    identifier = path or ac_id or category
    if identifier:
        failed.append(identifier)
    detail = (
        entry.get("detail") or entry.get("evidence")
        or entry.get("reason") or entry.get("message") or ""
    )
    fix = (
        entry.get("suggested_fix") or entry.get("fix_hint")
        or entry.get("suggestion") or ""
    )
    pieces = []
    if ac_id:
        pieces.append(f"[{ac_id}]")
    if category:
        pieces.append(f"[{category}]")
    if path:
        pieces.append(f"({path})")
    if str(detail or "").strip():
        pieces.append(str(detail).strip())
    line = " ".join(pieces)
    if str(fix or "").strip():
        line += f"；建议：{str(fix).strip()}"
    if line.strip():
        _append_line(lines, line)


def _collect_real_entry(value, failed, lines):
    if isinstance(value, dict):
        if value.get("passed") is True or str(value.get("result") or "").upper() in _PASSED_RESULT_TOKENS:
            return
        step = (
            value.get("failed_step") or value.get("step")
            or value.get("stage") or value.get("action") or ""
        )
        reason = (
            value.get("error") or value.get("reason")
            or value.get("detail") or value.get("message") or ""
        )
        if step or reason:
            failed.append(f"real_entry:{step}" if step else "real_entry")
            _append_line(
                lines,
                "真实入口失败步骤：" + str(step or "未标注步骤")
                + "；原因：" + str(reason or ""),
            )
        for sub in value.get("steps") or []:
            if isinstance(sub, dict) and _entry_failed(sub):
                _collect_real_entry(sub, failed, lines)
                break
    elif isinstance(value, str) and value.strip():
        failed.append("real_entry")
        _append_line(lines, value)


def _collect_payload(payload, failed, passed, lines):
    for node in _iter_dict_nodes(payload):
        for key in ("test_results", "tests"):
            value = node.get(key)
            if isinstance(value, list):
                for entry in value[:50]:
                    _collect_test_entry(entry, failed, passed, lines)
        value = node.get("scenario_results")
        if isinstance(value, list):
            for entry in value[:50]:
                _collect_test_entry(entry, failed, passed, lines)
        for key in ("verification", "checks"):
            value = node.get(key)
            if isinstance(value, list):
                for entry in value[:50]:
                    if isinstance(entry, dict) and ("check_id" in entry or "result" in entry or "status" in entry):
                        _collect_check_entry(entry, failed, passed, lines)
        for key in ("findings", "l2_findings"):
            value = node.get(key)
            if isinstance(value, list):
                for entry in value[:30]:
                    _collect_finding(entry, failed, lines)
        value = node.get("errors")
        if isinstance(value, list):
            for entry in value[:10]:
                if isinstance(entry, str) and entry.strip():
                    _append_line(lines, entry)
                    for match in _TEST_PATH_RE.findall(entry):
                        failed.append(match.replace("\\", "/").lstrip("./"))


def _collect_failure_lines(text, lines, failed, passed=None):
    if not isinstance(text, str) or not text.strip():
        return
    for payload in _iter_json_payloads(text):
        _collect_payload(payload, failed, passed if isinstance(passed, list) else [], lines)
    matched = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(("{", "[")) and line.endswith(("}", "]")):
            continue
        if not any(token in line for token in _FAILURE_LINE_TOKENS):
            continue
        _append_line(lines, line)
        for match in _TEST_PATH_RE.findall(line):
            failed.append(match.replace("\\", "/").lstrip("./"))
        matched += 1
        if matched >= 8:
            break


def _finalize_summary(code, failed, passed, lines, fallback_text=""):
    failed_norm = _normalize_name_list(failed, REWORK_LEDGER_FAILED_TESTS_MAX)
    passed_norm = _normalize_name_list(passed, REWORK_LEDGER_PASSED_TESTS_MAX)
    passed_norm = [name for name in passed_norm if name not in failed_norm]
    dedup_lines = []
    for line in lines:
        text = str(line or "").strip()
        if text and text not in dedup_lines:
            dedup_lines.append(text)
    raw_summary = "\n".join(dedup_lines[:10]) if dedup_lines else str(fallback_text or "").strip()
    assertion_summary = clip_head_tail(raw_summary, REWORK_LEDGER_SUMMARY_MAX_CHARS)
    fp_parts = []
    if code:
        fp_parts.append(str(code))
    if failed_norm:
        fp_parts.append("failed=" + ",".join(sorted(failed_norm)[:8]))
    if dedup_lines:
        fp_parts.append("assert=" + " | ".join(
            clip_head_tail(line, 160) for line in dedup_lines[:2]
        ))
    elif fallback_text:
        fp_parts.append("detail=" + clip_head_tail(str(fallback_text), 200))
    fingerprint_message = clip_head_tail(
        " ".join(fp_parts), REWORK_LEDGER_FINGERPRINT_MESSAGE_MAX_CHARS
    )
    return {
        "failure_category": str(code or (failed_norm[0] if failed_norm else "unknown")),
        "failed_tests": failed_norm,
        "passed_tests": passed_norm,
        "assertion_summary": assertion_summary,
        "fingerprint_message": fingerprint_message,
    }


def summarize_checks(checks, *, error_code="SCREEN_REJECTED"):
    """Summarize an artifact ``checks`` list into ledger fields."""
    failed = []
    passed = []
    lines = []
    for check in checks or []:
        if not isinstance(check, dict):
            continue
        _collect_check_entry(check, failed, passed, lines)
    return _finalize_summary(error_code, failed, passed, lines)


def summarize_failure(failure, *, fallback_detail=""):
    """Summarize a total-merge/QA failure dict into ledger fields."""
    failure = failure if isinstance(failure, dict) else {}
    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
    code = str(failure.get("code") or "").strip()
    detail = str(failure.get("detail") or fallback_detail or "").strip()
    failed = []
    passed = []
    lines = []
    if evidence:
        _collect_payload(evidence, failed, passed, lines)
    outer_payload = {
        key: failure.get(key)
        for key in (
            "test_results", "scenario_results", "verification", "checks",
            "findings", "l2_findings", "errors", "release_gate_error",
            "real_entry", "build_smoke",
        )
        if failure.get(key) is not None
    }
    if outer_payload:
        _collect_payload(outer_payload, failed, passed, lines)
    check_id = str(evidence.get("check_id") or failure.get("check_id") or "").strip()
    if check_id:
        failed.append(check_id)
    for key in ("failed_checks", "failed_tests", "failed_cases", "failing_checks"):
        value = evidence.get(key)
        if isinstance(value, list):
            for entry in value[:20]:
                if isinstance(entry, str):
                    failed.append(entry)
                elif isinstance(entry, dict):
                    name = (
                        entry.get("check_id") or entry.get("name")
                        or entry.get("file") or entry.get("path") or ""
                    )
                    if name and not _entry_passed(entry):
                        failed.append(name)
    text_blobs = [detail, str(failure.get("message") or "").strip()]
    build_smoke = evidence.get("build_smoke")
    if isinstance(build_smoke, dict):
        inner = (
            build_smoke.get("evidence")
            if isinstance(build_smoke.get("evidence"), dict) else {}
        )
        for obj in (inner, build_smoke):
            for key in ("error", "stderr", "stdout", "detail", "message"):
                value = obj.get(key) if isinstance(obj, dict) else None
                if isinstance(value, str) and value.strip():
                    text_blobs.append(value)
    elif isinstance(build_smoke, str) and build_smoke.strip():
        text_blobs.append(build_smoke)
    for key in ("error", "stderr", "stdout", "build_smoke_error"):
        value = evidence.get(key)
        if isinstance(value, str) and value.strip():
            text_blobs.append(value)
    for key in ("real_entry", "release_gate_error"):
        value = evidence.get(key) or failure.get(key)
        if value:
            _collect_real_entry(value, failed, lines)
    for blob in text_blobs:
        _collect_failure_lines(blob, lines, failed, passed)
    summary = _finalize_summary(code, failed, passed, lines, fallback_text=detail)
    summary["detail"] = detail
    return summary


def get_ledger(target):
    if not isinstance(target, dict):
        return None
    ledger = target.get(REWORK_LEDGER_KEY)
    return ledger if isinstance(ledger, dict) else None


def get_rounds(target):
    ledger = get_ledger(target)
    if not ledger:
        return []
    rounds = ledger.get("rounds")
    if not isinstance(rounds, list):
        return []
    return [dict(entry) for entry in rounds if isinstance(entry, dict)]


def _ledger_passed_tests(ledger):
    if not isinstance(ledger, dict):
        return []
    raw = ledger.get("passed_tests")
    if isinstance(raw, list) and raw:
        return _normalize_name_list(raw, REWORK_LEDGER_PASSED_TESTS_MAX)
    rounds = ledger.get("rounds")
    if isinstance(rounds, list):
        for entry in reversed(rounds):
            if isinstance(entry, dict) and entry.get("passed_tests"):
                return _normalize_name_list(
                    entry.get("passed_tests"), REWORK_LEDGER_PASSED_TESTS_MAX
                )
    return []


def get_passed_tests(target):
    return _ledger_passed_tests(get_ledger(target))


def _serialized_size(obj):
    try:
        return len(_json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        return len(str(obj))


def _enforce_bounds(ledger, max_rounds, max_chars):
    rounds = ledger.get("rounds")
    if not isinstance(rounds, list):
        ledger["rounds"] = rounds = []
    try:
        limit_rounds = max(1, int(max_rounds))
    except (TypeError, ValueError):
        limit_rounds = REWORK_LEDGER_MAX_ROUNDS
    while len(rounds) > limit_rounds:
        rounds.pop(0)
    try:
        limit_chars = max(200, int(max_chars))
    except (TypeError, ValueError):
        limit_chars = REWORK_LEDGER_MAX_CHARS
    while _serialized_size(ledger) > limit_chars:
        if len(rounds) > 1:
            rounds.pop(0)
            continue
        if rounds:
            entry = rounds[-1]
            summary = str(entry.get("assertion_summary") or "")
            if len(summary) > 80:
                entry["assertion_summary"] = clip_head_tail(
                    summary, max(80, len(summary) // 2)
                )
                continue
            failed_tests = entry.get("failed_tests")
            if isinstance(failed_tests, list) and len(failed_tests) > 1:
                entry["failed_tests"] = failed_tests[: max(1, len(failed_tests) // 2)]
                continue
            passed_tests = entry.get("passed_tests")
            if isinstance(passed_tests, list) and len(passed_tests) > 1:
                entry["passed_tests"] = passed_tests[: max(1, len(passed_tests) // 2)]
                continue
        ledger_passed = ledger.get("passed_tests")
        if isinstance(ledger_passed, list) and len(ledger_passed) > 1:
            ledger["passed_tests"] = ledger_passed[: max(1, len(ledger_passed) // 2)]
            continue
        if rounds:
            entry = rounds[-1]
            remaining = max(
                20,
                limit_chars - _serialized_size({
                    **ledger,
                    "rounds": [*rounds[:-1], {**entry, "assertion_summary": ""}],
                }),
            )
            entry["assertion_summary"] = clip_head_tail(
                str(entry.get("assertion_summary") or ""), remaining
            )
            if _serialized_size(ledger) > limit_chars and len(
                str(entry.get("assertion_summary") or "")
            ) <= 20:
                entry["assertion_summary"] = ""
        break


def append_round(
    target,
    *,
    round_no=None,
    kind="",
    failure_category="",
    failure_fingerprint="",
    failed_tests=(),
    assertion_summary="",
    passed_tests=(),
    at=None,
    max_rounds=REWORK_LEDGER_MAX_ROUNDS,
    max_chars=REWORK_LEDGER_MAX_CHARS,
):
    """Append one bounded rejection round to ``target[REWORK_LEDGER_KEY]``."""
    if not isinstance(target, dict):
        return None
    existing = target.get(REWORK_LEDGER_KEY)
    ledger = dict(existing) if isinstance(existing, dict) else {}
    rounds = [
        dict(entry) for entry in (ledger.get("rounds") or []) if isinstance(entry, dict)
    ] if isinstance(ledger.get("rounds"), list) else []
    if rounds:
        last_no = rounds[-1].get("round")
        default_round = (
            int(last_no) + 1 if isinstance(last_no, int) and not isinstance(last_no, bool)
            else len(rounds) + 1
        )
    else:
        default_round = 1
    resolved_round = (
        int(round_no)
        if isinstance(round_no, int) and not isinstance(round_no, bool)
        else default_round
    )
    passed_in = _normalize_name_list(passed_tests, REWORK_LEDGER_PASSED_TESTS_MAX)
    existing_passed = _ledger_passed_tests(ledger)
    entry = {
        "round": resolved_round,
        "kind": clip_head_tail(str(kind or ""), REWORK_LEDGER_KIND_MAX_CHARS),
        "failure_category": clip_head_tail(
            str(failure_category or ""), REWORK_LEDGER_CATEGORY_MAX_CHARS
        ),
        "failure_fingerprint": clip_head_tail(
            str(failure_fingerprint or ""), REWORK_LEDGER_FINGERPRINT_MAX_CHARS
        ),
        "failed_tests": _normalize_name_list(
            failed_tests, REWORK_LEDGER_FAILED_TESTS_MAX
        ),
        "assertion_summary": clip_head_tail(
            str(assertion_summary or "").strip(), REWORK_LEDGER_SUMMARY_MAX_CHARS
        ),
        "passed_tests": passed_in,
        "at": str(at or ""),
    }
    dedupe_keys = (
        "kind", "failure_category", "failure_fingerprint",
        "failed_tests", "assertion_summary",
    )
    if rounds and all(rounds[-1].get(key) == entry.get(key) for key in dedupe_keys):
        last = rounds[-1]
        if entry.get("at"):
            last["at"] = entry["at"]
        if passed_in:
            last["passed_tests"] = passed_in
        ledger["rounds"] = rounds
        ledger["passed_tests"] = passed_in or existing_passed
        ledger["schema"] = ledger.get("schema") or REWORK_LEDGER_SCHEMA
        _enforce_bounds(ledger, max_rounds, max_chars)
        target[REWORK_LEDGER_KEY] = ledger
        return last
    rounds.append(entry)
    ledger["schema"] = ledger.get("schema") or REWORK_LEDGER_SCHEMA
    ledger["rounds"] = rounds
    ledger["passed_tests"] = passed_in or existing_passed
    _enforce_bounds(ledger, max_rounds, max_chars)
    target[REWORK_LEDGER_KEY] = ledger
    return entry


def _format_round_line(entry):
    parts = [f"第{entry.get('round')}轮"]
    kind = str(entry.get("kind") or "").strip()
    category = str(entry.get("failure_category") or "").strip()
    if kind:
        parts.append(f"[{kind}]")
    if category:
        parts.append(f"失败类别={category}")
    failed = entry.get("failed_tests") or []
    if isinstance(failed, list) and failed:
        parts.append("失败测试/门=" + "、".join(str(name) for name in failed))
    summary = str(entry.get("assertion_summary") or "").strip()
    if summary:
        parts.append("关键断言=" + summary)
    return " ".join(part for part in parts if part)


def render_history_section(
    item=None,
    *,
    group=None,
    exclude_latest=True,
    max_chars=REWORK_LEDGER_RENDER_MAX_CHARS,
):
    """Render the ``历史已修约束（严禁回归）`` section from the ledger."""
    ledger = get_ledger(item) or get_ledger(group)
    if not ledger:
        return ""
    rounds = [
        dict(entry) for entry in (ledger.get("rounds") or []) if isinstance(entry, dict)
    ] if isinstance(ledger.get("rounds"), list) else []
    history_rounds = rounds[:-1] if (exclude_latest and rounds) else list(rounds)
    passed = _ledger_passed_tests(ledger)
    if not history_rounds and not passed:
        return ""
    lines = [REWORK_LEDGER_HISTORY_TITLE]
    for entry in history_rounds:
        lines.append("- " + _format_round_line(entry))
    if passed:
        lines.append(
            "上一轮已通过的测试/门（严禁回归）：" + "、".join(passed)
        )
    text = "\n".join(lines).strip()
    if len(text) > max_chars:
        text = clip_head_tail(text, max_chars)
    return text


def render_current_failure_section(current_text, *, max_chars=REWORK_LEDGER_RENDER_MAX_CHARS):
    """Render the ``本轮新失败（必须修复）`` section with full failure text."""
    text = str(current_text or "").strip()
    if not text:
        return ""
    prefix = REWORK_LEDGER_CURRENT_TITLE + "\n"
    try:
        budget = max(100, int(max_chars) - len(prefix))
    except (TypeError, ValueError):
        budget = REWORK_LEDGER_RENDER_MAX_CHARS - len(prefix)
    if len(text) > budget:
        text = clip_head_tail(text, budget)
    return prefix + text


def render_for_prompt(
    item=None,
    *,
    group=None,
    current_failure_text="",
    exclude_latest=True,
    max_chars=REWORK_LEDGER_RENDER_MAX_CHARS,
):
    """Return the ordered ledger prompt sections (history then current failure)."""
    sections = []
    history = render_history_section(
        item, group=group, exclude_latest=exclude_latest, max_chars=max_chars
    )
    if history:
        sections.append(history)
    current = render_current_failure_section(current_failure_text, max_chars=max_chars)
    if current:
        sections.append(current)
    return sections


__all__ = [
    "REWORK_LEDGER_CURRENT_TITLE",
    "REWORK_LEDGER_FAILED_TESTS_MAX",
    "REWORK_LEDGER_FINGERPRINT_MESSAGE_MAX_CHARS",
    "REWORK_LEDGER_HISTORY_TITLE",
    "REWORK_LEDGER_KEY",
    "REWORK_LEDGER_LEGACY_ROUND_KIND",
    "REWORK_LEDGER_MAX_CHARS",
    "REWORK_LEDGER_MAX_ROUNDS",
    "REWORK_LEDGER_PASSED_TESTS_MAX",
    "REWORK_LEDGER_RENDER_MAX_CHARS",
    "REWORK_LEDGER_SCHEMA",
    "REWORK_LEDGER_SUMMARY_MAX_CHARS",
    "append_round",
    "clip_head_tail",
    "get_ledger",
    "get_passed_tests",
    "get_rounds",
    "render_current_failure_section",
    "render_for_prompt",
    "render_history_section",
    "summarize_checks",
    "summarize_failure",
]

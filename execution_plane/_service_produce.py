"""Live/mock production, heterogeneous AI review, R-03 bounded repair rounds, and AI failure/heartbeat mixin."""

from __future__ import annotations

import contextvars
import copy
import difflib
import hashlib
import inspect
import json
import logging
import os
import re
import struct
import time
import wave
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from se_contracts.context import BOOTSTRAP_SKELETON_REVIEW_SCOPE
from se_contracts.hashing import canonical_file_bytes, compute_file_sha256, stable_json_sha256
from se_contracts.limits import (
    INTEG_REWORK_DIFF_CHAR_BUDGET,
    INTEG_REWORK_FULL_FILES_CHAR_BUDGET,
)
from se_contracts.rework_ledger import (
    REWORK_LEDGER_KEY,
    render_current_failure_section as _render_ledger_current_failure_section,
    render_history_section as _render_ledger_history_section,
)
from se_contracts.schemas import ArtifactFile, ArtifactManifest, OrchestratorError, TaskKind
from se_contracts.state_owner import safe_temp_dir as _safe_temp_dir
from se_contracts.tech_scaffold import (
    build_deterministic_web_tech_scaffold,
    supports_deterministic_web_tech,
)
from se_contracts.write_scope import is_path_allowed

from .ai import NOTE_MAX_CHARS, Calls, RepairPatchRejected
from .integ_runtime import (
    _allocate_excerpt_caps as _integ_allocate_excerpt_caps,
    collect_reference as _collect_integ_reference,
    enrich_context as _enrich_integ_context,
    integ_params as _integ_params,
    is_integ_task,
    produce_rules_for as _integ_produce_rules,
    review_note_for as _integ_review_note,
    scope_override_for as _integ_scope_override,
    static_violations as _integ_static_violations,
    system_declarations_for as _integ_system_declarations,
    runtime_write_scope as _integ_write_scope,
)
from .repair import (
    REPAIR_INSTRUCTIONS,
    STOP_REASON_TEXT,
    calls_count,
    repair_failed_checks_audit_view,
)
from .rework import VERDICT_NO_VERDICT, VERDICT_REJECT
from ._service_helpers import (
    _check_audit_summary,
    _check_failure_reason,
    _feedback_list,
    _repair_input_file,
    require,
)
from ._service_prompts import (
    ART_PRODUCTION_PROMPT,
    art_production_prompt,
    BOOTSTRAP_REVIEW_INSTRUCTIONS,
    BOOTSTRAP_TECH_PRODUCE_RULES,
    GODOT_SYS_PRODUCE_RULES,
    GODOT_SYS_REVIEW_RULES,
    GODOT_TECH_PRODUCE_RULES,
    REVIEW_INSTRUCTIONS,
    SYS_PRODUCE_RULES,
    SYS_REVIEW_RULES,
    _svc,
)

logger = logging.getLogger("execution_plane.service")


def _call_model_with_role(calls, spec, instructions, context, *, call_role: str, discipline: str):
    """Call ``calls.call`` with role metadata when supported (legacy test doubles keep 3 args)."""
    fn = getattr(calls, "call", None)
    try:
        params = inspect.signature(fn).parameters if fn is not None else {}
    except (TypeError, ValueError):
        params = {}
    accepts_kwargs = any(
        getattr(param, "kind", None) == inspect.Parameter.VAR_KEYWORD
        for param in params.values()
    )
    if fn is not None and ("call_role" in params or accepts_kwargs):
        return fn(spec, instructions, context, call_role=call_role, discipline=discipline)
    return fn(spec, instructions, context)


#: Zero-token, in-memory stage progress callback for long-running submit/receive
#: phases. Mirrors the ``run_qa_final`` contextvar callback design: it never
#: persists business events, never invokes an LLM, and is a no-op when unbound.
_EXECUTION_STAGE_PROGRESS_CB: contextvars.ContextVar[Optional[Callable[[Dict[str, Any]], None]]] = (
    contextvars.ContextVar("execution_stage_progress_cb", default=None)
)


def set_execution_stage_progress_callback(
    cb: Optional[Callable[[Dict[str, Any]], None]],
) -> contextvars.Token:
    """Bind a per-context stage progress callback for long-running L3 stages."""
    return _EXECUTION_STAGE_PROGRESS_CB.set(cb)


def reset_execution_stage_progress_callback(token: contextvars.Token) -> None:
    """Restore the previous execution stage progress callback."""
    _EXECUTION_STAGE_PROGRESS_CB.reset(token)


def emit_execution_stage_progress(**fields: Any) -> None:
    """Emit one in-memory stage heartbeat (no-op when no callback is bound)."""
    cb = _EXECUTION_STAGE_PROGRESS_CB.get()
    if not callable(cb):
        return
    event = {k: v for k, v in fields.items() if v is not None}
    if not event.get("stage"):
        return
    try:
        cb(event)
    except Exception as exc:  # progress must never interrupt production
        logger.debug("execution stage progress callback ignored error: %s", exc)


_TOTAL_REJECTION_FEEDBACK_MAX_CHARS = 8000
QA_FINAL_REWORK_CHECKLIST_TITLE = (
    "【终检 QA-FINAL 必须同时满足的整改清单（严禁在单组返修中漏改）】"
)
#: INTEG-RUNTIME 联调参考摘录三层优先级预算（通用 2D，无项目特判）：
#: 1) 反馈/QA-FINAL 点名文件与主入口保留完整/高预算全文；
#: 2) 只读 JSON 契约摘要（*_system.json / generated/*.json /
#:    module_binding.json）独立保底 12000 字符，绝不被无关辅助文件挤掉；
#: 3) 其余未点名写域辅助文件按剩余预算裁剪并附显式截断标记。
#: 总字符仍严格封顶 88000（不退回 155KB 膨胀），点名/主入口单文件上限对齐
#: L2 QA 的 64000 字符，消除“QA 看 64K、生产者只能看 24K 盲修”。
INTEG_REF_TOTAL_CHAR_BUDGET = 88000
INTEG_REF_NAMED_FILE_CHAR_CAP = 64000
INTEG_REF_AUX_FILE_CHAR_CAP = 3200
INTEG_REF_PRIORITY_FLOOR_CHARS = 2400
INTEG_REF_READONLY_JSON_RESERVE_CHARS = 12000
INTEG_REF_READONLY_JSON_FILE_CAP = 6000
INTEG_REF_MAIN_ENTRY_BASENAMES = frozenset({
    "main.gd", "main.tscn", "main.js", "index.html",
})
INTEG_REF_AUX_TRUNCATION_MARKER = (
    "\n...[为控制上下文体积已截断，此文件未被本轮反馈点名，可保持原样不重写]...\n"
)
INTEG_REF_NAMED_TRUNCATION_MARKER = (
    "\n...[为控制上下文体积已截断，请结合 previous_feedback 聚焦本轮需修改部分]...\n"
)
INTEG_REF_READONLY_JSON_TRUNCATION_MARKER = (
    "\n...[为控制上下文体积已截断，只读 JSON 结构摘要保留关键字段/计数；"
    "完整数据运行时读取]...\n"
)
_INTEG_REF_PATH_RE = re.compile(
    r"(?:game/[A-Za-z0-9_./-]+"
    r"|[A-Za-z0-9_./-]+\.(?:gd|tscn|tres|js|mjs|cjs|ts|tsx|jsx|json|html|css|yaml|yml|godot|cfg|ini|txt|md))"
)


class _FeedbackTextList(list):
    """List of feedback strings that also supports substring ``in`` checks."""

    def __contains__(self, item: object) -> bool:
        if isinstance(item, str) and not any(
            isinstance(entry, str) and entry == item for entry in self
        ):
            return any(isinstance(entry, str) and item in entry for entry in self)
        return super().__contains__(item)

    def __str__(self) -> str:
        return "\n".join(str(entry) for entry in self)


# Builtin runtime exceptions raised by our own code (not OrchestratorError and
# not a model/provider failure). These are code defects: never re-feed them to
# the producer as product feedback and never auto-retry them unchanged.
_INTERNAL_RUNTIME_ERROR_TYPES = (
    UnboundLocalError,
    NameError,
    AttributeError,
    TypeError,
    KeyError,
    IndexError,
    ZeroDivisionError,
    RecursionError,
    ValueError,
    RuntimeError,
    AssertionError,
    LookupError,
    ArithmeticError,
)


def _clip_feedback_text(value: Any, *, limit: int = 600, max_lines: int = 8) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            text = json.dumps(value, ensure_ascii=False)
        except Exception:
            text = str(value)
    else:
        text = str(value)
    text = text.strip()
    if not text:
        return ""
    if limit <= 0:
        return ""
    if len(text) > limit * 2:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) > max_lines > 0:
            head_lines = max(1, max_lines // 2)
            tail_lines = max_lines - head_lines
            kept = lines[:head_lines]
            if tail_lines > 0:
                kept += lines[-tail_lines:]
            text = "\n".join(kept)
    if len(text) > limit:
        # Preserve both the leading precise location (path/symbol/AC) and the
        # trailing core fix advice instead of tail-only truncation.
        marker = "…"
        if limit <= len(marker):
            return text[:limit]
        budget = limit - len(marker)
        head_len = budget // 2
        tail_len = budget - head_len
        head_part = text[:head_len]
        tail_part = text[-tail_len:] if tail_len > 0 else ""
        text = head_part + marker + tail_part
    return text


def _extract_total_rejection_feedback(
    rejection: Any,
    *,
    is_integ_runtime: bool = False,
    task_id: str = "",
) -> list:
    """Extract structured rework feedback from a group's ``last_total_rejection``.

    Returns a list of prompt-safe strings (combined length <= 8000 chars) so
    INTEG-RUNTIME producers see the actual total-merger rejection instead of a
    terse summary, while retry prompts stay bounded.
    """
    if not isinstance(rejection, dict):
        return []
    failure = rejection.get("failure") if isinstance(rejection.get("failure"), dict) else rejection
    if not isinstance(failure, dict):
        return []
    code = str(failure.get("code") or "").strip()
    detail = str(failure.get("detail") or "").strip()
    evidence = failure.get("evidence") if isinstance(failure.get("evidence"), dict) else {}
    if not (code or detail or evidence):
        return []

    lines: list = []
    prefix = "总合流退回（联调任务）" if is_integ_runtime else "总合流退回"
    head = " ".join(part for part in (f"[{code}]" if code else "", detail) if part)
    if head:
        lines.append(f"{prefix}：{head}")
    elif code:
        lines.append(f"{prefix}：[{code}]")

    # 1) Files silently overwritten/removed by the build step.
    overwritten = evidence.get("overwritten_files") or failure.get("overwritten_files") or []
    if isinstance(overwritten, dict):
        overwritten = [overwritten]
    if isinstance(overwritten, list) and overwritten:
        paths: list = []
        diffs: list = []
        for entry in overwritten:
            if isinstance(entry, dict):
                path = str(entry.get("path") or entry.get("file") or "").strip()
                if not path:
                    continue
                paths.append(path)
                exp = str(entry.get("expected_sha256") or entry.get("expected") or "").strip()
                act = str(entry.get("actual_sha256") or entry.get("actual") or "").strip()
                if exp or act:
                    diffs.append(f"{path}（任务提交={exp or '未知'}，构建后={act or '文件缺失'}）")
            elif str(entry or "").strip():
                paths.append(str(entry).strip())
        if paths:
            lines.append(
                "被构建脚本覆写的候选文件："
                + "、".join(dict.fromkeys(paths[:10]))
                + "。修复方向：检查构建脚本是否覆写了任务提交的候选文件，"
                "调整构建脚本或源码/构建产物归属，禁止构建过程改写候选文件。"
            )
        if diffs:
            lines.append("覆写哈希差异：" + "；".join(diffs[:10]))

    # 2) Build / smoke output (error + stderr/stdout tail).
    build_parts: list = []
    bs_candidates: list = []
    bs = evidence.get("build_smoke")
    if isinstance(bs, dict):
        inner = bs.get("evidence") if isinstance(bs.get("evidence"), dict) else {}
        bs_candidates.append((inner, bs))
    elif isinstance(bs, str) and bs.strip():
        bs_candidates.append(({}, {"error": bs}))
    direct_bs = {
        key: evidence.get(key)
        for key in ("error", "stderr", "stdout", "build_smoke_error")
        if evidence.get(key)
    }
    if direct_bs:
        bs_candidates.append((direct_bs, {}))
    for inner, outer in bs_candidates:
        for key in ("error", "stderr", "stdout"):
            value = inner.get(key) if inner.get(key) not in (None, "") else outer.get(key)
            text = _clip_feedback_text(value, limit=2000, max_lines=8)
            if text:
                build_parts.append(f"{key}: {text}")
    if not build_parts:
        bs_detail = str((bs or {}).get("detail") or "").strip() if isinstance(bs, dict) else ""
        if bs_detail:
            build_parts.append(bs_detail[:2000])
    if build_parts:
        lines.append("构建冒烟失败输出：" + " | ".join(dict.fromkeys(build_parts)))

    # 3) Independent QA findings from l2_reports / l2_report / l2_findings.
    raw_findings: list = []
    candidate_task_id = str(task_id or "").strip()

    def _is_cross_scope_finding(value: Any) -> bool:
        return isinstance(value, dict) and bool(
            value.get("cross_scope_upstream")
            or value.get("non_blocking_cross_scope")
        )

    def _collect_findings(value: Any, depth: int = 0) -> None:
        if depth > 4 or len(raw_findings) >= 12:
            return
        if isinstance(value, dict):
            scoped_task = value.get("task_id") or value.get("item_id") or value.get("task")
            if (
                candidate_task_id
                and isinstance(scoped_task, str)
                and scoped_task.strip()
                and scoped_task.strip() != candidate_task_id
            ):
                return
            if "finding" in value and isinstance(value.get("finding"), dict):
                if not _is_cross_scope_finding(value["finding"]) and not _is_cross_scope_finding(value):
                    raw_findings.append(value["finding"])
                return
            if any(k in value for k in ("ac_id", "failing_symbol_or_path", "path", "fix_hint", "suggested_fix", "detail", "evidence")):
                if not _is_cross_scope_finding(value):
                    raw_findings.append(value)
                return
            for key in ("findings",):
                if isinstance(value.get(key), list):
                    for entry in value[key]:
                        _collect_findings(entry, depth + 1)
            for key in ("l2_reports", "l2_report"):
                if key in value:
                    _collect_findings(value[key], depth + 1)
            if not raw_findings:
                for entry in value.values():
                    if isinstance(entry, dict) and "findings" in entry:
                        _collect_findings(entry, depth + 1)
        elif isinstance(value, list):
            for entry in value:
                _collect_findings(entry, depth + 1)

    for key in ("l2_reports", "l2_report", "l2_findings", "findings"):
        if evidence.get(key) is not None:
            _collect_findings(evidence[key])
    seen_findings: set = set()
    finding_lines: list = []
    for finding in raw_findings:
        if not isinstance(finding, dict):
            continue
        if _is_cross_scope_finding(finding):
            continue
        if str(finding.get("result") or "").strip().upper() in {"PASS", "PASSED", "OK"}:
            continue
        ac_id = str(finding.get("ac_id") or finding.get("acceptance_id") or finding.get("ac") or "").strip()
        category = str(
            finding.get("category")
            or finding.get("failure_category")
            or finding.get("defect_type")
            or finding.get("type")
            or ""
        ).strip()
        path = str(
            finding.get("path")
            or finding.get("failing_symbol_or_path")
            or finding.get("file")
            or finding.get("symbol")
            or ""
        ).strip()
        detail_val = (
            finding.get("detail")
            or finding.get("evidence")
            or finding.get("reason")
            or finding.get("message")
            or finding.get("summary")
            or ""
        )
        detail_text = _clip_feedback_text(detail_val, limit=700, max_lines=6)
        fix_val = (
            finding.get("suggested_fix")
            or finding.get("fix_hint")
            or finding.get("suggestion")
            or finding.get("recommended_fix")
            or ""
        )
        fix_text = _clip_feedback_text(fix_val, limit=400, max_lines=4)
        marker = (ac_id, category, path, detail_text[:120], fix_text[:120])
        if marker in seen_findings:
            continue
        seen_findings.add(marker)
        line = f"[{ac_id or '未标注AC'}][{category or '未分类'}][{path or '未标注路径'}] {detail_text}"
        if fix_text:
            line += f"；建议：{fix_text}"
        finding_lines.append(line)
        if len(finding_lines) >= 8:
            break
    if finding_lines:
        lines.append("QA 失败项：\n" + "\n".join(finding_lines))

    # 4) Real-entry failed step/reason.
    real_step = ""
    real_reason = ""

    def _extract_real_entry(obj: Any) -> None:
        nonlocal real_step, real_reason
        if isinstance(obj, dict):
            if obj.get("passed") is True or str(obj.get("result") or "").upper() == "PASS":
                return
            step = (
                obj.get("failed_step")
                or obj.get("step")
                or obj.get("stage")
                or obj.get("step_name")
                or obj.get("action")
                or ""
            )
            reason = (
                obj.get("error")
                or obj.get("reason")
                or obj.get("detail")
                or obj.get("message")
                or obj.get("stderr")
                or obj.get("output")
                or obj.get("failed_reason")
                or ""
            )
            if not real_step and isinstance(step, str) and step.strip():
                real_step = step.strip()
            if not real_reason and str(reason or "").strip():
                real_reason = str(reason).strip()
            # Nested steps list: pull the first failed step.
            for entry in obj.get("steps") or []:
                if not isinstance(entry, dict):
                    continue
                status = str(entry.get("result") or entry.get("status") or "").upper()
                if status in {"FAIL", "FAILED", "ERROR"} or entry.get("ok") is False or entry.get("passed") is False:
                    _extract_real_entry(entry)
                    break
        elif isinstance(obj, str) and obj.strip() and not real_reason:
            real_reason = obj.strip()

    real_entry = (
        evidence.get("real_entry")
        or failure.get("real_entry")
        or evidence.get("release_gate_error")
    )
    _extract_real_entry(real_entry)
    if not real_step:
        real_step = str(
            evidence.get("real_entry_failed_step")
            or evidence.get("real_entry_step")
            or evidence.get("failed_step")
            or ""
        ).strip()
    if not real_reason:
        real_reason = str(
            evidence.get("real_entry_error")
            or evidence.get("real_entry_reason")
            or evidence.get("real_entry_detail")
            or ""
        ).strip()
    if real_step or real_reason:
        lines.append(
            "真实入口（real_entry）失败步骤："
            + (real_step or "未标注步骤")
            + "；原因："
            + (_clip_feedback_text(real_reason, limit=700, max_lines=6) or "见总合流失败详情")
        )

    if not lines:
        return []
    text = "\n".join(str(x) for x in lines if str(x).strip()).strip()
    if len(text) > _TOTAL_REJECTION_FEEDBACK_MAX_CHARS:
        marker = "…"
        budget = _TOTAL_REJECTION_FEEDBACK_MAX_CHARS - len(marker)
        head_len = budget // 2
        tail_len = budget - head_len
        text = text[:head_len] + marker + (text[-tail_len:] if tail_len > 0 else "")
    return _FeedbackTextList([text])


def _render_qa_final_checklist_from_fields(checklist: dict) -> str:
    lines = [
        f"QA-FINAL 终检打回代次：rework_generation={checklist.get('rework_generation')}",
        f"打回原因：{checklist.get('reason') or '（未填写）'}",
    ]
    release_gate_error = checklist.get("release_gate_error")
    if isinstance(release_gate_error, dict) and (
        release_gate_error.get("reason") or release_gate_error.get("detail")
    ):
        lines.append(
            "终检前置门失败（release_gate/real_entry）：原因="
            + str(release_gate_error.get("reason") or "未标注")
            + "；详情="
            + str(release_gate_error.get("detail") or "")
        )
    elif isinstance(release_gate_error, str) and release_gate_error.strip():
        lines.append(
            "终检前置门失败（release_gate/real_entry）："
            + release_gate_error.strip()
        )
    findings = checklist.get("l2_findings") or []
    if findings:
        lines.append("本组终检整改项（必须逐条同时满足，严禁在单组返修中漏改）：")
        for index, finding in enumerate(findings, 1):
            if isinstance(finding, dict):
                parts = [f"{index}."]
                if finding.get("ac_id"):
                    parts.append(f"[{finding['ac_id']}]")
                if finding.get("category"):
                    parts.append(f"[{finding['category']}]")
                if finding.get("path"):
                    parts.append(f"({finding['path']})")
                if finding.get("detail"):
                    parts.append(str(finding["detail"]))
                if finding.get("suggested_fix"):
                    parts.append(f"建议：{finding['suggested_fix']}")
                lines.append(" ".join(parts))
            elif str(finding or "").strip():
                lines.append(f"{index}. {str(finding).strip()}")
    return "\n".join(lines)


def _qa_final_checklist_text(item) -> str:
    if not isinstance(item, dict):
        return ""
    raw = item.get("qa_final_rework_checklist")
    if not raw:
        return ""
    if isinstance(raw, dict):
        text = raw.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
        return _render_qa_final_checklist_from_fields(raw).strip()
    return str(raw).strip()


def _qa_final_checklist_feedback_entry(item) -> str:
    text = _qa_final_checklist_text(item)
    if not text:
        return ""
    if text.startswith(QA_FINAL_REWORK_CHECKLIST_TITLE):
        return text
    return f"{QA_FINAL_REWORK_CHECKLIST_TITLE}\n{text}"


def _prepend_qa_final_checklist(prev_fb: list, item) -> list:
    """Pin the persisted QA-FINAL checklist into ``previous_feedback``.

    Deduplicates by content so a checklist already echoed in ``item["feedback"]``
    is not appended twice (which would bloat the prompt).
    """
    entry = _qa_final_checklist_feedback_entry(item)
    if not entry:
        return prev_fb
    checklist_text = _qa_final_checklist_text(item)
    existing = "\n".join(str(existing_item) for existing_item in prev_fb)
    if checklist_text and checklist_text in existing:
        return prev_fb
    if entry in existing:
        return prev_fb
    prev_fb.insert(0, entry)
    return prev_fb


def _compose_previous_feedback(item, group, *, is_integ_runtime: bool = False):
    """Assemble the ordered live ``previous_feedback`` list and group rejection.

    When the bounded rework ledger exists the feedback is emitted as two
    explicit sections: historical fixed constraints (incl. the previous
    round's passed tests) and the current round's new failures. The
    total-rejection text is deduplicated by completeness so a shorter legacy
    entry never drops the fuller rejection text.
    """
    prev_fb = _feedback_list(item.get("feedback"))
    _prepend_qa_final_checklist(prev_fb, item)
    if item.get("versions"):
        last_checks = item["versions"][-1].get("checks") or []
        for chk in last_checks:
            if chk.get("result") == "FAIL":
                detail_msg = _check_failure_reason(chk)
                prev_fb.append({"source": chk.get("check_id", "CHECK"), "reason": detail_msg})
    rejection = group.get("last_total_rejection") or {}
    extracted = []
    if isinstance(rejection, dict) and rejection:
        item_task_id = str(
            (item.get("source_task_id") if isinstance(item, dict) else "")
            or (item.get("task_id") if isinstance(item, dict) else "")
            or ""
        ).strip()
        extracted = [
            msg for msg in _extract_total_rejection_feedback(
                rejection, is_integ_runtime=is_integ_runtime, task_id=item_task_id
            )
            if msg
        ]
    ledger = item.get(REWORK_LEDGER_KEY) if isinstance(item, dict) else None
    if not isinstance(ledger, dict) or not (ledger.get("rounds") or []):
        ledger = group.get(REWORK_LEDGER_KEY) if isinstance(group, dict) else None
    has_ledger = isinstance(ledger, dict) and bool(
        ledger.get("rounds") or ledger.get("passed_tests")
    )
    if not has_ledger:
        for msg in extracted:
            if not msg:
                continue
            covered = False
            replaced_indices = []
            for idx, existing in enumerate(prev_fb):
                if not isinstance(existing, str):
                    continue
                if msg in existing:
                    covered = True
                    break
                if existing.strip() and existing in msg:
                    replaced_indices.append(idx)
            if covered:
                continue
            for idx in reversed(replaced_indices):
                prev_fb.pop(idx)
            prev_fb.append(msg)
        return prev_fb, rejection
    history = _render_ledger_history_section(item, group=group, exclude_latest=True)
    if history and not any(isinstance(existing, str) and history in existing for existing in prev_fb):
        prev_fb.append(history)
    current_text = "\n".join(str(msg) for msg in extracted).strip()
    if not current_text:
        current_text = "\n".join(
            str(entry) for entry in _feedback_list(item.get("feedback"))
            if str(entry).strip()
        ).strip()
    current_section = _render_ledger_current_failure_section(current_text)
    if current_section and not any(
        isinstance(existing, str) and current_section in existing for existing in prev_fb
    ):
        prev_fb.append(current_section)
    return prev_fb, rejection


def _integ_reference_mentioned_paths(prev_fb, available_paths):
    """Extract file paths/basenames mentioned by previous_feedback generically."""
    parts = []
    for entry in prev_fb or []:
        if isinstance(entry, dict):
            parts.append(str(entry.get("reason") or entry.get("detail") or entry))
        elif entry is not None:
            parts.append(str(entry))
    blob = "\n".join(parts).replace("\\", "/")
    if not blob.strip():
        return set()
    tokens = set()
    for match in _INTEG_REF_PATH_RE.findall(blob):
        token = match.replace("\\", "/").lstrip("./")
        if token:
            tokens.add(token)
    mentioned = set()
    for raw_path in available_paths:
        norm = str(raw_path or "").replace("\\", "/").lstrip("./")
        if not norm:
            continue
        basename = norm.rsplit("/", 1)[-1]
        if norm in blob:
            mentioned.add(norm)
            continue
        if basename and re.search(
            rf"(?<![A-Za-z0-9_./-]){re.escape(basename)}(?![A-Za-z0-9_./-])",
            blob,
        ):
            mentioned.add(norm)
            continue
        for token in tokens:
            if "/" in token and (norm == token or norm.endswith("/" + token)):
                mentioned.add(norm)
                break
    return mentioned


def _apply_integ_reference_budget(
    entries,
    *,
    prev_fb,
    total_budget=None,
    named_cap=None,
    aux_cap=None,
    readonly_reserve=None,
    readonly_cap=None,
):
    """Clamp ``integ_reference.files`` under a strict total char budget.

    Three explicit tiers inside ``budget``:
    1. Files named in previous feedback / QA-FINAL checklist and common main
       entry files keep a high per-file budget (complete/high-budget text);
    2. Read-only JSON consumption surfaces (``*_system.json`` /
       ``generated/*.json`` / ``module_binding.json``) get a guaranteed
       reserve so their ``_summarize_json`` structural summaries always stay
       non-empty even when write-domain files are huge;
    3. Remaining unmentioned write-domain auxiliary files are trimmed to the
       leftover budget with an explicit truncation marker.
    Pure function; no project-specific hardcoding.
    """
    budget = int(total_budget if total_budget is not None else INTEG_REF_TOTAL_CHAR_BUDGET)
    named_limit = int(named_cap if named_cap is not None else INTEG_REF_NAMED_FILE_CHAR_CAP)
    aux_limit = int(aux_cap if aux_cap is not None else INTEG_REF_AUX_FILE_CHAR_CAP)
    reserve_chars = int(
        readonly_reserve
        if readonly_reserve is not None
        else INTEG_REF_READONLY_JSON_RESERVE_CHARS
    )
    readonly_limit = int(
        readonly_cap if readonly_cap is not None else INTEG_REF_READONLY_JSON_FILE_CAP
    )
    normalized = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or "").replace("\\", "/").lstrip("./")
        if not path:
            continue
        raw = entry.get("_full_text")
        if not isinstance(raw, str):
            raw = str(entry.get("text_excerpt") or "")
        base = {key: value for key, value in entry.items() if key != "_full_text"}
        base["path"] = path
        normalized.append({
            "entry": base,
            "text": raw,
            "path": path,
            "write_domain": bool(entry.get("write_domain")),
            "overlaid": entry.get("source") == "previous_rejected_version",
        })
    mentioned = _integ_reference_mentioned_paths(
        prev_fb, [entry["path"] for entry in normalized]
    )
    for idx, entry in enumerate(normalized):
        basename = entry["path"].rsplit("/", 1)[-1].lower()
        explicit = entry["path"] in mentioned
        main_entry = basename in INTEG_REF_MAIN_ENTRY_BASENAMES
        entry["explicit"] = explicit
        entry["main_entry"] = main_entry
        entry["priority"] = bool(explicit or main_entry)
        entry["readonly_json"] = bool(
            entry["path"].lower().endswith(".json")
            and not entry["write_domain"]
            and not entry["overlaid"]
        )
        entry["index"] = idx

    explicit_entries = [entry for entry in normalized if entry["explicit"]]
    main_entries = [
        entry for entry in normalized
        if not entry["explicit"] and entry["main_entry"]
    ]
    tier1 = explicit_entries + main_entries
    tier2 = [
        entry for entry in normalized
        if not entry["priority"] and entry["readonly_json"]
    ]
    tier3 = [
        entry for entry in normalized
        if not entry["priority"] and not entry["readonly_json"]
    ]

    # Tier 2: guaranteed read-only JSON structural summary reserve.
    tier2_caps = {}
    tier2_used = 0
    if tier2:
        tier2_wants = [min(len(entry["text"]), readonly_limit) for entry in tier2]
        want_total = sum(tier2_wants)
        if tier1 or tier3:
            tier2_budget = min(reserve_chars, budget, want_total)
        else:
            tier2_budget = min(budget, want_total)
        caps = _integ_allocate_excerpt_caps(tier2_wants, tier2_budget)
        for entry, cap in zip(tier2, caps):
            tier2_caps[entry["index"]] = int(cap)
        tier2_used = sum(tier2_caps.values())

    # Tier 1 + 3: named/main-entry first, then remaining auxiliaries.
    rest = tier1 + tier3
    remaining = max(0, budget - tier2_used)
    base_floors = [
        min(len(entry["text"]), INTEG_REF_PRIORITY_FLOOR_CHARS)
        for entry in rest
    ]
    floor_total = sum(base_floors)
    floor_scale = 1.0
    if floor_total > remaining and floor_total > 0:
        floor_scale = (remaining / floor_total) if remaining > 0 else 0.0
    floors = []
    for base_floor_val in base_floors:
        if base_floor_val <= 0 or remaining <= 0:
            floors.append(0)
        elif floor_scale < 1.0:
            floors.append(min(base_floor_val, max(1, int(base_floor_val * floor_scale))))
        else:
            floors.append(base_floor_val)
    rest_caps = {}
    rest_remaining = remaining
    for pos, entry in enumerate(rest):
        later_floor = sum(floors[pos + 1:])
        available = max(0, rest_remaining - later_floor)
        desired = named_limit if entry["priority"] else aux_limit
        cap = min(len(entry["text"]), desired, available)
        rest_caps[entry["index"]] = int(cap)
        rest_remaining -= int(cap)

    tier2_indices = set(tier2_caps)
    ordered = tier1 + tier2 + tier3
    result = []
    for entry in ordered:
        idx = entry["index"]
        if idx in tier2_indices:
            cap = tier2_caps[idx]
            marker = INTEG_REF_READONLY_JSON_TRUNCATION_MARKER
        else:
            cap = rest_caps.get(idx, 0)
            marker = (
                INTEG_REF_NAMED_TRUNCATION_MARKER
                if entry["explicit"]
                else INTEG_REF_AUX_TRUNCATION_MARKER
            )
        text = entry["text"]
        if not text or cap <= 0:
            # 绝不向模型塞入 0 字符空壳占位。
            continue
        base = dict(entry["entry"])
        had_truncated = bool(base.get("truncated"))
        prev_text_chars = base.get("text_chars")
        if len(text) <= cap:
            excerpt = text
            if not had_truncated:
                base.pop("truncated", None)
            elif prev_text_chars is not None:
                base["text_chars"] = prev_text_chars
        else:
            if cap > len(marker):
                excerpt = text[: cap - len(marker)] + marker
            else:
                excerpt = text[:cap]
            base["truncated"] = True
            try:
                prev_chars = int(prev_text_chars or 0)
            except (TypeError, ValueError):
                prev_chars = 0
            base["text_chars"] = max(prev_chars, len(text))
        base["text_excerpt"] = excerpt
        result.append(base)
    return result


def _sanitize_feedback_for_prompt(prev_fb):
    """Strip platform-internal worktree paths from the prompt copy of feedback.

    Persisted item feedback may predate output sanitization (e.g. legacy
    preflight failures with absolute verify-worktree paths). The producer must
    still see the relative candidate path and failure detail, never the
    platform's internal worktree location.
    """
    def _clean(value):
        if not isinstance(value, str):
            return value
        try:
            from .total_verify import sanitize_internal_build_paths

            return sanitize_internal_build_paths(value)
        except Exception:
            return value

    out = []
    for entry in prev_fb or []:
        if isinstance(entry, str):
            out.append(_clean(entry))
        elif isinstance(entry, dict):
            item = dict(entry)
            for key in ("reason", "detail", "text"):
                if isinstance(item.get(key), str):
                    item[key] = _clean(item[key])
            out.append(item)
        else:
            out.append(entry)
    return out


def _decode_candidate_version_files(version, blob_store=None) -> list:
    """Decode one artifact version's candidate files for rework context/diff."""
    decoded = []
    for pf in (version or {}).get("files") or []:
        if not isinstance(pf, dict) or not isinstance(pf.get("path"), str):
            continue
        path = str(pf["path"]).replace("\\", "/").lstrip("./")
        if not path:
            continue
        entry = {
            "path": path,
            "sha256": str(pf.get("sha256") or ""),
            "text": None,
            "binary": False,
            "chars": 0,
        }
        try:
            raw = _svc().artifact_bytes(pf, blob_store=blob_store)
            text = raw.decode("utf-8")
            if "\x00" in text:
                raise UnicodeDecodeError("utf-8", raw, 0, 1, "nul")
            entry["text"] = text
            entry["chars"] = len(text)
        except UnicodeDecodeError:
            entry["binary"] = True
            entry["chars"] = int(pf.get("bytes") or 0)
        except Exception:
            entry["binary"] = True
            try:
                entry["chars"] = int(
                    pf.get("bytes")
                    or len(_svc().artifact_bytes(pf, blob_store=blob_store))
                )
            except Exception:
                entry["chars"] = 0
        decoded.append(entry)
    return decoded


def _previous_candidate_failed_files(prev_version, candidate_paths) -> list:
    """Map previous-version failing checks onto candidate artifact files."""
    try:
        from .total_verify import extract_failed_candidate_files, match_failed_candidate_path
    except Exception:
        return []
    found: list = []

    def add_values(value):
        if isinstance(value, str):
            mapped = match_failed_candidate_path(value, candidate_paths)
            if mapped and mapped not in found:
                found.append(mapped)
        elif isinstance(value, (list, tuple)):
            for item in value:
                add_values(item)

    def add_text(text):
        if not isinstance(text, str) or not text.strip():
            return
        for mapped in extract_failed_candidate_files(text, candidate_paths):
            if mapped not in found:
                found.append(mapped)

    for chk in (prev_version or {}).get("checks") or []:
        if not isinstance(chk, dict):
            continue
        if str(chk.get("result") or "").upper() == "PASS":
            continue
        add_values(chk.get("files"))
        add_values(chk.get("target_files"))
        evidence = chk.get("evidence")
        if isinstance(evidence, dict):
            for key in ("files", "failed_files", "target_files"):
                add_values(evidence.get(key))
            add_text(evidence.get("error"))
            details = evidence.get("details")
            if isinstance(details, dict):
                for key in ("files", "failed_files", "target_files"):
                    add_values(details.get(key))
        add_text(chk.get("detail"))
        add_text(_check_failure_reason(chk))
    return found


def _build_previous_rejected_candidate_context(
    prev_version,
    prior_version,
    prev_fb,
    candidate_paths,
    *,
    blob_store=None,
    base_repo=None,
    base_ref=None,
    full_budget=None,
    diff_budget=None,
) -> Optional[dict]:
    """Build a bounded, complete rework context for the previous rejected candidate.

    Failed candidates are emphasized: every file named by the failing checks
    keeps its complete text regardless of the full-content budget; mentioned
    files and main entry files are next; remaining files are included in full
    while the budget allows and otherwise listed in the summary with their diff
    against the previous round / baseline head. Never includes internal
    worktree paths or read-only inputs (only files already submitted in the
    previous candidate version).
    """
    if not isinstance(prev_version, dict) or not prev_version.get("files"):
        return None
    full_limit = int(
        full_budget if full_budget is not None else INTEG_REWORK_FULL_FILES_CHAR_BUDGET
    )
    diff_limit = int(
        diff_budget if diff_budget is not None else INTEG_REWORK_DIFF_CHAR_BUDGET
    )
    decoded = _decode_candidate_version_files(prev_version, blob_store=blob_store)
    if not decoded:
        return None
    all_paths = [entry["path"] for entry in decoded]
    known = [
        str(path).replace("\\", "/").lstrip("./")
        for path in (candidate_paths or [])
        if str(path or "").strip()
    ]
    known = [path for path in known if path in set(all_paths)] or list(all_paths)
    failed = _previous_candidate_failed_files(prev_version, known)
    mentioned = _integ_reference_mentioned_paths(prev_fb, known) - set(failed)

    def _is_main(path: str) -> bool:
        return path.rsplit("/", 1)[-1].lower() in INTEG_REF_MAIN_ENTRY_BASENAMES

    ordered: list = []
    added: set = set()

    def _push(entry: dict) -> None:
        if entry["path"] not in added:
            ordered.append(entry)
            added.add(entry["path"])

    for path in failed:
        for entry in decoded:
            if entry["path"] == path:
                _push(entry)
                break
    for entry in decoded:
        if entry["path"] in mentioned:
            _push(entry)
    for entry in decoded:
        if _is_main(entry["path"]):
            _push(entry)
    for entry in decoded:
        _push(entry)

    used = 0
    full_files: list = []
    summaries: list = []
    for entry in ordered:
        is_failed = entry["path"] in failed
        summary = {
            "path": entry["path"],
            "sha256": entry["sha256"],
            "chars": int(entry.get("chars") or 0),
            "included": "binary" if entry["binary"] else "omitted",
            "failed": is_failed,
            "mentioned": entry["path"] in mentioned,
            "main_entry": _is_main(entry["path"]),
        }
        if not entry["binary"]:
            text = entry.get("text") or ""
            if is_failed or used + len(text) <= full_limit:
                summary["included"] = "full"
                full_files.append({
                    "path": entry["path"],
                    "sha256": entry["sha256"],
                    "chars": len(text),
                    "text": text,
                })
                used += len(text)
        summaries.append(summary)

    prev_text_map = {
        entry["path"]: entry.get("text") or ""
        for entry in decoded
        if not entry["binary"]
    }
    base_label = "none"
    old_text_map: Dict[str, str] = {}
    base_commit = None
    previous_version_no = None
    previous_sha = ""
    if isinstance(prior_version, dict) and prior_version.get("files"):
        base_label = "previous_version"
        previous_version_no = prior_version.get("version")
        previous_sha = str(prior_version.get("sha256") or "")
        for entry in _decode_candidate_version_files(prior_version, blob_store=blob_store):
            if not entry["binary"]:
                old_text_map[entry["path"]] = entry.get("text") or ""
    elif base_repo is not None:
        base_label = "total_head"
        base_commit = str(base_ref or "") or None
        for path in prev_text_map:
            try:
                fp = Path(base_repo) / path
                if fp.is_file() and not fp.is_symlink():
                    old_text_map[path] = fp.read_text(encoding="utf-8")
            except Exception:
                continue

    changed_paths: list = []
    unchanged_paths: list = []
    diff_chunks: list = []
    diff_chars = 0
    diff_truncated = False
    if base_label != "none":
        for path in sorted(set(prev_text_map) | set(old_text_map)):
            new_text = prev_text_map.get(path, "")
            old_text = old_text_map.get(path, "")
            if new_text == old_text:
                unchanged_paths.append(path)
                continue
            changed_paths.append(path)
            chunk = "".join(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"a/{path}",
                    tofile=f"b/{path}",
                    n=3,
                )
            )
            if not chunk:
                continue
            remaining = diff_limit - diff_chars
            if remaining <= 0:
                diff_truncated = True
                continue
            if len(chunk) > remaining:
                marker = "\n...[diff truncated for context budget]...\n"
                keep = max(0, remaining - len(marker))
                chunk = chunk[:keep] + marker
                diff_truncated = True
            diff_chunks.append(chunk)
            diff_chars += len(chunk)
            if diff_truncated and diff_chars >= diff_limit:
                continue

    return {
        "version": prev_version.get("version"),
        "sha256": prev_version.get("sha256"),
        "generation": prev_version.get("generation"),
        "failed_files": failed,
        "files": summaries,
        "full_files": full_files,
        "full_files_chars_used": used,
        "full_files_char_budget": full_limit,
        "diff_summary": {
            "base": base_label,
            "previous_version": previous_version_no,
            "previous_sha256": previous_sha,
            "base_commit": base_commit,
            "changed_paths": changed_paths,
            "unchanged_paths": unchanged_paths,
            "diff": "".join(diff_chunks),
            "diff_chars": diff_chars,
            "truncated": diff_truncated,
        },
    }


def _filter_compile_warnings_for_task(ctx, task_id) -> None:
    """Drop compile warnings explicitly attributed to a different task id."""
    if not isinstance(ctx, dict):
        return
    warnings = ctx.get("acceptance_contract_compile_warnings")
    if not isinstance(warnings, list) or not warnings:
        return
    tid = str(task_id or "").strip()
    filtered = []
    for warning in warnings:
        if isinstance(warning, dict):
            other = str(warning.get("task_id") or "").strip()
            if tid and other and other != tid:
                continue
        filtered.append(warning)
    ctx["acceptance_contract_compile_warnings"] = filtered


def _integ_acceptance_brief(ctx) -> str:
    """Short acceptance-contract pointer for INTEG without duplicating AC text.

    The full criteria already travel in the user payload
    (``context["acceptance_criteria"]`` / ``context["acceptance_items"]``), so
    the system prompt only references them by id/count.
    """
    items = ctx.get("acceptance_items") if isinstance(ctx.get("acceptance_items"), list) else []
    if items:
        ids = [
            str(item.get("ac_id"))
            for item in items
            if isinstance(item, dict) and item.get("ac_id")
        ]
        return (
            "\n【验收契约】以用户载荷 context.acceptance_items 中的 "
            f"{len(items)} 条验收条款为准（{', '.join(ids[:8])}）；"
            "系统提示不重复粘贴条款原文。\n"
        )
    acs = ctx.get("acceptance_criteria") if isinstance(ctx.get("acceptance_criteria"), list) else []
    if acs:
        ids = [
            str(item.get("ac_id"))
            for item in acs
            if isinstance(item, dict) and item.get("ac_id")
        ]
        return (
            "\n【验收契约】以用户载荷 context.acceptance_criteria 中的 "
            f"{len(acs)} 条验收条款为准（{', '.join(ids[:8])}）；"
            "系统提示不重复粘贴条款原文。\n"
        )
    return ""


def _supports_incremental_rework(task_kind, is_integ_runtime: bool, item: dict) -> bool:
    """判断本轮返工是否允许增量提交（仅返回修改文件，未改写域文件自动继承）。

    - INTEG-RUNTIME：任意历史版本返工均开启（非 rebuild_sys）。
    - 多文件 SYS / ART：上一版在写域内至少包含 2 个文件且非 rebuild_sys 时开启，
      防止单文件微调返工整包重抄撞 max_tokens。
    """
    versions = item.get("versions") or []
    if not versions:
        return False
    if (item.get("claim") or {}).get("strategy") == "rebuild_sys":
        return False
    if is_integ_runtime:
        return True
    if task_kind not in (TaskKind.SYS, TaskKind.ART):
        return False
    write_scope = item.get("write_scope") or []
    prev_files = versions[-1].get("files") or []
    allowed_prev = [
        pf for pf in prev_files
        if isinstance(pf, dict) and isinstance(pf.get("path"), str)
        and is_path_allowed(str(pf["path"]).replace("\\", "/").lstrip("./"), write_scope)
    ]
    return len(allowed_prev) >= 2


def _merge_incremental_rework_files(
    result: dict,
    prev_files: list,
    write_scope: list,
    *,
    blob_store=None,
    label: str = "返工",
) -> dict:
    """将 AI 增量返工返回的修改文件与上一版未改动写域文件合并。"""
    if not isinstance(result, dict):
        return result
    returned_files = list(result.get("files") or [])
    returned_paths = {
        str(e.get("path") or "").replace("\\", "/").lstrip("./")
        for e in returned_files
        if isinstance(e, dict) and isinstance(e.get("path"), str)
    }
    delete_paths = {
        str(p).replace("\\", "/").lstrip("./")
        for p in (result.get("delete_paths") or [])
        if isinstance(p, str)
    }
    carried = []
    for pf in (prev_files or []):
        if not isinstance(pf, dict) or not pf.get("path"):
            continue
        norm_p = str(pf["path"]).replace("\\", "/").lstrip("./")
        if norm_p in returned_paths or norm_p in delete_paths:
            continue
        if not is_path_allowed(norm_p, write_scope):
            continue
        try:
            raw_b = _svc().artifact_bytes(pf, blob_store=blob_store)
        except Exception:
            continue
        try:
            text_val = raw_b.decode("utf-8")
            if "\x00" in text_val:
                raise UnicodeDecodeError("utf-8", raw_b, 0, 1, "nul")
            carried.append({"path": norm_p, "content": text_val})
        except UnicodeDecodeError:
            import base64 as _b64
            carried.append({
                "path": norm_p,
                "base64": _b64.b64encode(raw_b).decode("ascii"),
            })
        returned_paths.add(norm_p)
    if not carried:
        return result
    merged = dict(result)
    merged["files"] = returned_files + carried
    logger.info(
        "%s增量合并：AI 返回 %d 个修改文件，自动继承上一版 %d 个未改动文件。",
        label,
        len(returned_files),
        len(carried),
    )
    return merged


def _lean_verify_enabled() -> bool:
    return str(os.environ.get("SE_EXEC_LEAN_VERIFY") or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _is_tier1_lean_item(
    item: dict,
    task: Any,
    *,
    is_integ_runtime: bool,
    is_bootstrap_tech: bool,
) -> bool:
    """Lean physical-only review skip; never skips items holding a checklist."""
    return (
        _lean_verify_enabled()
        and task is not None
        and not item.get("derived")
        and not item.get("qa_final_rework_checklist")
        and task.kind in (TaskKind.ART, TaskKind.AUD, TaskKind.NAR)
        and not is_integ_runtime
        and not is_bootstrap_tech
    )


def _deterministic_scaffold_rework_context(item: dict) -> bool:
    """True when TECH-001 is being re-produced after a prior attempt or rejection.

    The deterministic Web scaffold ignores ``previous_feedback`` and always emits the
    exact same bytes, so re-running it on rework can never converge (identical SHA ->
    same rejection -> convergence hard stop). First-pass dispatch guidance may live in
    both ``guidance_notes`` and ``feedback``; only prior versions, rejection counters/
    fingerprints, or feedback outside the initial guidance count as rework and must go
    through the feedback-aware LLM producer instead.
    """
    if not isinstance(item, dict):
        return False
    if item.get("versions"):
        return True
    for key in ("god_reject_count", "machine_gap_count", "autorun_retry_count"):
        try:
            if int(item.get(key) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    if item.get("failure_fingerprints"):
        return True
    guidance = set(_feedback_list(item.get("guidance_notes")))
    return any(entry not in guidance for entry in _feedback_list(item.get("feedback")))


_ANCHOR_GENERIC_TOKENS = frozenset({
    "art", "shared", "common", "base", "set", "ui", "char", "asset", "assets",
    "world", "scn", "reg", "main", "default", "style", "kit", "pack",
})
_SVG_HEX_COLOR_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_SVG_STROKE_W_RE = re.compile(r'stroke-width\s*=\s*["\']([^"\']+)["\']')
_SVG_VIEWBOX_RE = re.compile(r'viewBox\s*=\s*["\']([^"\']+)["\']')


def _bundle_tree_path(bundle, req_id) -> str:
    if not bundle or not req_id:
        return ""
    rid = str(req_id).strip()
    for disc in ("system", "narrative", "art", "audio"):
        reqs = getattr(bundle, f"{disc}_requirements", None)
        for d in (getattr(reqs, "stage_deliverables", None) or []):
            if str(getattr(d, "req_id", "") or "").strip() == rid:
                raw = str(getattr(d, "tree_path", "") or "").strip()
                return raw.replace("\\", "/").strip("/") if raw else ""
    return ""


def _tree_tokens(text) -> set[str]:
    if not text:
        return set()
    return {
        tok
        for tok in re.split(r"[^a-z0-9]+", str(text).lower())
        if len(tok) >= 3 and tok not in _ANCHOR_GENERIC_TOKENS and not tok.isdigit()
    }


def _collect_style_anchor_reference(
    repo,
    *,
    current_task_id: str = "",
    reuse_group: str = "",
    tree_path: str = "",
    max_bytes: int = 4096,
):
    """Extract compact read-only style anchor excerpts from already-merged ART dirs."""
    if repo is None:
        return None
    try:
        art_root = Path(repo) / "game" / "assets" / "art"
        if not art_root.is_dir():
            return None
        cur_slug = str(current_task_id or "").strip().lower()
        rg_norm = str(reuse_group or "").strip().lower()
        tp_tokens = _tree_tokens(tree_path)
        candidates = []
        for entry in sorted(art_root.iterdir()):
            if not entry.is_dir():
                continue
            dname = entry.name.lower()
            if cur_slug and dname == cur_slug:
                continue
            idx_path = entry / "index.yaml"
            idx_text = ""
            if idx_path.is_file():
                try:
                    idx_text = idx_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    idx_text = ""
            score = 0
            reason = ""
            if rg_norm and rg_norm in idx_text.lower():
                score = 30
                reason = "reuse_group"
            elif tp_tokens and (tp_tokens & _tree_tokens(dname)):
                score = 20
                reason = "tree_path"
            elif any(tag in dname for tag in ("art-sys-001", "art-sys004", "shared", "common", "base")):
                score = 10
                reason = "base_anchor"
            if score > 0:
                candidates.append((score, reason, entry, idx_text))
        if not candidates:
            return None
        candidates.sort(key=lambda x: (-x[0], x[2].name.lower()))
        _score, match_reason, anchor_dir, idx_text = candidates[0]
        svg_files = sorted(anchor_dir.rglob("*.svg"))[:4]
        palette: list[str] = []
        strokes: list[str] = []
        viewboxes: list[str] = []
        svg_excerpts = []
        for sf in svg_files:
            try:
                content = sf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for c in _SVG_HEX_COLOR_RE.findall(content):
                cu = c.upper()
                if cu not in palette:
                    palette.append(cu)
            for sw in _SVG_STROKE_W_RE.findall(content):
                if sw not in strokes:
                    strokes.append(sw)
            for vb in _SVG_VIEWBOX_RE.findall(content):
                if vb not in viewboxes:
                    viewboxes.append(vb)
            if len(svg_excerpts) < 2:
                svg_excerpts.append({
                    "path": sf.relative_to(Path(repo)).as_posix(),
                    "excerpt": content[:700],
                })
        anchor = {
            "anchor_dir": anchor_dir.relative_to(Path(repo)).as_posix(),
            "match_reason": match_reason,
            "index_excerpt": idx_text[:1200],
            "svg_palette": palette[:16],
            "svg_stroke_widths": strokes[:8],
            "svg_viewboxes": viewboxes[:6],
            "svg_excerpts": svg_excerpts,
        }
        # Enforce compact max_bytes ceiling (UTF-8 JSON).
        while len(json.dumps(anchor, ensure_ascii=False).encode("utf-8")) > max_bytes:
            if anchor["svg_excerpts"] and len(anchor["svg_excerpts"][-1]["excerpt"]) > 120:
                anchor["svg_excerpts"][-1]["excerpt"] = anchor["svg_excerpts"][-1]["excerpt"][:-120]
            elif len(anchor["index_excerpt"]) > 120:
                anchor["index_excerpt"] = anchor["index_excerpt"][:-120]
            elif len(anchor["svg_excerpts"]) > 1:
                anchor["svg_excerpts"].pop()
            else:
                anchor["index_excerpt"] = anchor["index_excerpt"][:200]
                if anchor["svg_excerpts"]:
                    anchor["svg_excerpts"][0]["excerpt"] = anchor["svg_excerpts"][0]["excerpt"][:120]
                break
        return anchor
    except Exception:
        return None


def _inspect_wav_telemetry(files, root: Path):
    """Fast 0-token stdlib wave+struct check for materialized .wav files."""
    wav_entries = [f for f in (files or []) if str(f.get("path") or "").lower().endswith(".wav")]
    if not wav_entries:
        return None
    items = []
    warnings = []
    for entry in wav_entries:
        rel_path = str(entry.get("path") or "")
        wav_path = root / rel_path
        info = {
            "path": rel_path,
            "valid": False,
            "channels": 0,
            "sample_rate": 0,
            "sample_width": 0,
            "duration_sec": 0.0,
            "peak_abs": 0.0,
            "is_silent": True,
            "onset_silence_ms": None,
            "warnings": [],
        }
        try:
            with wave.open(str(wav_path), "rb") as wf:
                channels = int(wf.getnchannels())
                sampwidth = int(wf.getsampwidth())
                framerate = int(wf.getframerate())
                nframes = int(wf.getnframes())
                if channels <= 0 or framerate <= 0 or sampwidth not in (1, 2, 3, 4):
                    info["warnings"].append("invalid_wav_header")
                else:
                    info["valid"] = True
                    info["channels"] = channels
                    info["sample_rate"] = framerate
                    info["sample_width"] = sampwidth
                    duration_sec = nframes / float(framerate)
                    info["duration_sec"] = round(duration_sec, 4)
                    read_frames = min(nframes, max(framerate * 2, 1), 200000)
                    raw = wf.readframes(read_frames) if read_frames > 0 else b""
                    frame_bytes = channels * sampwidth
                    actual_frames = len(raw) // frame_bytes if frame_bytes > 0 else 0
                    peak_abs = 0.0
                    onset_frame = None
                    thresh = 0.005
                    if actual_frames > 0:
                        if sampwidth == 1:
                            samples = struct.unpack(f"<{actual_frames * channels}B", raw[:actual_frames * frame_bytes])
                            scale = 128.0
                            for fi in range(actual_frames):
                                base = fi * channels
                                fpeak = max(abs(samples[base + c] - 128) for c in range(channels)) / scale
                                if fpeak > peak_abs:
                                    peak_abs = fpeak
                                if onset_frame is None and fpeak >= thresh:
                                    onset_frame = fi
                        elif sampwidth == 2:
                            samples = struct.unpack(f"<{actual_frames * channels}h", raw[:actual_frames * frame_bytes])
                            scale = 32768.0
                            for fi in range(actual_frames):
                                base = fi * channels
                                fpeak = max(abs(samples[base + c]) for c in range(channels)) / scale
                                if fpeak > peak_abs:
                                    peak_abs = fpeak
                                if onset_frame is None and fpeak >= thresh:
                                    onset_frame = fi
                        elif sampwidth == 4:
                            samples = struct.unpack(f"<{actual_frames * channels}i", raw[:actual_frames * frame_bytes])
                            scale = 2147483648.0
                            for fi in range(actual_frames):
                                base = fi * channels
                                fpeak = max(abs(samples[base + c]) for c in range(channels)) / scale
                                if fpeak > peak_abs:
                                    peak_abs = fpeak
                                if onset_frame is None and fpeak >= thresh:
                                    onset_frame = fi
                        else:  # 24-bit signed LE
                            scale = 8388608.0
                            mv = memoryview(raw)
                            for fi in range(actual_frames):
                                base = fi * frame_bytes
                                fpeak = 0.0
                                for c in range(channels):
                                    off = base + c * 3
                                    val = int.from_bytes(mv[off:off + 3], "little", signed=True)
                                    amp = abs(val) / scale
                                    if amp > fpeak:
                                        fpeak = amp
                                if fpeak > peak_abs:
                                    peak_abs = fpeak
                                if onset_frame is None and fpeak >= thresh:
                                    onset_frame = fi
                    info["peak_abs"] = round(peak_abs, 4)
                    info["is_silent"] = peak_abs < 1e-4
                    if onset_frame is not None:
                        info["onset_silence_ms"] = round((onset_frame / float(framerate)) * 1000.0, 2)
                    if duration_sec < 0.03:
                        info["warnings"].append("duration_too_short")
                    if info["is_silent"]:
                        info["warnings"].append("silent_waveform")
                    elif info["onset_silence_ms"] is not None and info["onset_silence_ms"] > 150.0:
                        info["warnings"].append("leading_silence_high")
        except (wave.Error, EOFError, struct.error, OSError):
            info["warnings"].append("invalid_wav_header")
        for w in info["warnings"]:
            warnings.append(f"{rel_path}: {w}")
        items.append(info)
    passed = all(it["valid"] and not it["is_silent"] and it["duration_sec"] >= 0.03 for it in items)
    return {
        "schema_version": "AUDIO.WAVEFORM.v1",
        "wav_count": len(items),
        "files": items,
        "warnings": warnings,
        "passed": passed,
    }


_SVG_GRAPHIC_TAGS = frozenset({
    "path", "rect", "circle", "ellipse", "polygon",
    "polyline", "line", "text", "g", "image",
})


def _svg_local_tag(tag: str) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _inspect_svg_telemetry(files, root: Path):
    """Fast 0-token stdlib XML sanity check for materialized .svg files."""
    svg_entries = [f for f in (files or []) if str(f.get("path") or "").lower().endswith(".svg")]
    if not svg_entries:
        return None
    items = []
    warnings = []
    for entry in svg_entries:
        rel_path = str(entry.get("path") or "")
        svg_path = root / rel_path
        info = {
            "path": rel_path,
            "valid": False,
            "bytes": 0,
            "graphic_elements": 0,
            "warnings": [],
        }
        try:
            raw = svg_path.read_bytes()
            info["bytes"] = len(raw)
            if len(raw) <= 60:
                info["warnings"].append("svg_too_small")
            elem = ET.fromstring(raw.decode("utf-8", errors="strict"))
            if _svg_local_tag(elem.tag) != "svg":
                info["warnings"].append("root_not_svg")
            else:
                graphic_count = sum(
                    1
                    for node in elem.iter()
                    if node is not elem and _svg_local_tag(node.tag) in _SVG_GRAPHIC_TAGS
                )
                info["graphic_elements"] = graphic_count
                if graphic_count < 1:
                    info["warnings"].append("no_graphic_elements")
            info["valid"] = not info["warnings"]
        except (ET.ParseError, UnicodeDecodeError, OSError):
            info["warnings"].append("invalid_svg_xml")
        for w in info["warnings"]:
            warnings.append(f"{rel_path}: {w}")
        items.append(info)
    passed = all(it["valid"] for it in items)
    detail = f"已校验 {len(items)} 个 SVG 文件"
    if warnings:
        detail += "；告警：" + "；".join(warnings)
    return {
        "check_id": "ART.SVG.PHYSICAL.v1",
        "result": "PASS" if passed else "FAIL",
        "detail": detail,
        "evidence": {
            "schema_version": "ART.SVG.PHYSICAL.v1",
            "svg_count": len(items),
            "files": items,
            "warnings": warnings,
            "passed": passed,
        },
    }


class _ServiceProduceMixin:
    """Task production, AI review, R-03 bounded repair rounds, failure persistence, and claim heartbeat."""

    def _integ_preflight_build_smoke_check(
        self,
        session,
        bundle,
        group,
        item,
        published_plan,
        version,
        candidate_files,
    ):
        """Run total-merger build+smoke before INTEG approval; returns check dict or None."""
        if bool(getattr(self, "force_mock", False)):
            return None
        task_id = str(item.get("task_id") or "")
        if not is_integ_task(task_id):
            return None
        merger = self._get_total_merger()
        if merger is None:
            return None
        try:
            from .total_verify import (
                extract_failed_candidate_files,
                match_failed_candidate_path,
                run_integ_preflight_build_smoke,
            )

            project_id = session.project_id
            spec_version = session.spec_version
            repo = merger.repo_path(project_id, spec_version)
            if not (repo / ".git").exists():
                return None
            partial_artifact = {
                "artifact_id": task_id,
                "version": version,
                "sha256": stable_json_sha256(
                    {
                        str(entry.get("path")): str(entry.get("sha256"))
                        for entry in candidate_files
                        if isinstance(entry, dict)
                    }
                ),
                "files": list(candidate_files),
            }
            group_entry = {
                "group_id": str(group.get("group_id") or "TG-INTEG-RUNTIME"),
                "group_kind": "integration",
                "gdd_ref": "",
                "task_ids": [task_id],
                "item_policies": {
                    task_id: {"write_scope": list(item.get("write_scope") or [])}
                },
                "v6": copy.deepcopy(group.get("v6")) if isinstance(group.get("v6"), dict) else {},
            }
            remove_paths: list = []
            try:
                new_paths = {
                    str(entry.get("path"))
                    for entry in candidate_files
                    if isinstance(entry, dict) and entry.get("path")
                }
                other_owned: set = set()
                for other in merger.store.list_packages(project_id, spec_version):
                    if str(other.get("status") or "") != "MERGED":
                        continue
                    receipt = other.get("receipt") or {}
                    owned = set((receipt.get("tree_files") or {}).keys()) - set(
                        receipt.get("managed_outputs") or []
                    )
                    if str(other.get("group_id") or "") == group_entry["group_id"]:
                        remove_paths.extend(sorted(owned - new_paths))
                    else:
                        other_owned |= owned
                remove_paths = [p for p in remove_paths if p not in other_owned]
            except Exception:
                remove_paths = []
            result = run_integ_preflight_build_smoke(
                merger._manager,
                merger._git(project_id, spec_version),
                merger._verify_root(project_id, spec_version),
                session,
                bundle,
                group_entry=group_entry,
                artifacts={task_id: partial_artifact},
                blob_store=getattr(self.remote, "blob_store", None),
                published_plan=published_plan,
                attempt=version,
                remove_paths=remove_paths,
            )
            if isinstance(result, dict) and isinstance(result.get("check"), dict):
                candidate_paths = sorted(
                    {
                        str(entry.get("path") or "").replace("\\", "/").lstrip("./")
                        for entry in candidate_files
                        if isinstance(entry, dict) and entry.get("path")
                    }
                )
                check = result["check"]
                evidence = (
                    check.get("evidence")
                    if isinstance(check.get("evidence"), dict)
                    else {}
                )
                raw_files: list = []
                for source in (check.get("files"), check.get("target_files")):
                    if isinstance(source, (list, tuple)):
                        raw_files.extend(source)
                for key in ("failed_files", "files", "target_files"):
                    source = evidence.get(key)
                    if isinstance(source, (list, tuple)):
                        raw_files.extend(source)
                mapped: list = []
                for raw_path in raw_files:
                    matched = match_failed_candidate_path(raw_path, candidate_paths)
                    if matched and matched not in mapped:
                        mapped.append(matched)
                if not mapped and str(check.get("result") or "").upper() != "PASS":
                    failure_text = "\n".join(
                        [
                            str(check.get("detail") or ""),
                            str(evidence.get("error") or ""),
                            str((evidence.get("build_smoke") or {}).get("detail") or ""),
                        ]
                    )
                    mapped = extract_failed_candidate_files(failure_text, candidate_paths)
                if isinstance(check.get("evidence"), dict):
                    check["evidence"]["files"] = list(mapped)
                    check["evidence"]["failed_files"] = list(mapped)
                    check["evidence"]["target_files"] = list(mapped)
                check["files"] = list(mapped)
                check["target_files"] = list(mapped)
                return result["check"]
            return None
        except Exception as exc:
            logger.warning(
                "INTEG 联调期 build+smoke 预检异常，按失败门禁处理 [project=%s task=%s]: %s",
                getattr(session, "project_id", ""),
                task_id,
                exc,
            )
            return {
                "check_id": "INTEG.BUILD.SMOKE.v1",
                "result": "FAIL",
                "detail": f"INTEG 联调期 build+smoke 预检异常：{type(exc).__name__}: {exc}",
                "evidence": {
                    "error": f"{type(exc).__name__}: {exc}",
                    "check_id": "INTEG.BUILD.SMOKE.v1",
                },
            }

    def _produce(self, session, bundle, group, item, budget, *, agent=None, reviewer=None, calls=None, review_lock=None):
        # Derived items (e.g. runtime landing indexes) skip the task branch below;
        # keep these bound so downstream lean-verify / repair logic can test them
        # instead of raising UnboundLocalError.
        task = None
        payload = None
        published = None
        version = len(item["versions"]) + 1
        initial_call_count = calls_count(calls)
        producer = agent.id if agent else "deterministic_mock"
        producer_model_used = ""
        producer_served_model = ""
        producer_fallback_used = False
        declared_bases = {}
        live_producer = agent is not None and agent.adapter != "mock"

        def _emit_stage(stage: str, stage_label: str, **extra: Any) -> None:
            emit_execution_stage_progress(
                stage=stage,
                stage_label=stage_label,
                project_id=getattr(session, "project_id", None) or None,
                current_group_id=(group.get("group_id") if isinstance(group, dict) else None) or None,
                current_task_id=(item.get("task_id") if isinstance(item, dict) else None) or None,
                current_task_title=(
                    (item.get("title") or item.get("task_id")) if isinstance(item, dict) else None
                ) or None,
                **extra,
            )

        _emit_stage("claiming", "正在领取任务")
        # bootstrap/tech 身份：只有 TECH 工种走骨架审校口径，SYS 等全量审不变。
        is_bootstrap_tech = False
        is_integ_runtime = False
        is_godot_sys = False
        use_deterministic_web_tech = False
        sys_inputs = None
        input_normalizations = []
        sys_prompt = ""
        prev_fb = []
        with _safe_temp_dir(prefix="se-exec-") as directory:
            root = Path(directory)
            if item.get("derived"):
                source = group["items"][item["source_task_id"]]["versions"][-1]
                references = [{"path": f["path"], "sha256": f["sha256"]} for f in source["files"]]
                payload = {"source_task_id": item["source_task_id"], "source_version": source["version"],
                           "source_sha256": source["sha256"], "references": references}
                derived_feedback = _feedback_list(item.get("feedback"))
                _prepend_qa_final_checklist(derived_feedback, item)
                ctx = {"task_id": item["task_id"], "acceptance_criteria": item["acceptance_criteria"],
                       "source": payload, "previous_feedback": derived_feedback}
                if live_producer:
                    _emit_stage("producing_ai", f"正在调用模型生成产物 · {getattr(agent, 'model', '') or '默认模型'}")
                else:
                    _emit_stage("producing_ai", "正在调用模型生成产物 · Mock")
                landing = ({"implementation_notes": calls.note(_call_model_with_role(
                    calls, agent,
                    '编写运行时索引接入说明。返回 {"summary":"..."}，仅使用给定文件与摘要。',
                    ctx,
                    call_role="producer", discipline=str(item.get("discipline") or ""),
                ).get("summary"))} if live_producer else {})
                path = f'{item["write_scope"][0]}index.json'
                file = root / path
                file.parent.mkdir(parents=True)
                file.write_text(json.dumps({**payload, **landing}, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")
                declared = {path: compute_file_sha256(file)}
                checks = []
            else:
                task = session.tasks[item["source_task_id"]]
                is_bootstrap_tech = task.kind == TaskKind.TECH
                is_integ_runtime = is_integ_task(task.task_id)
                incremental_rework = _supports_incremental_rework(
                    task.kind, is_integ_runtime, item
                )
                if is_integ_runtime:
                    # L1 写域检查用 task.writable_paths：按引擎覆盖，
                    # 否则 Godot 联调文件会被 HTML 写域误杀。
                    task = task.model_copy(update={"writable_paths": _integ_write_scope(
                        getattr(session.tech_profile, "engine_plugin_id", None))})
                published = None
                if self.integration_owner == "execution":
                    plan = self.release_plan(session.project_id, session.spec_version) or {}
                    published = plan.get("published_plan")
                authored = _svc()._stage_sys_scenarios(session, bundle, task, root, published_plan=published)
                scenarios = [scenario.model_dump(mode="json") for scenario in authored]
                ctx = _svc().pack_task_context(session, bundle, task, scenario_payloads=scenarios,
                                        published_plan=published)
                _filter_compile_warnings_for_task(ctx, task.task_id)
                prev_fb, rejection = _compose_previous_feedback(
                    item, group, is_integ_runtime=is_integ_runtime)
                prev_fb = _sanitize_feedback_for_prompt(prev_fb)
                if is_integ_runtime:
                    enrich_kwargs = {}
                    try:
                        if "incremental_rework" in inspect.signature(
                            _enrich_integ_context
                        ).parameters:
                            enrich_kwargs["incremental_rework"] = incremental_rework
                    except (TypeError, ValueError):
                        enrich_kwargs = {}
                    _enrich_integ_context(ctx, session, bundle, **enrich_kwargs)
                    # 联调生产者必须对齐总工程 head 现有接口：注入只读摘录。
                    merger = self._get_total_merger()
                    repo = head = None
                    if merger is not None:
                        try:
                            repo = merger.repo_path(session.project_id, session.spec_version)
                            head = merger.head_commit(session.project_id, session.spec_version)
                        except Exception:  # 参考摘录缺失不阻断生产（提示有通用口径）
                            repo = head = None
                    ctx["integ_reference"] = _collect_integ_reference(
                        repo, head,
                        engine=getattr(session.tech_profile, "engine_plugin_id", None))
                    # 返工上下文对齐：若上一版候选项因总合流/L2 QA 被退回，总工程 HEAD
                    # 仍停留在旧骨架，不含上一版联调代码；把 item["versions"][-1]["files"]
                    # 的原文叠加进 integ_reference，确保 AI 直接看到 QA 指出的代码行，
                    # 避免盲修陷入超长 reasoning 死循环。
                    if item.get("versions"):
                        prev_ver_files = item["versions"][-1].get("files") or []
                        blob_store = getattr(self.remote, "blob_store", None)
                        overlay_entries = []
                        prev_paths = set()
                        for pf in prev_ver_files:
                            if not isinstance(pf, dict) or not pf.get("path"):
                                continue
                            norm_p = str(pf["path"]).replace("\\", "/").lstrip("./")
                            try:
                                raw_b = _svc().artifact_bytes(pf, blob_store=blob_store)
                                text_val = raw_b.decode("utf-8")
                            except Exception:
                                continue
                            overlay_entries.append({
                                "path": norm_p,
                                "write_domain": True,
                                "source": "previous_rejected_version",
                                "_full_text": text_val,
                            })
                            prev_paths.add(norm_p)
                        kept_head = [
                            dict(e) for e in (ctx["integ_reference"].get("files") or [])
                            if isinstance(e, dict)
                            and not (
                                str(e.get("path") or "").replace("\\", "/").lstrip("./")
                                in prev_paths
                            )
                        ]
                        if overlay_entries:
                            combined = overlay_entries + kept_head
                        else:
                            combined = kept_head
                        if combined:
                            ctx["integ_reference"]["files"] = _apply_integ_reference_budget(
                                combined,
                                prev_fb=prev_fb,
                            )
                        if overlay_entries:
                            ctx["integ_reference"]["previous_version_overlaid"] = True
                    elif isinstance(ctx.get("integ_reference"), dict):
                        ctx["integ_reference"]["files"] = _apply_integ_reference_budget(
                            ctx["integ_reference"].get("files") or [],
                            prev_fb=prev_fb,
                        )
                    if item.get("versions"):
                        prev_ver = item["versions"][-1]
                        prior_ver = (
                            item["versions"][-2]
                            if len(item["versions"]) >= 2
                            else None
                        )
                        prev_candidate_paths = sorted(
                            {
                                str(pf.get("path") or "").replace("\\", "/").lstrip("./")
                                for pf in (prev_ver.get("files") or [])
                                if isinstance(pf, dict) and pf.get("path")
                            }
                        )
                        prev_candidate_ctx = _build_previous_rejected_candidate_context(
                            prev_ver,
                            prior_ver,
                            prev_fb,
                            prev_candidate_paths,
                            blob_store=getattr(self.remote, "blob_store", None),
                            base_repo=repo,
                            base_ref=head,
                        )
                        if prev_candidate_ctx:
                            ctx["previous_rejected_candidate"] = prev_candidate_ctx
                is_godot_sys = (task.kind == TaskKind.SYS and not is_integ_runtime
                                and getattr(session.tech_profile, "engine_plugin_id", None) == "godot4-2d")
                if task.kind == TaskKind.SYS and not is_integ_runtime:
                    sys_inputs = _svc()._sys_input_ids(ctx)
                    sys_prompt = _svc()._sys_input_prompt(ctx)
                    # 总合流直接退回时，订单 reason 只有摘要，原文保存在拒收回执。
                    for tid, finding in _svc()._sys_qa_findings(rejection.get("failure")):
                        if tid in (item["task_id"], item["source_task_id"]) and not any(
                            finding in msg for msg in prev_fb if isinstance(msg, str)
                        ):
                            prev_fb.append(finding)
                    if prev_fb:
                        sys_prompt += "\n逐条修复 previous_feedback 中的 QA finding 和失败检查，按需求复核。\n"
                ctx.update(attempt=version, injected_faults=[], previous_feedback=prev_fb)
                if is_integ_runtime:
                    # 旧授权可能带 HTML 写域：生产前按引擎刷新联调写域。
                    item["write_scope"] = _integ_write_scope(
                        getattr(session.tech_profile, "engine_plugin_id", None))
                ctx["writable_paths"] = item["write_scope"]
                ctx["runtime_limits"]["per_attempt_call_cap"] = budget["per_attempt_call_cap"]
                item_guidance = _feedback_list(item.get("guidance_notes"))
                if item_guidance:
                    merged_guidance = _feedback_list(ctx.get("guidance_notes"))
                    for note in item_guidance:
                        if note not in merged_guidance:
                            merged_guidance.append(note)
                    ctx["guidance_notes"] = merged_guidance
                if group.get("v6"):
                    ctx["v6_directives"] = {
                        key: copy.deepcopy(group["v6"].get(key))
                        for key in ("architecture_directive", "quality_directives",
                                    "delivery_directive", "capabilities")
                        if group["v6"].get(key) is not None
                    }
                if live_producer:
                    merger = self._get_total_merger()
                    if merger is not None and hasattr(merger, "write_scope_base"):
                        ctx["total_write_scope_base_sha256"] = merger.write_scope_base(
                            session.project_id, session.spec_version, item["write_scope"])
                    if task.kind == TaskKind.ART and merger is not None:
                        try:
                            art_repo = merger.repo_path(session.project_id, session.spec_version)
                        except Exception:
                            art_repo = None
                        anchor_ref = _collect_style_anchor_reference(
                            art_repo,
                            current_task_id=task.task_id,
                            reuse_group=str(getattr(task, "reuse_group", "") or ""),
                            tree_path=_bundle_tree_path(bundle, task.req_id),
                        )
                        if anchor_ref is not None:
                            ctx["style_anchor_reference"] = anchor_ref
                    ctx["approved_dependencies"] = [{"task_id": dep, "files": [
                        _svc().artifact_preview(f, limit=2000, blob_store=getattr(self.remote, "blob_store", None))
                        for f in group["items"][dep]["versions"][-1]["files"][:20]]} for dep in item["depends_on"]]
                    is_godot_tech = (
                        is_bootstrap_tech and ctx["output_contract"].get("engine_plugin_id") == "godot4-2d"
                    )
                    engine_plugin_id = str(
                        ctx["output_contract"].get("engine_plugin_id")
                        or getattr(session.tech_profile, "engine_plugin_id", "")
                        or ""
                    ).strip().lower()
                    force_tech_llm = str(os.environ.get("SE_TECH_FORCE_LLM") or "").strip().lower() in (
                        "1", "true", "yes", "on",
                    )
                    # 0-Token deterministic scaffold is first-pass only: it cannot react
                    # to previous_feedback, so any rework falls back to the feedback-aware
                    # LLM producer (prompt + ctx.previous_feedback) to avoid byte-identical
                    # regeneration loops. First-pass generation stays zero-token.
                    scaffold_rework = _deterministic_scaffold_rework_context(item)
                    use_deterministic_web_tech = (
                        is_bootstrap_tech
                        and live_producer
                        and _lean_verify_enabled()
                        and not force_tech_llm
                        and not scaffold_rework
                        and supports_deterministic_web_tech(engine_plugin_id)
                    )
                    if use_deterministic_web_tech:
                        _emit_stage("producing_ai", "正在生成确定性 Web 骨架产物（0-Token）")
                        result = build_deterministic_web_tech_scaffold(session, bundle, ctx)
                        manifest = _svc().materialize(result, ctx, root)
                        scope_base = ctx.get("total_write_scope_base_sha256")
                        if isinstance(scope_base, dict):
                            normalized_base = {
                                str(p).replace("\\", "/").lstrip("./"): str(h)
                                for p, h in scope_base.items()
                                if isinstance(p, str) and isinstance(h, str)
                            }
                            for entry in manifest.files:
                                path = str(entry.path)
                                if path in normalized_base and path not in declared_bases:
                                    declared_bases[path] = normalized_base[path]
                        producer_model_used = "deterministic-web-scaffold"
                        producer_served_model = "deterministic-web-scaffold"
                        producer_fallback_used = False
                    else:
                        _emit_stage("producing_ai", f"正在调用模型生成产物 · {getattr(agent, 'model', '') or '默认模型'}")
                        replay_rules = ""
                        if task.kind == TaskKind.TECH:
                            # 骨架口径：TECH 只搭骨架，不下发 SYS 全量业务硬要求。
                            replay_rules = (
                                GODOT_TECH_PRODUCE_RULES
                                if is_godot_tech
                                else BOOTSTRAP_TECH_PRODUCE_RULES
                            )
                        elif is_integ_runtime:
                            # 联调口径：接运行时而非再写 SYS，SYS 全量业务硬要求不下发。
                            # 增量返工标志透传：系统提示统一切换为增量修补口径，
                            # 不再与 rework_patch_prompt 重复或自相矛盾。
                            replay_rules = _integ_produce_rules(
                                _integ_params(session, bundle),
                                incremental_rework=incremental_rework,
                            )
                        elif is_godot_sys:
                            replay_rules = GODOT_SYS_PRODUCE_RULES
                        elif task.kind == TaskKind.SYS:
                            replay_rules = SYS_PRODUCE_RULES
                        if (item.get("claim") or {}).get("strategy") == "rebuild_sys":
                            replay_rules += (
                                "常规返工已耗尽。本轮从空规则表重新推导，先按输入和 mode 分组，"
                                "逐动作列出状态前后值及事件，再合并通用规则。逐场景检查缺省字段、"
                                "同动作多规则串联和边界值。只提交重建后的文件，不输出推导过程。"
                            )
                        # 写域优先于通用硬性要求：写域为窄目录时，通用要求里
                        # package.json/replay_harness/其它系统等域外文件一律不产出，
                        # 否则模型照通用要求写必被写域护栏整批拒绝（SYS-001 实证）。
                        scope_override = (_integ_scope_override(
                            getattr(session.tech_profile, "engine_plugin_id", None))
                            if is_integ_runtime else "")
                        _scope = [str(p) for p in (item.get("write_scope") or [])]
                        if not is_integ_runtime and _scope and all(p.rstrip("/") != "game" for p in _scope):
                            scope_override = (
                                "【写域覆盖规则，优先级最高，与上文冲突时以本条为准】"
                                f"本任务授权写域仅为：{'、'.join(_scope)}。"
                                "返回的每个 files[].path 必须位于上述写域内；"
                                "上文提到的 game/package.json、game/src/replay_harness.*、"
                                "game/data/save_schema.yaml、其它系统的 *_system.json、"
                                "scripts/ 脚本等写域外文件一律不要产出（那些由骨架/其它任务负责，"
                                "写了会被写域护栏整批拒绝）。本任务只需在写域内产出本系统声明文件"
                                "（如 *_system.json：states/events/inputs 声明齐全，transitions 逐条"
                                "编码验收场景 expect 的状态变化与事件触发，语义方向以场景原文为准）"
                                "及写域内测试文件。"
                            )
                        rework_patch_prompt = ""
                        if incremental_rework and not is_integ_runtime:
                            # INTEG-RUNTIME 的增量修补指引已由
                            # produce_rules_for(..., incremental_rework=True)
                            # 统一注入，这里不再重复追加同义段落。
                            prev_scope_paths = [
                                str(pf["path"]).replace("\\", "/").lstrip("./")
                                for pf in (item["versions"][-1].get("files") or [])
                                if isinstance(pf, dict) and isinstance(pf.get("path"), str)
                                and is_path_allowed(
                                    str(pf["path"]).replace("\\", "/").lstrip("./"),
                                    item["write_scope"],
                                )
                            ]
                            ctx["previous_version_paths"] = prev_scope_paths
                            rework_patch_prompt = (
                                "【返工增量修补模式】你上一版已提交写域文件："
                                f"{'、'.join(prev_scope_paths)}。"
                                "本轮返工只需在 files 中返回**需要修改或新增的文件**（须为该文件的完整新内容），"
                                "未列出的上一版未改动写域文件将由平台自动原样保留合并"
                                "（如需显式删除旧文件可附加 \"delete_paths\":[\"...\"]），"
                                "严禁整包重抄未改动文件以免触发输出长度截断。"
                            )
                        result = _call_model_with_role(
                            calls, agent,
                            '按游戏需求、技术契约、output_contract、previous_feedback 和验收标准完成该工种任务。只输出 JSON {"files":[{"path":"...",'
                            '"content":"..."}]}。二进制使用 base64 字段替代 content。仅使用授权写域。'
                            '对于 index.yaml，可以在 content 中使用等价的 JSON 对象文本，避免文本引号破坏 YAML；'
                            '叙事台词必须严格遵守单句字数上限（如 ≤60 字，务必将每条 text 精炼在 35 字以内）。'
                            '不要写场景验收文件或以模拟证明替代实际产物。'
                            + (
                                ""
                                if is_bootstrap_tech
                                else (
                                    _integ_acceptance_brief(ctx)
                                    if is_integ_runtime
                                    else _svc().contract_acceptance_prompt(ctx)
                                )
                            )
                            + replay_rules
                            + rework_patch_prompt
                            # 有验收回放场景时把场景原文显式写进提示并要求逐条自检
                            # （与 ctx["scenarios_readonly"] 同源；无场景为空串，提示不变）。
                            + sys_prompt
                            + _svc().scenario_prompt_section(ctx.get("scenarios_readonly"))
                            + self._v6_prompt_text(group, item, is_tech=is_bootstrap_tech)
                            + scope_override
                            + (art_production_prompt(ctx) if task.kind == TaskKind.ART else "")
                            + _svc()._audio_prompt(ctx)
                            + ("若覆盖总工程中的现有文件，files 条目必须明确声明从 "
                               "total_write_scope_base_sha256 读取的 base_sha256。"
                               if ctx.get("total_write_scope_base_sha256") else ""),
                            ctx,
                            call_role="producer",
                            discipline=str(item.get("discipline") or ""))
                        # 通用返工增量合并（覆盖 INTEG-RUNTIME 及多文件 SYS / ART 非 rebuild 返工）：
                        # 允许 AI 只输出需修改的文件，未改动写域文件自动继承，合并后仍过完整校验门。
                        if incremental_rework and isinstance(result, dict):
                            result = _merge_incremental_rework_files(
                                result,
                                item["versions"][-1].get("files") or [],
                                item["write_scope"],
                                blob_store=getattr(self.remote, "blob_store", None),
                                label="INTEG-RUNTIME 返工" if is_integ_runtime else f"{task.task_id} 返工",
                            )
                        if is_godot_tech:
                            _svc()._add_godot_metadata(result, ctx, session.project_id)
                        if sys_inputs is not None:
                            input_normalizations.extend(_svc()._normalize_sys_inputs(
                                result.get("files"), task.req_id, sys_inputs, 0, session))
                        manifest = _svc().materialize(result, ctx, root)
                        for entry in result.get("files") or []:
                            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                                base_sha = entry.get("base_sha256")
                                if base_sha is not None:
                                    require(isinstance(base_sha, str) and re.fullmatch(r"[0-9a-f]{64}", base_sha),
                                            "覆盖产物的 base_sha256 必须为 64 位十六进制 SHA-256。")
                                    declared_bases[entry["path"]] = base_sha
                        scope_base = ctx.get("total_write_scope_base_sha256")
                        if isinstance(scope_base, dict):
                            normalized_base = {
                                str(p).replace("\\", "/").lstrip("./"): str(h)
                                for p, h in scope_base.items()
                                if isinstance(p, str) and isinstance(h, str)
                            }
                            # 覆盖总工程已有文件时，base_sha256 是集成基的客观事实。
                            # 模型漏写该字段时由编排器按写域基线哈希补齐，避免产物明明基于
                            # 该文件却因 declared=None 被合流发布证据门误判为共享路径冲突。
                            for entry in manifest.files:
                                path = str(entry.path)
                                if path in normalized_base and path not in declared_bases:
                                    declared_bases[path] = normalized_base[path]
                            for entry in result.get("files") or []:
                                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                                    norm = str(entry["path"]).replace("\\", "/").lstrip("./")
                                    if norm in normalized_base and norm not in declared_bases:
                                        declared_bases[norm] = normalized_base[norm]
                        producer_model_used = getattr(calls, "last_model_used", "") or agent.model
                        producer_served_model = getattr(calls, "last_served_model", "") or ""
                        producer_fallback_used = bool(getattr(calls, "last_used_fallback", False))
                else:
                    _emit_stage("producing_ai", "正在调用模型生成产物 · Mock")
                    result = _svc().MockWorker(task.role).run(ctx, root, 30)
                    require(result.ok and result.manifest is not None, "模拟 Worker 未生成有效的产物清单。")
                    manifest = result.manifest
                    producer_model_used = ""
                    producer_served_model = ""
                # Check the actual materialized file, including MockWorker and
                # dual content/base64 responses where materialize chose one.
                if sys_inputs is not None and task.req_id:
                    slug = task.req_id.lower()
                    for entry in manifest.files:
                        if entry.path != f"game/src/systems/{slug}/{slug}_system.json":
                            continue
                        target = root / entry.path
                        raw = canonical_file_bytes(target)
                        require(hashlib.sha256(raw).hexdigest() == entry.sha256, "SYS 文件摘要不符。")
                        raw, changes = _svc()._normalize_sys_bytes(entry.path, raw, task.req_id, sys_inputs, 0, session)
                        if changes:
                            target.write_bytes(raw)
                            entry.sha256 = compute_file_sha256(target)
                            input_normalizations.extend(changes)
                declared = {entry.path: entry.sha256 for entry in manifest.files}
                # 真实链路必须按真实口径做 L1（含外部 scenario harness）；只有 Mock 生产者
                # 才允许走 mock 解释分支。此前这里漏传导致 live 生产误入 mock 分支，
                # 模型把 inputs 写成对象数组时在 `set(...)` 处抛 TypeError（real-e2e 证据 346）。
                _emit_stage("l1_checking", "正在运行确定性规则与构建体检")
                if live_producer:
                    _svc().stage_l1_replay_harness(session, task, root)
                report = _svc().run_level1_checks_guarded(
                    session,
                    bundle,
                    task,
                    manifest,
                    root,
                    list(declared),
                    is_mock_mode=not live_producer,
                    published_plan=published,
                )
                checks = [{
                    "check_id": f"{task.kind.value}.L1.v1",
                    "result": "PASS" if report.passed and not report.manual_required else "FAIL",
                    "detail": "共享编排 L1 确定性检查",
                    "evidence": report.model_dump(mode="json"),
                }]
            files = []
            for path, sha in declared.items():
                require(is_path_allowed(path, item["write_scope"]), "Worker 产物超出子项写域。")
                raw = canonical_file_bytes(root / path)
                require(hashlib.sha256(raw).hexdigest() == sha, "Worker 产物与声明哈希不匹配。")
                files.append(_svc().artifact_file(path, sha, raw))
            require(bool(files), "产物清单不能为空。")
            if not item.get("derived") and task.kind == TaskKind.AUD:
                wav_telemetry = _inspect_wav_telemetry(files, root)
                if wav_telemetry is not None:
                    wav_detail = f"已校验 {wav_telemetry['wav_count']} 个 WAV 波形"
                    if wav_telemetry["warnings"]:
                        wav_detail += "；告警：" + "；".join(wav_telemetry["warnings"])
                    checks.append({
                        "check_id": "AUDIO.WAVEFORM.v1",
                        "result": "PASS" if (wav_telemetry["passed"] or not live_producer) else "FAIL",
                        "detail": wav_detail,
                        "evidence": wav_telemetry,
                    })
            if not item.get("derived") and task.kind == TaskKind.ART:
                svg_check = _inspect_svg_telemetry(files, root)
                if svg_check is not None:
                    checks.append(svg_check)
        bindings = []
        if item.get("derived"):
            bindings.append(payload)
            checks.append({"check_id": "SYS.LANDING.REF.v1", "result": "PASS",
                           "detail": "已生成指向当前已批内容的运行时索引", "evidence": payload})
        checks.append({"check_id": "FILE.MANIFEST.v1", "result": "PASS", "detail": "已核对文件、SHA-256 与写域",
                       "evidence": [{"path": f["path"], "sha256": f["sha256"]} for f in files]})
        if is_integ_runtime:
            # 联调确定性静态门：必备入口文件、无骨架残留、index 引用、写域。
            # 声明加载只要求总工程真实存在的声明（existing_paths），不存在
            # 的 SYS 声明豁免并以 warnings 留痕，不静默。
            static_warnings = []
            violations = _integ_static_violations(
                files,
                system_declarations=_integ_system_declarations(session, bundle),
                engine=getattr(session.tech_profile, "engine_plugin_id", None),
                existing_paths=self._integ_existing_declaration_paths(session),
                existing_declaration_texts=self._integ_existing_declaration_texts(session),
                warnings=static_warnings,
            )
            checks.append({
                "check_id": "INTEG.RUNTIME.STATIC.v1",
                "result": "FAIL" if violations else "PASS",
                "detail": "；".join(violations) if violations else "联调静态门通过（必备文件/无残留/入口引用/写域/集成测试真实声明）"
                + ("；告警：" + "；".join(static_warnings) if static_warnings else ""),
                "evidence": {"violations": violations, "warnings": static_warnings},
            })
            if live_producer:
                preflight_check = self._integ_preflight_build_smoke_check(
                    session, bundle, group, item, published, version, files
                )
                if preflight_check is not None:
                    checks.append(preflight_check)
        # R-03：初始审查只跑一次；质量失败且显式启用受限修复策略时，在同一次
        # _produce、同一任务上下文内进入“受限修复回合”：只授权失败定位到的文件。
        live_reviewer = reviewer is None or reviewer.adapter != "mock"
        live_review_calls = 0
        initial_live_review_calls = 0
        repair_calls = 0
        reviewer_model_used = ""
        reviewer_fallback_used = False

        def _run_review(cur_files, cur_declared, cur_checks):
            """在给定候选文件上运行一次异构验收；把 AI.REVIEW.v1 追加进 cur_checks。"""
            nonlocal live_review_calls, reviewer_model_used, reviewer_fallback_used
            if reviewer is not None:
                _emit_stage(
                    "reviewing_ai",
                    "正在由审校模型评审 · "
                    + str(getattr(reviewer, "model", "") or getattr(reviewer, "id", "") or "默认模型"),
                )
            # Mock reviewers never assign this below; keep it bound so the
            # evidence dict reads an empty string instead of UnboundLocalError.
            reviewer_served_model = ""
            checklist_text = _qa_final_checklist_text(item)
            excerpts = _svc().review_text_excerpts(
                cur_files,
                per_file_limit=self.review_excerpt_limit,
                total_budget=self.review_total_budget,
            )
            review_task = {
                k: v for k, v in ctx.items()
                if k not in ("previous_feedback", "previous_rejected_candidate")
            }
            if checklist_text:
                # QA-FINAL 返工整改清单必须完整进入单组审校上下文，不得裁掉后半段。
                review_task["qa_final_rework_checklist"] = checklist_text
            if is_integ_runtime and isinstance(review_task.get("integ_reference"), dict):
                # 联调审校只核产物与 AC：总工程参考摘录是给生产者对齐接口
                # 用的，整份再注入审校纯属重复上下文（曾与生产侧同为数万
                # 字符），审校侧只留文件清单。
                ref = review_task["integ_reference"]
                review_task["integ_reference"] = {
                    "source": ref.get("source"),
                    "head_commit": ref.get("head_commit"),
                    "note": "审校侧省略参考摘录正文，只核产物/AC/写域。",
                    "files": [{"path": f.get("path")} for f in ref.get("files") or []
                              if isinstance(f, dict)],
                }
            if is_bootstrap_tech:
                # 骨架口径：剥掉 requirement 里的 SYS 业务规则注入，审校只看骨架面。
                review_task = _svc().skeleton_review_context(review_task)
            review_input = {"task": review_task, "artifact_sha256": stable_json_sha256(cur_declared),
                            "files": [{
                                "path": f["path"],
                                "sha256": f["sha256"],
                                "text_excerpt": ex["text_excerpt"],
                                "text_chars": ex["text_chars"],
                                "binary": ex["binary"],
                                "binary_bytes": f.get("bytes"),
                                **({"text_truncated": True, "truncated": True, "excerpt_limit": ex["excerpt_limit"]}
                                   if ex["text_truncated"] or f.get("text_truncated") else {}),
                            } for f, ex in zip(cur_files, excerpts)],
                            "checks": [{"check_id": c["check_id"], "result": c["result"]} for c in cur_checks]}
            if reviewer.adapter == "mock":
                review = {"passed": all(check["result"] == "PASS" for check in cur_checks), "reason": "Mock 验收依据确定性检查结果。"}
                reviewer_model_used = reviewer.model
                reviewer_fallback_used = False
            else:
                with review_lock:
                    review = _call_model_with_role(
                        calls,
                        reviewer,
                        (BOOTSTRAP_REVIEW_INSTRUCTIONS if is_bootstrap_tech
                         else REVIEW_INSTRUCTIONS + _integ_review_note(
                             _integ_params(session, bundle)) if is_integ_runtime
                         else REVIEW_INSTRUCTIONS + GODOT_SYS_REVIEW_RULES if is_godot_sys
                         else REVIEW_INSTRUCTIONS + SYS_REVIEW_RULES if (
                             not item.get("derived") and task.kind == TaskKind.SYS
                         )
                         else REVIEW_INSTRUCTIONS)
                        # 审校同步可见同一批验收回放场景原文（无场景为空串，提示不变）。
                        + (_svc().contract_acceptance_prompt(review_task)
                           if (not is_bootstrap_tech and review_task.get("acceptance_items")) else "")
                        + _svc().scenario_prompt_section(
                            review_task.get("scenarios_readonly"), audience="review"
                        )
                        + self._v6_prompt_text(group, item, is_tech=is_bootstrap_tech, review=True)
                        + _svc()._audio_prompt(review_task, review=True)
                        + (
                            "\n【单组审校必须逐条核对的 QA-FINAL 返工整改清单】\n"
                            + checklist_text
                            if checklist_text else ""
                        ),
                        review_input,
                        call_role="reviewer",
                        discipline=str(item.get("discipline") or ""),
                    )
                    live_review_calls += 1
                reviewer_model_used = getattr(calls, "last_model_used", "") or reviewer.model
                reviewer_served_model = getattr(calls, "last_served_model", "") or ""
                reviewer_fallback_used = bool(getattr(calls, "last_used_fallback", False))
            raw_passed = review.get("passed")
            if type(raw_passed) is not bool:
                dec = str(review.get("decision") or review.get("result") or "").strip().upper()
                if dec in ("PASS", "PASSED", "TRUE"):
                    raw_passed = True
                elif dec in ("FAIL", "FAILED", "FALSE"):
                    raw_passed = False
                else:
                    raise OrchestratorError("ERR_EXEC_AI_RESPONSE", "验收 AI 必须返回布尔判定。")
            raw_reason = (
                review.get("reason")
                or review.get("summary")
                or review.get("notes")
                or review.get("detail")
                or review.get("comment")
                or review.get("evidence")
            )
            if isinstance(raw_reason, (dict, list)):
                raw_reason = json.dumps(raw_reason, ensure_ascii=False)
            if not isinstance(raw_reason, str) or not raw_reason.strip():
                raw_reason = "异构验收 AI 核对通过。" if raw_passed else "异构验收 AI 核对未通过。"
            detail_reason = raw_reason if raw_passed else _svc().prioritize_failure_text(raw_reason, NOTE_MAX_CHARS)
            cur_checks.append({"check_id": "AI.REVIEW.v1", "result": "PASS" if raw_passed else "FAIL",
                               "detail": calls.note(detail_reason),
                               "evidence": {
                                   "provider": reviewer.provider,
                                   "model": reviewer_served_model or reviewer_model_used,
                                   "requested_model": reviewer_model_used,
                                   **({"served_model": reviewer_served_model} if reviewer_served_model else {}),
                                   "adapter": reviewer.adapter,
                                   **({"review_scope": BOOTSTRAP_SKELETON_REVIEW_SCOPE}
                                      if is_bootstrap_tech else {}),
                                   **({"fallback_used": True, "fallback_model": reviewer.fallback_model}
                                      if reviewer_fallback_used else {}),
                               }})

        is_tier1_lean = _is_tier1_lean_item(
            item,
            task,
            is_integ_runtime=is_integ_runtime,
            is_bootstrap_tech=is_bootstrap_tech,
        )
        if reviewer:
            if use_deterministic_web_tech:
                all_det_ok = all(check["result"] == "PASS" for check in checks)
                checks.append({
                    "check_id": "AI.REVIEW.v1",
                    "result": "PASS" if all_det_ok else "FAIL",
                    "detail": (
                        "确定性 Web 骨架脚手架（0-Token 契约对齐，已过 TECH.L1.v1 与文件校验，跳过冗余纯文本审校）"
                        if all_det_ok
                        else "确定性 Web 骨架校验未通过"
                    ),
                    "evidence": {
                        "run_mode": "LEAN_DETERMINISTIC_SCAFFOLD",
                        "lean_skipped": True,
                        "discipline": task.kind.value,
                        "producer_model": "deterministic-web-scaffold",
                    },
                })
            elif is_tier1_lean:
                all_det_ok = all(check["result"] == "PASS" for check in checks)
                checks.append({
                    "check_id": "AI.REVIEW.v1",
                    "result": "PASS" if all_det_ok else "FAIL",
                    "detail": (
                        "精简分层验收（小粒 0-Token 物理/契约硬检通过，跳过纯文本盲审）"
                        if all_det_ok
                        else "物理/契约硬检未通过，需自修"
                    ),
                    "evidence": {
                        "run_mode": "LEAN_PHYSICAL_ONLY",
                        "lean_skipped": True,
                        "discipline": task.kind.value,
                    },
                })
            elif all(check["result"] == "PASS" for check in checks):
                _run_review(files, declared, checks)
        initial_live_review_calls = live_review_calls
        initial_logical_calls = (1 if (live_producer and not use_deterministic_web_tech) else 0) + live_review_calls
        has_live_reviewer = reviewer is not None and reviewer.adapter != "mock"
        repair_supported = not item.get("derived")

        # ---------------- R-03 受限修复回合 ----------------
        repair_policy = self.repair_policy
        repair_audit = None
        if repair_policy.get("enabled"):
            repair_audit = {
                "enabled": True,
                "policy": {
                    key: repair_policy[key]
                    for key in ("max_rounds", "max_files", "max_patch_chars", "max_calls")
                },
                "attempted": False,
                "outcome": "not_applicable" if not (live_producer and repair_supported and agent is not None)
                else ("not_needed" if all(check["result"] == "PASS" for check in checks) else "escalated"),
                "stop_reason": None,
                "escalation": None,
                "rounds": [],
                "calls": {
                    "initial": initial_logical_calls,
                    "repair": 0,
                    "re_reviews": 0,
                    "total": initial_logical_calls,
                },
            }
        repair_attempted = bool(
            repair_policy.get("enabled") and live_producer and not use_deterministic_web_tech
            and repair_supported and agent is not None
            and any(check["result"] != "PASS" for check in checks)
        )
        if repair_attempted:
            repair_audit["attempted"] = True
            current_files, current_declared, current_checks = list(files), dict(declared), list(checks)
            stop_reason = None
            round_no = 0

            def _run_repair_checks(candidate_files):
                """在修复后的候选文件上重跑 L1、清单/联调静态门与复审（等价于一次完整审查）。"""
                _emit_stage("l1_checking", "正在运行确定性规则与构建体检")
                candidate_declared = {entry["path"]: entry["sha256"] for entry in candidate_files}
                with _safe_temp_dir(prefix="se-exec-repair-") as repair_dir:
                    repair_root = Path(repair_dir)
                    for entry in candidate_files:
                        target = repair_root / entry["path"]
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(_svc().artifact_bytes(entry))
                    _svc()._stage_sys_scenarios(session, bundle, task, repair_root, published_plan=published)
                    _svc().stage_l1_replay_harness(session, task, repair_root)
                    candidate_manifest = ArtifactManifest(
                        task_id=item["task_id"],
                        attempt=version,
                        files=[ArtifactFile(path=entry["path"], sha256=entry["sha256"]) for entry in candidate_files],
                    )
                    repair_report = _svc().run_level1_checks_guarded(
                        session, bundle, task, candidate_manifest, repair_root,
                        list(candidate_declared), is_mock_mode=False,
                        published_plan=published,
                    )
                    repair_wav_telemetry = (
                        _inspect_wav_telemetry(candidate_files, repair_root)
                        if (not item.get("derived") and task.kind == TaskKind.AUD)
                        else None
                    )
                    repair_svg_check = (
                        _inspect_svg_telemetry(candidate_files, repair_root)
                        if (not item.get("derived") and task.kind == TaskKind.ART)
                        else None
                    )
                new_checks = [{
                    "check_id": f"{task.kind.value}.L1.v1",
                    "result": "PASS" if repair_report.passed and not repair_report.manual_required else "FAIL",
                    "detail": "共享编排 L1 确定性检查",
                    "evidence": repair_report.model_dump(mode="json"),
                }, {
                    "check_id": "FILE.MANIFEST.v1", "result": "PASS", "detail": "已核对文件、SHA-256 与写域",
                    "evidence": [{"path": f["path"], "sha256": f["sha256"]} for f in candidate_files],
                }]
                if repair_wav_telemetry is not None:
                    wav_detail = f"已校验 {repair_wav_telemetry['wav_count']} 个 WAV 波形"
                    if repair_wav_telemetry["warnings"]:
                        wav_detail += "；告警：" + "；".join(repair_wav_telemetry["warnings"])
                    new_checks.append({
                        "check_id": "AUDIO.WAVEFORM.v1",
                        "result": "PASS" if (repair_wav_telemetry["passed"] or not live_producer) else "FAIL",
                        "detail": wav_detail,
                        "evidence": repair_wav_telemetry,
                    })
                if repair_svg_check is not None:
                    new_checks.append(repair_svg_check)
                if is_integ_runtime:
                    repair_warnings = []
                    repair_violations = _integ_static_violations(
                        candidate_files,
                        system_declarations=_integ_system_declarations(session, bundle),
                        engine=getattr(session.tech_profile, "engine_plugin_id", None),
                        existing_paths=self._integ_existing_declaration_paths(session),
                        existing_declaration_texts=self._integ_existing_declaration_texts(session),
                        warnings=repair_warnings,
                    )
                    new_checks.append({
                        "check_id": "INTEG.RUNTIME.STATIC.v1",
                        "result": "FAIL" if repair_violations else "PASS",
                        "detail": "；".join(repair_violations) if repair_violations else "联调静态门通过（必备文件/无残留/入口引用/写域/集成测试真实声明）"
                        + ("；告警：" + "；".join(repair_warnings) if repair_warnings else ""),
                        "evidence": {"violations": repair_violations,
                                     "warnings": repair_warnings},
                    })
                    if live_producer:
                        repair_preflight = self._integ_preflight_build_smoke_check(
                            session,
                            bundle,
                            group,
                            item,
                            published,
                            version,
                            candidate_files,
                        )
                        if repair_preflight is not None:
                            new_checks.append(repair_preflight)
                if reviewer:
                    if is_tier1_lean:
                        all_det_ok = all(check["result"] == "PASS" for check in new_checks)
                        new_checks.append({
                            "check_id": "AI.REVIEW.v1",
                            "result": "PASS" if all_det_ok else "FAIL",
                            "detail": (
                                "精简分层验收（小粒 0-Token 物理/契约硬检通过，跳过纯文本盲审）"
                                if all_det_ok
                                else "物理/契约硬检未通过，需自修"
                            ),
                            "evidence": {
                                "run_mode": "LEAN_PHYSICAL_ONLY",
                                "lean_skipped": True,
                                "discipline": task.kind.value,
                            },
                        })
                    elif all(check["result"] == "PASS" for check in new_checks):
                        _run_review(candidate_files, candidate_declared, new_checks)
                return new_checks

            while True:
                if round_no >= repair_policy["max_rounds"]:
                    stop_reason = "repair_limit_reached"
                    break
                base_artifact_sha256 = stable_json_sha256(current_declared)
                localized = _svc().localize_repair_scope(
                    current_files, current_checks, item.get("acceptance_criteria"),
                    max_files=repair_policy["max_files"],
                    write_scope=item.get("write_scope"),
                )
                authorized_files = list(localized["authorized_files"])
                record = {
                    "round": round_no + 1,
                    "base_artifact_sha256": base_artifact_sha256,
                    "base_files": [
                        {"path": entry["path"], "sha256": entry["sha256"]}
                        for entry in current_files if entry["path"] in authorized_files
                    ],
                    "authorized_files": authorized_files,
                    "failed_checks": repair_failed_checks_audit_view(localized["failed_checks"]),
                    "unmatched_checks": repair_failed_checks_audit_view(localized["unmatched_checks"]),
                    "acceptance_criteria": localized["acceptance_criteria"],
                    "acceptance_criteria_source": localized["acceptance_criteria_source"],
                    "model": None,
                    "fallback_used": False,
                    "outcome": None,
                    "stop_reason": None,
                    "violations": [],
                    "detail": "",
                    "changed_files": [],
                    "preserved_files": [{"path": entry["path"], "sha256": entry["sha256"]} for entry in current_files],
                    "checks": [_check_audit_summary(check) for check in current_checks],
                    "artifact_sha256": base_artifact_sha256,
                    "patch_chars": 0,
                    "patch_reason": "",
                }
                if localized["stop_reason"] is not None:
                    record["outcome"] = "rejected"
                    record["stop_reason"] = localized["stop_reason"]
                    record["detail"] = STOP_REASON_TEXT.get(localized["stop_reason"], "")
                    repair_audit["rounds"].append(record)
                    stop_reason = localized["stop_reason"]
                    break
                logical_used = (1 if live_producer else 0) + live_review_calls + repair_calls
                counted = calls_count(calls)
                actual_used = (
                    counted - initial_call_count
                    if counted is not None and initial_call_count is not None else logical_used
                )
                budget_stop = _svc().repair_budget_stop(
                    repair_policy, budget,
                    logical_used=logical_used,
                    actual_used=actual_used,
                    round_cost=_svc().repair_round_cost(live_reviewer=has_live_reviewer),
                )
                if budget_stop is not None:
                    record["outcome"] = "rejected"
                    record["stop_reason"] = budget_stop
                    record["detail"] = STOP_REASON_TEXT.get(budget_stop, "")
                    repair_audit["rounds"].append(record)
                    stop_reason = budget_stop
                    break
                authorized_set = set(authorized_files)
                repair_input = {
                    "task_id": item["task_id"],
                    "task": {
                        k: v for k, v in ctx.items()
                        if k not in ("previous_feedback", "previous_rejected_candidate")
                    },
                    "attempt": version,
                    "repair_round": record["round"],
                    "base_artifact_sha256": base_artifact_sha256,
                    "expected_base_sha256_by_path": {
                        entry["path"]: entry["sha256"]
                        for entry in current_files if entry["path"] in authorized_set
                    },
                    "write_scope": item["write_scope"],
                    "failed_checks": localized["failed_checks"],
                    "acceptance_criteria": localized["acceptance_criteria"],
                    "authorized_files": [
                        _repair_input_file(entry) for entry in current_files if entry["path"] in authorized_set
                    ],
                    "preserved_files": [
                        {"path": entry["path"], "sha256": entry["sha256"]}
                        for entry in current_files if entry["path"] not in authorized_set
                    ],
                }
                if prev_fb and (sys_prompt or item.get("qa_final_rework_checklist")):
                    repair_input["task"]["previous_feedback"] = prev_fb
                _emit_stage(
                    "repairing",
                    f"正在执行第 {record['round']}/{repair_policy['max_rounds']} 轮自动修复",
                )
                repair_result = _call_model_with_role(
                    calls,
                    agent,
                    REPAIR_INSTRUCTIONS + sys_prompt,
                    repair_input,
                    call_role="repair_producer",
                    discipline=str(item.get("discipline") or ""),
                )
                repair_calls += 1
                record["model"] = getattr(calls, "last_served_model", "") or getattr(calls, "last_model_used", "") or agent.model
                record["requested_model"] = getattr(calls, "last_model_used", "") or agent.model
                if getattr(calls, "last_served_model", ""):
                    record["served_model"] = getattr(calls, "last_served_model", "")
                record["fallback_used"] = bool(getattr(calls, "last_used_fallback", False))
                round_no = record["round"]
                patch_options = dict(
                    base_artifact_sha256=base_artifact_sha256,
                    authorized_files=authorized_files,
                    write_scope=item["write_scope"],
                    max_patch_chars=repair_policy["max_patch_chars"],
                    max_files=repair_policy["max_files"],
                )
                applied = None
                rejected_exc: RepairPatchRejected | None = None
                for patch_attempt in range(2):
                    if patch_attempt > 0:
                        assert rejected_exc is not None
                        retry_logical_used = (1 if live_producer else 0) + live_review_calls + repair_calls
                        retry_counted = calls_count(calls)
                        retry_actual_used = (
                            retry_counted - initial_call_count
                            if retry_counted is not None and initial_call_count is not None else retry_logical_used
                        )
                        retry_budget_stop = _svc().repair_budget_stop(
                            repair_policy, budget,
                            logical_used=retry_logical_used,
                            actual_used=retry_actual_used,
                            round_cost=_svc().repair_round_cost(live_reviewer=has_live_reviewer),
                            format_correction=(rejected_exc.reason == "invalid_patch"),
                        )
                        if retry_budget_stop is not None:
                            break
                        expected_by_path = dict(repair_input["expected_base_sha256_by_path"])
                        returned_keys = (
                            sorted(str(k) for k in repair_result.keys())
                            if isinstance(repair_result, dict)
                            else []
                        )
                        key_hint = ""
                        if returned_keys:
                            key_hint = f"\n- 你上一次返回的顶层键为：{returned_keys}；"
                            if "files" in returned_keys and "patches" not in returned_keys:
                                key_hint += (
                                    "你误用了 files 键！REPAIR.PATCH.v1 必须使用顶层 patches 数组"
                                    '（格式 {"base_artifact_sha256":"...","patches":[{"path":"...","base_sha256":"...","content":"..."}]}），'
                                    "严禁返回 files 键。"
                                )
                            elif "patches" not in returned_keys:
                                key_hint += (
                                    "缺少顶层 patches 数组，必须返回包含 base_artifact_sha256 与 patches 数组的 JSON 对象。"
                                )
                        correction_prompt = (
                            REPAIR_INSTRUCTIONS + sys_prompt
                            + "\n\n【格式/摘要纠错重投】你上一次返回的 REPAIR.PATCH.v1 补丁被严格校验拒绝，"
                            f"原因代码：{rejected_exc.reason}；详情：{rejected_exc.message}。"
                            + key_hint
                            + "\n请严格修正后重新返回完整 JSON 对象："
                            f"\n- base_artifact_sha256 必须逐字等于：{base_artifact_sha256}"
                            f"\n- expected_base_sha256_by_path 映射：{json.dumps(expected_by_path, ensure_ascii=False)}"
                            "\n- 严禁返回空 patches 数组或未实际改动任何内容的文件；"
                            "必须至少修改一个授权文件并返回其完整新内容。"
                        )
                        retry_input = dict(repair_input)
                        retry_input["patch_correction"] = {
                            "stop_reason": rejected_exc.reason,
                            "detail": rejected_exc.message,
                            "violations": rejected_exc.violations,
                            "returned_keys": returned_keys,
                            "expected_base_artifact_sha256": base_artifact_sha256,
                            "expected_base_sha256_by_path": expected_by_path,
                        }
                        record["correction_retried"] = True
                        record["correction_trigger_reason"] = rejected_exc.reason
                        _emit_stage(
                            "repairing",
                            f"正在执行第 {record['round']}/{repair_policy['max_rounds']} 轮自动修复",
                        )
                        repair_result = _call_model_with_role(
                            calls,
                            agent,
                            correction_prompt,
                            retry_input,
                            call_role="repair_producer",
                            discipline=str(item.get("discipline") or ""),
                        )
                        repair_calls += 1
                        record["model"] = getattr(calls, "last_served_model", "") or getattr(calls, "last_model_used", "") or agent.model
                        record["requested_model"] = getattr(calls, "last_model_used", "") or agent.model
                        if getattr(calls, "last_served_model", ""):
                            record["served_model"] = getattr(calls, "last_served_model", "")
                        record["fallback_used"] = bool(getattr(calls, "last_used_fallback", False))
                    try:
                        applied = _svc().apply_repair_patch(repair_result, current_files, **patch_options)
                        if sys_inputs is not None:
                            # 原补丁和校正后补丁均须通过范围、大小、摘要及实际变更检查。
                            # Use the bytes selected by the patch decoder, including
                            # responses containing both content and base64.
                            preview = {"files": [dict(f) for f in applied["files"]]}
                            changes = _svc()._normalize_sys_artifact(task, bundle, preview, round_no=round_no, session=session)
                            if changes:
                                path = changes[0]["path"]
                                corrected = next(f for f in preview["files"] if f["path"] == path)
                                for patch in repair_result["patches"]:
                                    if patch["path"] == path:
                                        patch["content"] = _svc().artifact_bytes(corrected).decode("utf-8")
                                        patch.pop("base64", None)
                                applied = _svc().apply_repair_patch(repair_result, current_files, **patch_options)
                                input_normalizations.extend(changes)
                        rejected_exc = None
                        break
                    except RepairPatchRejected as exc:
                        rejected_exc = exc
                        if patch_attempt == 0 and exc.reason in ("base_mismatch", "invalid_patch"):
                            continue
                        break
                if rejected_exc is not None or applied is None:
                    assert rejected_exc is not None
                    record["outcome"] = "rejected"
                    record["stop_reason"] = rejected_exc.reason
                    record["violations"] = rejected_exc.violations
                    record["detail"] = rejected_exc.message
                    repair_audit["rounds"].append(record)
                    stop_reason = rejected_exc.reason
                    break
                record["outcome"] = "applied"
                record["changed_files"] = applied["changed"]
                record["preserved_files"] = applied["preserved"]
                record["artifact_sha256"] = applied["artifact_sha256"]
                record["patch_chars"] = applied["patch_chars"]
                record["patch_reason"] = applied["reason"]
                current_files = applied["files"]
                current_declared = {entry["path"]: entry["sha256"] for entry in current_files}
                current_checks = _run_repair_checks(current_files)
                record["checks"] = [_check_audit_summary(check) for check in current_checks]
                repair_audit["rounds"].append(record)
                if all(check["result"] == "PASS" for check in current_checks):
                    stop_reason = None
                    break
                # 修复后仍有检查失败：还有轮次就继续（授权范围按新的失败面重新定位），
                # 否则下一轮循环顶部以 repair_limit_reached 确定停因并升级。
                stop_reason = None
            repair_audit["calls"].update({
                "repair": repair_calls,
                "re_reviews": live_review_calls - initial_live_review_calls,
                "total": initial_logical_calls + repair_calls + (live_review_calls - initial_live_review_calls),
            })
            files, declared, checks = current_files, current_declared, current_checks
            if stop_reason is None and all(check["result"] == "PASS" for check in checks):
                repair_audit["outcome"] = "repaired"
                repair_audit["stop_reason"] = None
                repair_audit["escalation"] = None
                checks = checks + [_svc().repair_pass_check(repair_audit)]
            else:
                if stop_reason is None:
                    stop_reason = "repair_limit_reached"
                repair_audit["outcome"] = "escalated"
                repair_audit["stop_reason"] = stop_reason
                repair_audit["escalation"] = _svc().repair_escalation(stop_reason)
                checks = checks + [_svc().repair_failure_check(repair_audit, stop_reason)]
        sha256 = stable_json_sha256(declared)
        for file in files:
            if file["path"] in declared_bases:
                file["base_sha256"] = declared_bases[file["path"]]
        # mock 收紧：生产或审校任一为 mock，证据只能标 mock，不得冒充 real。
        verification_mode = "real" if (live_producer and live_reviewer) else "mock"
        return {"artifact_id": item["task_id"], "version": version, "sha256": sha256, "files": files, "bindings": bindings,
                "checks": checks, "created_at": _svc().utc_now_iso(), "producer": producer,
                "verification_mode": verification_mode,
                **({"sys_input_normalizations": input_normalizations} if input_normalizations else {}),
                **({"worker_model": producer_served_model or producer_model_used or agent.model or ("Mock" if agent.adapter == "mock" else "默认模型"),
                    "requested_model": producer_model_used or agent.model,
                    **({"served_model": producer_served_model} if producer_served_model else {}),
                    **({"fallback_used": True, "fallback_model": agent.fallback_model} if producer_fallback_used and agent.fallback_model else {}),
                    "worker_provider": agent.provider, "worker_mode": agent.adapter} if agent else {}),
                **({"repair": repair_audit} if repair_audit is not None else {})}

    def _record_ai_failure(self, session, bundle, action: str, body: dict, calls: Calls, exc: BaseException) -> None:
        """Persist an L3 model-call failure as an event + recoverable state without losing other results."""
        key = (session.project_id, session.spec_version)
        error_code = exc.code if isinstance(exc, OrchestratorError) else type(exc).__name__
        message = self.guard.redact_text(exc.message if isinstance(exc, OrchestratorError) else str(exc))
        details = self.guard.redact_obj(exc.details) if isinstance(exc, OrchestratorError) else {}
        internal_error = (
            not isinstance(exc, OrchestratorError)
            and isinstance(exc, _INTERNAL_RUNTIME_ERROR_TYPES)
        )
        if internal_error:
            error_code = "ERR_INTERNAL_RUNTIME"
            details = {
                "reason": "internal_runtime_error",
                "error_type": type(exc).__name__,
                "error_class": "internal",
                "retryable": False,
            }
        circuit_open_no_alternate = (
            str(details.get("reason") or "") == "circuit_open_no_alternate"
            or (
                details.get("circuit_open") is True
                and details.get("retryable") is False
            )
        )
        calls_error = getattr(calls, "last_error", None)
        if isinstance(calls_error, dict):
            calls_error = self.guard.redact_obj(calls_error)
        actual_model = str(
            details.get("model")
            or (calls_error or {}).get("model")
            or getattr(calls, "last_requested_model", "")
            or getattr(calls, "last_model_used", "")
            or ""
        ).strip()
        call_role = str(details.get("call_role") or (calls_error or {}).get("call_role") or "").strip()
        call_discipline = str(
            details.get("discipline") or (calls_error or {}).get("discipline") or ""
        ).strip()
        requested_model = str(
            details.get("requested_model")
            or (calls_error or {}).get("requested_model")
            or actual_model
        ).strip()
        actual_provider = str(
            details.get("provider") or (calls_error or {}).get("provider") or ""
        ).strip()
        now = _svc().utc_now_iso()
        # NO_VERDICT：传输/限流/超时/5xx/检查器崩溃/本地工种锁临时忙没有产生验收结论，
        # 与语义打回（REJECT）分离——不判失败、不打回生产者、不计返工。
        machine = None if (internal_error or circuit_open_no_alternate) else _svc().classify_machine_failure(
            error_code, details, calls_error, message)
        # 内部确定性检查错误（如 L1 检查器自身抛 TypeError）不属于模型输出错误：
        # 记录清楚并允许重试，避免把「检查器崩了」误报成不可重试的产物缺陷。
        retryable = False if (internal_error or circuit_open_no_alternate) else (
            error_code in {
                "ERR_EXEC_AI_PROVIDER",
                "ERR_EXEC_AI_RESPONSE",
                "ERR_EXEC_L1_INTERNAL",
            }
            or bool(details.get("retryable"))
            or (isinstance(machine, dict) and machine.get("kind") == "transient_lock_conflict")
        )
        verdict = (
            "INTERNAL_ERROR"
            if internal_error
            else (
                VERDICT_NO_VERDICT
                if (machine or circuit_open_no_alternate)
                else VERDICT_REJECT
            )
        )
        error_entry = {
            "at": now,
            "action": action,
            "error_code": error_code,
            "message": message[:1000],
            "details": details,
            **({"model": actual_model} if actual_model else {}),
            **({"requested_model": requested_model} if requested_model else {}),
            **({"provider": actual_provider} if actual_provider else {}),
            **({"call_role": call_role} if call_role else {}),
            **({"discipline": call_discipline} if call_discipline else {}),
            "calls_used": int(getattr(calls, "count", 0) or 0),
            "cost": round(float(getattr(calls, "cost", 0.0) or 0.0), 6),
            "retryable": retryable,
            "calls_error": calls_error,
            "verdict": verdict,
            **({"machine_failure": machine} if machine else {}),
            **({"circuit_open": True} if circuit_open_no_alternate else {}),
            **({"error_class": "internal", "error_type": type(exc).__name__}
               if internal_error else {}),
        }
        logger.warning(
            "L3 AI call failed [project=%s action=%s task=%s error=%s]: %s",
            session.project_id,
            action,
            body.get("task_id") if isinstance(body, dict) else None,
            error_code,
            message[:300],
        )
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = self._load(db, key)
                group = None
                item = None
                # 先验证授权与世代、再记录错误（清单第 11 项）：迟到的
                # 旧授权/旧世代失败不得写 last_ai_error/feedback、不得改
                # 状态或重试计数。旧实现先写错误再验 claim，且授权不匹配
                # 时回落 group_id 查找，旧世代错误会污染新世代。
                stale_reason = None
                if plan:
                    auth = body.get("authorization_id") if isinstance(body, dict) else None
                    gid = body.get("group_id") if isinstance(body, dict) else None
                    if auth is not None:
                        group = next(
                            (g for g in plan["dispatched"].values()
                             if g["manifest"]["authorization_id"] == auth),
                            None,
                        )
                        if group is None:
                            stale_reason = "authorization_mismatch"
                        elif isinstance(gid, str) and group["group_id"] != gid:
                            stale_reason = "authorization_group_mismatch"
                            group = None
                    elif isinstance(gid, str):
                        group = plan["dispatched"].get(gid)
                    if group is not None and action == "submit":
                        tid = body.get("task_id") if isinstance(body, dict) else None
                        candidate_item = group["items"].get(tid) if isinstance(tid, str) else None
                        claim = (candidate_item or {}).get("claim") or {}
                        same_claim = (
                            candidate_item is not None
                            and candidate_item.get("state") == "EXECUTING"
                            and claim.get("generation") == body.get("generation")
                            and claim.get("token") == body.get("claim_token")
                        )
                        if same_claim:
                            item = candidate_item
                        else:
                            stale_reason = "claim_replaced"
                elif action == "submit":
                    stale_reason = "plan_missing"
                if stale_reason is not None:
                    # 丢弃迟到错误：不写状态、不发事件、不保存计划。
                    logger.warning(
                        "Dropping stale L3 AI failure [project=%s action=%s task=%s "
                        "error=%s reason=%s]: %s",
                        session.project_id, action,
                        body.get("task_id") if isinstance(body, dict) else None,
                        error_code, stale_reason, message[:300],
                    )
                    return
                if item is not None:
                    item["last_ai_error"] = error_entry
                    item["claim"] = None
                    if circuit_open_no_alternate:
                        model_name = str(
                            details.get("model")
                            or getattr(calls, "last_requested_model", "")
                            or getattr(calls, "last_model_used", "")
                            or ""
                        ).strip()
                        if not model_name:
                            matched = re.search(r"模型\s*([^\s，。]+)", message)
                            model_name = matched.group(1) if matched else "当前模型"
                        item["machine_failure_streak"] = 0
                        self._park_item_for_human(
                            db, key, group, item, kind="circuit_open",
                            verdict=VERDICT_NO_VERDICT,
                            reason=(
                                f"模型 {model_name} 连续超时/故障已触发熔断且模型池无可用异构替代，"
                                "请在模型中心测通其他异构模型或切换模型后点击开启新一轮"
                            ),
                            extra={
                                "circuit_open": True,
                                "reason_code": "circuit_open_no_alternate",
                                "model": model_name,
                            },
                        )
                    elif internal_error:
                        # 执行层代码缺陷：不写生产者 feedback、不自动重试，挂起待人工。
                        item["machine_failure_streak"] = 0
                        self._park_item_for_human(
                            db, key, group, item, kind="internal_error",
                            verdict="INTERNAL_ERROR",
                            reason=(
                                f"执行层内部运行时异常（{type(exc).__name__}）："
                                "代码缺陷导致，非产物缺陷；已挂起待人工，"
                                "未打回生产者、未自动重试。"
                            ),
                            extra={
                                "internal_error": {
                                    "error_type": type(exc).__name__,
                                    "message": message[:1000],
                                }
                            },
                        )
                    elif machine:
                        # 机器失败：不写 feedback（不是生产者的错）、不计
                        # machine_gap/god 返工；连败达上限挂起待人工。
                        streak = int(item.get("machine_failure_streak") or 0) + 1
                        item["machine_failure_streak"] = streak
                        error_entry["machine_failure_streak"] = streak
                        if streak >= _svc().NO_VERDICT_MAX_MACHINE_RETRIES:
                            self._park_item_for_human(
                                db, key, group, item, kind="no_verdict",
                                verdict=VERDICT_NO_VERDICT,
                                reason=(f"机器失败（{machine['kind']}）连续 {streak} 次"
                                        "仍无验收结论（NO_VERDICT），已挂起待人工；"
                                        "未判失败、未打回生产者。"),
                                extra={"machine_failure": machine,
                                       "machine_failure_streak": streak})
                        else:
                            self._transition(
                                db, key, group, item, "QUEUED", "execution",
                                reason="ai_call_failed_no_verdict",
                                error_code=error_code, verdict=verdict,
                            )
                    else:
                        item["machine_failure_streak"] = 0
                        # 把本次 AI 调用失败的原因写进 feedback，让下一次重试（同一 claim 生命周期内）
                        # 能看到「上次为什么失败」，而不是从零开始重复同样的错误。
                        failure_note = f"上次生成失败（{error_code}）：{message[:600]}"
                        if retryable and failure_note not in _feedback_list(item.get("feedback")):
                            item["feedback"] = _feedback_list(item.get("feedback")) + [failure_note]
                        self._transition(
                            db, key, group, item, "QUEUED", "execution",
                            reason="ai_call_failed", error_code=error_code,
                            verdict=verdict,
                        )
                    group["state_revision"] += 1
                if group is not None and action != "submit":
                    group["last_ai_error"] = error_entry
                    if internal_error:
                        group.pop("no_verdict", None)
                        group["internal_error"] = {
                            "error_type": type(exc).__name__,
                            "message": message[:1000],
                            "at": now,
                        }
                    elif machine:
                        # 回填复验/终检侧传输失败：只标记 NO_VERDICT 待重试，
                        # 不得据此判终检失败（终检侧同名三态消费此标记）。
                        group["no_verdict"] = {
                            "verdict": VERDICT_NO_VERDICT,
                            "action": action,
                            "at": now,
                            "machine_failure": machine,
                            "error_code": error_code,
                        }
                    else:
                        group.pop("no_verdict", None)
                payload = {
                    **error_entry,
                    **({"group_id": group["group_id"]} if group is not None else {}),
                    **({"task_id": body.get("task_id")} if isinstance(body, dict) and body.get("task_id") else {}),
                }
                self._emit(
                    db, key, group,
                    "internal_error" if internal_error else "ai_call_failed",
                    payload, source="execution", actor="system",
                )
                if plan is not None:
                    self._save(db, key, plan)
        except Exception as record_exc:  # never mask the original model error
            logger.error("Failed to persist L3 AI failure event: %s", record_exc)

    def _renew_claim(self, session, body: dict) -> bool:
        """模型调用期间续租当前 claim；token 不变，只把 expires_at 推后。

        返回 True 表示续租成功。任何异常都不向外抛（心跳不得中断模型调用）：
        续租失败时 submit 复核仍会给出 ``claim_expired``/``claim_replaced`` 的明确原因。
        """
        if not isinstance(body, dict):
            return False
        task_id = body.get("task_id")
        group_id = body.get("group_id")
        token = body.get("claim_token")
        if not isinstance(task_id, str) or not isinstance(token, str):
            return False
        key = (session.project_id, session.spec_version)
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = self._load(db, key)
                if not plan:
                    return False
                group = None
                if isinstance(group_id, str):
                    group = plan.get("dispatched", {}).get(group_id)
                if group is None:
                    group = next(
                        (g for g in plan.get("dispatched", {}).values() if task_id in (g.get("items") or {})),
                        None,
                    )
                item = (group or {}).get("items", {}).get(task_id)
                claim = (item or {}).get("claim")
                if not claim or claim.get("token") != token:
                    return False
                if claim.get("expires_at", 0) <= time.time():
                    return False
                claim["expires_at"] = time.time() + _svc().CLAIM_SECONDS
                self._save(db, key, plan)
                return True
        except Exception as exc:  # pragma: no cover - 心跳失败仅记录
            logger.warning("L3 claim 续租失败 [project=%s task=%s]: %s", session.project_id, task_id, exc)
            return False

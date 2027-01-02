"""Deterministic E9 evidence routing and E10 blocking projections."""

from __future__ import annotations

from collections import defaultdict

from se_contracts.rework_ledger import summarize_failure as _summarize_ledger_failure

CONFIDENCE_THRESHOLD = 0.6
WARNING_LEVELS = {3: 1, 5: 2, 7: 3}

#: Total-merger adjudication scope (bornshinenew scheme §3.3/§6).  The legacy
#: ``orchestrator_merge`` spelling is kept as an input alias so stored events,
#: pending reviews and the current frontend keep working; everything new is
#: recorded as ``total_merge``.
TOTAL_MERGE_SCOPE = "total_merge"
LEGACY_TOTAL_MERGE_SCOPE = "orchestrator_merge"
REWORK_SCOPES = ("item", "merge_itself", TOTAL_MERGE_SCOPE)


def normalize_scope(scope):
    """Map the legacy orchestrator-merge scope onto ``total_merge``."""
    if scope == LEGACY_TOTAL_MERGE_SCOPE:
        return TOTAL_MERGE_SCOPE
    return scope


def evidence_catalog(group):
    candidate = group["candidate"]
    if not candidate:
        return {}
    catalog = {path: ("item", tid) for tid, item in candidate["items"].items() for path in item["files"]}
    # Bindings / generated connector files are produced by the total merger
    # itself (scheme §6): a failure there is a total_merge problem, fixed by
    # bumping merge_revision and re-running the merge, never by bouncing
    # production.  ``merge_itself`` stays reserved for the in-package merge
    # step (ordering/packaging) and is only chosen explicitly.
    catalog["PACKAGE.BINDINGS.v1"] = (TOTAL_MERGE_SCOPE, None)
    catalog["PACKAGE.GENERATED.v1"] = (TOTAL_MERGE_SCOPE, None)
    catalog[".se-total.json"] = (TOTAL_MERGE_SCOPE, None)
    delivery = group["delivery"] or {}
    for path in delivery.get("managed_outputs") or []:
        if isinstance(path, str) and path:
            catalog[path] = (TOTAL_MERGE_SCOPE, None)
    for check in delivery.get("verification", []):
        if not isinstance(check, dict) or check.get("result") == "NOT_RUN":
            continue
        check_id = check.get("check_id")
        if not check_id or check_id in ("PACKAGE.BINDINGS.v1", "PACKAGE.GENERATED.v1"):
            continue
        task_id = check.get("task_id") or check.get("item_id")
        if isinstance(task_id, str) and task_id in candidate["items"]:
            catalog[check_id] = ("item", task_id)
        # Generic check_ids without a task are not evidence of a
        # total-merge connector fault; only bindings/generated/managed
        # paths above map to total_merge.
    return catalog


def downstream(start, children):
    pending = list(children.get(start, ()))
    result = set()
    while pending:
        target = pending.pop()
        if target in result:
            continue
        result.add(target)
        pending.extend(children.get(target, ()))
    return result


def impacted(plan, session, group, item):
    item_children = {tid: entry["downstream_intra"] for tid, entry in group["items"].items()}
    item_ids = downstream(item["task_id"], item_children)
    task_children = defaultdict(list)
    for tid, task in session.tasks.items():
        for parent in plan.get("task_edges", {}).get(tid, task.depends_on):
            task_children[parent].append(tid)
    for gid, entry in plan["groups"].items():
        if gid == group["group_id"]:
            continue
        for parent in [*entry["depends_on"], *entry["external_tasks"]]:
            task_children[parent].append(gid)
        task_children[gid].extend(entry["task_ids"])
    affected = downstream(group["group_id"], task_children) | downstream(item["source_task_id"], task_children)
    group_ids = affected & plan["groups"].keys()
    task_ids = affected & session.tasks.keys()
    return sorted(item_ids), sorted(task_ids), sorted(group_ids)


def release_rework(plan, session, rejected, *, scoped=False):
    """Find affected execution packages and the source DAG projection they gate.

    ``scoped=True`` is the explicit-adjudication path (reject_total with
    rejected_task_ids / rejected_group_ids): only the named tasks' own
    groups reopen.  Downstream groups keep their delivery; in
    total-merger mode the revised package marks merged downstream
    packages DIRTY on merge, and they clear via receive reverify --
    reopening every downstream group for re-production (the legacy
    closure below) destroys already-merged work that only needs
    re-verification (2026-12-21: rejecting TECH+INTEG reopened all
    8 groups because TECH is the DAG root).  Without explicit
    adjudication the conservative full downstream closure applies.
    """
    groups = plan["groups"]
    if scoped:
        direct = {tid for tid in rejected
                  if any(tid in entry["task_ids"] for entry in groups.values())}
        affected = {gid for gid, entry in groups.items()
                    if direct.intersection(entry["task_ids"])}
        # Intra-group downstream items are reopened by
        # _reopen_release_group; mirror them in the reset record.
        reset = set(direct)
        dispatched = plan.get("dispatched") or {}
        for gid in affected:
            items = (dispatched.get(gid) or {}).get("items") or {}
            children = {tid: item.get("downstream_intra") or []
                        for tid, item in items.items()}
            for tid in direct.intersection(items):
                reset |= downstream(tid, children)
        return direct, affected, set(), set(direct), reset
    children = defaultdict(list)
    for tid, task in session.tasks.items():
        for parent in plan.get("task_edges", {}).get(tid, task.depends_on):
            children[parent].append(tid)

    def closure(seeds):
        return seeds | set().union(*(downstream(tid, children) for tid in seeds))

    direct = closure(rejected)
    groups = plan["groups"]
    affected = {gid for gid, entry in groups.items() if direct.intersection(entry["task_ids"])}
    rebuild_all = set()
    while True:
        source_ids = {tid for gid in affected for tid in groups[gid]["task_ids"]}
        reset = closure(direct | source_ids)
        consumers = {
            gid
            for gid, entry in groups.items()
            if affected.intersection(entry["depends_on"]) or reset.intersection(entry["external_tasks"])
        }
        if consumers <= rebuild_all:
            return direct, affected, rebuild_all, source_ids, reset
        rebuild_all.update(consumers)
        affected.update(consumers)


def active_freezes(plan):
    for group in plan.get("dispatched", {}).values():
        for item in group["items"].values():
            block = item.get("blocking")
            if block and block.get("frozen_at") and not block.get("resolved_at"):
                yield block


# ---------------------------------------------------------------------------
# NO_VERDICT 三态与收敛硬闸（2026-12-21 修复轮 D）
#
# 验收结论三态，与终检侧（total_verify / QA-FINAL）共用命名：
#   PASS       验收通过
#   REJECT     语义打回（产物/审校明确不通过，计返工、给生产者反馈）
#   NO_VERDICT 机器失败（传输/限流/超时/5xx/检查器内部崩溃）：没有产生
#              验收结论，不得判终检失败、不得打回生产者、不得计返工次数；
#              重试耗尽后挂起待人工（WAITING_DISPOSITION + blocking 标记）。
# ---------------------------------------------------------------------------

import hashlib as _hashlib
import json as _json
import re as _re

VERDICT_PASS = "PASS"
VERDICT_REJECT = "REJECT"
VERDICT_NO_VERDICT = "NO_VERDICT"
VERDICTS = (VERDICT_PASS, VERDICT_REJECT, VERDICT_NO_VERDICT)

#: 机器失败连续重试上限（与 autorun 默认 max_item_retries=3 对齐）：
#: 达到后挂起待人工，不再自动烧轮次。语义打回不走这条计数。
NO_VERDICT_MAX_MACHINE_RETRIES = 3

#: 同错误指纹 / 产物哈希无变化的收敛硬闸阈值：连续达到即硬停车挂起待人工。
CONVERGENCE_FINGERPRINT_THRESHOLD = 2

#: 2-cycle 震荡（A→B→A→B）检测窗口：至少 4 条失败记录。
CONVERGENCE_OSCILLATION_WINDOW = 4

#: 必须人工裁决、禁止自动 retryround 重开的挂起 kind 集合。
#: server.py 现有 `_HARD_PARKED_KINDS` 应在合流阶段改为引用本共享常量。
HARD_PARKED_KINDS = (
    "convergence_gate",
    "no_verdict",
    "retry_exhausted",
    "internal_error",
    "total_rework_exhausted",
)

_MACHINE_REASONS = frozenset({
    "rate_limit", "rate_limited", "too_many_requests", "quota",
    "timeout", "timed_out", "deadline_exceeded",
    "transport", "connection", "connection_error", "connect_error",
    "network", "dns", "tls", "eof", "reset", "broken_pipe",
    "server_error", "upstream_error", "provider_unavailable",
    "service_unavailable", "bad_gateway", "gateway_timeout",
    "overloaded", "capacity",
    # 响应体/推理体超出传输上限属于机器/传输失败（不是生产者语义拒绝），
    # 必须判 NO_VERDICT、不污染生产者 feedback、不清零 machine_failure_streak。
    "body_too_large", "wire_limit_exceeded", "effective_body_too_large",
})
_MACHINE_MESSAGE_HINTS = (
    "429", "too many requests", "rate limit", "限流", "超时", "timeout",
    "timed out", "connection", "连接失败", "断连", "502", "503", "504",
    "bad gateway", "service unavailable", "gateway timeout",
)


def _status_of(details):
    if not isinstance(details, dict):
        return None
    for key in ("http_status", "status", "status_code", "upstream_status"):
        value = details.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


_TRANSIENT_LOCK_EXCLUSIONS = ("revision", "修订", "授权", "摘要", "digest", "hash", "领取凭证")


def classify_machine_failure(error_code, details=None, calls_error=None, message=""):
    """机器失败（NO_VERDICT）分类；语义失败返回 None。

    只认结构化信号优先：错误码 ERR_EXEC_AI_PROVIDER（传输/限流/超时/5xx
    在 ai.Calls 内已重试+备用模型降级后仍失败）与 ERR_EXEC_L1_INTERNAL
    （确定性检查器自身崩溃）是机器失败；details/calls_error 带 429/5xx
    状态或机器类 reason 同样是；ERR_EXEC_CONFLICT 仅在消息明确为本地工种/
    资源锁临时忙（含“正忙”或“busy”，排除修订号/授权/摘要等业务冲突）时
    归类为 ``transient_lock_conflict``（NO_VERDICT 可重试竞争）。
    ERR_EXEC_AI_RESPONSE（模型返回非法内容）是生产者语义问题，不在此列。
    message 提示仅在错误码为 provider 类时作辅助归类（reason 细分），不单独
    把语义错误洗成机器失败。
    """
    details = details if isinstance(details, dict) else {}
    calls_error = calls_error if isinstance(calls_error, dict) else {}
    nested = calls_error.get("details") if isinstance(calls_error.get("details"), dict) else {}
    status = _status_of(details) or _status_of(nested) or _status_of(calls_error)
    reason = str(details.get("reason") or nested.get("reason") or "").strip().lower()
    code = str(error_code or "")
    if code == "ERR_EXEC_L1_INTERNAL":
        return {"verdict": VERDICT_NO_VERDICT, "kind": "checker_internal",
                "error_code": code, "http_status": status, "reason": reason or "l1_internal"}
    if code == "ERR_EXEC_CONFLICT":
        text = str(message or "").lower()
        if (
            (("正忙" in text) or ("busy" in text))
            and not any(hint in text for hint in _TRANSIENT_LOCK_EXCLUSIONS)
        ):
            return {"verdict": VERDICT_NO_VERDICT, "kind": "transient_lock_conflict",
                    "error_code": code, "http_status": status, "reason": reason or "transient_lock_conflict"}
    machine = (
        code == "ERR_EXEC_AI_PROVIDER"
        or status == 429
        or (isinstance(status, int) and status >= 500)
        or reason in _MACHINE_REASONS
        or bool(details.get("machine_failure") or nested.get("machine_failure"))
    )
    if not machine:
        return None
    if status == 429 or reason in {"rate_limit", "rate_limited", "too_many_requests", "quota"}:
        kind = "rate_limit"
    elif reason in {"timeout", "timed_out", "deadline_exceeded"}:
        kind = "timeout"
    elif isinstance(status, int) and status >= 500:
        kind = "upstream_5xx"
    elif reason in _MACHINE_REASONS:
        kind = "transport"
    else:
        text = str(message or "").lower()
        if any(hint in text for hint in ("429", "rate limit", "限流")):
            kind = "rate_limit"
        elif any(hint in text for hint in ("超时", "timeout", "timed out")):
            kind = "timeout"
        elif any(hint in text for hint in _MACHINE_MESSAGE_HINTS):
            kind = "transport"
        else:
            kind = "provider"
    return {"verdict": VERDICT_NO_VERDICT, "kind": kind,
            "error_code": code, "http_status": status, "reason": reason or kind}


def _normalize_failure_text(text):
    """指纹归一化：抹掉数字/哈希/路径等易变部分，保留错误骨架。"""
    text = str(text or "").lower()
    text = _re.sub(r"[0-9a-f]{16,}", "<hash>", text)
    text = _re.sub(r"\d+(?:\.\d+)?", "<n>", text)
    text = _re.sub(r"\s+", " ", text).strip()
    return text[:400]


def failure_fingerprint(*, error_code="", failed_check_ids=(), message="",
                        artifact_sha256=""):
    """同一任务失败指纹：错误码 + 失败检查集合 + 归一化原因骨架。

    产物哈希单独记录（见 convergence_gate 的 unchanged 判定），不混入
    指纹——同一错误换了产物仍应被识别为同指纹，反之产物没变但错误
    变了也应停车，两条判据独立。
    """
    payload = {
        "error_code": str(error_code or ""),
        "failed_checks": sorted({str(c) for c in failed_check_ids if c}),
        "message": _normalize_failure_text(message),
    }
    return _hashlib.sha256(
        _json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:32]


def effective_convergence_threshold(
    item,
    *,
    roster=None,
    base_threshold=CONVERGENCE_FINGERPRINT_THRESHOLD,
):
    """计算收敛硬闸生效阈值。

    若当前子项工种启用了升级档（优先取 ``roster.escalation``，无 ``roster``
    时按默认升级策略判定），且历史版本与 ``model_escalation_events`` 中没有
    任何一版真正使用过升级档（``escalated: True``），则临时放宽 ``+1``，
    让第 3 次尝试由升级档接管跑一轮；一旦已有升级档版本尝试过仍同指纹失败，
    立即回到基础阈值触发硬停车。
    """
    from .escalation import (
        default_escalation_policies,
        effective_discipline,
        merge_escalation_policies,
    )

    item = item if isinstance(item, dict) else {}
    kind = effective_discipline(item.get("discipline") or "")
    configured = getattr(roster, "escalation", None) if roster is not None else None
    policies = (
        merge_escalation_policies(configured)
        if configured is not None
        else default_escalation_policies()
    )
    policy = policies.get(kind)
    if policy is None or not getattr(policy, "enabled", False):
        return base_threshold
    for version in item.get("versions") or []:
        if not isinstance(version, dict):
            continue
        esc = version.get("model_escalation")
        if isinstance(esc, dict) and esc.get("escalated"):
            return base_threshold
    for esc in item.get("model_escalation_events") or []:
        if isinstance(esc, dict) and esc.get("escalated"):
            return base_threshold
    return base_threshold + 1


def convergence_gate(history, *, threshold=CONVERGENCE_FINGERPRINT_THRESHOLD):
    """收敛硬闸：history 为按时间序的失败记录 [{fingerprint, artifact_sha256}]。

    最近 ``threshold`` 条同指纹，或最近 4 条构成 A→B→A→B 的 2-cycle
    震荡，或最近 ``threshold`` 条产物哈希相同且非空（产物无变化地反复失败），
    返回停车原因 dict；否则 None。
    WARNING_LEVELS 的人工打回警告阶梯与本闸独立、保持不变。
    """
    records = [r for r in (history or []) if isinstance(r, dict)]
    if threshold < 2:
        return None
    if len(records) >= CONVERGENCE_OSCILLATION_WINDOW:
        cycle = [
            str(r.get("fingerprint") or "")
            for r in records[-CONVERGENCE_OSCILLATION_WINDOW:]
        ]
        if (
            all(cycle)
            and cycle[-1] == cycle[-3]
            and cycle[-2] == cycle[-4]
            and cycle[-1] != cycle[-2]
        ):
            return {
                "gate": "oscillation_2cycle",
                "threshold": threshold,
                "fingerprints": [cycle[-2], cycle[-1]],
                "cycle_length": 2,
                "window": CONVERGENCE_OSCILLATION_WINDOW,
            }
    if len(records) < threshold:
        return None
    tail = records[-threshold:]
    fingerprints = [str(r.get("fingerprint") or "") for r in tail]
    if fingerprints[0] and len(set(fingerprints)) == 1:
        return {"gate": "same_failure_fingerprint", "threshold": threshold,
                "fingerprint": fingerprints[0], "consecutive": threshold}
    hashes = [str(r.get("artifact_sha256") or "") for r in tail]
    if hashes[0] and len(set(hashes)) == 1:
        return {"gate": "artifact_unchanged", "threshold": threshold,
                "artifact_sha256": hashes[0], "consecutive": threshold}
    return None


def total_rejection_constraint_entry(failure, *, fallback_reason="", kind="total_reject"):
    """Build one ledger entry (incl. fingerprint) for a total-merge rejection.

    Fingerprint uses the same :func:`failure_fingerprint` as the single-task
    ``SCREEN_REJECTED`` path; inputs are reduced to failing test/gate names and
    key assertion lines so two different failing tests never collide on the
    hash of an entire smoke JSON blob.
    """
    failure = failure if isinstance(failure, dict) else {}
    summary = _summarize_ledger_failure(failure, fallback_detail=fallback_reason)
    failure_code = str(failure.get("code") or "").strip() or "TOTAL_MERGE_REJECTED"
    fingerprint = failure_fingerprint(
        error_code=f"TOTAL_REJECT:{failure_code}",
        failed_check_ids=summary.get("failed_tests") or (),
        message=(
            summary.get("fingerprint_message")
            or summary.get("assertion_summary")
            or fallback_reason
            or failure_code
        ),
    )
    return {
        "kind": kind,
        "failure_category": summary.get("failure_category") or failure_code,
        "failure_fingerprint": fingerprint,
        "failed_tests": summary.get("failed_tests") or [],
        "passed_tests": summary.get("passed_tests") or [],
        "assertion_summary": (
            str(failure.get("detail") or fallback_reason
                or summary.get("assertion_summary") or "").strip()
        ),
    }

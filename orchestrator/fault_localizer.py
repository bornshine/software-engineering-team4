"""Confidence-tiered fault localization for task and seam failures (Milestone A2).

Implements ``docs/12_21_l2_acceptance_governance_and_integration_escalation.md`` v2.4 §4.3:

- Outputs ``fault_diagnosis/v1`` with ``attribution_confidence`` in
  ``{"INFRA", "HIGH", "MEDIUM", "LOW"}``.
- Explicitly records ``solo_passed_tasks`` as baseline context ONLY (passing solo
  never exonerates a task from cross-module integration blame).
- Keeps ``auto_reopen_high_confidence_only`` OFF by default so Stage A triages via human.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence, Set

from se_contracts.schemas import HandoffBundle, SessionState, TaskKind, TaskStatus

SCHEMA_VERSION = "fault_diagnosis/v1"

_INFRA_MARKERS = (
    "no_verdict",
    "timeout",
    "timed out",
    "connection reset",
    "connection refused",
    "connection error",
    "rate limit",
    "429",
    "sandbox",
    "access is denied",
    "transport",
    "unavailable",
    "broken pipe",
)


def _norm_path(value: str) -> str:
    return str(value or "").replace("\\", "/").lstrip("./").strip()


_FAULT_PATH_LINE_RE = re.compile(r"(?::\d+){1,2}$")


def _norm_owner_path(value: str) -> str:
    """Normalize a failing path/symbol before write-scope ownership lookup."""
    text = str(value or "").strip().strip("`'\"")
    text = text.replace("\\", "/")
    had_res = text.lower().startswith("res://")
    if had_res:
        text = text[6:]
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    if "::" in text:
        text = text.split("::", 1)[0]
    text = _FAULT_PATH_LINE_RE.sub("", text)
    text = text.strip()
    if had_res and text and not text.startswith("game/"):
        text = "game/" + text
    return text


def _path_matches_writable(path: str, writable_paths: Sequence[str]) -> bool:
    norm = _norm_path(path)
    if not norm:
        return False
    for raw_wp in writable_paths or []:
        wp = _norm_path(raw_wp).rstrip("/")
        if not wp:
            continue
        if wp.endswith("*"):
            prefix = wp[:-1]
            if norm.startswith(prefix):
                return True
        elif norm == wp or norm.startswith(wp + "/"):
            return True
    return False


def _task_to_group_map(e1_state: Optional[Dict[str, Any]]) -> Dict[str, str]:
    groups = ((e1_state or {}).get("plan") or {}).get("groups") or {}
    mapping: Dict[str, str] = {}
    for gid, entry in groups.items():
        if isinstance(entry, dict):
            for tid in entry.get("task_ids") or []:
                mapping[str(tid)] = str(gid)
    return mapping


def _is_infra_text(text: str) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in _INFRA_MARKERS)


def _owners_of_symbol(symbol: str, session: SessionState, bundle: Optional[HandoffBundle]) -> List[str]:
    owners: Set[str] = set()
    se = getattr(session, "state_events", None)
    if se is not None:
        for collection in (se.states, se.events, se.inputs):
            for item in collection or []:
                owner = getattr(item, "owner_req", None) or getattr(item, "req_id", None)
                if getattr(item, "id", None) == symbol and owner:
                    owners.add(str(owner))
    if not owners and bundle is not None:
        for sys_item in bundle.system_requirements.stage_deliverables:
            ids = {s.id for s in sys_item.exposed_state_ids} | {e.id for e in sys_item.emitted_event_ids}
            if symbol in ids:
                owners.add(str(sys_item.req_id))
    return sorted(owners)


def _owners_of_path(path: str, session: SessionState) -> List[str]:
    norm_path = _norm_owner_path(path)
    best_len = -1
    best_owners: List[str] = []
    for tid, task in sorted((session.tasks or {}).items()):
        for wp in task.writable_paths or []:
            norm_wp = str(wp or "").replace("\\", "/").lstrip("./")
            if not norm_wp:
                continue
            if norm_wp.endswith("/"):
                matched = norm_path.startswith(norm_wp)
            else:
                matched = norm_path == norm_wp or norm_path.startswith(norm_wp + "/")
            if not matched:
                continue
            plen = len(norm_wp)
            if plen > best_len:
                best_len = plen
                best_owners = [tid]
            elif plen == best_len and tid not in best_owners:
                best_owners.append(tid)
    if len(best_owners) > 1:
        tasks = getattr(session, "tasks", None) or {}
        non_tech = [
            tid for tid in best_owners
            if getattr(tasks.get(tid), "kind", None) != TaskKind.TECH
        ]
        if non_tech:
            best_owners = non_tech
    return sorted(best_owners)


def diagnose_failure(
    *,
    scope_id: str,
    session: SessionState,
    bundle: Optional[HandoffBundle] = None,
    e1_state: Optional[Dict[str, Any]] = None,
    seam_receipt: Optional[Dict[str, Any]] = None,
    verify_report: Optional[Dict[str, Any]] = None,
    infra_error: Optional[str] = None,
    auto_reopen_high_confidence_only: bool = False,
) -> Dict[str, Any]:
    """Classify a verification or seam failure into ``fault_diagnosis/v1``."""
    task_to_group = _task_to_group_map(e1_state)
    solo_passed = sorted(
        tid for tid, t in (session.tasks or {}).items() if t.state == TaskStatus.SUCCEEDED
    )
    evidence_chain: List[Dict[str, Any]] = []

    def _pack(
        confidence: str,
        reason: str,
        suspect_tasks: List[str],
        seam_pair: Optional[List[str]] = None,
        recommended_action: Optional[str] = None,
    ) -> Dict[str, Any]:
        suspects = sorted({str(t) for t in suspect_tasks if t})
        suspect_groups = sorted({task_to_group[t] for t in suspects if t in task_to_group})
        if recommended_action is None:
            if confidence == "INFRA":
                recommended_action = "RETRY_INFRA"
            elif confidence == "HIGH" and len(suspects) == 1:
                recommended_action = (
                    "AUTO_SCOPED_REOPEN" if auto_reopen_high_confidence_only else "PROPOSE_SCOPED_REOPEN"
                )
            else:
                recommended_action = "HUMAN_TRIAGE"
        return {
            "schema_version": SCHEMA_VERSION,
            "scope_id": str(scope_id or ""),
            "attribution_confidence": confidence,
            "reason": reason,
            "counts_as_substantive_failure": confidence != "INFRA",
            "solo_passed_tasks": solo_passed,
            "suspect_tasks": suspects,
            "suspect_groups": suspect_groups,
            "seam_pair": list(seam_pair) if seam_pair else None,
            "recommended_action": recommended_action,
            "auto_reopen_allowed": recommended_action == "AUTO_SCOPED_REOPEN",
            "evidence_chain": evidence_chain,
        }

    # 1. INFRA check (never counts as substantive failure)
    if infra_error and str(infra_error).strip():
        evidence_chain.append({"source": "infra_error", "detail": str(infra_error).strip()})
        return _pack("INFRA", f"基础设施/传输故障：{str(infra_error).strip()}", [])

    if isinstance(verify_report, dict):
        l2 = verify_report.get("level2") or {}
        decision = str(l2.get("decision") or "").upper()
        notes = str(l2.get("notes") or "")
        if decision == "NO_VERDICT" or (decision != "PASS" and _is_infra_text(notes)):
            evidence_chain.append({"source": "verify_report.level2", "decision": decision, "notes": notes})
            return _pack("INFRA", f"独立 QA 返回非实质判定（{decision or 'INFRA'}）", [])

    # 2. Seam receipt inspection
    if isinstance(seam_receipt, dict):
        failed_records = [
            cr for cr in (seam_receipt.get("check_records") or [])
            if isinstance(cr, dict) and cr.get("result") in ("FAIL", "NOT_RUN")
        ]
        if failed_records:
            symbol_owners: Set[str] = set()
            path_owners: Set[str] = set()
            has_replay_failure = False
            has_asset_failure = False
            has_unattributed_failure = False
            for cr in failed_records:
                cid = str(cr.get("check_id") or "")
                ev = cr.get("evidence") if isinstance(cr.get("evidence"), dict) else {}
                evidence_chain.append({"source": "seam_receipt", "check_id": cid, "seam_id": cr.get("seam_id"), "evidence": ev})
                rec_sym_owners: Set[str] = set()
                rec_path_owners: Set[str] = set()
                if cid == "SEAM.REPLAY.CROSS_MODULE":
                    has_replay_failure = True
                elif cid == "SEAM.ASSET.INDEX_BINDING":
                    has_asset_failure = True
                    for ref in ev.get("missing_refs") or []:
                        if isinstance(ref, dict):
                            if ref.get("req_id"):
                                rec_path_owners.add(str(ref["req_id"]))
                            if ref.get("identifier"):
                                rec_sym_owners.update(_owners_of_symbol(str(ref["identifier"]), session, bundle))
                            if ref.get("path"):
                                rec_path_owners.update(_owners_of_path(str(ref["path"]), session))
                    if not (rec_sym_owners or rec_path_owners):
                        has_unattributed_failure = True
                elif cid == "SEAM.CONTRACT.SYMBOL_CLOSURE":
                    for item in ev.get("unknown_ids") or []:
                        if isinstance(item, dict):
                            if item.get("identifier"):
                                rec_sym_owners.update(_owners_of_symbol(str(item["identifier"]), session, bundle))
                            if item.get("path"):
                                rec_path_owners.update(_owners_of_path(str(item["path"]), session))
                    for item in ev.get("contract_conflicts") or []:
                        if isinstance(item, dict):
                            for p in item.get("paths") or []:
                                rec_path_owners.update(_owners_of_path(str(p), session))
                    if not (rec_sym_owners or rec_path_owners):
                        has_unattributed_failure = True
                elif cid == "SEAM.BUILD_AND_ENTRY_STATIC":
                    for err in ev.get("entry_errors") or []:
                        if _is_infra_text(str(err)):
                            return _pack("INFRA", f"构建/入口静态环境异常：{err}", [])
                    has_unattributed_failure = True
                else:
                    has_unattributed_failure = True
                symbol_owners.update(rec_sym_owners)
                path_owners.update(rec_path_owners)

            all_owners = sorted(symbol_owners | path_owners)
            if has_replay_failure:
                # Cross-module replay conflict: try to recover seam req_ids from contract/receipt.
                pair: List[str] = all_owners[:2]
                if not pair:
                    rev_groups = sorted((seam_receipt.get("group_revisions") or {}).keys())
                    pair = rev_groups[:2] if len(rev_groups) >= 2 else rev_groups
                return _pack(
                    "MEDIUM",
                    "跨模块联合回放接缝失败（单任务可能已分别通过，但组合交互冲突）。",
                    all_owners or [t for t in solo_passed if task_to_group.get(t) in set(seam_receipt.get("group_revisions") or {})][:2],
                    seam_pair=pair or None,
                )
            if len(all_owners) == 1 and (symbol_owners or path_owners) and not has_unattributed_failure:
                kind_label = "资产索引绑定" if has_asset_failure else "唯一写域/唯一声明符号"
                return _pack(
                    "HIGH",
                    f"{kind_label}确定性定位到单一责任任务 {all_owners[0]}。",
                    all_owners,
                )
            if all_owners and (len(all_owners) >= 2 or has_unattributed_failure):
                return _pack(
                    "MEDIUM",
                    f"接缝检查涉及多个候选任务/写域或存在未归因失败 {all_owners}，交人工/QA 分诊。",
                    all_owners,
                    seam_pair=all_owners[:2] if len(all_owners) >= 2 else None,
                )
            return _pack(
                "LOW",
                "接缝失败但缺少单一写域或唯一符号归因证据，需人工分诊。",
                [],
            )

    # 3. Single-task verify_report inspection
    if isinstance(verify_report, dict):
        task_id = str(verify_report.get("task_id") or scope_id or "")
        l2 = verify_report.get("level2") or {}
        findings = [f for f in (l2.get("findings") or []) if isinstance(f, dict) and f.get("result") == "FAIL"]
        path_or_sym_owners: Set[str] = set()
        has_semantic_only = False
        for f in findings:
            cat = str(f.get("failure_category") or "").upper()
            sym = str(f.get("failing_symbol_or_path") or "").strip()
            evidence_chain.append({"source": "verify_report.finding", "ac_id": f.get("ac_id"), "failure_category": cat or None, "failing_symbol_or_path": sym or None})
            if cat in ("WRITE_SCOPE", "BUILD_OR_IMPORT", "CONTRACT_SYMBOL") and sym:
                matched = _owners_of_symbol(sym, session, bundle) or _owners_of_path(sym, session)
                if matched:
                    path_or_sym_owners.update(matched)
                elif task_id in (session.tasks or {}):
                    path_or_sym_owners.add(task_id)
            else:
                has_semantic_only = True
        if len(path_or_sym_owners) == 1 and not has_semantic_only:
            only = next(iter(path_or_sym_owners))
            return _pack("HIGH", f"机器级技术错误唯一指向任务 {only}。", [only])
        if len(path_or_sym_owners) >= 2:
            owners_list = sorted(path_or_sym_owners)
            return _pack("MEDIUM", f"涉及多个模块写域/符号 {owners_list}，交人工分诊。", owners_list, seam_pair=owners_list[:2])
        if findings:
            return _pack(
                "LOW",
                "语义/视觉/体验类 QA 未通过，缺少唯一文件路径或符号栈证据，需人工/QA 分诊。",
                [task_id] if task_id in (session.tasks or {}) else [],
            )

    return _pack("LOW", "缺少足够机器级归因证据，默认转人工分诊。", [])

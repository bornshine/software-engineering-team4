"""Explicit ``acceptance-basis/v2 -> v3`` clause-diff migration tool (Milestone A2).

Implements ``docs/12_21_l2_acceptance_governance_and_integration_escalation.md`` v2.4 §8.3:

- Never auto-migrates in-flight ``v2`` projects.
- On explicit operator call: pauses/snapshots ``v2`` state, compiles ``v3``
  ``AcceptanceContractV1``, diffs every clause (inheriting ONLY semantically
  equivalent clauses whose strength & threshold did NOT tighten), marks
  tightened clauses and new required seams dirty, invalidates old G2 scenario
  approval, and requires human G2 re-approval before resuming.
"""

from __future__ import annotations

from typing import Any, Dict, List, Set

from se_contracts.seam_governance import AcceptanceContractV1, parse_l1_acceptance_intent
from se_contracts.check_registry import get_registered_numeric_probes
from se_contracts.release_plan import GOVERNED_BASIS_SCHEMA_VERSION

from .acceptance_compiler import compile_acceptance_contract
from .state_store import utc_now_iso

_STRENGTH_RANK = {"ADVISORY": 0, "TARGET": 1, "HARD": 2}


def _collect_v2_ac_index(old_basis: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Index v2/v3 ``acceptance_criteria`` entries by ``source_ac_id`` (best-effort)."""
    out: Dict[str, Dict[str, Any]] = {}
    # Real acceptance-basis/v3 stores compiled items under acceptance_contract.tasks.
    v3_tasks = ((old_basis.get("acceptance_contract") or {}).get("tasks"))
    if isinstance(v3_tasks, dict):
        for tid, items in v3_tasks.items():
            if not isinstance(items, list):
                continue
            for idx, item in enumerate(items, start=1):
                if not isinstance(item, dict):
                    continue
                s = str(item.get("source_text") or item.get("observable_statement") or "").strip()
                if not s:
                    continue
                intent = parse_l1_acceptance_intent(s, req_id=str(tid), index=idx)
                key = str(item.get("source_ac_id") or intent.source_ac_id)
                out[key] = {
                    "task_id": str(tid),
                    "source_text": s,
                    "strength": str(item.get("strength") or intent.strength),
                    "active_threshold": intent.target_spec.active_threshold if intent.target_spec else None,
                    "direction": intent.target_spec.direction if intent.target_spec else None,
                }
    task_acs = old_basis.get("task_acceptance") or old_basis.get("tasks") or {}
    if isinstance(task_acs, dict):
        # Real acceptance-basis/v2 uses {"source": ..., "tasks": [{"task_id": ..., "ac_ids": ..., "criteria_sha256": ...}]}.
        summary_list = task_acs.get("tasks")
        if isinstance(summary_list, list):
            for entry in summary_list:
                if not isinstance(entry, dict):
                    continue
                tid = str(entry.get("task_id") or "")
                if not tid:
                    continue
                if isinstance(entry.get("acceptance_criteria"), list):
                    for idx, txt in enumerate(entry["acceptance_criteria"], start=1):
                        s = str(txt or "").strip()
                        if not s:
                            continue
                        intent = parse_l1_acceptance_intent(s, req_id=tid, index=idx)
                        out[intent.source_ac_id] = {
                            "task_id": tid,
                            "source_text": s,
                            "strength": intent.strength,
                            "active_threshold": intent.target_spec.active_threshold if intent.target_spec else None,
                            "direction": intent.target_spec.direction if intent.target_spec else None,
                        }
                else:
                    # Hash-only v2 summary cannot prove clause text/threshold equality directly.
                    out[f"__v2_task_sha__:{tid}"] = {
                        "task_id": tid,
                        "criteria_sha256": entry.get("criteria_sha256"),
                        "ac_ids": list(entry.get("ac_ids") or []),
                    }
        for tid, entry in task_acs.items():
            if tid in ("source", "tasks", "sha256"):
                continue
            ac_list = entry if isinstance(entry, list) else (entry.get("acceptance_criteria") if isinstance(entry, dict) else [])
            for idx, txt in enumerate(ac_list or [], start=1):
                if isinstance(txt, dict):
                    continue
                s = str(txt or "").strip()
                if not s:
                    continue
                intent = parse_l1_acceptance_intent(s, req_id=str(tid), index=idx)
                out[intent.source_ac_id] = {
                    "task_id": str(tid),
                    "source_text": s,
                    "strength": intent.strength,
                    "active_threshold": intent.target_spec.active_threshold if intent.target_spec else None,
                    "direction": intent.target_spec.direction if intent.target_spec else None,
                }
    return out


def _threshold_tightened(old_dir: Any, old_val: Any, new_dir: Any, new_val: Any) -> bool:
    if old_val is None and new_val is None:
        return False
    if old_val is None and new_val is not None:
        return True
    if old_val is not None and new_val is None:
        return True
    if old_dir != new_dir:
        return True
    try:
        o = float(old_val)
        n = float(new_val)
    except (TypeError, ValueError):
        return True
    if new_dir == "upper_bound":
        return n < o
    if new_dir == "lower_bound":
        return n > o
    return n != o


def diff_v2_vs_v3_clauses(
    old_basis: Dict[str, Any],
    new_contract: AcceptanceContractV1,
) -> Dict[str, Any]:
    """Deterministically diff a legacy ``v2`` basis against a compiled ``v3`` contract."""
    old_index = _collect_v2_ac_index(old_basis or {})
    clause_diffs: List[Dict[str, Any]] = []
    inheritable_tasks: Set[str] = set()
    dirty_tasks: Set[str] = set()

    # When v2 only recorded per-task criteria_sha256, match task-level AC hash deterministically.
    from se_contracts.hashing import stable_json_sha256

    new_texts_by_task: Dict[str, List[str]] = {}
    for tc in new_contract.task_clauses:
        new_texts_by_task.setdefault(tc.task_id, []).append(tc.source_text)
    task_sha_match: Dict[str, bool] = {}
    for tid, texts in new_texts_by_task.items():
        v2_meta = old_index.get(f"__v2_task_sha__:{tid}")
        if isinstance(v2_meta, dict) and v2_meta.get("criteria_sha256"):
            task_sha_match[tid] = stable_json_sha256(texts) == v2_meta["criteria_sha256"]

    for tc in new_contract.task_clauses:
        prev = old_index.get(tc.source_ac_id)
        if prev is None and task_sha_match.get(tc.task_id):
            inheritable_tasks.add(tc.task_id)
            clause_diffs.append(
                {
                    "clause_id": tc.clause_id,
                    "task_id": tc.task_id,
                    "status": "inheritable",
                    "reason": "v2 任务级 criteria_sha256 与当前条款文本哈希完全一致。",
                }
            )
            continue
        if prev is None:
            dirty_tasks.add(tc.task_id)
            clause_diffs.append(
                {
                    "clause_id": tc.clause_id,
                    "task_id": tc.task_id,
                    "status": "dirty_new_clause",
                    "reason": "v2 基线中不存在该条款。",
                }
            )
            continue
        old_rank = _STRENGTH_RANK.get(str(prev.get("strength") or "HARD"), 2)
        new_rank = _STRENGTH_RANK.get(tc.strength, 2)
        new_dir = tc.target_spec.direction if tc.target_spec else None
        new_val = tc.target_spec.active_threshold if tc.target_spec else None
        if new_rank > old_rank:
            dirty_tasks.add(tc.task_id)
            clause_diffs.append(
                {
                    "clause_id": tc.clause_id,
                    "task_id": tc.task_id,
                    "status": "dirty_strength_escalated",
                    "reason": f"条款强度收紧：{prev.get('strength')} -> {tc.strength}。",
                }
            )
        elif _threshold_tightened(prev.get("direction"), prev.get("active_threshold"), new_dir, new_val):
            dirty_tasks.add(tc.task_id)
            clause_diffs.append(
                {
                    "clause_id": tc.clause_id,
                    "task_id": tc.task_id,
                    "status": "dirty_threshold_tightened",
                    "reason": f"条款阈值变更/收紧：{prev.get('active_threshold')} -> {new_val}。",
                }
            )
        elif str(prev.get("source_text") or "").strip() != tc.source_text.strip():
            dirty_tasks.add(tc.task_id)
            clause_diffs.append(
                {
                    "clause_id": tc.clause_id,
                    "task_id": tc.task_id,
                    "status": "dirty_text_changed",
                    "reason": "条款正文发生变化，不能静默继承旧通过结论。",
                }
            )
        else:
            inheritable_tasks.add(tc.task_id)
            clause_diffs.append(
                {
                    "clause_id": tc.clause_id,
                    "task_id": tc.task_id,
                    "status": "inheritable",
                    "reason": "语义等价且强度与阈值未变严。",
                }
            )

    # Any task that has at least one dirty clause cannot be treated as cleanly inherited.
    inheritable_tasks -= dirty_tasks
    dirty_seams = sorted(
        sc.seam_id for sc in new_contract.seam_clauses if sc.required and not sc.deferred_reason
    )
    return {
        "from_schema_version": str((old_basis or {}).get("schema_version") or "acceptance-basis/v2"),
        "to_schema_version": GOVERNED_BASIS_SCHEMA_VERSION,
        "inheritable_tasks": sorted(inheritable_tasks),
        "dirty_tasks": sorted(dirty_tasks),
        "dirty_seams": dirty_seams,
        "clause_diffs": clause_diffs,
        "requires_g2_reapproval": True,
    }


def migrate_project_v2_to_v3(
    engine: Any,
    project_id: str,
    *,
    actor: str = "human_director",
    note: str = "",
) -> Dict[str, Any]:
    """Explicitly migrate one project from ``acceptance-basis/v2`` to ``v3`` with clause diff."""
    with engine._lock:
        session = engine._load_session(project_id)
        bundle = engine._get_bundle(session)
        state = engine._load_e1_e8_state(session, bundle)
        plan = state.get("plan") if isinstance(state.get("plan"), dict) else {}
        published = plan.get("published_plan") if isinstance(plan.get("published_plan"), dict) else {}
        old_basis = ((published.get("acceptance") or {}).get("acceptance_basis")) or {}

        # Snapshot previous v2 state before mutating.
        snapshot = {
            "migrated_at": utc_now_iso(),
            "migrated_by": str(actor or "human_director"),
            "note": str(note or ""),
            "old_basis_schema_version": old_basis.get("schema_version") or "acceptance-basis/v2",
            "old_basis_sha256": ((published.get("acceptance") or {}).get("acceptance_basis_sha256")),
            "old_scenario_approval": old_basis.get("scenario_approval"),
        }
        state["v2_migration_snapshot"] = snapshot

        # Compile v3 contract against current plan groups & registered numeric probes.
        arch = engine._get_architecture(project_id, session.spec_version)
        contract = compile_acceptance_contract(
            session,
            bundle,
            plan.get("groups") or {},
            architecture=arch,
            registered_numeric_probes=get_registered_numeric_probes(),
        )
        diff = diff_v2_vs_v3_clauses(old_basis, contract)

        # Persist v3 contract & force G2 re-approval before resuming.
        contract_dump = contract.model_dump(mode="json")
        state["basis_schema_version"] = GOVERNED_BASIS_SCHEMA_VERSION
        state["acceptance_contract"] = contract_dump
        state["seam_acceptance_contract"] = contract_dump
        state["migration_diff_v2_v3"] = diff
        state["g2_reapproval_required"] = True

        # Invalidate previous scenario approval so operator MUST re-approve at G2.
        if isinstance(published.get("acceptance"), dict):
            if isinstance(published["acceptance"].get("acceptance_basis"), dict):
                basis_mut = published["acceptance"]["acceptance_basis"]
                basis_mut["scenario_approval"] = None
                basis_mut["seam_contract"] = contract.summary()
                basis_mut["seam_checkpoints"] = [
                    cp.model_dump(mode="json") for cp in contract.seam_checkpoints
                ]
                basis_mut["trusted_seam_runner_digests"] = list(
                    contract.trusted_seam_runner_digests
                )

        engine._save_e1_e8_state(project_id, state)
        engine._emit(
            session,
            "ACCEPTANCE_BASIS_MIGRATED_V3",
            payload={
                "actor": snapshot["migrated_by"],
                "note": snapshot["note"],
                "inheritable_count": len(diff["inheritable_tasks"]),
                "dirty_task_count": len(diff["dirty_tasks"]),
                "dirty_seam_count": len(diff["dirty_seams"]),
                "requires_g2_reapproval": True,
            },
        )
        engine.store.save_session(session)
        return {
            "project_id": project_id,
            "spec_version": session.spec_version,
            "schema_version": GOVERNED_BASIS_SCHEMA_VERSION,
            "snapshot": snapshot,
            "diff": diff,
            "requires_g2_reapproval": True,
        }

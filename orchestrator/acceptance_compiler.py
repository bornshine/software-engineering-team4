"""Minimal two-tier acceptance contract compiler (Milestone A0a-2).

Compiles a frozen L1 ``HandoffBundle`` (+ optional LLM ``architecture_plan``) into an
``AcceptanceContractV1`` with:

- ``task_clauses`` for every requirement AC across all 4 tables (never guessing TARGET values)
- Handoff-derived ``static_scan`` seam clauses (``SEAM.CONTRACT.SYMBOL_CLOSURE`` and
  ``SEAM.BUILD_AND_ENTRY_STATIC``), so deterministic architect fallback never deadlocks
- Deferred placeholders for ``system_interaction_matrix`` entries in A0 (no empty-shell PASS)
- Strict R5-4 enforcement that ``SEAM.BUILD_AND_ENTRY_STATIC.trigger_groups`` includes entry groups
- All 6 0-Token compilation invariants validated before returning
"""

from __future__ import annotations

from typing import AbstractSet, Any, Dict, List, Optional, Sequence

from se_contracts.seam_governance import (
    STATIC_PREVIEW_ID,
    STATIC_SEAM_CHECKPOINT_ID,
    SEAM_ASSET_INDEX_BINDING_CHECK_ID,
    SEAM_BUILD_ENTRY_STATIC_CHECK_ID,
    SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
    SEAM_SYMBOL_CLOSURE_CHECK_ID,
    AcceptanceContractV1,
    SeamCheckpointSpec,
    SeamClause,
    TaskAcceptanceClause,
    expected_entry_trigger_groups,
    parse_l1_acceptance_intent,
    validate_acceptance_contract_invariants,
)
from se_contracts.schemas import HandoffBundle, OrchestratorError, SessionState
from se_contracts.seam_runner import seam_runner_code_digest

REPLAY_SEAM_CHECKPOINT_ID = "XINTEG-REPLAY-01"


def _req_to_task_id(session: SessionState) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for tid, task in sorted((session.tasks or {}).items()):
        if task.req_id:
            mapping[str(task.req_id)] = tid
    return mapping


def _all_production_groups(plan_groups: Dict[str, Any]) -> List[str]:
    groups = [
        gid
        for gid, grp in sorted((plan_groups or {}).items())
        if isinstance(grp, dict) and grp.get("required") is True
    ]
    return groups or sorted((plan_groups or {}).keys())


def _clause_check_type(strength: str, target_spec: Any) -> str:
    if strength == "TARGET" and target_spec is not None and target_spec.auto_adjustable:
        return "deterministic_script"
    if strength == "TARGET":
        return "qa_rubric"
    return "qa_rubric"


def compile_acceptance_contract(
    session: SessionState,
    bundle: HandoffBundle,
    plan_groups: Dict[str, Any],
    *,
    architecture: Optional[Dict[str, Any]] = None,
    registered_numeric_probes: AbstractSet[str] = frozenset(),
    trusted_seam_runner_digests: Optional[Sequence[str]] = None,
    active_seam_scenarios: Optional[Dict[str, List[str]]] = None,
    contract_revision: int = 1,
) -> AcceptanceContractV1:
    """Compile ``AcceptanceContractV1`` deterministically (0-Token)."""
    req_to_tid = _req_to_task_id(session)
    task_clauses: List[TaskAcceptanceClause] = []

    for attr in (
        "system_requirements",
        "narrative_requirements",
        "art_requirements",
        "audio_requirements",
    ):
        table = getattr(bundle, attr, None)
        for item in getattr(table, "stage_deliverables", None) or []:
            req_id = str(getattr(item, "req_id", "") or "")
            if not req_id:
                continue
            task_id = req_to_tid.get(req_id, req_id)
            for idx, ac_text in enumerate(getattr(item, "acceptance_criteria", None) or [], start=1):
                txt = str(ac_text or "").strip()
                if not txt:
                    continue
                intent = parse_l1_acceptance_intent(
                    txt,
                    req_id=req_id,
                    index=idx,
                    registered_numeric_probes=registered_numeric_probes,
                )
                task_clauses.append(
                    TaskAcceptanceClause(
                        clause_id=f"CL-{intent.source_ac_id}",
                        task_id=task_id,
                        source_req_id=req_id,
                        source_ac_id=intent.source_ac_id,
                        source_text=intent.source_text,
                        observable_statement=intent.statement,
                        strength=intent.strength,
                        target_spec=intent.target_spec,
                        check_type=_clause_check_type(intent.strength, intent.target_spec),  # type: ignore[arg-type]
                        evidence_required=["check_evidence"],
                    )
                )

    # Static seam clauses derived directly from HandoffBundle (works with architect fallback).
    sys_reqs = [
        str(d.req_id)
        for d in (getattr(bundle.system_requirements, "stage_deliverables", None) or [])
        if getattr(d, "req_id", None)
    ]
    all_groups = _all_production_groups(plan_groups)
    entry_triggers = expected_entry_trigger_groups(plan_groups)
    # Static checkpoint waits for entry-producing groups (and all required groups if none explicit)
    # so SEAM.BUILD_AND_ENTRY_STATIC never fires before entry files exist (R5-4).
    static_triggers = sorted(set(entry_triggers) | (set(all_groups) if not entry_triggers else set()))
    # Include all required groups for symbol closure when they exist alongside entry groups.
    checkpoint_triggers = sorted(set(all_groups) | set(entry_triggers)) if all_groups else static_triggers

    symbol_seam_id = f"SEAM-{STATIC_SEAM_CHECKPOINT_ID}-SYMBOL"
    entry_seam_id = f"SEAM-{STATIC_SEAM_CHECKPOINT_ID}-ENTRY"
    seam_clauses: List[SeamClause] = [
        SeamClause(
            seam_id=symbol_seam_id,
            checkpoint_id=STATIC_SEAM_CHECKPOINT_ID,
            seam_tier="static_scan",
            source_req_ids=sys_reqs,
            source_text="跨模块合流后 ST_*/EVT_*/IN_* 契约符号须完整闭合且无冲突定义。",
            observable_statement="合并树所有源码与 game/src/generated/*.json 仅引用已声明契约符号且无定义冲突。",
            strength="HARD",
            check_id=SEAM_SYMBOL_CLOSURE_CHECK_ID,
            required=True,
        ),
        SeamClause(
            seam_id=entry_seam_id,
            checkpoint_id=STATIC_SEAM_CHECKPOINT_ID,
            seam_tier="static_scan",
            source_req_ids=sys_reqs,
            source_text="构建冒烟与 real-entry/v1 静态入口契约须在合流树就绪后通过预检。",
            observable_statement="build_smoke 复用/执行通过，且 check_*_entry_contract 静态契约零错误。",
            strength="HARD",
            check_id=SEAM_BUILD_ENTRY_STATIC_CHECK_ID,
            required=True,
        ),
    ]

    static_clause_ids = [symbol_seam_id, entry_seam_id]
    bound_asset_req_ids: List[str] = []
    for attr in ("narrative_requirements", "art_requirements", "audio_requirements"):
        table = getattr(bundle, attr, None)
        for item in getattr(table, "stage_deliverables", None) or []:
            linked = list(getattr(item, "linked_state_ids", None) or [])
            trig = list(getattr(item, "trigger_event_ids", None) or [])
            if (linked or trig) and getattr(item, "req_id", None):
                bound_asset_req_ids.append(str(item.req_id))
    if bound_asset_req_ids:
        asset_seam_id = f"SEAM-{STATIC_SEAM_CHECKPOINT_ID}-ASSET"
        seam_clauses.append(
            SeamClause(
                seam_id=asset_seam_id,
                checkpoint_id=STATIC_SEAM_CHECKPOINT_ID,
                seam_tier="static_scan",
                source_req_ids=sorted(set(bound_asset_req_ids)),
                source_text="叙事/美术/音频资产索引须与 SYS 状态/事件跨表绑定且真实存在非空。",
                observable_statement="game/assets 索引合法、引用路径不越界且非空，所有 linked_state_ids/trigger_event_ids 命中契约白名单。",
                strength="HARD",
                check_id=SEAM_ASSET_INDEX_BINDING_CHECK_ID,
                required=True,
            )
        )
        static_clause_ids.append(asset_seam_id)

    # Mark system_interaction_matrix entries deferred by default; promote active
    # pilot/approved seams in ``active_seam_scenarios`` (A0b-1) to required replay checkpoints.
    active_map = {str(k): list(v) for k, v in (active_seam_scenarios or {}).items() if v}
    active_replay_ids: List[str] = []
    raw_matrix = getattr(bundle.system_requirements, "system_interaction_matrix", None)
    if not raw_matrix:
        gc = getattr(bundle.system_requirements, "global_constraints", None) or {}
        raw_matrix = gc.get("system_interaction_matrix") if isinstance(gc, dict) else None
    if isinstance(raw_matrix, list):
        for i, row in enumerate(raw_matrix, start=1):
            if hasattr(row, "model_dump"):
                row_dict = row.model_dump(mode="json")
            elif isinstance(row, dict):
                row_dict = row
            else:
                continue
            pair = [str(x) for x in (row_dict.get("pair") or row_dict.get("systems") or row_dict.get("req_ids") or []) if x]
            rule_text = str(
                row_dict.get("resolution_rule")
                or row_dict.get("rule")
                or row_dict.get("description")
                or row_dict.get("arbitration")
                or ""
            ).strip()
            trigger_text = str(row_dict.get("concurrent_trigger") or "").strip()
            full_text = f"{trigger_text}：{rule_text}".strip("：") if (trigger_text and rule_text) else (rule_text or trigger_text)
            seam_id = f"SEAM-MATRIX-{i:02d}"
            sc_paths = active_map.get(seam_id) or []
            if sc_paths:
                active_replay_ids.append(seam_id)
                seam_clauses.append(
                    SeamClause(
                        seam_id=seam_id,
                        checkpoint_id=REPLAY_SEAM_CHECKPOINT_ID,
                        seam_tier="replay_scenario",
                        source_req_ids=pair,
                        source_text=full_text or f"跨系统交互规则 #{i}",
                        observable_statement=full_text or f"跨系统交互规则 #{i}。",
                        strength="HARD",
                        check_id=SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
                        scenario_paths=sc_paths,
                        required=True,
                        deferred_reason=None,
                    )
                )
            else:
                seam_clauses.append(
                    SeamClause(
                        seam_id=seam_id,
                        checkpoint_id=STATIC_SEAM_CHECKPOINT_ID,
                        seam_tier="replay_scenario",
                        source_req_ids=pair,
                        source_text=full_text or f"跨系统交互规则 #{i}",
                        observable_statement=full_text or f"跨系统交互规则 #{i}（A0 阶段延后人工核验）。",
                        strength="HARD",
                        check_id=SEAM_REPLAY_CROSS_MODULE_CHECK_ID,
                        required=False,
                        deferred_reason="deferred_manual_g4",
                    )
                )

    seam_checkpoints: List[SeamCheckpointSpec] = [
        SeamCheckpointSpec(
            checkpoint_id=STATIC_SEAM_CHECKPOINT_ID,
            title="静态跨模块符号闭合与入口契约预检",
            trigger_groups=checkpoint_triggers,
            seam_clause_ids=static_clause_ids,
            required=True,
            source="architecture_plan" if architecture else "handoff_derived",
        )
    ]
    if static_triggers != checkpoint_triggers:
        # Reuse the same clauses, but never the required full-tree receipt.
        seam_checkpoints.append(SeamCheckpointSpec(
            checkpoint_id=STATIC_PREVIEW_ID,
            title="入口合流静态预检",
            trigger_groups=static_triggers,
            seam_clause_ids=static_clause_ids,
            required=False,
            source=seam_checkpoints[0].source,
        ))
    if active_replay_ids:
        seam_checkpoints.append(
            SeamCheckpointSpec(
                checkpoint_id=REPLAY_SEAM_CHECKPOINT_ID,
                title="跨模块联合回放接缝检查点",
                trigger_groups=checkpoint_triggers,
                seam_clause_ids=active_replay_ids,
                required=True,
                source="architecture_plan" if architecture else "handoff_derived",
            )
        )

    digests = sorted(
        {str(d) for d in (trusted_seam_runner_digests or [seam_runner_code_digest()]) if d}
    )

    contract = AcceptanceContractV1(
        project_id=session.project_id,
        spec_version=session.spec_version,
        contract_revision=int(contract_revision),
        handoff_sha256=session.canonical_sha256,
        task_clauses=task_clauses,
        seam_clauses=seam_clauses,
        seam_checkpoints=seam_checkpoints,
        trusted_seam_runner_digests=digests,
    )

    errors = validate_acceptance_contract_invariants(
        contract,
        bundle,
        plan_groups,
        registered_numeric_probes=registered_numeric_probes,
    )
    if errors:
        raise OrchestratorError(
            "ERR_ACCEPTANCE_CONTRACT_INVALID",
            "验收契约编译未通过 0-Token 不变量校验：" + "；".join(errors),
            {"errors": errors},
        )
    return contract


def build_seam_constraints_for_task(
    contract: Optional[AcceptanceContractV1],
    task_id: str,
    group_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Build read-only seam constraint summaries injected into producer task context."""
    if contract is None:
        return []
    out: List[Dict[str, Any]] = []
    cp_by_id = {cp.checkpoint_id: cp for cp in contract.seam_checkpoints}
    for sc in contract.seam_clauses:
        if sc.deferred_reason:
            continue
        cp = cp_by_id.get(sc.checkpoint_id)
        if group_id and cp and cp.trigger_groups and group_id not in cp.trigger_groups:
            continue
        out.append(
            {
                "seam_id": sc.seam_id,
                "checkpoint_id": sc.checkpoint_id,
                "seam_tier": sc.seam_tier,
                "check_id": sc.check_id,
                "strength": sc.strength,
                "observable_statement": sc.observable_statement,
            }
        )
    return out

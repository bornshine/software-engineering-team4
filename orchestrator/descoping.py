"""orchestrator/descoping.py — L2 减重（task descoping）引擎，schema `descoping/v1`。

业务背景
--------
执行层（L3）时间不够时通过 E12 `schedule_pressure_report` 上报
`{available_hours, estimated_remaining_hours, item_states?, velocity?, note?, ...}`；
本模块在 L2 编排层对"尚未开工"的任务做"降质量 / 降范围等级"（不删任务，契约仍须满足），
把工时省出来留给游戏核心部分。执行层（L3）本身暂不改：减重只通过两层输出落地——

1. ``duration_overrides()`` → ``cpm.compute_cpm(..., duration_overrides=...)``：降档后工时折减、重算关键路径；
2. ``quality_directives()`` → E1 顶层 ``quality_directives``：给执行层的质量指令（tier / substeps / acceptance_focus / quality_contract）。

审查口径（.team/report_review.md C4/C5/T6/T7/T11）
-------------------------------------------------
- 仅"尚未开工"任务可减：L2 状态 ∈ {PENDING, READY} 且（报告提供 item_states 时）L3 item 状态为 QUEUED；
  报告 item_states 未列出的任务视为 QUEUED（未开工）；报告没提供 item_states 时仅按 L2 状态判定。
- TECH / INTEG / QA_FINAL（以及任何 ``XINTEG-`` 前缀的跨模块联调任务）永不减重；P0 永不减重（自动/人工均 FORBIDDEN）。
- core 模块任务最多降到 Q2（``protect_core_below``，默认 Q2）；P2 的 Q3→Q2、Q2→Q1 可 AUTO；
  P1 任何降档、任何 Q0 均需人工审批（HUMAN）；Q0 仅限非 core 的 P1/P2，且受 ``max_q0_ratio`` 配额约束（向上取整至少 1）。
- 配额：离开 Q3 的生产任务数（唯一 task 数）/ 全部生产任务数 ≤ ``max_descoped_ratio``（默认 0.35）；
  每任务最多 ``max_steps_per_task``（默认 2）步；总步数 ≤ 生产任务数 × ``max_steps_per_task``。
- 迭代到稳定：每应用一步都用新 duration 重算 CPM；收益 = 重算后的关键路径时长差值（cp_before - cp_after）。
  只降非关键路径任务可能零收益；多条并行关键路径时单步也可能零收益，但持续迭代后合并收益才会显现，
  因此按候选顺序继续评估/应用，直到缺口填平或没有可选项。
- 自动动作仍填不平 → 把 HUMAN 候选按确定性顺序模拟合并为 pending 提案（不应用）：
  若批准可填平 → ``awaiting_approval``；全部可选项都算上仍不够 → ``cannot_meet``。
- Q0 不删任务：保留接口契约与可运行最小占位，quality_contract 显式标注 CONTRACT_PRESERVED。
- 优雅降级：旧式 L3 报告只有 capacity / paused / active_freezes → status="invalid_report"，不做任何减重。
- ``plan_descoping`` 是纯函数：不修改 session / architecture / report / state 入参，不写盘；
  approve/reject 同样只返回新 state（不写盘，由调用方 save_state）。

关于 Q0 可达性（契约推论，重要）
--------------------------------
档位按相邻档逐档下降，每档 1 步：Q3→Q2（1 步）→Q1（2 步）→Q0（3 步）。默认 ``max_steps_per_task=2`` 时
Q3 出发的任务无法在本策略下到达 Q0；要启用 Q0 请把 ``max_steps_per_task`` 设为 ≥3（或 state 中任务已处于
较低档且已用步数 < 上限）。Q0 始终只出现在 HUMAN 候选里，仍需人工批准。

关于 outcome 的 gap 字段
-------------------------
- ``gap_before_hours = estimated_remaining_hours - available_hours``；
- ``gap_after_hours``：仅计算已实际应用的 AUTO 步骤后的缺口 = estimated - cp_gain(auto) - available；
- ``residual_gap_hours``（= ``projected_gap_after_hours``）：把 pending 提案也视为已批准后的剩余缺口；
  无 pending 时等于 ``gap_after_hours``。``cannot_meet`` / ``awaiting_approval`` 用它判断是否填平。
"""

from __future__ import annotations

from .cpm import compute_cpm
from .state_store import atomic_write_text, utc_now_iso

from ._descoping_state import (
    DEFAULT_POLICY,
    HARD_PROTECTED_KINDS,
    L3_NOT_STARTED_STATE,
    QUALITY_DIRECTIVES_SCHEMA_VERSION,
    SCHEMA_VERSION,
    STARTABLE_STATES,
    TIER_INDEX,
    TIERS,
    XINTEG_PREFIX,
    _CONFIG_POLICY_KEYS,
    _MISSING,
    _POLICY_KEYS,
    _Q0_CONTRACT,
    _Q1_CONTRACT,
    _Q2_CONTRACT,
    _Q3_CONTRACT,
    _RANK_OTHER,
    _RANK_P1_CORE,
    _RANK_P1_NONCORE,
    _RANK_P2_CORE,
    _RANK_P2_NONCORE,
    _SCHEDULE_FIELDS,
    _arch_index,
    _arch_modules,
    _arch_tasks,
    _as_bool,
    _candidate_rank,
    _deep_merge,
    _empty_summary,
    _enum_str,
    _field,
    _hard_protected,
    _is_int,
    _item_text,
    _lead_pillars,
    _module_id_for,
    _normalize_policy,
    _normalize_state,
    _now,
    _policy_or_default,
    _quality_contract,
    _rec_from,
    _rec_steps,
    _rec_tier,
    _refresh_summary,
    _restore_task_schedule,
    _session_tasks,
    _snapshot_task_schedule,
    _state_path,
    _state_tiers,
    _strict_number,
    _tier_acceptance,
    _tier_instruction,
    _tier_substeps,
    _to_float,
    _valid_from,
    duration_overrides,
    empty_state,
    load_state,
    policy_from_config,
    quality_directives,
    save_state,
    task_tier,
)
from ._descoping_simulation import (
    _Planner,
    _append_stale_estimate_note,
    _apply_tier,
    _change_reason,
    _collect_forbidden,
    _compact_outcome,
    _make_outcome,
    _next_seq,
    _norm_item_state,
    _pick_best,
    _supersede_pending,
    _validate_report,
)
from ._descoping_proposals import (
    _find_proposal,
    _not_found_outcome,
    _not_pending_outcome,
    _plan_descoping_impl,
    approve_proposal,
    plan_descoping,
    reject_proposal,
)

__all__ = [
    "SCHEMA_VERSION",
    "QUALITY_DIRECTIVES_SCHEMA_VERSION",
    "TIERS",
    "DEFAULT_POLICY",
    "policy_from_config",
    "empty_state",
    "load_state",
    "save_state",
    "task_tier",
    "duration_overrides",
    "quality_directives",
    "plan_descoping",
    "approve_proposal",
    "reject_proposal",
]

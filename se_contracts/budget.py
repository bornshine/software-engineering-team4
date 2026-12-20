from __future__ import annotations

import re
import time
from typing import Any, Callable, Dict, List, Optional, Pattern, Tuple, TypeVar

from .schemas import BudgetState, OrchestratorError

T = TypeVar("T")

DEFAULT_REDACT_PATTERNS = [
    r"sk-[A-Za-z0-9_-]{16,}",
    r"ghp_[A-Za-z0-9]{20,}",
    r"AKIA[0-9A-Z]{16}",
]


class BudgetGuard:
    """§7.5 执行安全与预算守卫：费用/调用上限控制、退避重试与日志密钥脱敏。"""

    def __init__(self, patterns: Optional[List[str]] = None) -> None:
        raw_patterns = patterns or DEFAULT_REDACT_PATTERNS
        self._compiled: List[Pattern[str]] = [re.compile(p) for p in raw_patterns]

    def can_dispatch(self, budget: BudgetState, *, pending_cost: float = 0.0, pending_calls: int = 0) -> Tuple[bool, str]:
        eff_cost = round(budget.cost_used + budget.cost_reserved + max(0.0, float(pending_cost)), 6)
        eff_calls = budget.calls_used + budget.calls_reserved + max(0, int(pending_calls))
        if budget.cost_cap > 0 and (budget.cost_used + budget.cost_reserved >= budget.cost_cap or (pending_cost > 0 and eff_cost > budget.cost_cap)):
            # F14: 区分「真用完」与「在途预留占满」——后者组 settle 后释放，
            # 不是项目费用耗尽，文案不得误导为已达上限。
            if budget.cost_used < budget.cost_cap and budget.cost_reserved > 0:
                return False, (f"项目费用被在途预留占满，待在途组 settle 后释放"
                               f" (已用{budget.cost_used:.4f}+预留{budget.cost_reserved:.4f} / {budget.cost_cap:.4f})")
            return False, f"项目费用已达上限 ({budget.cost_used:.4f}+预留{budget.cost_reserved:.4f} / {budget.cost_cap:.4f})"
        if budget.calls_cap > 0 and (budget.calls_used + budget.calls_reserved >= budget.calls_cap or (pending_calls > 0 and eff_calls > budget.calls_cap)):
            if budget.calls_used < budget.calls_cap and budget.calls_reserved > 0:
                return False, (f"模型调用次数被在途预留占满，待在途组 settle 后释放"
                               f" (已用{budget.calls_used}+预留{budget.calls_reserved} / {budget.calls_cap})")
            return False, f"模型调用次数已达上限 ({budget.calls_used}+预留{budget.calls_reserved} / {budget.calls_cap})"
        return True, ""

    def reserve_dispatch(self, budget: BudgetState, *, est_calls: int = 1, est_cost: float = 0.0) -> Tuple[bool, str]:
        """并发派单前预留预算额度，避免多个并发任务同时击穿项目上限。"""
        ok, reason = self.can_dispatch(budget, pending_cost=est_cost, pending_calls=est_calls)
        if not ok:
            return False, reason
        budget.calls_reserved += max(0, int(est_calls))
        budget.cost_reserved = round(budget.cost_reserved + max(0.0, float(est_cost)), 6)
        return True, ""

    def settle_dispatch(
        self,
        budget: BudgetState,
        *,
        reserved_calls: int = 0,
        reserved_cost: float = 0.0,
        actual_calls: int = 0,
        actual_cost: float = 0.0,
    ) -> bool:
        """释放单次派单的预留额度并按真实消耗入账；超限返回 False。"""
        budget.calls_reserved = max(0, budget.calls_reserved - max(0, int(reserved_calls)))
        budget.cost_reserved = max(0.0, round(budget.cost_reserved - max(0.0, float(reserved_cost)), 6))
        return self.record_usage(budget, calls=actual_calls, cost=actual_cost)

    def record_usage(self, budget: BudgetState, *, calls: int, cost: float) -> bool:
        """累计一次尝试的资源消耗；超出项目预算返回 False。"""
        budget.calls_used += max(0, int(calls))
        budget.cost_used = round(budget.cost_used + max(0.0, float(cost)), 6)
        ok, _ = self.can_dispatch(budget)
        return ok

    def redact_text(self, text: str) -> str:
        out = text
        for pat in self._compiled:
            out = pat.sub(lambda m: f"{m.group(0)[:4]}***REDACTED***", out)
        return out

    def redact_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, list):
            return [self.redact_obj(v) for v in value]
        if isinstance(value, dict):
            return {k: self.redact_obj(v) for k, v in value.items()}
        return value


def call_with_backoff(
    fn: Callable[[], T],
    *,
    max_retries: int = 3,
    base_sec: float = 2.0,
    should_retry: Optional[Callable[[Exception], bool]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """对 429 / 5xx / 超时执行指数退避（退避重试不计入任务 attempts_failed）。"""
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            if attempt >= max_retries or (should_retry and not should_retry(exc)):
                raise
            delay = base_sec * (2**attempt)
            sleep_fn(delay)
            attempt += 1

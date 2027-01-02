from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from app.models.l2 import AcceptanceScenario, WaveTaskPackage


RUNTIME_ACCEPTANCE_ENTRY_CHECK = "runtime_acceptance_entry"
_ORDERING_COMPARISONS = frozenset({"gt", "gte", "lt", "lte"})
# A runtime assertion is evaluated directly against the JSON snapshot in the
# browser.  These shapes are source-level names (constants, dotted lookups),
# not concrete JSON literals.  Accepting them would compare an actual number
# against the *name* of a constant (for example 1 === "HINT_COUNT") and turn a
# contract defect into endless candidate rework.
_SYMBOLIC_EXPECTED_PATTERNS = (
    re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$"),
    re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)+$"),
)


def runtime_expectation_issue(
    comparison: str,
    expected: Any,
    *,
    criterion: str = "",
) -> str | None:
    """Return why a frozen assertion expectation cannot be executed verbatim.

    Runtime assertions are compared with strict JSON values by the browser
    harness; they are never evaluated as JavaScript expressions.  Therefore:

    * ordering comparisons require a finite numeric literal (booleans are not
      numbers in JSON semantics);
    * ``eq`` / ``ne`` may compare against concrete strings, but an unquoted
      ALL_CAPS_CONSTANT or dotted.identifier used as the expected value is a
      source reference that must be resolved to its frozen literal first.

    The check is intentionally domain-agnostic: it never knows product names,
    paths or specific constant names.  A title-cased/lowercase state name such
    as ``ready`` or ``game_over`` remains a valid literal.  If an uppercase
    token is genuinely a string literal, quoting it in the frozen criterion
    makes that intent explicit and keeps it executable.
    """
    if comparison in _ORDERING_COMPARISONS:
        if (
            isinstance(expected, bool)
            or not isinstance(expected, (int, float))
            or not math.isfinite(float(expected))
        ):
            return (
                f"比较符 {comparison!r} 的期望值必须为有限数值字面量，"
                f"当前为 {expected!r}，无法作为可执行断言冻结"
            )
        return None
    if isinstance(expected, str):
        token = expected.strip()
        if not token:
            return None
        quoted = bool(
            re.search(
                rf"['\"`“”‘’「」『』]{re.escape(token)}['\"`“”‘’「」『』]",
                criterion or "",
            )
        )
        if not quoted and any(pattern.fullmatch(token) for pattern in _SYMBOLIC_EXPECTED_PATTERNS):
            return (
                f"期望值 {token!r} 是未解析的符号引用，而不是具体字面量；"
                "运行时断言只按冻结的值直接比较，不会解析源码常量"
            )
    return None


def runtime_assertion_issue(step: Any) -> str | None:
    """Validate one runtime assertion (Pydantic model or persisted dict)."""
    if isinstance(step, dict):
        if step.get("op") != "assert":
            return None
        comparison = str(step.get("comparison") or "")
        expected = step.get("expected")
        criterion = str(step.get("criterion") or "")
    else:
        if getattr(step, "op", "") != "assert":
            return None
        comparison = str(getattr(step, "comparison", "") or "")
        expected = getattr(step, "expected", None)
        criterion = str(getattr(step, "criterion", "") or "")
    return runtime_expectation_issue(comparison, expected, criterion=criterion)


def runtime_scenario_has_invalid_expectation(scenario: Any) -> bool:
    steps = scenario.get("runtime_steps") if isinstance(scenario, dict) else getattr(scenario, "runtime_steps", [])
    return any(runtime_assertion_issue(step) for step in steps or [])


def frozen_runtime_scenarios(contract: dict[str, Any] | None) -> list[dict[str, Any]]:
    if contract is None:
        return []
    scenarios: list[dict[str, Any]] = []
    for row in contract.get("runtime_scenarios") or []:
        scenario = AcceptanceScenario.model_validate(row)
        # Defense in depth for already-frozen legacy contracts.  Normal state
        # migration removes these steps from L2 and refreezes the contract; an
        # unhealed snapshot still must never send a symbolic expression to the
        # browser comparator or blame the candidate for a contract defect.
        if runtime_scenario_has_invalid_expectation(scenario):
            continue
        if not any(step.op == "assert" for step in scenario.runtime_steps):
            continue
        scenarios.append(
            {"kind": "acceptance_replay", **scenario.model_dump(mode="json")}
        )
    return scenarios


def runtime_assertion_ids(scenarios: list[dict[str, Any]]) -> set[str]:
    return {
        f"runtime_scenario:{scenario['scenario_id']}:{index}"
        for scenario in scenarios
        for index, step in enumerate(scenario["runtime_steps"], 1)
        if step["op"] == "assert"
    }


def runtime_scenario_prompt(scenarios: list[dict[str, Any]]) -> str:
    if not scenarios:
        return ""
    return (
        "\n【冻结的运行验收】基础运行时会根据通过 window.GAMECRAFT_REGISTER_MODULE 注册的正式模块自动生成 "
        "window.__GAMECRAFT_ACCEPTANCE__：reset() 停止自主计时并调用模块 reset(game)（缺省回退 init），"
        "tick(seconds) 小步调用实际 update(dt, game)，act(action,payload) 调用实际 "
        "handleInput(action,payload,game)，snapshot() 聚合各模块 snapshot(game) 返回的真实状态。"
        "不要另写一套用于通过验收的状态机，也不要自行覆盖 window.__GAMECRAFT_ACCEPTANCE__。"
        "模块必须复用实际玩法函数导出 init/update/handleInput/snapshot，并提供 reset(game)（或可重复调用的 init）恢复初值。"
        "snapshot 返回当前真实状态的普通对象，其顶层字段会直接合并，同时整个快照也会以模块 module_id 为命名空间暴露；"
        "冻结场景中的每个 path 都必须可按此读取。若 path 使用其它命名空间或别名（例如 skill_wheel），"
        "请在负责的模块 snapshot 中返回对应的真实字段或对象，不要编造无关数据。"
        "handleInput 必须接收冻结场景中的 action 并复用真实玩法函数。"
        "玩家可见文案必须通过 game.readInteractionCopy('<冻结键>') 或 window.readInteractionCopy('<冻结键>') 读取已装配的叙事文案，"
        "不得在 HUD/画布上输出内部键名、模块 ID 或内部状态标识。"
        "每个程序模块必须在注册对象顶层声明 inputBindings（keyboard/pointer → 语义 action），"
        "真实键盘和鼠标事件由运行时光桥接到同一套 handleInput(action,payload,game) 并改变真实 snapshot 状态；"
        "禁止只让 facade.act() 能推动玩法而真实键鼠无效，也不得另写只供验收使用的输入分支或第二套状态机。"
        "浏览器按以下场景逐步断言，每个场景先重置。保留已经通过的动作、字段和行为。\n"
        + json.dumps(scenarios, ensure_ascii=False)
    )


@dataclass(frozen=True)
class WaveReplayPlan:
    check_progression: bool
    upgrade_effects: tuple[str, ...]

    @property
    def required(self) -> bool:
        return self.check_progression or bool(self.upgrade_effects)

    def to_scenario(self) -> dict[str, object]:
        return {
            "kind": "wave_replay",
            "check_progression": self.check_progression,
            "upgrade_effects": list(self.upgrade_effects),
        }

    def for_prompt(self) -> str:
        if not self.required:
            return ""
        return (
            f"\n\n【HTML5 运行验收】推进={self.check_progression}，实测升级={list(self.upgrade_effects)}。"
            "模块必须在真实 index.html 加载后注册 window.__GAMECRAFT_WAVE_REPLAY__，"
            "提供同步或异步 reset()、tick(seconds)、act(type, payload={})、snapshot()。"
            "现有 HTML 以普通 script 加载切片：用 IIFE 和 window 公开接口，禁止使用 ES module 的 import/export。"
            "适配器调用正式游戏的同一套初始化、时间推进、购买、伤害、开火、波次结束和跳过函数，"
            "不另造用于通过验收的状态机。普通模式接入真实 Canvas 和输入，"
            "真实页面用 DOMContentLoaded 初始化并用 EngineLoop.start(update, render) 接管画布，绑定玩家实际输入。"
            "验收页面加载后也先正常启动，直到调用 reset() 才停止自主循环，由 tick 使用小步推进同一个 update。"
            "若已有模块只提供局部能力，复用它已有的运行接口，并在本切片允许写域内接通实际的战斗、整备、"
            "进入下一波和可试玩入口。单独声明状态、回调或遥测不足以完成游戏行为。"
            "\nsnapshot() 返回当前实际状态 {wave,phase,clock,coins,prices,health,shotsFired,lastHitDamage}，"
            "wave 是连续整数，phase 对应 briefing/battle/intermission/finished；"
            "clock 为正式 update 累计的游戏秒数，用于验证页面里的游戏确实启动。"
            "prices 以 fire_rate/damage/repair 为键，shotsFired 是真实开火累计计数，"
            "lastHitDamage 是实际命中造成的伤害，health 是实际核心或玩家血量。"
            "\nact 支持 skip_briefing、complete_wave、skip_intermission、buy_upgrade、take_damage、fire。"
            "complete_wave 用正常敌方击败和结算路径完成本波并发放应有的击杀奖励，禁止直接跳到下一波、补金币。"
            "buy_upgrade 接收 {kind} 并通过正式购买路径，take_damage 接收 {amount}。"
            "fire 使用正式武器计时、开火和伤害路径，不重置开火冷却；"
            "验收时可使用可反复承伤的目标保证能观察到实际命中。"
            "推进会分别测试跳过和超时，必须观察到下一波的战斗状态；"
            "升级会与同一波的未购买对照比较实际开火间隔、命中伤害或血量，并查验实际扣款。"
            "将阶段切换与升级值集中于程序实际状态；美术仅承载表现，动态文字从运行时传入。"
        )


def plan_wave_replay(package: WaveTaskPackage) -> WaveReplayPlan:
    """Recognize supported behavior contracts from the frozen task clauses."""
    system_tasks = [task for task in package.tasks if task.discipline == "system"]
    clauses = "\n".join(clause for task in system_tasks for clause in task.acceptance_clauses)
    feature_text = "\n".join([clauses, *(task.requirement_summary for task in system_tasks)])
    intermission = bool(re.search(r"整备|波次间隙|intermission|between waves", clauses, re.I))
    next_wave = bool(re.search(r"下一波|下[一个]波次|\bnext wave\b", clauses, re.I))
    upgrade = re.search(r"购买|升级|purchase|upgrade", clauses, re.I)
    effect = re.search(r"生效|体现|反映|effect|affect|appl(?:y|ies)", clauses, re.I)
    effects = {
        "fire_rate": r"射速|攻速|firing rate|fire rate|attack speed",
        "damage": r"伤害|damage",
        "repair": r"修复|修理|repair",
    }
    return WaveReplayPlan(
        check_progression=intermission and next_wave,
        upgrade_effects=tuple(kind for kind, pattern in effects.items()
                              if intermission and upgrade and effect and re.search(pattern, feature_text, re.I)),
    )

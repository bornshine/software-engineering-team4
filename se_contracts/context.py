from __future__ import annotations

import copy
import json
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from .contracts_builder import build_state_events_contract
from .deliverable_specs import (
    DEFAULT_ENGINE_ID,
    ENGINE_DELIVERABLE_SPECS,
    get_engine_deliverable_spec,
)
from .entry_contract import entry_contract_prompt
from .integ_runtime_contract import TASK_ID as RUNTIME_INTEG_TASK_ID
from .schemas import HandoffBundle, SessionState, TaskKind, TaskRecord, TaskStatus

logger = logging.getLogger("se_contracts.context")


# ---------------------------------------------------------------------------
# L2-5 契约符号单一数据源：契约 ID 白名单 ≠ 内部符号键
# ---------------------------------------------------------------------------
# 背景（12_19检验成果 L2-5）：提示里曾写死 ST_CURSE_LOCKED / IN_SWITCH_NARRATOR /
# ST_CASE_OPEN 等与真实契约无关的 ID，symbol_rule 又笼统要求"严禁自造 ST_*/EVT_*/IN_*
# 标识符"，让审校把 submittedEvidence、currentDay、phase、final_state 等合法内部键
# 误判成契约 ID。修复口径：
#   * 契约 ID 白名单只从真实 state/event/input 契约读取（contract_id_whitelist）；
#   * 只有前缀为大写 ST_/EVT_/IN_ 且前缀后首字符为大写字母或数字的标识符才是契约 ID
#     （后续允许混合大小写，如 ST_Mode / IN_PrimaryFire / EVT_ShotFired）；小写开头的
#     驼峰/蛇形键（如 ST_lowercase、submittedEvidence）是内部符号键，不参与契约白名单判定；
#   * 提示、allowed_contract_ids、自检守卫共用同一白名单，绝不再手写契约 ID 字面量。
CONTRACT_ID_PREFIXES = ("ST_", "EVT_", "IN_")

#: 与 se_contracts.level1 的 CONTRACT.ID.CLOSED 共用同一识别函数；显式用 ASCII
#: 邻接排除：Python 里中文字符属于 \w，\b 会漏掉紧贴中文的 ST_XXX；这里取更严格的
#: ASCII 边界，并保证提示/自检与 L1 校验器不会出现更宽松一侧。
CONTRACT_ID_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:ST|EVT|IN)_[A-Z0-9][A-Za-z0-9_]*(?![A-Za-z0-9_])"
)

#: 合法内部符号键的代表性样例（小写开头的 camelCase / snake_case 持久化键、数据结构键）。
#: 仅用于统一提示口径，不是穷举清单，也不参与契约白名单。
INTERNAL_SYMBOL_KEY_EXAMPLES = (
    "submittedEvidence",
    "currentDay",
    "phase",
    "final_state",
    "initial_state",
    "states",
    "events",
    "inputs",
)


def _contract_section_items(contract: Any, section: str) -> List[Any]:
    if contract is None:
        return []
    if isinstance(contract, dict):
        items = contract.get(section)
    else:
        items = getattr(contract, section, None)
    return list(items) if isinstance(items, (list, tuple)) else []


def _declared_id(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        value = item.get("id")
    else:
        value = getattr(item, "id", None)
    return str(value).strip() if value is not None else ""


def sys_contract_for_checks(session: SessionState, bundle: HandoffBundle):
    """需求决定显式 ID，旧会话仅提供仍匹配的描述性输入映射。"""
    contract, _ = build_state_events_contract(bundle, session.state_events)
    return contract


def contract_id_whitelist(contract: Any) -> Dict[str, List[str]]:
    """L2-5 单一数据源：从真实 state/event/input 契约读出唯一允许的契约 ID 集合。

    ``contract`` 可为 ``StateEventsContract``（pydantic 模型）或等价的
    ``{"states": [...], "events": [...], "inputs": [...]}`` 字典，元素可为含
    ``id`` 的对象/字典或裸字符串。返回 ``{"states": [...], "events": [...],
    "inputs": [...]}``（保持契约声明顺序、去重）。

    ``output_contract.allowed_contract_ids``、提示中的示例 ID、领域提示过滤与
    不一致守卫全部只从本函数取数；任何提示都不得再手写 ST_/EVT_/IN_ 字面量。
    """
    whitelist: Dict[str, List[str]] = {}
    for section in ("states", "events", "inputs"):
        ids: List[str] = []
        for item in _contract_section_items(contract, section):
            cid = _declared_id(item)
            if cid and cid not in ids:
                ids.append(cid)
        whitelist[section] = ids
    return whitelist


def _item_field(item: Any, field: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(field, default)
    return getattr(item, field, default)


_NAR_STYLE_GUIDE_SPEC_MARKERS = (
    "【整体文案基调】",
    "【角色名册】",
    "【极简 HUD 文案约定】",
    "【使用说明】",
)
_NAR_STYLE_GUIDE_TITLE_MARKERS = (
    "文案总则",
    "文案风格",
    "风格指南",
    "全局文案",
    "角色名册",
)


def is_non_runtime_nar_style_guide(
    nar_item: Any,
    global_constraints: Optional[Dict[str, Any]] = None,
) -> bool:
    """单一事实源：基于语义元数据判定 NAR 交付项是否为非运行时文案风格指南。

    供 L2 ``orchestrator/e1_planner.py`` 与 L3 ``execution_plane/plan.py`` 共同调用，
    确保双层对 ``landing="none"`` / ``landing="required"`` 的口径 100% 一致：

    1. ``global_constraints`` 显式列出该 ``req_id``（``non_runtime_style_guide_req_ids``
       或 ``non_runtime_req_ids``）→ ``True``；
    2. ``nar_item`` 显式携带 ``copy_role == "style_guide"`` 或 ``is_style_guide is True`` → ``True``；
    3. 仅当无运行时状态/事件绑定（``linked_state_ids`` 与 ``trigger_event_ids`` 均为空）时：
       - ``tree_path`` 以 ``/COPY-GUIDE``（或精确 ``COPY-GUIDE``）结尾 → ``True``；
       - 标题/规格命中通用风格指南语义标记（文案总则/风格指南/角色名册等）→ ``True``；
    4. 反向红线：不带上述任何语义标记、仅仅 ID 叫 ``NAR-COPY-GUIDE`` 的普通场景文案必须返回 ``False``。
    """
    if nar_item is None:
        return False

    req_id = str(
        _item_field(nar_item, "req_id", "") or _item_field(nar_item, "task_id", "") or ""
    ).strip()

    if isinstance(global_constraints, dict) and req_id:
        non_runtime_ids = {
            str(x).strip()
            for key in ("non_runtime_style_guide_req_ids", "non_runtime_req_ids")
            for x in (global_constraints.get(key) or [])
            if str(x).strip()
        }
        if req_id in non_runtime_ids:
            return True

    copy_role = str(_item_field(nar_item, "copy_role", "") or "").strip().lower()
    if copy_role == "style_guide" or _item_field(nar_item, "is_style_guide", False) is True:
        return True

    linked_states = [
        str(x).strip()
        for x in (_item_field(nar_item, "linked_state_ids", None) or [])
        if str(x).strip()
    ]
    trigger_events = [
        str(x).strip()
        for x in (_item_field(nar_item, "trigger_event_ids", None) or [])
        if str(x).strip()
    ]
    if linked_states or trigger_events:
        return False

    tree_path = (
        str(_item_field(nar_item, "tree_path", "") or "")
        .replace("\\", "/")
        .strip()
        .rstrip("/")
        .upper()
    )
    if tree_path == "COPY-GUIDE" or tree_path.endswith("/COPY-GUIDE"):
        return True

    spec = str(_item_field(nar_item, "deliverable_spec", "") or "")
    if any(marker in spec for marker in _NAR_STYLE_GUIDE_SPEC_MARKERS):
        return True

    title = str(_item_field(nar_item, "title", "") or "")
    if any(marker in title for marker in _NAR_STYLE_GUIDE_TITLE_MARKERS):
        return True

    return False


def _dedupe_ids(values: Any) -> List[str]:
    out: List[str] = []
    for raw in values or []:
        cid = _declared_id(raw)
        if cid and cid not in out:
            out.append(cid)
    return out


def task_owned_contract_symbols(
    sys_item: Any,
    contract: Any,
) -> Dict[str, Any]:
    """单一事实源：计算单个 SYS 任务允许使用的契约符号集合。

    供 ``se_contracts.context.pack_task_context``（打包给生产者与 ``AI.REVIEW.v1`` 的
    ``state_event_contract``）和 ``se_contracts.scenario_runner``（场景编写提示与
    ``validate_scenarios``）共同调用，确保三方看到的允许 ``inputs`` / ``states`` /
    ``events`` 集合 100% 同源一致，杜绝「场景允许跨系统符号、回放强查 inputs、审校
    禁声明外系统符号」的三方死锁。

    返回字段：
    - ``req_id``：系统需求 ID；
    - ``inputs``：本任务允许在 ``steps[].actions[].input`` 与 ``state_event_contract.inputs`` 使用的输入 ID；
    - ``states``：本任务允许在 ``expect.final_state`` 与 ``state_event_contract.states`` 使用的状态 ID；
    - ``events``：本任务拥有且允许在 ``expect.events_include`` 断言发射的事件 ID（无自有事件时为 ``[]``）；
    - ``context_events``：``events`` 并上本任务在契约 ``referenced_by`` 中引用的事件（用于
      ``state_event_contract.events`` / ``frame_policy`` / ``inject_event`` 兼容，如西游破咒压制外事件）；
    - ``consumer_only``：当且仅当系统自身无暴露状态且无自有/引用事件（如纯表现/构图编排型
      ``SYS-004``）时为 ``True``；此时 ``events`` 严格为空 ``[]``，``states`` 确定性推导为
      共享其 ``owned_inputs`` 的上游/同辈系统所拥有的状态（若无共享输入则回退全契约状态），
      且与 ``pack_task_context`` 给出的 ``state_event_contract.states`` 完全一致。

    向后兼容：若旧测试夹具未填写 ``req_id`` / ``owner_req`` / ``referenced_by`` 归属元数据，
    温和回退至契约内全部声明项，避免误伤老夹具；一旦归属元数据存在则 100% 强制归属边界。
    """
    req_id = str(_item_field(sys_item, "req_id", "") or "").strip()
    contract_states = _contract_section_items(contract, "states")
    contract_events = _contract_section_items(contract, "events")
    contract_inputs = _contract_section_items(contract, "inputs")

    all_state_ids = _dedupe_ids(contract_states)
    all_event_ids = _dedupe_ids(contract_events)
    all_input_ids = _dedupe_ids(contract_inputs)
    all_state_set = set(all_state_ids)
    all_event_set = set(all_event_ids)

    # 1. inputs：严格按 req_id 归属；仅当整张契约完全缺失 req_id 元数据时回退旧夹具。
    has_input_req_meta = any(bool(str(_item_field(i, "req_id", "") or "").strip()) for i in contract_inputs)
    owned_inputs: List[str] = []
    for inp in contract_inputs:
        cid = _declared_id(inp)
        ireq = str(_item_field(inp, "req_id", "") or "").strip()
        if cid and req_id and ireq == req_id and cid not in owned_inputs:
            owned_inputs.append(cid)
    if not owned_inputs and contract_inputs and not has_input_req_meta:
        owned_inputs = list(all_input_ids)

    # 2. states：sys_item.exposed_state_ids ∪ contract.states(owner_req==req_id or req_id in referenced_by)
    exposed_states = _dedupe_ids(_item_field(sys_item, "exposed_state_ids", []) or [])
    has_state_owner_meta = any(
        bool(str(_item_field(s, "owner_req", "") or "").strip())
        or bool(_item_field(s, "referenced_by", []) or [])
        for s in contract_states
    )
    direct_state_set: Set[str] = set()
    for cid in exposed_states:
        if not all_state_set or cid in all_state_set:
            direct_state_set.add(cid)
    for st in contract_states:
        cid = _declared_id(st)
        if not cid:
            continue
        owner = str(_item_field(st, "owner_req", "") or "").strip()
        refs = [str(r).strip() for r in (_item_field(st, "referenced_by", []) or [])]
        if req_id and (owner == req_id or req_id in refs):
            direct_state_set.add(cid)
    owned_states = [cid for cid in all_state_ids if cid in direct_state_set]
    for cid in exposed_states:
        if cid in direct_state_set and cid not in owned_states:
            owned_states.append(cid)

    # 3. events：owned_events 仅含本系统发射的事件（emitted_event_ids ∪ owner_req==req_id）；
    #    context_events 额外包含 referenced_by 命中的跨系统引用事件（供 frame_policy / 审校兼容）。
    emitted_events = _dedupe_ids(_item_field(sys_item, "emitted_event_ids", []) or [])
    has_event_owner_meta = any(
        bool(str(_item_field(e, "owner_req", "") or "").strip())
        or bool(_item_field(e, "referenced_by", []) or [])
        for e in contract_events
    )
    owned_event_set: Set[str] = set()
    for cid in emitted_events:
        if not all_event_set or cid in all_event_set:
            owned_event_set.add(cid)
    ref_event_set: Set[str] = set()
    for ev in contract_events:
        cid = _declared_id(ev)
        if not cid:
            continue
        owner = str(_item_field(ev, "owner_req", "") or "").strip()
        refs = [str(r).strip() for r in (_item_field(ev, "referenced_by", []) or [])]
        if req_id and owner == req_id:
            owned_event_set.add(cid)
        if req_id and req_id in refs:
            ref_event_set.add(cid)
    owned_events = [cid for cid in all_event_ids if cid in owned_event_set]
    for cid in emitted_events:
        if cid in owned_event_set and cid not in owned_events:
            owned_events.append(cid)
    context_event_set = owned_event_set | ref_event_set
    context_events = [cid for cid in all_event_ids if cid in context_event_set]
    for cid in owned_events:
        if cid not in context_events:
            context_events.append(cid)

    # 4. 旧夹具兼容 & 纯消费/编排型系统（如 SYS-004：无自有状态、无自有/引用事件）
    consumer_only = False
    if not owned_states and not context_events:
        if contract_states and not has_state_owner_meta:
            owned_states = list(all_state_ids)
        if contract_events and not has_event_owner_meta:
            owned_events = list(all_event_ids)
            context_events = list(all_event_ids)
        if not owned_states and not owned_events and contract_states and has_state_owner_meta:
            # 现代契约中确属无自有状态/无自有事件的纯消费编排系统（如 SYS-004）：
            # - events 严格保持 []（严禁在单任务场景断言发射其他系统事件）；
            # - states 推导为共享其 owned_inputs 的其他系统所拥有的状态（零交集时回退全契约状态），
            #   同时注入 pack_task_context 与 validate_scenarios，彻底消除自相矛盾死锁。
            consumer_only = True
            owned_input_set = set(owned_inputs)
            peer_reqs: Set[str] = set()
            for inp in contract_inputs:
                cid = _declared_id(inp)
                ireq = str(_item_field(inp, "req_id", "") or "").strip()
                if cid in owned_input_set and ireq and ireq != req_id:
                    peer_reqs.add(ireq)
            peer_state_set = {
                _declared_id(st)
                for st in contract_states
                if _declared_id(st)
                and str(_item_field(st, "owner_req", "") or "").strip() in peer_reqs
            }
            if peer_state_set:
                owned_states = [cid for cid in all_state_ids if cid in peer_state_set]
            else:
                owned_states = list(all_state_ids)

    return {
        "req_id": req_id,
        "inputs": owned_inputs,
        "states": owned_states,
        "events": owned_events,
        "context_events": context_events,
        "consumer_only": consumer_only,
    }


def flatten_contract_ids(whitelist: Any) -> Set[str]:
    """把 contract_id_whitelist 结果或任意 ID 可迭代对象摊平为集合。"""
    allowed: Set[str] = set()
    if isinstance(whitelist, dict):
        for section in ("states", "events", "inputs"):
            values = whitelist.get(section)
            if not isinstance(values, (list, tuple, set, frozenset)):
                values = [values] if values else []
            for value in values:
                cid = _declared_id(value)
                if cid:
                    allowed.add(cid)
    elif isinstance(whitelist, (list, tuple, set, frozenset)):
        for value in whitelist:
            cid = _declared_id(value)
            if cid:
                allowed.add(cid)
    return allowed


def is_contract_identifier(symbol: Any) -> bool:
    """是否形如 ST_*/EVT_*/IN_* 的契约标识符（前缀大写，前缀后首字符大写/数字，后续可混合大小写）。

    ``submittedEvidence``、``currentDay``、``phase``、``final_state`` 等内部符号键
    返回 False：它们不受契约 ID 白名单约束。
    """
    if not isinstance(symbol, str):
        return False
    return bool(CONTRACT_ID_PATTERN.fullmatch(symbol.strip()))


def classify_contract_symbol(symbol: Any, allowed_ids: Any) -> str:
    """区分契约 ID 与内部符号键，供提示、审校与守卫共用。

    返回：
    - ``"allowed-contract-id"``：ST_/EVT_/IN_* 且在 allowed_ids 白名单内；
    - ``"unknown-contract-id"``：形似 ST_/EVT_/IN_* 但不在白名单（必须拒绝）；
    - ``"internal-key"``：其它内部符号键（不参与契约 ID 白名单判定）。
    """
    name = str(symbol or "").strip()
    allowed = allowed_ids if isinstance(allowed_ids, (set, frozenset)) else flatten_contract_ids(allowed_ids)
    if name in allowed:
        return "allowed-contract-id"
    if not is_contract_identifier(name):
        return "internal-key"
    return "unknown-contract-id"


def find_contract_identifiers(text: Any) -> List[str]:
    """按出现顺序提取文本中的契约标识符（去重）；内部符号键不会命中。"""
    found: List[str] = []
    for token in CONTRACT_ID_PATTERN.findall(str(text or "")):
        if token not in found:
            found.append(token)
    return found


def find_unknown_contract_ids(text: Any, allowed_ids: Any) -> List[str]:
    """返回文本中出现、但不在 allowed_ids 内的契约标识符（内部键不会命中）。"""
    allowed = allowed_ids if isinstance(allowed_ids, (set, frozenset)) else flatten_contract_ids(allowed_ids)
    return [token for token in find_contract_identifiers(text) if token not in allowed]


def collect_unknown_contract_references(value: Any, allowed_ids: Any) -> List[Dict[str, str]]:
    """递归扫描 JSON 兼容结构里的所有字符串，列出不在 allowed_ids 内的契约 ID。

    内部符号键（submittedEvidence/currentDay/phase/final_state…）不是 ST_/EVT_/IN_*
    契约标识符，永远不会被本函数报告。
    """
    allowed = allowed_ids if isinstance(allowed_ids, (set, frozenset)) else flatten_contract_ids(allowed_ids)
    hits: List[Dict[str, str]] = []
    seen: Set[Tuple[str, str]] = set()

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, item in node.items():
                walk(item, f"{path}.{key}" if path else str(key))
        elif isinstance(node, (list, tuple)):
            for idx, item in enumerate(node):
                walk(item, f"{path}[{idx}]")
        elif isinstance(node, str):
            for token in find_contract_identifiers(node):
                if token not in allowed and (path, token) not in seen:
                    seen.add((path, token))
                    hits.append({"path": path, "id": token})

    walk(value, "")
    return hits


def build_symbol_rule() -> str:
    """SYS 产物的符号口径：契约 ID 白名单与内部符号键分开判定。"""
    internal_keys = "、".join(INTERNAL_SYMBOL_KEY_EXAMPLES)
    return (
        "契约 ID 与内部符号键分开判定："
        "仅形如 ST_*/EVT_*/IN_*（前缀大写，前缀后首字符为大写字母或数字，后续允许混合大小写）的契约标识符必须出现在 "
        "output_contract.allowed_contract_ids 中，"
        "严禁在任何产物文件（.json/.ts/.js/.py 等，含注释、类型名、字符串与示例）中自造或引用白名单外的 "
        "ST_*/EVT_*/IN_* 标识符；"
        f"而 {internal_keys} 等小写开头的驼峰/蛇形名称是实现内部持久化键或数据结构键，"
        "不是契约 ID，不在 allowed_contract_ids 白名单校验范围内（审校/QA 不得据此判 FAIL）；"
        "且 *_system.json 的 inputs 必须包含 required_scenario_inputs 中的全部输入 ID。"
    )


#: TECH 契约语义提示（项目领域提示，仅在真实契约确实声明了所引用 ID 时才呈现）。
#: 每条文本引用的契约 ID 由 find_contract_identifiers 自动提取，渲染时逐条与真实
#: 契约白名单取交集：不存在的 ID 既不出现在提示里，也不会凭空新造状态。
_FRAME_PRIORITY_SEMANTICS_HINT = (
    "破咒后 ST_WATER_CURSE_STAGE 归 0 并锁定不可再升（“锁定”是状态的取值语义，"
    "不是额外的契约状态，不得为此新造 ST_ 标识符）；"
    "SYS-002 的 ST_COURT_SUSPICION 结算与 EVT_DEBATE_EXPOSED 触发在后续帧独立生效。"
    "仅在同一结算帧同时出现 EVT_BREAK_CURSE 与 EVT_DEBATE_EXPOSED 时，按契约强制优先结算 "
    "EVT_BREAK_CURSE、丢弃该帧的 EVT_DEBATE_EXPOSED；不得永久抑制之后帧的疑心结算与暴露事件。"
)

_CONTRACT_ACTION_EVENT_MAPPING_HINTS: List[Dict[str, str]] = [
    {
        "term_in_requirements": "误饮子母河水",
        "contract_ref": "EVT_DRINK_RIVER_WATER",
        "kind": "event",
        "guidance": "通过 scenario steps[].actions[].inject_event 注入；状态 ST_WATER_CURSE_STAGE 由 0 变为 1；不是 input，不得新造 IN_ 标识符。",
    },
    {
        "term_in_requirements": "隐瞒/伪装",
        "contract_ref": "IN_CONCEAL_DISGUISE",
        "kind": "input",
        "guidance": "通过 scenario steps[].actions[].input 触发；未被拆穿时 ST_WATER_CURSE_STAGE +1（上限 3）；阶段 3 再隐瞒立即触发 EVT_DEBATE_EXPOSED。",
    },
    {
        "term_in_requirements": "宵禁阶段使用落胎泉试样",
        "contract_ref": "IN_SPRING_SAMPLE_SAMPLE",
        "kind": "input",
        "guidance": "仅当处于宵禁阶段且 action.context.is_genuine === true（核验为真品落胎泉）时成功触发 EVT_BREAK_CURSE，ST_WATER_CURSE_STAGE 归 0 并锁定不可再升；伪造或未核验不得破咒。",
    },
    {
        "term_in_requirements": "向案台呈递证物卡（伪证/实证）",
        "contract_ref": "IN_SUBMIT_EVIDENCE_SUBMIT",
        "kind": "input",
        "guidance": "真伪通过共享状态或动作上下文的显式确定性字段区分；伪证 +25、实证 -15，结果钳位到 [0,100]；不得新造 IN_ 标识符。",
    },
    {
        "term_in_requirements": "昼夜阶段切换",
        "contract_ref": "IN_ADVANCE_PHASE_SWITCH_PHASE",
        "kind": "input",
        "guidance": "驱动第 1 日至第 7 日及昼夜/宵禁阶段确定性切换，并处理第 7 日终局边界。",
    },
]


def contract_hints_for(allowed_ids: Any) -> Dict[str, Any]:
    """按真实契约白名单过滤领域提示：只呈现引用 ID 全部已声明的条目。

    ``allowed_ids`` 可为 contract_id_whitelist 的结果、裸 ID 集合，或任意含
    states/events/inputs 的契约字典/对象。没有真实契约时返回 {}，绝不把某个
    项目（西游）的领域 ID 注入其它项目的提示。
    """
    if isinstance(allowed_ids, (set, frozenset)):
        allowed = {str(x).strip() for x in allowed_ids if str(x).strip()}
    elif isinstance(allowed_ids, dict) and "states" in allowed_ids and "events" in allowed_ids:
        allowed = flatten_contract_ids(allowed_ids)
    elif isinstance(allowed_ids, (list, tuple)):
        allowed = {str(x).strip() for x in allowed_ids if str(x).strip()}
    else:
        allowed = flatten_contract_ids(contract_id_whitelist(allowed_ids))
    hints: Dict[str, Any] = {}
    if not allowed:
        return hints
    frame_refs = set(find_contract_identifiers(_FRAME_PRIORITY_SEMANTICS_HINT))
    if frame_refs and frame_refs <= allowed:
        hints["frame_priority_semantics"] = _FRAME_PRIORITY_SEMANTICS_HINT
    mapping: List[Dict[str, str]] = []
    for entry in _CONTRACT_ACTION_EVENT_MAPPING_HINTS:
        refs = set(find_contract_identifiers(json.dumps(entry, ensure_ascii=False)))
        if entry.get("contract_ref") in allowed and refs <= allowed:
            mapping.append(copy.deepcopy(entry))
    if mapping:
        hints["contract_action_event_mapping"] = mapping
    return hints


def _replace_unauthorized_symbols(value: Any, allowed_ids: Set[str]) -> Any:
    """把提示可见数据中未声明的 ST_/EVT_/IN_ 字面量替换为中性描述。

    与 L2-5 的白名单/自检守卫共用 ``CONTRACT_ID_PATTERN`` 与同一份真实契约
    ID 集合；只处理原始 GDD 需求文本等自由文本字段（例如 ``business_rules``
    里手写的 ST_FAKE_UNDECLARED），不删除授权 ID，也不改变字段结构。
    """
    if not allowed_ids:
        return value
    if isinstance(value, str):
        def _replacement(match: re.Match[str]) -> str:
            ident = match.group(0)
            if ident in allowed_ids:
                return ident
            prefix = ident.split("_", 1)[0]
            return {"ST": "该状态", "EVT": "该事件", "IN": "该输入"}.get(prefix, "该契约项")

        return CONTRACT_ID_PATTERN.sub(_replacement, value)
    if isinstance(value, list):
        return [_replace_unauthorized_symbols(item, allowed_ids) for item in value]
    if isinstance(value, dict):
        return {
            key: _replace_unauthorized_symbols(item, allowed_ids)
            for key, item in value.items()
        }
    return value


ENGINE_TECH_REQUIRED_FILES: Dict[str, List[str]] = {
    eid: list(spec.required_files) for eid, spec in ENGINE_DELIVERABLE_SPECS.items()
}

TECH_CONTRACT_NOTES: Dict[str, str] = {
    eid: spec.contract_notes for eid, spec in ENGINE_DELIVERABLE_SPECS.items()
}


# ---------------------------------------------------------------------------
# L3 上下文裁剪（context slimming）
# ---------------------------------------------------------------------------
# 实测：未裁剪的 TECH-001 上下文约 29.7k 字符，便宜模型因此推理失控/超时（real-e2e
# 证据见 .runtime_spool/monitor/real_e2e/context_minimal_plan.json）。裁剪只去掉
#   * 反向索引 referenced_by（可由正向声明重建，Worker 不需要）；
#   * 与本工种无关的 SYS×SYS 仲裁对（TECH 脚手架、INTEG 只保留全依赖覆盖的对）；
#   * 对纯脚手架/绑定工种无用的散文字段 meaning；
#   * 同一份信息在 requirement 中的重复副本；
# 正向声明（id / value_type / owner_req / exposed_state_ids / emitted_event_ids）、
# required_files、writable_paths、guidance_notes 与本任务 requirements 一律保留。

#: 这些工种不需要 state/event 的散文释义（它们不撰写叙事文案，只做骨架与绑定）。
MEANINGLESS_TASK_KINDS = frozenset({TaskKind.TECH, TaskKind.INTEG})

#: 显式约束模型不要超产，同时不锁死多文件架构：实测裁剪后模型曾输出 89k 字符撞
#: max_tokens 截断成非法 JSON；但把上限压到 len(required_files) 又会让模型只产必需
#: 文件、漏掉 tools/ 与 src/generated/ 等被引用的辅助文件（real-e2e P1 记录）。
OUTPUT_FILE_POLICY = (
    "必须包含 output_contract.required_files 中列出的全部文件；"
    "如需可补充必要的辅助文件（如 tools/、src/generated/ 下的脚本/数据）且必须位于 writable_paths 内；"
    "不要输出解释或总结文字；不要引用不存在的文件。"
)

#: 辅助文件余量：在 required_files 之外额外允许的文件数（下限 8，TECH/INTEG 至少 32）。
OUTPUT_AUX_FILE_SLACK = 16
OUTPUT_MAX_FILES_FLOOR = 8
OUTPUT_MAX_FILES_MIN_BY_KIND = {
    TaskKind.TECH: 32,
    TaskKind.INTEG: 32,
}


#: bootstrap/TECH-001 骨架审校口径（老大拍板）：TECH 只搭骨架，审校只看骨架本身；
#: SYS 业务规则（具体玩法事件处理、同帧优先级、业务日志、数值结算等）由 SYS
#: 任务自身、INTEG 与 QA-FINAL 全量审，缺失不构成骨架失败。生产上下文仍保留
#: system_deliverables 全文（生产者需要契约全貌），收窄只发生在审校输入侧。
BOOTSTRAP_SKELETON_REVIEW_SCOPE = "bootstrap_skeleton"
BOOTSTRAP_SKELETON_REVIEW_NOTE = (
    "本任务是 bootstrap/TECH-001 工程骨架，按骨架口径审校：只审 "
    "1) 共享状态/事件/数据格式契约完整且自洽（契约 ID 与 state_event_contract 一致、无自造 ID）；"
    "2) 工程入口存在且有实质逻辑（非空壳/占位），output_contract.required_files 齐全；"
    "3) 仅核对本引擎验收标准列出的工具，脚本非占位且目标文件真实存在，不得追加其他引擎产物；"
    "4) 回放 harness/回放测试桩就位；"
    "5) 写域、哈希与文件格式合规。"
    "禁止以 SYS 业务规则打回骨架：具体玩法事件处理、同帧并发优先级、业务日志、"
    "数值结算/钳位、阶段前置校验等 SYS 业务细节缺失或未实现，不构成骨架失败，"
    "那些由 SYS 任务自身审校、INTEG 与 QA-FINAL 全量把关。"
    "骨架本身不合格（缺入口/必需文件、契约不一致、必需工具占位或悬空、"
    "回放 harness 缺失、写域/哈希/格式违规）仍必须判 FAIL。"
    "审校契约 ID 时只校验以 ST_/EVT_/IN_ 开头的全大写标识符；"
    "submittedEvidence/currentDay/phase/final_state 等小写开头的内部持久化键不是契约 ID，"
    "不得按契约白名单判违规。"
)
BOOTSTRAP_SKELETON_ACCEPTANCE_CRITERIA: List[Dict[str, str]] = [
    {
        "ac_id": "TECH-001-AC1",
        "text": (
            "生成共享状态/事件契约、数据格式契约、工程骨架与回放测试桩（骨架口径）："
            "契约完整一致、工程入口有实质逻辑、构建/冒烟脚本非占位且目标存在、"
            "回放 harness 就位、写域/哈希/格式合规；SYS 业务细节不在本任务审校范围。"
        ),
    }
]


def godot_tech_criteria() -> List[Dict[str, str]]:
    spec = ENGINE_DELIVERABLE_SPECS["godot4-2d"]
    return [{"ac_id": "TECH-001-AC1", "text": (
        "Godot TECH 仅验收共享状态/事件和数据格式契约及以下骨架文件："
        + "、".join(spec.required_files) + "。" + spec.contract_notes
        + "无头工具必须可执行、非占位，回放须调用真实入口。写域/哈希/格式合规。"
        "SYS 业务细节不在本任务审校范围，其他引擎的工具要求及相关返工意见不适用。"
    )}]


def skeleton_review_requirement(requirement_obj: Any) -> Dict[str, Any]:
    """把 TECH requirement 收窄为骨架审校视图：剥掉 SYS 业务规则注入。

    pack_task_context 的 TECH 分支把每个 SYS 的 business_rules / edge_cases /
    acceptance_criteria、frame_priority_semantics 与 contract_action_event_mapping
    全量塞进 requirement，审校 AI 据此按 SYS 全业务规则打回骨架。这里只保留
    骨架审校需要的契约面：每个 deliverable 的 req_id/title 与 exposed/emitted
    契约 ID（核对契约完整一致），业务散文一律去掉。非 dict 输入原样返回 {}。
    """
    if not isinstance(requirement_obj, dict):
        return {}
    narrowed: Dict[str, Any] = {}
    for key in ("task_id", "scope_tier", "lead_pillars", "runtime_environment_note"):
        if key in requirement_obj:
            narrowed[key] = copy.deepcopy(requirement_obj[key])
    deliverables = requirement_obj.get("system_deliverables")
    if isinstance(deliverables, list):
        narrowed["system_deliverables"] = [
            {
                "req_id": entry.get("req_id"),
                "title": entry.get("title"),
                "exposed_state_ids": copy.deepcopy(entry.get("exposed_state_ids") or []),
                "emitted_event_ids": copy.deepcopy(entry.get("emitted_event_ids") or []),
            }
            for entry in deliverables
            if isinstance(entry, dict)
        ]
    narrowed["review_scope"] = BOOTSTRAP_SKELETON_REVIEW_SCOPE
    narrowed["review_scope_note"] = BOOTSTRAP_SKELETON_REVIEW_NOTE
    return narrowed


def skeleton_review_context(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """TECH/bootstrap 审校专用上下文：深拷贝后收窄 requirement 与验收标准。

    只供审校（AI.REVIEW / L2 QA）使用，生产上下文不受影响；调用方必须先以
    tech/bootstrap 身份为条件，不得对 SYS/INTEG/QA-FINAL 使用。
    """
    narrowed = copy.deepcopy(ctx) if isinstance(ctx, dict) else {}
    narrowed["requirement"] = skeleton_review_requirement(narrowed.get("requirement"))
    engine = ((narrowed.get("output_contract") or {}).get("engine_plugin_id")
              or (narrowed.get("tech_profile_excerpt") or {}).get("engine_plugin_id"))
    narrowed["acceptance_criteria"] = (
        godot_tech_criteria() if engine == "godot4-2d"
        else copy.deepcopy(BOOTSTRAP_SKELETON_ACCEPTANCE_CRITERIA)
    )
    narrowed.pop("understanding_echo", None)
    narrowed["review_scope"] = BOOTSTRAP_SKELETON_REVIEW_SCOPE
    narrowed["review_scope_note"] = BOOTSTRAP_SKELETON_REVIEW_NOTE
    return narrowed


#: 提示文本中验收回放场景原文段的标题（生产/审校共用，测试据此定位）。
SCENARIO_PROMPT_HEADING = "【验收回放场景原文（必须逐条对标准）】"


def scenario_prompt_section(scenarios: Any, *, audience: str = "produce") -> str:
    """把验收回放场景原文显式渲染进提示文本；无场景时返回空串（不注入空段）。

    背景：场景此前只埋在 ctx["scenarios_readonly"] 里随上下文整体下发，提示
    文本（replay_rules / REVIEW_INSTRUCTIONS）从未引用它，模型容易只按硬编码
    规则散文实现、把回放语义写反。这里把同一批场景（与 ctx 中
    scenarios_readonly 同源、逐字段原文，含 initial_state / steps[].frame /
    steps[].actions / expect / covers）以 JSON 形式写进指令本身，并要求逐条
    对标准。通用机制：凡任务 ctx 带验收回放场景即注入，不分工种、不写死
    任何具体任务/系统；无场景（如 TECH 骨架、叙事/美术）返回 ""，原提示
    一字不变。
    """
    if not isinstance(scenarios, (list, tuple)):
        return ""
    payloads = [copy.deepcopy(sc) for sc in scenarios if isinstance(sc, dict) and sc]
    if not payloads:
        return ""
    body = json.dumps(payloads, ensure_ascii=False, indent=2)
    if audience == "review":
        directive = (
            "审校时必须逐条对照以上场景原文做静态推演核对（不要求实跑回放）："
            "以每条场景的 initial_state 为起点，按 steps 的 frame 顺序与 actions"
            "（input / inject_event 及其 context）推演产物逻辑，核对终态是否满足 "
            "expect.final_state、事件日志是否满足 expect.events_include / "
            "expect.events_exclude，且 covers 所列验收标准确被实现覆盖；"
            "任一场景的语义方向写反、漏处理某个 action、或 expect 不满足，"
            "即判 FAIL 并在 reason 中指明 scenario_id 与不满足的 expect 条目。"
            "审校推演必须严格遵循冻结场景的帧数与动作序列：当确定性检查 SYS.L1.v1 已全部 PASS "
            "且冻结场景本身为单帧单动作直达终态时，不得以「缺少多帧动画/物理时长/静默计时器」为由"
            "推翻已通过回放的单步声明式实现。"
            "注意：steps[].actions[].inject_event 仅是测试框架注入的外部刺激事件，"
            "不是本系统发射的输出事件；严禁把 inject_event 误判为本系统产出。"
        )
    else:
        directive = (
            "输出前必须逐条自检以上每一条场景：以 initial_state 为起点，按 steps 的 "
            "frame 顺序与 actions（input / inject_event 及其 context）逐帧推演你的实现，"
            "确认终态满足 expect.final_state、事件日志满足 expect.events_include / "
            "expect.events_exclude，且 covers 所列验收标准全部被覆盖；"
            "语义方向不得写反（增减、触发/抑制、先后顺序以场景原文为准，"
            "与你的直觉或散文规则冲突时以场景原文的 expect 为准并据此修正实现）。"
            "场景是只读验收标准：不得改写、弱化或硬编码命中 expect，"
            "不得写场景验收文件或以模拟证明替代实际产物。"
        )
    return (
        f"\n{SCENARIO_PROMPT_HEADING}\n"
        "以下 JSON 是本任务验收实际回放的场景原文（与上下文 scenarios_readonly "
        "同源、逐字段原文），是判定通过与否的硬标准，不是示例：\n"
        f"{body}\n{directive}"
    )


def _max_files_for(task: Optional[TaskRecord], required_files: List[Any]) -> int:
    """计算 files 数组上限：足够容纳必需文件 + 合理辅助文件，避免锁死多文件架构。"""
    base = len(required_files) + OUTPUT_AUX_FILE_SLACK
    if task is not None:
        base = max(base, OUTPUT_MAX_FILES_MIN_BY_KIND.get(task.kind, 0))
    return max(base, OUTPUT_MAX_FILES_FLOOR)


def _attach_output_policy(contract: Dict[str, Any], task: Optional[TaskRecord] = None) -> Dict[str, Any]:
    """给产物契约补上「必须含必需文件、可补辅助文件」的约束与文件数上限。

    仅在 required_files 非空时声明 max_files：空清单（未知工种回退分支）由
    writable_paths 决定落盘范围，不能把上限写成 0。
    """
    required = contract.get("required_files") or []
    if required:
        contract["max_files"] = _max_files_for(task, required)
        contract["output_policy"] = OUTPUT_FILE_POLICY
    return contract


def _slim_state_items(states: List[Dict[str, Any]], *, keep_meaning: bool) -> List[Dict[str, Any]]:
    """保留状态的正向声明（id / 类型 / 属主），去掉反向索引 referenced_by。"""
    slimmed: List[Dict[str, Any]] = []
    for state in states:
        if not isinstance(state, dict):
            continue
        item: Dict[str, Any] = {
            "id": state.get("id"),
            "value_type": state.get("value_type"),
            "owner_req": state.get("owner_req"),
        }
        if keep_meaning and state.get("meaning"):
            item["meaning"] = state["meaning"]
        slimmed.append(item)
    return slimmed


def _slim_event_items(events: List[Dict[str, Any]], *, keep_meaning: bool) -> List[Dict[str, Any]]:
    """保留事件的正向声明（id / 属主），去掉反向索引 referenced_by。"""
    slimmed: List[Dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        item: Dict[str, Any] = {"id": event.get("id"), "owner_req": event.get("owner_req")}
        if keep_meaning and event.get("meaning"):
            item["meaning"] = event["meaning"]
        slimmed.append(item)
    return slimmed


def _resolve_tech_engine_id(engine_plugin_id: Optional[str]) -> str:
    return str(engine_plugin_id or "").strip().lower()


def build_output_contract(
    task: TaskRecord,
    engine_plugin_id: Optional[str] = None,
    *,
    allowed_contract_ids: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """§3.3 / §4.1 / §4.2 产物契约（含「必须含必需文件、可补辅助文件」的约束）。

    ``allowed_contract_ids`` 只接受 contract_id_whitelist(...) 产出的
    ``{"states": [...], "events": [...], "inputs": [...]}``：传入时 SYS 规则里的
    示例 ID 全部取自真实契约；不传时使用不可被契约 ID 正则匹配的占位符，绝不
    手写看似真实却不存在的契约 ID。
    """
    return _attach_output_policy(
        _build_output_contract(task, engine_plugin_id, allowed_contract_ids=allowed_contract_ids), task
    )


def _sample_contract_id(whitelist: Dict[str, List[str]], section: str, fallback: str) -> str:
    ids = whitelist.get(section) or []
    return ids[0] if ids else fallback


def _build_output_contract(
    task: TaskRecord,
    engine_plugin_id: Optional[str] = None,
    *,
    allowed_contract_ids: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """§3.3 / §4.1 / §4.2 向 Worker 显式注入精确产物路径、二进制规则与回放词表契约。

    TECH-001 的产物清单按所选引擎插件生成（html5-web / godot4-2d / web-canvas-ts）；
    未知或未指定引擎时回退到历史默认的 Web/TS 清单，保证向后兼容。
    """
    slug = (task.req_id or task.gdd_ref or task.task_id).lower()
    sys_owned_symbols: Optional[Dict[str, Any]] = None
    if task.kind == TaskKind.TECH:
        engine_id = _resolve_tech_engine_id(engine_plugin_id)
        spec, known = get_engine_deliverable_spec(engine_id)
        effective_id = spec.engine_id if known else DEFAULT_ENGINE_ID
        payload: Dict[str, Any] = {
            "required_files": list(spec.required_files),
            "notes": spec.contract_notes,
            "engine_plugin_id": effective_id,
            # F18：骨架必须从第一天就带稳定可观测入口（HTML testid /
            # Godot se_state+se_drive），否则发布门与产物无契约关联。
            "real_entry_contract": entry_contract_prompt(effective_id),
        }
        if not known:
            if engine_id:
                payload["requested_engine_plugin_id"] = engine_id
            payload["engine_contract_fallback"] = True
        return payload
    if task.kind == TaskKind.SYS:
        whitelist = allowed_contract_ids if isinstance(allowed_contract_ids, dict) else {}
        input_ids = whitelist.get("inputs") or []
        input_sample = _sample_contract_id(whitelist, "inputs", "IN_<输入ID>")
        reset_input_sample = input_ids[1] if len(input_ids) > 1 else input_sample
        state_sample = _sample_contract_id(whitelist, "states", "ST_<状态ID>")
        event_sample = _sample_contract_id(whitelist, "events", "EVT_<事件ID>")
        godot = _resolve_tech_engine_id(engine_plugin_id) == "godot4-2d"
        complete_example = json.dumps(
            {
                "on_input": input_sample,
                "when_state": {state_sample: {"lt": 3}},
                "set_state": {state_sample: "+1"},
                "clamp": {state_sample: [0, 3]},
                "emit_events": [],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        reset_example = json.dumps(
            {
                "on_input": reset_input_sample,
                "set_state": {state_sample: 0},
                "emit_events": [event_sample],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        object_array_example = json.dumps({"id": input_sample}, ensure_ascii=False, separators=(",", ":"))
        return {
            "required_files": [f"game/src/systems/{slug}/{slug}_system.json"],
            "initial_state_rule": (
                "initial_state 以状态 ID 为键给出默认值（场景提供的字段优先），也可额外声明实现内部记忆键"
                '（不得以 ST_/EVT_/IN_ 开头，如 {"curseLocked": false}）用于跨动作锁定/历史语义；'
                "when_state/set_state/clamp 可引用 allowed_contract_ids.states 中已声明的状态或上述 initial_state 中声明的内部记忆键，"
                "严禁新造 ST_/EVT_/IN_ 前缀 ID；states 数组仍只能填 allowed_contract_ids.states 的原始 ID（内部记忆键不要写进 states）；"
                "同帧事件优先级用 frame_policy 表达。"
            ),
            **({"engine_plugin_id": "godot4-2d"} if godot else {}),
            "transitions_rule": (
                "必须在 *_system.json 中声明 inputs 数组与 transitions 规则表，"
                "每条规则支持 {on_input?, on_event?, mode?, when_state?, set_state?, clamp?, emit_events?}。"
                + ("mode 可选：规则写了 mode 时仅匹配带同 mode 的 action，action 不带 mode 时规则照常适用；"
                   "若需求按 mode 区分不同分支（如未被拆穿/被拆穿、成功/失败），对应规则必须写明 mode，"
                   "仅通用于所有模式的规则才省略 mode。")
                + "when_state 值为字面量（严格相等）或操作符对象 {eq,ne,lt,lte,gt,gte,in}（多个操作符需全部满足，in 用数组）。"
                "set_state 值为字面量或 '+N'/'-N' 增量字符串（可配 clamp）。"
                "when_state/set_state/clamp 都是以状态 ID 为键的映射对象，严禁写成裸字符串/裸数组，"
                "完整示例（ID 均取自本任务真实契约，仅示范语法）：" + complete_example + "；"
                "归零示例：" + reset_example + "。"
                "sequential 模式下前置条件更严格的规则（边界/溢出分支）应排在前置更宽的规则之前，"
                "并防止同动作级联误触发（互斥分支用 mode 或内部守卫键让一次动作只命中其一）。"
                "规则求值模式（系统顶层可选字段 eval_mode）：缺省/`\"sequential\"` 按声明顺序逐条判定，"
                "when_state 读取当前状态（含同一动作前序规则已写入的更新）；推荐新系统声明 `\"eval_mode\": \"staged\"` "
                "（两阶段求值）：阶段 1 只评估带 on_input/on_event 的规则、when_state 全部基于本动作开始前的快照"
                "（分档赋值不会同动作级联穿透）；阶段 2 基于更新后状态评估 `\"phase\": \"post\"` 或"
                "无 on_input/on_event 的阈值/终局规则（增量与终局判定不再依赖书写顺序）。"
                "staged 下把推进规则与溢出/终局规则分开写：推进规则照常 on_input + set_state 增量，"
                "达阈值后才该发生的状态切换/完成事件放 `\"phase\": \"post\"` 规则。"
                "【staged 阶段 2 单快照硬约束】阶段 2 所有 `\"phase\": \"post\"`（或无触发器）规则"
                "共享同一份阶段 1 结束后的 `post_snapshot`，两条 `post` 规则彼此看不到对方刚写入的状态；"
                "严禁编写「规则 A（phase=post）写中间字段 → 规则 B（phase=post）读取该中间字段」的链式双 post 规则"
                "（前置状态写入必须放阶段 1，或将同一动作内的终局结算合并为单条 post 规则）。"
                "若需求涉及互斥分支（例如昼夜翻转 DAY→NIGHT 与 NIGHT→DAY），必须用 mode 或内部守卫键"
                "让一次动作只命中互斥分支之一，避免一次输入连续迁移两次。"
            ),
            "frame_policy_rule": (
                "若需求要求同一结算帧内事件并发优先级（如某事件压制另一事件），"
                "在 *_system.json 顶层声明 frame_policy，如 "
                '{"frame_policy": {"break_priority_event": "EVT_<优先事件ID>", "suppressed_on_break": ["EVT_<被压制事件ID>"]}}；'
                "回放器同一 frame 内若产生 break_priority_event，会压制 suppressed_on_break 中列出的事件。"
                "frame_policy 只是声明元数据，不替代 when_state/set_state 的合法状态键约束。"
            ),
            "contract_grounding_rule": (
                "确定性预检会核对：本任务负责的每个 input 必须出现在某条规则的 on_input；"
                "每个 state 必须出现在某条规则的 set_state/when_state/clamp；"
                "每个 event 必须出现在某条规则的 emit_events（inject_event 只是输入刺激，不算实现产出）。"
                "任何 owned input/state/event 未被规则覆盖都会被 L2 QA 直接判失败。"
            ),
            "contract_id_array_rule": (
                "*_system.json 的 inputs / states / events 必须是契约原始 ID 的字符串数组，"
                f'例如 "inputs": ["{input_sample}"]、"states": ["{state_sample}"]、'
                f'"events": ["{event_sample}"]；以上示例 ID 均来自 '
                "output_contract.allowed_contract_ids（真实契约），不得另行新造；"
                f"严禁写成对象数组（如 [{object_array_example}]）"
                "或 {ID: 说明} 映射：真实回放器只认字符串元素，对象元素会被视为「未声明」"
                "并让 SYS.SCENARIO.REPLAY 判失败。"
            ),
            "scenario_vocabulary": (
                "严格对齐 scenario/v1：steps[].actions 为 {input: 'IN_*'}、{inject_event: 'EVT_*'}，"
                + ("" if godot else "或 {op: 'save', slot: '...'} / {op: 'load', slot: '...'}"
                "（存读档仅保存/恢复已暴露的共享状态，用于 AC 存读档，不涉及任何契约 ID）；")
                + "动作可附带 mode 字段，规则 mode 语义见 transitions_rule。"
            ),
            "symbol_rule": build_symbol_rule(),
        }
    if task.kind == TaskKind.NAR:
        return {
            "required_files": [f"game/data/narrative/{slug}/index.yaml"],
            "index_rule": (
                "index.yaml 顶层必须含非空 items 列表，每项含 line_id/req_id/speaker/text/when；"
                "items 必须逐条覆盖 requirement.trigger_event_ids 中的每个事件（用 when.event_trigger.event_id 标注），"
                "并逐条覆盖 requirement.linked_state_ids 中的每个状态（用 when.state_condition.state_id 标注）；"
                "缺任一 → L1 NAR.INDEX.COVERAGE FAIL。严格遵守 discipline_global_constraints 中的"
                "单句字数上限（如 ≤60 字，建议单句控制在 45 字以内）且严禁出现禁用词。"
            ),
        }
    if task.kind == TaskKind.ART:
        return {
            "required_files": [f"game/assets/art/{slug}/index.yaml"],
            "binary_rule": (
                "顶层必须使用 items 列表键（不要用 assets 等别名键）；必须按 requirement.deliverable_spec 与 acceptance_criteria 逐项列全全部核心资产档位"
                "（不要少列或把多个角色/神态档位合并成单项；例如 4 档状态列 4 项，2 位角色各 3 档神态差分共列 6 项；总文件数不得超过 output_contract.max_files）；"
                "每项含 asset_id/req_id/file/kind/size_px/base_frame_id/variant/intent；"
                "items 每项含 base_frame_id（reuse_group 非空时必填）；"
                "同 reuse_group 内所有资产必须使用完全相同的 base_frame_id（复用组共享基础帧；即使包含多位角色也共用同一个 base_frame_id 元数据，角色/神态差异通过各自 SVG 图元与 variant/intent 表达，不得拆分 base_frame_id）；"
                "缺少或组内不一致会导致 L1 ART.REUSE.DECLARED FAIL。"
                "矢量 SVG 必须为每个资产写出与基础帧一致且可区分的内容：仅允许使用 requirement.global_constraints.color_palette 中声明的精确十六进制色值"
                "（不得自造色板外颜色，明暗用 fill-opacity/stroke-opacity）；同复用组的每个差分 SVG 必须保留与基础帧相同的核心基础体块几何，"
                "只在其上叠加/修改眉眼、线条、装饰等神态差异图元，不得多份雷同只改 <title>，也不得丢失基础体块；"
                "严禁手写 PNG 字节，合规矢量 SVG 由确定性资产合成器按 items 中的精确 size_px 与色板自动落盘。"
            ),
            "path_rule": f"每项 file 必须写相对工程根完整路径，例如 game/assets/art/{slug}/{slug}_01.svg。",
        }
    if task.kind == TaskKind.AUD:
        return {
            "required_files": [f"game/assets/audio/{slug}/index.yaml"],
            "binary_rule": (
                "顶层必须使用 items 列表键（不要用 assets 等别名键），列出 2~6 条核心音频（asset_id/req_id/file/kind/duration_sec，按需加 binds/intent），"
                "每条 duration_sec 控制在 0.5~8.0 秒（长环境声/BGM 用可循环短切片表达并在 intent 说明循环方式），"
                "严禁手写 WAV 字节，合规 16-bit PCM WAV 由确定性资产合成器为 items 中每一项自动落盘。"
            ),
            "audio_binding_rule": (
                '事件触发用 binds.event_trigger.event_id，覆盖 trigger_event_ids。'
                '状态区间用 binds.state_range，必须同时含 state_id、整数 min 和 max（min ≤ max，表示状态值边界，不是 Hz）。'
                'ID 和区间按本任务契约与需求填写。要求随状态发生频率漂移时，同条还须用 intent 说明'
                '状态如何驱动频率变化（方向或映射，遵守需求指定的频段和曲线）；仅写名称、区间或音量变化不足。'
                '禁止 state_range min=max=0 的退化区间；字符串枚举状态不得用数值区间冒充，'
                '环境音持续存在时用契约声明的数值状态区间 [0,1]（替换为真实状态 ID）绑定，'
                '并在 intent 写明频率漂移频段与周期（如 45-55Hz、约8秒正弦漂移）。'
                '示例（替换为真实 ID 和范围，数值非验收条件）：'
                '{"binds":{"state_range":{"state_id":"<状态ID>","min":0,"max":10}},'
                '"intent":"状态从 0 增至 10 时，中心频率从 80 Hz 线性降至 60 Hz"}'
            ),
            "path_rule": f"每项 file 必须写相对工程根完整路径，例如 game/assets/audio/{slug}/{slug}_01.wav。",
        }
    if task.kind == TaskKind.INTEG and task.gdd_ref:
        import re as _re

        if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(task.gdd_ref)) or ".." in str(task.gdd_ref):
            raise ValueError(f"非法 gdd_ref: {task.gdd_ref!r}")
        return {
            "required_files": [f"game/src/modules/{str(task.gdd_ref).lower()}/module_binding.json"],
            "binding_rule": "module_binding.json 必须含 bound_events 数组，完整覆盖本模块上游全部事件。",
            # F18：联调不得删除/改名 TECH 骨架的真实入口契约面。
            "real_entry_contract": entry_contract_prompt(engine_plugin_id),
        }
    return {"required_files": [], "notes": "仅在 writable_paths 内落盘产物。"}


def build_acceptance_criteria(req_id: str, criteria_texts: List[str]) -> List[Dict[str, str]]:
    return [{"ac_id": f"{req_id}-AC{idx}", "text": txt} for idx, txt in enumerate(criteria_texts, start=1)]


def _fallback_discipline_acceptance_criteria(
    item: Any,
    discipline_gc: Dict[str, Any],
    siblings: Sequence[Any],
) -> List[Dict[str, str]]:
    """Synthesize grounded, reviewable ACs when an L1 NAR/ART/AUD stub omits acceptance_criteria.

    Never relaxes L2 QA's non-empty AC requirement: instead pulls real constraints
    from same-tree_path/same-GDD sibling deliverables and discipline global_constraints
    so L2 QA audits real requirements rather than deadlocking on ``insufficient_criteria``.
    """
    req_id = str(getattr(item, "req_id", "") or "TASK")
    tree_path = str(getattr(item, "tree_path", "") or "").strip()
    gdd_ref = str(getattr(item, "linked_gdd_ref", "") or "").strip()
    texts: List[str] = []

    def _add(raw: Any) -> None:
        t = str(raw or "").strip()
        if t and t not in texts:
            texts.append(t)

    # 1) Prefer same tree_path siblings (e.g. NAR-COPY-SCN-001 alongside NAR-SCN-001)
    for sib in siblings:
        if getattr(sib, "req_id", None) == req_id:
            continue
        sib_tp = str(getattr(sib, "tree_path", "") or "").strip()
        if tree_path and sib_tp == tree_path:
            for ac in getattr(sib, "acceptance_criteria", None) or []:
                _add(ac)
                if len(texts) >= 4:
                    break
        if len(texts) >= 4:
            break

    # 2) Discipline global constraints (readability_ac / text_budget / tone / forbidden_text / style)
    if isinstance(discipline_gc, dict):
        for key in ("readability_ac", "text_budget", "tone", "style_guide", "art_style", "audio_style", "budget"):
            val = discipline_gc.get(key)
            if isinstance(val, str) and val.strip():
                _add(f"[HARD] 遵循学科全局约束（{key}）：{val.strip()[:240]}")
            if len(texts) >= 4:
                break
        forbidden = discipline_gc.get("forbidden_text") or discipline_gc.get("forbidden")
        if isinstance(forbidden, list) and forbidden and len(texts) < 4:
            joined = "、".join(str(x).strip() for x in forbidden[:6] if str(x).strip())
            if joined:
                _add(f"[HARD] 严禁违反学科禁忌项：{joined}。")

    # 3) Fallback grounded in linked_gdd_ref + asset schema conformance
    if not texts:
        scope = f"（关联 {gdd_ref}）" if gdd_ref else ""
        _add(f"[HARD] 交付物{scope}符合本工种资产模式与项目全局约束，无占位词、工程代号或越界字段。")

    return build_acceptance_criteria(req_id, texts[:4])


def _slim_state_event_contract(
    se_payload: Dict[str, Any],
    *,
    keep_meaning: bool,
    keep_input_source: bool,
) -> Dict[str, Any]:
    """裁剪 state_event_contract：只保留正向声明，剔除反向索引与冗余散文。"""
    se_payload["states"] = _slim_state_items(se_payload.get("states") or [], keep_meaning=keep_meaning)
    se_payload["events"] = _slim_event_items(se_payload.get("events") or [], keep_meaning=keep_meaning)
    slim_inputs: List[Dict[str, Any]] = []
    for action in se_payload.get("inputs") or []:
        if not isinstance(action, dict):
            continue
        item: Dict[str, Any] = {"id": action.get("id"), "req_id": action.get("req_id")}
        if keep_input_source and action.get("source_text"):
            item["source_text"] = action["source_text"]
        slim_inputs.append(item)
    se_payload["inputs"] = slim_inputs
    return se_payload


def _slim_tech_profile(profile: Dict[str, Any]) -> Dict[str, Any]:
    """只保留 Worker 实际要用的技术档案字段（引擎、目录、运行命令）。"""
    keys = (
        "schema_version",
        "engine_plugin_id",
        "engine_config",
        "engine_selection_source",
        "engine_selection_reason",
        "platform",
        "language",
        "render",
        "data_format",
        "directories",
        "runtime_harness",
    )
    return {key: profile[key] for key in keys if key in profile}


def _dedupe_requirement(requirement_obj: Dict[str, Any], task: TaskRecord, acceptance_list: List[Dict[str, str]]) -> None:
    """删掉 requirement 里与顶层字段逐字重复的副本（信息不丢，只去重）。

    * acceptance_criteria：仅当顶层 acceptance_criteria 的文本序列与 requirement 内的
      原文逐条相同（build_acceptance_criteria 就是从它生成的）时才删，保证零信息损失；
    * gdd_module：INTEG 的 requirement.gdd_module 与顶层 gdd_module 完全同源重复。
    """
    raw_acs = requirement_obj.get("acceptance_criteria")
    if isinstance(raw_acs, list) and raw_acs and acceptance_list:
        top_texts = [entry.get("text") for entry in acceptance_list]
        if [str(x) for x in raw_acs] == [str(t) for t in top_texts]:
            requirement_obj.pop("acceptance_criteria", None)
    if task.kind == TaskKind.INTEG:
        requirement_obj.pop("gdd_module", None)


MAX_COMPILE_WARNINGS_PER_TASK = 8
_AC_OWNER_PREFIX_RE = re.compile(r"^(.+)-AC\d+$")


def filter_compile_warnings_for_task(
    warnings: Any,
    *,
    task_id: Optional[str] = None,
    req_id: Optional[str] = None,
    max_warnings: int = MAX_COMPILE_WARNINGS_PER_TASK,
) -> List[Any]:
    """Filter ``acceptance_contract_compile_warnings`` to current-task + global warnings.

    Drops warnings explicitly attributed to other tasks/requirements (via ``task_id``,
    ``req_id``/``source_req_id``, or ``<owner>-AC<n>`` prefix in ``ac_id`` when explicit
    owner fields are absent). Keeps warnings matching the current ``task_id`` or
    ``req_id`` and global warnings with no task ownership, capped at ``max_warnings``
    (default 8) with task-specific warnings prioritized ahead of global warnings.
    """
    if not isinstance(warnings, (list, tuple)):
        return []
    limit = max(0, int(max_warnings))
    if limit == 0:
        return []
    target_ids = {
        ident
        for ident in (str(task_id or "").strip(), str(req_id or "").strip())
        if ident
    }
    task_specific: List[Any] = []
    global_level: List[Any] = []
    for entry in warnings:
        if isinstance(entry, dict):
            w_task = str(entry.get("task_id") or "").strip()
            w_req = str(entry.get("req_id") or entry.get("source_req_id") or "").strip()
            if w_task or w_req:
                if (w_task and w_task in target_ids) or (w_req and w_req in target_ids):
                    task_specific.append(copy.deepcopy(entry))
                continue
            w_ac = str(entry.get("ac_id") or "").strip()
            ac_match = _AC_OWNER_PREFIX_RE.match(w_ac) if w_ac else None
            if ac_match is not None:
                if ac_match.group(1) in target_ids:
                    task_specific.append(copy.deepcopy(entry))
                continue
            global_level.append(copy.deepcopy(entry))
        else:
            global_level.append(copy.deepcopy(entry))
    return (task_specific + global_level)[:limit]


def pack_task_context(
    session: SessionState,
    bundle: HandoffBundle,
    task: TaskRecord,
    *,
    scenario_payloads: Optional[List[Dict[str, Any]]] = None,
    published_plan: Optional[Dict[str, Any]] = None,
    seam_constraints_readonly: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    §7.6 最小闭环上下文打包：
    只携带本任务所需的需求原文、工种上栏、关联契约、命中 Canon/ADR、前置摘要与独占路径；
    绝对不包含 memory/ideas_backlog.md 与全量无关会话历史。

    L3 生产任务再做一层按工种的裁剪（见 MEANINGLESS_TASK_KINDS）：去掉反向索引、
    无关 SYS×SYS 仲裁对与重复散文，只保留 required_files / writable_paths /
    guidance_notes / 本任务 requirements 与 state/event 正向声明。
    """
    gdd_mod = next((m for m in bundle.gdd_index.modules if m.gdd_id == task.gdd_ref), None)
    contract = sys_contract_for_checks(session, bundle) if task.kind == TaskKind.SYS else session.state_events
    schemas = session.asset_schemas.schemas if session.asset_schemas else {}

    requirement_obj: Dict[str, Any] = {}
    discipline_gc: Dict[str, Any] = {}
    acceptance_list: List[Dict[str, str]] = []
    relevant_state_ids: set[str] = set()
    relevant_event_ids: set[str] = set()
    canon_refs: List[str] = []
    asset_schema: Dict[str, Any] = {}
    ref_images: List[str] = []
    understanding_echo: Optional[Dict[str, Any]] = None
    system_interaction_rules: List[Dict[str, Any]] = []

    _engine = str(getattr(session.tech_profile, "engine_plugin_id", "") or "")
    _godot = "godot" in _engine.lower()
    _entry = ("game/project.godot、game/scenes/main.tscn 与 game/src/main.gd"
              if _godot else "game/src/main.js 与 game/index.html")
    _required = (["game/project.godot", "game/scenes/main.tscn", "game/src/main.gd"]
                 if _godot else ["game/src/main.js", "game/index.html"])
    sys_owned_symbols: Optional[Dict[str, Any]] = None
    if task.kind == TaskKind.TECH:
        discipline_gc = bundle.system_requirements.global_constraints
        if bundle.system_requirements.understanding_echo is not None:
            understanding_echo = bundle.system_requirements.understanding_echo.model_dump(mode="json")
        # TECH 只搭骨架：SYS×SYS 同帧仲裁对与它无关（实测 28 对占 9.9k 字符），整段省略。
        system_interaction_rules = []
        requirement_obj = {
            "task_id": task.task_id,
            "scope_tier": bundle.manifest.scope_tier,
            "lead_pillars": bundle.manifest.lead_pillars,
            "runtime_environment_note": (
                "本机 Node.js v24 原生支持可擦除语法 TypeScript，可用于 Node 命令行构建/测试脚本"
                "（tools/、tests/ 等）直接 import 含 .ts 的模块，无需 ts-node/esbuild 或第三方包；"
                "但浏览器 game/index.html 的 <script> 标签必须引用构建产物 ./src/main.js，"
                "严禁在 <script> 中直接引用 .ts 文件。"
            ),
            "system_inputs": [
                {"req_id": d.req_id, "inputs": d.inputs}
                for d in bundle.system_requirements.stage_deliverables
            ],
            "system_deliverables": [
                {
                    "req_id": d.req_id,
                    "title": d.title,
                    "inputs": d.inputs,
                    "business_rules": d.business_rules,
                    "edge_cases": d.edge_cases,
                    "exposed_state_ids": [x.model_dump(mode="json") for x in d.exposed_state_ids],
                    "emitted_event_ids": [x.model_dump(mode="json") for x in d.emitted_event_ids],
                    "acceptance_criteria": d.acceptance_criteria,
                }
                for d in bundle.system_requirements.stage_deliverables
            ],
        }
        tech_hints = contract_hints_for(contract_id_whitelist(contract))
        if tech_hints:
            requirement_obj.update(tech_hints)
        # GDD 原文的 business_rules/edge_cases 等可能手写未声明的契约 ID；
        # 它们会诱导 TECH 照抄进共享契约，因此在进入模型前按白名单剥离。
        if contract:
            requirement_obj = _replace_unauthorized_symbols(
                requirement_obj, flatten_contract_ids(contract_id_whitelist(contract))
            )
        acceptance_list = [
            {"ac_id": "TECH-001-AC1", "text": "生成共享状态/事件契约、数据格式契约、工程骨架与回放测试桩。"}
        ]
        if contract:
            relevant_state_ids = {s.id for s in contract.states}
            relevant_event_ids = {e.id for e in contract.events}
    elif task.kind == TaskKind.SYS and task.task_id == RUNTIME_INTEG_TASK_ID and not task.req_id:
        # L2-1 把 TG-INTEG-RUNTIME 纳入 L2 派发/验收后，它和普通 SYS 不同：
        # 没有 GDD/req 归属，也没有系统需求的 acceptance_criteria。若不补
        # 验收条款，L2 QA 会按“空 AC 禁止默认 PASS”确定性打回整个联调组
        # （见 level2_qa.run_level2_qa 的 insufficient_criteria 分支）。
        # 这里依据 INTEG-RUNTIME 共享契约与 guidance 生成可审阅的验收条款；
        # 不改 L3 生产上下文，也不伪造 SYS 需求。
        discipline_gc = bundle.system_requirements.global_constraints
        if bundle.system_requirements.understanding_echo is not None:
            understanding_echo = bundle.system_requirements.understanding_echo.model_dump(mode="json")
        requirement_obj = {
            "task_id": task.task_id,
            "title": task.title,
            "scope": "formally_scheduled_runtime_integration",
            "deliverable_spec": (
                "正式运行时联调包：把全部已合入 SYS 系统声明与叙事/美术/音频 generated 索引"
                f"真正接入运行时入口；入口文件为 {_entry}。"
            ),
            "guidance": list(task.guidance_notes),
            "required_files": _required,
            # F18：运行时联调是入口文件的最终写入者，必须实现/保留
            # 稳定可观测入口契约（HTML testid / Godot se_state+se_drive）。
            "real_entry_contract": entry_contract_prompt(_engine),
        }
        acceptance_list = [
            {
                "ac_id": "INTEG-RUNTIME-AC1",
                "text": (
                    f"运行时入口 {_entry} 真正接入已合入的 SYS 系统声明"
                    "与 narrative/art/audio generated 索引，不再是 TECH 骨架占位，且不越出本任务写域。"
                ),
            },
            {
                "ac_id": "INTEG-RUNTIME-AC2",
                "text": (
                    "只消费 *_system.json、generated 索引与 module_binding，禁止改写这些受管文件；"
                    "反馈/资源选择按索引 binds/when 通用解析，禁止硬编码 line id 或 asset id。"
                ),
            },
            {
                "ac_id": "INTEG-RUNTIME-AC3",
                "text": (
                    "交付可执行的运行时集成测试与入口冒烟测试（game/tests/integration/），"
                    "覆盖入口加载、系统声明接入及基本输入/事件驱动，不允许占位测试。"
                ),
            },
        ]
        if contract:
            relevant_state_ids = {s.id for s in contract.states}
            relevant_event_ids = {e.id for e in contract.events}
    elif task.kind == TaskKind.SYS and task.req_id:
        item = next(d for d in bundle.system_requirements.stage_deliverables if d.req_id == task.req_id)
        requirement_obj = item.model_dump(mode="json")
        discipline_gc = bundle.system_requirements.global_constraints
        if bundle.system_requirements.understanding_echo is not None:
            understanding_echo = bundle.system_requirements.understanding_echo.model_dump(mode="json")
        system_interaction_rules = [
            r.model_dump(mode="json")
            for r in bundle.system_requirements.system_interaction_matrix
            if not r.pair or task.req_id in r.pair
        ]
        acceptance_list = build_acceptance_criteria(item.req_id, item.acceptance_criteria)
        sys_owned_symbols = task_owned_contract_symbols(item, contract)
        relevant_state_ids = set(sys_owned_symbols["states"])
        relevant_event_ids = set(sys_owned_symbols["context_events"])
    elif task.kind == TaskKind.NAR and task.req_id:
        item = next(d for d in bundle.narrative_requirements.stage_deliverables if d.req_id == task.req_id)
        requirement_obj = item.model_dump(mode="json")
        discipline_gc = bundle.narrative_requirements.global_constraints
        if bundle.narrative_requirements.understanding_echo is not None:
            understanding_echo = bundle.narrative_requirements.understanding_echo.model_dump(mode="json")
        acceptance_list = build_acceptance_criteria(item.req_id, item.acceptance_criteria)
        if not acceptance_list:
            acceptance_list = _fallback_discipline_acceptance_criteria(
                item, discipline_gc, bundle.narrative_requirements.stage_deliverables
            )
        relevant_state_ids = set(item.linked_state_ids)
        relevant_event_ids = set(item.trigger_event_ids)
        canon_refs = list(item.canon_refs)
        asset_schema = schemas.get("narrative_line", {})
    elif task.kind == TaskKind.ART and task.req_id:
        item = next(d for d in bundle.art_requirements.stage_deliverables if d.req_id == task.req_id)
        requirement_obj = item.model_dump(mode="json")
        discipline_gc = bundle.art_requirements.global_constraints
        if bundle.art_requirements.understanding_echo is not None:
            understanding_echo = bundle.art_requirements.understanding_echo.model_dump(mode="json")
        acceptance_list = build_acceptance_criteria(item.req_id, item.acceptance_criteria)
        if not acceptance_list:
            acceptance_list = _fallback_discipline_acceptance_criteria(
                item, discipline_gc, bundle.art_requirements.stage_deliverables
            )
        relevant_state_ids = set(item.linked_state_ids)
        relevant_event_ids = set(item.trigger_event_ids)
        asset_schema = schemas.get("art_asset", {})
        ref_images = list(bundle.reference_images)
    elif task.kind == TaskKind.AUD and task.req_id:
        item = next(d for d in bundle.audio_requirements.stage_deliverables if d.req_id == task.req_id)
        requirement_obj = item.model_dump(mode="json")
        discipline_gc = bundle.audio_requirements.global_constraints
        if bundle.audio_requirements.understanding_echo is not None:
            understanding_echo = bundle.audio_requirements.understanding_echo.model_dump(mode="json")
        acceptance_list = build_acceptance_criteria(item.req_id, item.acceptance_criteria)
        if not acceptance_list:
            acceptance_list = _fallback_discipline_acceptance_criteria(
                item, discipline_gc, bundle.audio_requirements.stage_deliverables
            )
        relevant_state_ids = set(item.linked_state_ids)
        relevant_event_ids = set(item.trigger_event_ids)
        # intent 是索引层的说明字段。仅扩展任务视图，保留原始契约及其哈希。
        asset_schema = dict(schemas.get("audio_asset", {}))
        if "intent" not in asset_schema.get("optional", []) + asset_schema.get("required", []):
            asset_schema["optional"] = [*asset_schema.get("optional", []), "intent"]
    elif task.kind == TaskKind.INTEG and task.gdd_ref:
        discipline_gc = bundle.system_requirements.global_constraints
        # INTEG 只关心「本模块依赖里含有的 SYS 之间」的仲裁规则：一对都不涉及的 SYS×SYS
        # 仲裁对（实测 2652 字符里的绝大部分）与本模块无关。
        dep_set = set(task.depends_on)
        system_interaction_rules = [
            r.model_dump(mode="json")
            for r in bundle.system_requirements.system_interaction_matrix
            if not r.pair or all(member in dep_set for member in r.pair)
        ]
        child_items = []
        for dep_id in task.depends_on:
            dep_task = session.tasks.get(dep_id)
            if dep_task:
                child_items.append(
                    {
                        "task_id": dep_id,
                        "kind": dep_task.kind.value,
                        "state": dep_task.state.value,
                        "artifacts": [a.model_dump(mode="json") for a in dep_task.artifacts],
                    }
                )
        requirement_obj = {
            "gdd_module": gdd_mod.model_dump(mode="json") if gdd_mod else {},
            "child_deliverables": child_items,
        }
        acceptance_list = [
            {
                "ac_id": f"{task.task_id}-AC1",
                "text": f"完成模块 {task.gdd_ref} 下全部系统与表现资源的集成绑定并复跑场景通过。",
            }
        ]
        if contract:
            for s in contract.states:
                if any(dep_id in s.referenced_by for dep_id in task.depends_on):
                    relevant_state_ids.add(s.id)
            for e in contract.events:
                if any(dep_id in e.referenced_by for dep_id in task.depends_on):
                    relevant_event_ids.add(e.id)
    elif task.kind == TaskKind.QA_FINAL:
        discipline_gc = bundle.system_requirements.global_constraints
        requirement_obj = {
            "non_functional_targets": discipline_gc.get("non_functional_targets", {}),
            "waived_tasks": session.cpm.waived_tasks,
            "modules": [m.model_dump(mode="json") for m in bundle.gdd_index.modules],
        }
        acceptance_list = [
            {"ac_id": "QA-FINAL-AC1", "text": "全量单元测试与验收场景全部通过，非功能指标及 Canon 无违背。"}
        ]
        if contract:
            relevant_state_ids = {s.id for s in contract.states}
            relevant_event_ids = {e.id for e in contract.events}

    # 筛选状态、事件与输入动作契约
    se_payload: Dict[str, Any] = {"states": [], "events": [], "inputs": []}
    if contract:
        se_payload["states"] = [
            s.model_dump(mode="json") for s in contract.states if s.id in relevant_state_ids
        ]
        se_payload["events"] = [
            e.model_dump(mode="json") for e in contract.events if e.id in relevant_event_ids
        ]
        if task.kind in (TaskKind.TECH, TaskKind.SYS, TaskKind.INTEG, TaskKind.QA_FINAL):
            if task.kind == TaskKind.SYS and sys_owned_symbols is not None:
                allowed_input_ids = list(sys_owned_symbols["inputs"])
                allowed_input_set = set(allowed_input_ids)
                chosen_by_id: Dict[str, Dict[str, Any]] = {}
                for i in contract.inputs:
                    if i.id not in allowed_input_set:
                        continue
                    if i.req_id == task.req_id or i.id not in chosen_by_id:
                        chosen_by_id[i.id] = i.model_dump(mode="json")
                se_payload["inputs"] = [
                    chosen_by_id[cid] for cid in allowed_input_ids if cid in chosen_by_id
                ]
            else:
                target_reqs = (
                    {task.req_id}
                    if task.kind == TaskKind.SYS
                    else set(task.depends_on)
                    if task.kind == TaskKind.INTEG
                    else {i.req_id for i in contract.inputs}
                )
                se_payload["inputs"] = [
                    i.model_dump(mode="json") for i in contract.inputs if i.req_id in target_reqs
                ]

    # 裁剪：去反向索引 referenced_by；脚手架/绑定工种再去散文 meaning 与 source_text。
    keep_meaning = task.kind not in MEANINGLESS_TASK_KINDS
    se_payload = _slim_state_event_contract(
        se_payload,
        keep_meaning=keep_meaning,
        keep_input_source=keep_meaning,
    )
    _dedupe_requirement(requirement_obj, task, acceptance_list)

    # Canon 仅取 canon_refs 命中的条目（QA_FINAL 除外，用于全量防吃书）
    if task.kind == TaskKind.QA_FINAL:
        canon_entries = [c.model_dump(mode="json") for c in bundle.canon_registry.entries]
    else:
        canon_entries = [
            c.model_dump(mode="json") for c in bundle.canon_registry.entries if c.canon_id in canon_refs
        ]

    # ADR 仅取 impacted_refs 命中本任务 req_id 或 linked_gdd_ref 的条目
    adr_targets = {x for x in (task.req_id, task.gdd_ref) if x}
    if task.kind == TaskKind.QA_FINAL:
        adr_entries = [a.model_dump(mode="json") for a in bundle.adr_records]
    else:
        adr_entries = [
            a.model_dump(mode="json")
            for a in bundle.adr_records
            if any(ref in adr_targets for ref in a.impacted_refs)
        ]

    # C-1 同 reuse_group 已完成产物的参考引用
    reuse_refs: List[Dict[str, Any]] = []
    if task.reuse_group:
        for other in sorted(session.tasks.values(), key=lambda x: x.task_id):
            if (
                other.task_id != task.task_id
                and other.reuse_group == task.reuse_group
                and other.state == TaskStatus.SUCCEEDED
            ):
                reuse_refs.append(
                    {
                        "task_id": other.task_id,
                        "reuse_group": other.reuse_group,
                        "artifacts": [a.model_dump(mode="json") for a in other.artifacts],
                    }
                )

    upstream_artifacts: List[Dict[str, Any]] = []
    tech_task = session.tasks.get("TECH-001")
    if task.kind != TaskKind.TECH and tech_task and tech_task.artifacts:
        upstream_artifacts.append(
            {
                "task_id": "TECH-001",
                "files": [a.path for a in tech_task.artifacts[:10]],
            }
        )

    failed_hist = [h for h in task.history if h.result in ("FAILED", "REJECTED")]
    previous_failures = [
        {"attempt": h.attempt, "result": h.result, "report": h.report_path, "summary": (h.summary or "")[:800]}
        for h in failed_hist[-2:]
    ]

    engine_plugin_id = None
    if session.tech_profile is not None:
        engine_plugin_id = getattr(session.tech_profile, "engine_plugin_id", None)
    whitelist = contract_id_whitelist(contract)
    out_contract = build_output_contract(task, engine_plugin_id, allowed_contract_ids=whitelist)
    if task.kind == TaskKind.TECH and out_contract.get("engine_plugin_id") == "godot4-2d":
        acceptance_list = godot_tech_criteria()
    if task.kind in (TaskKind.TECH, TaskKind.SYS):
        if contract:
            out_contract["allowed_contract_ids"] = whitelist
    if task.kind == TaskKind.SYS:
        req_sc_inputs: List[str] = []
        for sc in scenario_payloads or []:
            if not isinstance(sc, dict):
                continue
            for st in sc.get("steps") or []:
                if not isinstance(st, dict):
                    continue
                for act in st.get("actions") or []:
                    if isinstance(act, dict) and act.get("input"):
                        inp = str(act["input"]).strip()
                        if inp and inp not in req_sc_inputs:
                            req_sc_inputs.append(inp)
        if req_sc_inputs:
            out_contract["required_scenario_inputs"] = req_sc_inputs

    payload = {
        "task_id": task.task_id,
        "kind": task.kind.value,
        "spec_version": session.spec_version,
        "attempt": task.next_attempt_seq,
        "attempt_epoch": task.attempt_epoch,
        "role": task.role,
        "requirement": requirement_obj,
        "discipline_global_constraints": discipline_gc,
        "gdd_module": gdd_mod.model_dump(mode="json") if gdd_mod else None,
        "state_event_contract": se_payload,
        "asset_schema": asset_schema,
        "canon_entries": canon_entries,
        "adr_entries": adr_entries,
        "reference_images": ref_images,
        "reuse_references": reuse_refs,
        "upstream_artifacts": upstream_artifacts,
        "scenarios_readonly": scenario_payloads or [],
        "tech_profile_excerpt": _slim_tech_profile(session.tech_profile.model_dump(mode="json")),
        "writable_paths": list(task.writable_paths),
        "output_contract": out_contract,
        "acceptance_criteria": acceptance_list,
        "previous_failures": previous_failures,
        "guidance_notes": list(task.guidance_notes),
        "runtime_limits": {
            "per_attempt_call_cap": session.budget.per_attempt_call_cap,
            "budget_remaining_calls": max(0, session.budget.calls_cap - session.budget.calls_used),
        },
        "injected_faults": list(session.demo_faults.get(task.task_id, [])),
    }
    if understanding_echo is not None:
        payload["understanding_echo"] = understanding_echo
    if system_interaction_rules:
        payload["system_interaction_matrix"] = system_interaction_rules
    if seam_constraints_readonly:
        payload["seam_constraints_readonly"] = list(seam_constraints_readonly)
    if published_plan is not None:
        from .acceptance_contract import contract_context

        compiled = contract_context(published_plan, task.task_id)
        if "acceptance_contract_compile_warnings" in compiled:
            compiled["acceptance_contract_compile_warnings"] = filter_compile_warnings_for_task(
                compiled.get("acceptance_contract_compile_warnings"),
                task_id=task.task_id,
                req_id=task.req_id,
            )
        if compiled.get("acceptance_items"):
            payload["requirement"].pop("acceptance_criteria", None)
        payload.update(compiled)
    if not payload.get("acceptance_items"):
        # L2 合成的基础设施任务（如 TECH-001 / INTEG-RUNTIME，req_id 为空）不在 L1
        # 四张需求表内，本就无 L1 编译条款；仅对真正的 L1 需求任务打印 WARNING，避免刷屏。
        if getattr(task, "req_id", None):
            logger.warning(
                "NO_COMPILED_CONTRACT_RAW_L1_FALLBACK project=%s task=%s spec=%s",
                getattr(session, "project_id", ""), getattr(task, "task_id", ""),
                getattr(session, "spec_version", ""),
            )
        else:
            logger.debug(
                "NO_COMPILED_CONTRACT_SYNTHETIC_TASK project=%s task=%s spec=%s",
                getattr(session, "project_id", ""), getattr(task, "task_id", ""),
                getattr(session, "spec_version", ""),
            )
    return payload

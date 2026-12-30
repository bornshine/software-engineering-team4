from __future__ import annotations

import hashlib
import logging
import re

logger = logging.getLogger(__name__)
from typing import Dict, List, Optional, Set, Tuple

from .hashing import stable_json_sha256
from .schemas import (
    AssetSchemasContract,
    EventContractItem,
    HandoffBundle,
    InputActionDef,
    OrchestratorError,
    StateContractItem,
    StateEventsContract,
    TaskKind,
    TechProfile,
)

STATE_OR_EVENT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:ST|EVT)_[A-Z0-9][A-Za-z0-9_]*(?![A-Za-z0-9_])"
)

#: 遗留题材词典白名单（仅用于旧需求自然语言动作的中文关键词映射）。
#: 通用项目不依赖该词典：ASCII 词元或摘要哈希兜底可派生稳定契约 ID。
LEGACY_INPUT_LEXICON_PROFILE = "legacy-natural-language-input-lexicon/v1"
KNOWN_INPUT_TOKENS = {
    "隐瞒": "CONCEAL",
    "伪装": "DISGUISE",
    "落胎泉": "SPRING_SAMPLE",
    "试样": "SAMPLE",
    "证物": "SUBMIT_EVIDENCE",
    "呈递": "SUBMIT",
    "昼夜": "ADVANCE_PHASE",
    "切换": "SWITCH_PHASE",
    "跳过": "SKIP",
    "重开": "RESTART",
    "倒计时": "TICK",
    "时间推进": "TICK",
    "自然推进": "TICK",
    "开局": "START",
    "开始": "START",
    "暂停": "PAUSE",
    "锤击": "HAMMER",
    "落锤": "HAMMER",
    "升级": "UPGRADE",
}


def propose_tech_profile(
    bundle: HandoffBundle,
    *,
    engine_plugin_id: Optional[str] = None,
    engine_config: Optional[Dict[str, object]] = None,
    selection_source: Optional[str] = None,
) -> TechProfile:
    """§5.1 B-1：通过游戏引擎插件注册表生成技术档案提案（待 G1 确认）。

    显式指定的插件不存在时直接报错，不再静默回退到内置 web-canvas-ts 空壳；
    选型来源写入 TechProfile，保证设置与交付可追溯。
    """
    from engine_plugins.contracts import PluginValidationError
    from engine_plugins.registry import get_engine_plugin_registry
    from .schemas import OrchestratorError

    registry = get_engine_plugin_registry()
    requested = (engine_plugin_id or "").strip().lower() or None
    try:
        plugin = registry.resolve(requested)
    except PluginValidationError as exc:
        raise OrchestratorError(
            "ERR_ENGINE_PLUGIN_UNAVAILABLE",
            f"无法解析游戏引擎插件 '{requested}': {exc.message}",
            {"requested": requested, "available": exc.details.get("available", [])},
        ) from exc
    profile = plugin.build_tech_profile(bundle, engine_config=engine_config)  # type: ignore[arg-type]
    resolved_id = (profile.engine_plugin_id or requested or "").strip().lower()
    snapshot = registry.get_snapshot(probe_env=False)
    selection_mode = snapshot.get("selection_mode", "auto")
    if requested:
        source = selection_source or "explicit_request"
        reason = f"调用方显式请求引擎插件 {requested}"
    elif selection_mode == "explicit":
        source = selection_source or "registry_explicit_default"
        reason = f"使用注册中心当前显式选用/启用的引擎插件 {resolved_id}"
    else:
        source = selection_source or "auto_builtin_fallback"
        reason = f"未显式选择引擎插件，自动使用注册中心默认插件 {resolved_id}"
    profile.engine_plugin_id = resolved_id
    profile.engine_selection_source = source
    profile.engine_selection_reason = reason
    return profile


def is_requirement_input_id(value: object) -> bool:
    """与 SYS 产物规范化共用判定，保留动作名的原始拼写。"""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", value) is not None


def extract_explicit_input_id(source_text: object) -> Optional[str]:
    """从如 'IN_PAUSE：暂停或继续单局' 的描述中提取显式 IN_* 动作标识（折叠误写的 IN_IN_ 前缀）。"""
    if not isinstance(source_text, str):
        return None
    m = re.match(r"^\s*(IN_[A-Z0-9][A-Za-z0-9_]*)(?=\s*(?:[：:—–\-（(]|\s|$))", source_text)
    if not m:
        return None
    token = re.sub(r"^(?:IN_)+", "IN_", m.group(1))
    return token if re.fullmatch(r"IN_[A-Z0-9][A-Za-z0-9_]*", token) else None


def _derive_input_id(req_id: str, source_text: str, used_ids: Set[str], idx: int) -> str:
    """为系统输入自然语言描述生成稳定、唯一的 IN_* 动作标识符。"""
    matched_parts: List[str] = []
    for zh_kw, en_tok in KNOWN_INPUT_TOKENS.items():
        if zh_kw in source_text and en_tok not in matched_parts:
            matched_parts.append(en_tok)
    if matched_parts:
        candidate = f"IN_{'_'.join(matched_parts[:2])}"
    else:
        ascii_words = re.findall(r"[A-Za-z0-9]+", source_text.upper())
        while ascii_words and ascii_words[0] == "IN":
            ascii_words.pop(0)
        if ascii_words:
            candidate = f"IN_{'_'.join(ascii_words[:3])}"
        else:
            digest = hashlib.sha256(f"{req_id}:{source_text}".encode("utf-8")).hexdigest()[:6].upper()
            clean_req = re.sub(r"[^A-Z0-9]", "_", req_id.upper())
            candidate = f"IN_{clean_req}_{idx}_{digest}"

    base = candidate
    suffix = 2
    while candidate in used_ids:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


def build_state_events_contract(
    bundle: HandoffBundle,
    previous_contract: Optional[StateEventsContract] = None,
) -> Tuple[StateEventsContract, List[str]]:
    """
    §5.3 与 §9.2 步骤 2：
    - states / events 完全由代码从系统需求表提取；
    - referenced_by 通过正则扫描 business_rules / edge_cases 生成；
    - 显式动作 ID 原样登记，描述性 inputs 按 source_text 逐字匹配沿用旧 IN_* 标识，新增或改写项登记需要补登列表。
    """
    state_map: Dict[str, StateContractItem] = {}
    event_map: Dict[str, EventContractItem] = {}

    for sys_item in bundle.system_requirements.stage_deliverables:
        for st in sys_item.exposed_state_ids:
            if st.id in state_map:
                raise OrchestratorError(
                    "ERR_CROSS_REF_BROKEN",
                    f"状态 {st.id} 在系统表中重复声明。",
                    {"state_id": st.id},
                )
            state_map[st.id] = StateContractItem(
                id=st.id,
                value_type=st.value_type,
                owner_req=sys_item.req_id,
                referenced_by=[sys_item.req_id],
                meaning=st.meaning,
            )
        for ev in sys_item.emitted_event_ids:
            if ev.id in event_map:
                raise OrchestratorError(
                    "ERR_CROSS_REF_BROKEN",
                    f"事件 {ev.id} 在系统表中重复声明。",
                    {"event_id": ev.id},
                )
            event_map[ev.id] = EventContractItem(
                id=ev.id,
                owner_req=sys_item.req_id,
                referenced_by=[sys_item.req_id],
                meaning=ev.meaning,
            )

    # 扫描系统业务规则与边界条件补充 referenced_by
    for sys_item in bundle.system_requirements.stage_deliverables:
        corpus = "\n".join([*sys_item.business_rules, *sys_item.edge_cases, *sys_item.acceptance_criteria])
        for ident in STATE_OR_EVENT_RE.findall(corpus):
            if ident in state_map and sys_item.req_id not in state_map[ident].referenced_by:
                state_map[ident].referenced_by.append(sys_item.req_id)
            if ident in event_map and sys_item.req_id not in event_map[ident].referenced_by:
                event_map[ident].referenced_by.append(sys_item.req_id)

    # 也登记叙事/美术/音频消费引用，便于跨表溯源
    for disc_reqs in (
        bundle.narrative_requirements.stage_deliverables,
        bundle.art_requirements.stage_deliverables,
        bundle.audio_requirements.stage_deliverables,
    ):
        for item in disc_reqs:
            for st_id in item.linked_state_ids:
                if st_id in state_map and item.req_id not in state_map[st_id].referenced_by:
                    state_map[st_id].referenced_by.append(item.req_id)
            for ev_id in item.trigger_event_ids:
                if ev_id in event_map and item.req_id not in event_map[ev_id].referenced_by:
                    event_map[ev_id].referenced_by.append(item.req_id)

    prev_by_key: Dict[Tuple[str, str], str] = {}
    if previous_contract is not None:
        for inp in previous_contract.inputs:
            prev_by_key[(inp.req_id, inp.source_text)] = inp.id

    # 先预留所有显式 ID（含 'IN_PAUSE：...' 头部标识），避免旧映射或自然语言派生名抢占后续需求的动作。
    used_input_ids: Set[str] = set()
    for req in bundle.system_requirements.stage_deliverables:
        for text in req.inputs:
            if is_requirement_input_id(text):
                used_input_ids.add(text)
            else:
                explicit_id = extract_explicit_input_id(text)
                if explicit_id:
                    used_input_ids.add(explicit_id)
    inputs: List[InputActionDef] = []
    new_or_changed_inputs: List[str] = []

    for sys_item in bundle.system_requirements.stage_deliverables:
        for idx, text in enumerate(sys_item.inputs, start=1):
            key = (sys_item.req_id, text)
            if is_requirement_input_id(text):
                # 同一动作可被多个系统使用，保留每个 req_id 的绑定。
                inputs.append(InputActionDef(id=text, req_id=sys_item.req_id, source_text=text))
                if previous_contract is not None and prev_by_key.get(key) != text:
                    new_or_changed_inputs.append(text)
                continue
            explicit_id = extract_explicit_input_id(text)
            if explicit_id:
                inputs.append(InputActionDef(id=explicit_id, req_id=sys_item.req_id, source_text=text))
                if previous_contract is not None and prev_by_key.get(key) != explicit_id:
                    new_or_changed_inputs.append(explicit_id)
                continue
            if key in prev_by_key and prev_by_key[key] not in used_input_ids:
                in_id = prev_by_key[key]
                used_input_ids.add(in_id)
            else:
                in_id = _derive_input_id(sys_item.req_id, text, used_input_ids, idx)
                if previous_contract is not None:
                    new_or_changed_inputs.append(in_id)
            if not re.fullmatch(r"IN_[A-Z0-9][A-Za-z0-9_]*", in_id):
                raise OrchestratorError(
                    "ERR_SCHEMA_INVALID",
                    f"非法输入标识 {in_id}，必须满足 ^IN_[A-Z0-9][A-Za-z0-9_]*$。",
                    {"input_id": in_id},
                )
            inputs.append(InputActionDef(id=in_id, req_id=sys_item.req_id, source_text=text))

    sys_manifest_entry = next(
        (e for e in bundle.manifest.files if e.path.replace("\\", "/") == "requirements/system_requirements.yaml"),
        None,
    )
    source_sha = sys_manifest_entry.sha256 if sys_manifest_entry else stable_json_sha256(bundle.system_requirements.model_dump())

    contract = StateEventsContract(
        source="requirements/system_requirements.yaml",
        source_sha256=source_sha,
        states=list(state_map.values()),
        events=list(event_map.values()),
        inputs=inputs,
    )
    digest_payload = {
        "states": [s.model_dump() for s in contract.states],
        "events": [e.model_dump() for e in contract.events],
        "inputs": [i.model_dump() for i in contract.inputs],
    }
    contract.contract_sha256 = stable_json_sha256(digest_payload)
    return contract, new_or_changed_inputs


def build_asset_schemas_contract() -> AssetSchemasContract:
    """§5.4：由编排器代码固定生成叙事/美术/音频三类核心数据格式契约，防止联调结构冲突。"""
    schemas = {
        "narrative_line": {
            "required": ["line_id", "req_id", "speaker", "text", "when"],
            "when_one_of": {
                "state_condition": {"state_id": "ST_*", "values": ["int"]},
                "event_trigger": {"event_id": "EVT_*"},
            },
            "optional": ["order", "variant", "note"],
        },
        "art_asset": {
            "required": ["asset_id", "req_id", "file", "kind", "size_px"],
            "kind_enum": ["sprite", "vector", "overlay", "portrait", "ui_frame"],
            "optional": ["reuse_group", "base_frame_id", "binds", "variant"],
            "binds": {"state_id": "ST_*", "value": "int"},
        },
        "audio_asset": {
            "required": ["asset_id", "req_id", "file", "kind", "duration_sec"],
            "kind_enum": ["sfx", "bgm_layer", "ambience"],
            "optional": ["loop", "binds", "gain_db"],
            "binds_one_of": {
                "event_trigger": {"event_id": "EVT_*"},
                "state_range": {"state_id": "ST_*", "min": "int", "max": "int"},
            },
        },
    }
    return AssetSchemasContract(schemas=schemas, contract_sha256=stable_json_sha256(schemas))


def get_task_writable_paths(
    kind: TaskKind,
    req_id: Optional[str] = None,
    gdd_ref: Optional[str] = None,
    *,
    engine_plugin_id: Optional[str] = None,
) -> List[str]:
    """§5.6 独占目录表（优先允许引擎插件自定义写域，未覆盖则沿用标准 game/ 目录规范）。"""
    import re as _re

    def _safe_id(value: Optional[str], label: str) -> Optional[str]:
        if value is None:
            return None
        clean = str(value)
        if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", clean) or ".." in clean:
            raise OrchestratorError("ERR_PATH_TRAVERSAL", f"非法 {label}: {value!r}")
        return clean

    req_id = _safe_id(req_id, "req_id")
    gdd_ref = _safe_id(gdd_ref, "gdd_ref")
    if engine_plugin_id:
        try:
            from engine_plugins.registry import get_engine_plugin_registry

            custom_paths = get_engine_plugin_registry().resolve(engine_plugin_id).get_task_writable_paths(
                kind, req_id=req_id, gdd_ref=gdd_ref
            )
            if custom_paths is not None:
                return list(custom_paths)
        except Exception as exc:
            logger.warning("Engine plugin writable paths lookup failed [plugin=%s]: %s", engine_plugin_id, exc)
    if kind == TaskKind.TECH:
        return ["game/"]
    if kind == TaskKind.SYS and req_id:
        slug = req_id.lower()
        return [f"game/src/systems/{slug}/", f"game/tests/systems/{slug}/"]
    if kind == TaskKind.NAR and req_id:
        return [f"game/data/narrative/{req_id.lower()}/"]
    if kind == TaskKind.ART and req_id:
        return [f"game/assets/art/{req_id.lower()}/"]
    if kind == TaskKind.AUD and req_id:
        return [f"game/assets/audio/{req_id.lower()}/"]
    if kind == TaskKind.INTEG and gdd_ref:
        slug = gdd_ref.lower()
        return [f"game/src/modules/{slug}/", f"game/tests/integration/{slug}/"]
    return []


def get_scenario_dir(req_id: str) -> str:
    import re as _re

    clean = str(req_id or "")
    if not _re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", clean) or ".." in clean:
        raise OrchestratorError("ERR_PATH_TRAVERSAL", f"非法 req_id: {req_id!r}")
    return f"game/tests/scenarios/{clean.lower()}/"

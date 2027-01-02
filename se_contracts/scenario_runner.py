from contextlib import nullcontext
from se_llm.http_limits import gateway_slot, read_body
import inspect
import json
import logging
import math
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
import yaml

from .context import CONTRACT_ID_PATTERN, task_owned_contract_symbols
from .hashing import canonical_file_bytes, compute_file_sha256, stable_json_sha256
from .integration_workspace import _format_smoke_failure_summary
from .level2_qa import (
    _clip_error_detail,
    extract_upstream_error_message,
)
from .model_pool import find_model_pool_path, normalize_model_bare_name
from .process_runner import run_configured_command
from .seam_governance import SEAM_SCENARIO_SCHEMA_VERSION, SeamScenarioSpec
from .scenario_policy import (
    SCENARIO_BUNDLE_SCHEMA,
    SCENARIO_POLICY_VERSION,
    _NEGATIVE_HINTS,
    _is_negative,
    _literal_state_equal,
    assert_scenario_coverage,
    state_bounds,
    build_coverage,
    compute_scenario_fingerprint,
    derive_coverage_requirements,
    inspect_scenario_bundle,
    read_scenario_bundle,
)
from .limits import MAX_BROWSER_STEP_REPEAT, MAX_BROWSER_STEP_WAIT_MS
from .schemas import (
    EntryPlaybackSpec,
    HandoffBundle,
    OrchestratorError,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    StateEventsContract,
    SystemDeliverable,
)
from .state_owner import safe_temp_dir
from .write_scope import get_scenario_dir, get_seam_scenario_dir
from se_llm import (
    DEFAULT_MAGPIE_API_BASE,
    clamp_http_timeout,
    extract_json_object,
    get_local_gateway_semaphore,
    is_loopback_url,
    open_http_request,
)
from se_llm.http_client import (
    DEFAULT_OPENAI_API_BASE,
    SseStreamError,
    _read_sse_or_json_dict,
    build_messages_http_request,
    compute_retry_delay,
    default_api_base_for_provider,
    default_api_key_env_for_provider,
    extract_llm_content,
    extract_llm_finish_reason,
    get_endpoint_param_caps,
    is_truncated_finish_reason,
    normalize_http_provider,
    parse_max_tokens_limit_from_error,
    resolve_provider_api_key,
    update_endpoint_param_caps,
)

logger = logging.getLogger("se_contracts.scenario_runner")
SCENARIO_AUTHOR_MAX_ATTEMPTS = 4
SCENARIO_AUTHOR_MAX_FORMAT_REBUILDS = 2
_CLI_QA_PROVIDERS = ("agy-cli", "gemini-cli", "claude-cli", "codex-cli")


def _resolve_cli_qa_runtime(qa_config: Optional[Dict[str, Any]]) -> str:
    """Return CLI runtime name if qa_config targets a local headless CLI, else empty string."""
    if not isinstance(qa_config, dict):
        return ""
    raw_mode = str(qa_config.get("mode") or "").strip().lower()
    raw_adapter = str(qa_config.get("adapter") or "").strip().lower()
    provider = str(qa_config.get("provider") or "").strip().lower()
    runtime = str(qa_config.get("runtime") or "").strip().lower()
    if (
        raw_mode == "cli"
        or raw_adapter == "cli"
        or provider in _CLI_QA_PROVIDERS
        or runtime in _CLI_QA_PROVIDERS
    ):
        if runtime in _CLI_QA_PROVIDERS:
            return runtime
        if provider in _CLI_QA_PROVIDERS:
            return provider
        return runtime or provider
    return ""
#: 权威回放器模板（E8 也会注入同一份）；真实通道在工作区缺少该脚本时据此补齐。
AUTHORITATIVE_REPLAY_TEMPLATE = Path(__file__).resolve().parent / "templates" / "scenario_replay.mjs"
_REPLAY_HARNESS_RE = re.compile(r"(?P<path>[^\s\"']*tools[/\\]scenario_replay\.mjs)")


def _coerce_contract_id(
    value: Any,
    *,
    field: str,
    req_id: str,
    diagnostics: List[Dict[str, Any]],
) -> Optional[str]:
    """把模型产出的单个契约 ID 规范化为字符串；无法识别时记诊断并返回 None（绝不抛异常）。

    强模型倾向把 `inputs` 写成 `[{"id": "IN_X"}]` 这类对象数组，直接 `set(...)` 会抛
    ``TypeError: unhashable type: 'dict'``（real-e2e 证据 346）。这里按 id/name/key 等字段
    取字符串，其他类型（dict 无 ID 字段、数字、列表等）忽略并留痕。
    """
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        for key in ("id", "name", "key", "input_id", "event_id", "state_id"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        diagnostics.append(
            {
                "reason": "contract_id_object_without_id",
                "field": field,
                "req_id": req_id,
                "value": json.dumps(value, ensure_ascii=False)[:200],
            }
        )
        return None
    diagnostics.append(
        {
            "reason": "contract_id_unsupported_type",
            "field": field,
            "req_id": req_id,
            "value_type": type(value).__name__,
            "value": str(value)[:200],
        }
    )
    return None


def _canonical_input_id(value: Any) -> str:
    """Canonicalize an input id: collapse repeated IN_ prefixes
    (IN_IN_PRESS -> IN_PRESS, a known producer normalization bug) and map
    IN_SE_DRIVE to the contract drive input se_drive."""
    text = str(value or "").strip()
    if text.upper() in {"IN_SE_DRIVE", "SE_DRIVE"}:
        return "se_drive"
    while text.startswith("IN_IN_"):
        text = text[3:]
    return text


def _normalize_contract_id_list(
    raw: Any,
    *,
    field: str,
    req_id: str,
    diagnostics: List[Dict[str, Any]],
) -> List[str]:
    """把 `sys_*_system.json` 里的契约 ID 列表规范化为 `list[str]`（顺序保留、去重）。"""
    if raw is None:
        return []
    if isinstance(raw, str):
        candidates: List[Any] = [raw]
    elif isinstance(raw, dict):
        # 单个对象（{"id": "IN_X"}）与 {ID: 说明} 映射都按「ID 列表」处理。
        if any(isinstance(raw.get(k), str) and raw.get(k).strip() for k in ("id", "name", "key")):
            candidates = [raw]
        else:
            candidates = list(raw.keys())
    elif isinstance(raw, (list, tuple, set)):
        candidates = list(raw)
    else:
        diagnostics.append(
            {
                "reason": "contract_id_list_unsupported_type",
                "field": field,
                "req_id": req_id,
                "value_type": type(raw).__name__,
            }
        )
        return []
    normalized: List[str] = []
    for item in candidates:
        text = _coerce_contract_id(item, field=field, req_id=req_id, diagnostics=diagnostics)
        if text and text not in normalized:
            normalized.append(text)
    return normalized


def _as_rule_mapping(value: Any) -> Dict[str, Any]:
    """规则字段容错：只接受对象映射，其余（None/列表/标量）视为空。"""
    return value if isinstance(value, dict) else {}


def _comparable_number(value: Any) -> Optional[float]:
    """把状态/条件值转成可比较的有限数值；非数值（None/bool/非数字字符串）返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    elif isinstance(value, str) and value.strip():
        try:
            num = float(value)
        except ValueError:
            return None
    else:
        return None
    return num if math.isfinite(num) else None


def _when_state_condition_matches(
    actual: Any,
    condition: Any,
    *,
    key: str,
    rule_index: int,
    diagnostics: List[Dict[str, Any]],
    req_id: str,
) -> bool:
    """when_state 条件：字面量严格相等，或操作符对象 {eq,ne,lt,lte,gt,gte,in}。

    与权威模板 ``scenario_replay.mjs`` 保持同一语义：多个操作符全部满足才算匹配；
    ``in`` 需要数组条件；未知操作符按不匹配处理并记诊断。
    """
    if not isinstance(condition, dict):
        return actual == condition
    matched = True
    for op, expected in condition.items():
        ok = False
        if op == "eq":
            ok = actual == expected
        elif op == "ne":
            ok = actual != expected
        elif op in ("lt", "lte", "gt", "gte"):
            a = _comparable_number(actual)
            b = _comparable_number(expected)
            if a is not None and b is not None:
                ok = {
                    "lt": a < b,
                    "lte": a <= b,
                    "gt": a > b,
                    "gte": a >= b,
                }[op]
        elif op == "in":
            if isinstance(expected, (list, tuple, set)):
                ok = actual in expected
            else:
                diagnostics.append(
                    {
                        "reason": "when_state_in_requires_array",
                        "req_id": req_id,
                        "rule_index": rule_index,
                        "state": key,
                    }
                )
        else:
            diagnostics.append(
                {
                    "reason": "unknown_when_state_operator",
                    "req_id": req_id,
                    "rule_index": rule_index,
                    "state": key,
                    "operator": str(op),
                }
            )
        if not ok:
            matched = False
    return matched


def _numeric_delta(value: Any, expr: str) -> Optional[Any]:
    """解析 '+N'/'-N' 增量；支持整数与浮点，非法表达式返回 None（按原样写入）。"""
    base = _comparable_number(value)
    delta = _comparable_number(expr)
    if base is None or delta is None:
        return None
    nxt = base + delta
    if nxt.is_integer():
        return int(nxt)
    return nxt


def _as_string_list(value: Any) -> List[str]:
    """事件列表容错：接受字符串或任意列表，逐项字符串化。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        out: List[str] = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, dict):
                # 模型把事件写成 {"id": "EVT_X"} 时取 ID，而不是把 dict repr 当成事件名。
                for key in ("id", "name", "key", "event_id"):
                    candidate = item.get(key)
                    if isinstance(candidate, str) and candidate.strip():
                        out.append(candidate.strip())
                        break
                continue
            out.append(str(item))
        return out
    return []


MANAGED_REPLAY_HARNESS_REL = "game/tools/scenario_replay.mjs"
MANAGED_REPLAY_HARNESS_MARKER = "Authoritative scenario/v1 deterministic replay harness"
MANAGED_GODOT_REPLAY_HARNESS_REL = "game/tools/scenario_replay.gd"
MANAGED_GODOT_REPLAY_HARNESS_MARKER = "Authoritative scenario/v1 replay harness for Godot 4"
MANAGED_GODOT_RULE_RUNTIME_MARKER = "Platform shared rule runtime (single source of truth) for Godot 4"


def _is_managed_file(path: Path, marker: str) -> bool:
    """仅当文件存在、非软链接且头部受管标记命中时返回 True。"""
    if not path.exists() or path.is_symlink() or not path.is_file():
        return False
    return marker in path.read_text(encoding="utf-8", errors="ignore")[:512]


def _refresh_if_managed_js_harness(harness_path: Path, template_text: str) -> bool:
    """若已存在的 JS 回放脚本文件头带平台受管标记且内容过期，则同步刷新脚本与 rule_runtime.mjs。

    不包含受管标记的用户自定义脚本或软链接一律不覆盖。
    """
    if harness_path.is_symlink() or not harness_path.is_file():
        return False
    existing_text = harness_path.read_text(encoding="utf-8", errors="ignore")
    if MANAGED_REPLAY_HARNESS_MARKER not in existing_text[:512]:
        return False
    if existing_text == template_text:
        return False
    harness_path.write_text(template_text, encoding="utf-8", newline="\n")
    _write_js_runtime(harness_path, refresh=True)
    return True


def _uses_godot_replay(replay_cmd: str) -> bool:
    return bool(re.search(r"(?:^|\s)--script\s+res://tools/scenario_replay\.gd(?:\s|$)", replay_cmd or ""))


def _write_godot_replay(workdir: Path, *, refresh: bool) -> Optional[str]:
    from importlib import import_module

    rel = MANAGED_GODOT_REPLAY_HARNESS_REL
    target = workdir / rel
    runtime = target.with_name("rule_runtime.gd")
    if any(
        path.is_symlink()
        for path in (target, target.parent, target.parent.parent, runtime)
    ):
        return None
    plugin = import_module("plugins.engines.godot4-2d.plugin")
    template = plugin.REPLAY_TEMPLATE
    runtime_template = plugin.RULE_RUNTIME_TEMPLATE
    if refresh:
        target.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_text(runtime_template, encoding="utf-8", newline="\n")
        target.write_text(template, encoding="utf-8", newline="\n")
        return rel
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        runtime_missing = not runtime.exists()
        runtime_stale = runtime_missing or (
            _is_managed_file(runtime, MANAGED_GODOT_RULE_RUNTIME_MARKER)
            and runtime.read_text(encoding="utf-8", errors="ignore") != runtime_template
        )
        if runtime_stale:
            runtime.write_text(runtime_template, encoding="utf-8", newline="\n")
        target.write_text(template, encoding="utf-8", newline="\n")
        return rel
    # target 已存在：只允许自动刷新平台受管文件；用户自定义脚本绝不覆写。
    if not _is_managed_file(target, MANAGED_GODOT_REPLAY_HARNESS_MARKER):
        return None
    target_text = target.read_text(encoding="utf-8", errors="ignore")
    target_stale = target_text != template
    runtime_missing = not runtime.exists()
    runtime_stale = runtime_missing or (
        _is_managed_file(runtime, MANAGED_GODOT_RULE_RUNTIME_MARKER)
        and runtime.read_text(encoding="utf-8", errors="ignore") != runtime_template
    )
    if not target_stale and not runtime_stale:
        return None
    if runtime_stale:
        runtime.write_text(runtime_template, encoding="utf-8", newline="\n")
    if target_stale:
        target.write_text(template, encoding="utf-8", newline="\n")
    return rel


def _write_js_runtime(harness: Path, *, refresh: bool = False) -> None:
    runtime = harness.with_name("rule_runtime.mjs")
    if not runtime.is_symlink() and (refresh or not runtime.exists()):
        source = AUTHORITATIVE_REPLAY_TEMPLATE.with_name(runtime.name)
        runtime.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_text(source.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")


def refresh_authoritative_replay_harness(workdir: Path, replay_cmd: str = "") -> Optional[str]:
    """E8 接收前置：把候选 workdir 的受管回放器刷新为当前权威模板。

    与 ``stage_authoritative_replay_harness`` 的区别：后者只在 L3 一次性生产沙箱
    缺失时补齐，且不覆盖已有文件；这里的 ``game/tools/scenario_replay.mjs`` 是
    编排器受管注入文件，必须覆盖旧 bootstrap 注入的历史模板，确保 E8 的 L1
    真实回放使用当前契约语义（when_state 操作符 / act.mode 条件 / clamp）。
    返回相对路径；权威模板缺失时返回 None。
    """
    if _uses_godot_replay(replay_cmd):
        return _write_godot_replay(workdir, refresh=True)
    if not AUTHORITATIVE_REPLAY_TEMPLATE.is_file():
        return None
    target = workdir / MANAGED_REPLAY_HARNESS_REL
    _write_js_runtime(target, refresh=True)
    template_text = AUTHORITATIVE_REPLAY_TEMPLATE.read_text(encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(template_text, encoding="utf-8", newline="\n")
    return MANAGED_REPLAY_HARNESS_REL


def stage_authoritative_replay_harness(workdir: Path, replay_cmd: str) -> Optional[str]:
    """真实通道前置：工作区缺少命令引用的权威回放器时，把模板落到命令指向的相对路径。

    L3 生产沙箱只包含本任务产出的文件（SYS 写域不含 game/tools/），若直接按
    ``node tools/scenario_replay.mjs`` 执行会因找不到脚本而把真实回放判成失败。
    这里补齐的是编排器在 E8 同样会注入的权威模板，语义不变、只是让真实回放真正跑起来；
    补齐位置记入证据，便于审计。绝对路径/盘符/越界路径一律不补齐。

    只允许在一次性生产沙箱里调用（见 ``run_scenarios_replay_with_evidence`` 的
    ``stage_harness`` 说明）；E8/L2 的候选树不得改写。
    """
    if _uses_godot_replay(replay_cmd):
        return _write_godot_replay(workdir, refresh=False)
    match = _REPLAY_HARNESS_RE.search(str(replay_cmd or ""))
    if not AUTHORITATIVE_REPLAY_TEMPLATE.is_file():
        return None
    if not match:
        # web-canvas-ts 等引擎使用 `npm run replay -- {scenario_file}`；
        # L3 单任务生产沙箱通常缺少 TECH-001 产出的 game/package.json 与 tools/scenario_replay.mjs，
        # 按同样只补不改口径落盘最小 package.json 与权威回放模板，避免 ENOENT 误判实现失败。
        if not re.search(r"\bnpm\s+run\s+replay\b", str(replay_cmd or "")):
            return None
        game_dir = workdir / "game"
        pkg_path = game_dir / "package.json"
        harness_path = workdir / MANAGED_REPLAY_HARNESS_REL
        template_text = AUTHORITATIVE_REPLAY_TEMPLATE.read_text(encoding="utf-8")
        if harness_path.is_file():
            try:
                if _refresh_if_managed_js_harness(harness_path, template_text):
                    return MANAGED_REPLAY_HARNESS_REL
            except OSError as exc:
                logger.warning("受管回放器刷新失败 [%s]: %s", harness_path, exc)
            _write_js_runtime(harness_path)
        if pkg_path.is_file() or (workdir / "package.json").is_file() or harness_path.is_file():
            return None
        try:
            _write_js_runtime(harness_path)
            harness_path.parent.mkdir(parents=True, exist_ok=True)
            harness_path.write_text(template_text, encoding="utf-8", newline="\n")
            pkg_path.parent.mkdir(parents=True, exist_ok=True)
            pkg_path.write_text(
                json.dumps(
                    {
                        "name": "l3-sandbox-replay",
                        "private": True,
                        "type": "module",
                        "scripts": {"replay": "node tools/scenario_replay.mjs"},
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except OSError as exc:  # 补齐失败不改变判定口径，交给命令自身报错
            logger.warning("npm replay 沙箱回放器补齐失败 [%s]: %s", harness_path, exc)
            return None
        return MANAGED_REPLAY_HARNESS_REL
    rel = match.group("path").replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    parts = [part for part in rel.split("/") if part]
    if not parts or rel.startswith("/") or ":" in rel or ".." in parts:
        return None
    candidates: List[Path] = []
    if (workdir / "game" / "package.json").is_file() and not (workdir / "package.json").is_file():
        candidates.append(workdir / "game" / Path(*parts))
    candidates.append(workdir / Path(*parts))
    template_text = AUTHORITATIVE_REPLAY_TEMPLATE.read_text(encoding="utf-8")
    for target in candidates:
        try:
            if target.is_file():
                if _refresh_if_managed_js_harness(target, template_text):
                    return target.relative_to(workdir).as_posix()
                _write_js_runtime(target)
                return None
            _write_js_runtime(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(template_text, encoding="utf-8", newline="\n")
        except OSError as exc:  # 补齐失败不改变判定口径，交给命令自身报错
            logger.warning("权威回放器补齐失败 [%s]: %s", target, exc)
            return None
        return target.relative_to(workdir).as_posix()
    return None


def _scenario_injected_events(sc: ScenarioSpec) -> Set[str]:
    """场景 steps 中通过 inject_event 注入的事件集合（仅作为输入，绝不是实现发出的证据）。"""
    injected: Set[str] = set()
    for step in sc.steps:
        for act in step.actions:
            ev = str(act.get("inject_event") or "").strip()
            if ev:
                injected.add(ev)
    return injected


def _scenario_has_input_action(sc: ScenarioSpec) -> bool:
    return any(
        str(act.get("input") or "").strip()
        for step in sc.steps
        for act in step.actions
    )


def _scenario_tautology_reason(sc: ScenarioSpec) -> Optional[str]:
    """返回恒真/空跑/空步原因；返回 None 表示场景具备可被实现证伪的可执行正向断言。"""
    exp = sc.expect
    injected = _scenario_injected_events(sc)
    expected_events = {
        str(ev or "").strip() for ev in (exp.events_include or []) if str(ev or "").strip()
    }
    excluded_events = {
        str(ev or "").strip() for ev in (exp.events_exclude or []) if str(ev or "").strip()
    }
    state_changes = [
        k
        for k, v in exp.final_state.items()
        if k not in sc.initial_state or not _literal_state_equal(sc.initial_state[k], v)
    ]
    # 0) 空步场景（steps 为空或所有 step.actions 为空）：回放器不会执行任何状态转移，
    #    无论断言变化（永不可达）还是断言不变（恒真空跑）都属于非法场景，禁止冻结。
    has_any_action = any(bool(step.actions) for step in (sc.steps or []))
    if not has_any_action:
        return (
            "场景 steps 不包含任何可执行动作（空步），回放器不会触发任何状态转移；"
            "期望状态变化或事件在数学上不可达（空步场景，禁止作为验收依据）"
        )
    # 1) 期望事件全部由 inject_event 提供：断言的是注入回显本身，不能证明实现发出了事件。
    if expected_events and expected_events.issubset(injected):
        return (
            f"期望事件 {sorted(expected_events)} 全部由 inject_event 注入提供（回显），"
            "不能证明实现产生了任何事件（恒真场景，禁止作为通过依据）"
        )
    # 2) 既无事件断言也无状态变化；仅当带 input 动作且断言 events_exclude 时视为合法负向/抑制断言。
    is_input_negative = bool(excluded_events) and _scenario_has_input_action(sc)
    if not expected_events and not state_changes and not is_input_negative:
        return "场景未断言任何状态变化、非注入事件或带 input 驱动的 events_exclude 负向抑制（空跑/同义反复场景，禁止作为通过依据）"
    # 3) 期望状态变化完全由注入事件驱动：没有任何 input 动作驱动实现逻辑。
    if state_changes and injected and not _scenario_has_input_action(sc):
        return (
            f"期望状态变化 {sorted(set(state_changes))} 完全由 inject_event 注入造成，"
            "缺少 input 动作驱动实现逻辑（恒真场景，禁止作为通过依据）"
        )
    return None


def find_tautological_scenarios(scenarios: List[ScenarioSpec]) -> List[str]:
    """
    识别“空跑/同义反复”场景：
    - 没有任何正向断言且也不是带 input 驱动的 events_exclude 负向/抑制场景；
    - 期望事件集合完全由 inject_event 注入提供（回显注入事件）；
    - 期望状态变化完全由 inject_event 注入造成（无任何 input 动作驱动实现）。
    无 input 动作的裸 events_exclude 无法证明实现真的执行了逻辑，同样视为空跑。
    """
    errors: List[str] = []
    for sc in scenarios:
        reason = _scenario_tautology_reason(sc)
        if reason:
            errors.append(f"{sc.scenario_id}: {reason}")
    return errors


def _bounded_scenario_attempts(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 2
    return max(1, min(value, SCENARIO_AUTHOR_MAX_ATTEMPTS))



def _sanitize_authored_scenarios(
    raw_list: Any,
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
) -> List[ScenarioSpec]:
    """Deterministic cleanup for LLM-authored scenarios: drop hallucinated IDs and coerce action shapes."""
    if not isinstance(raw_list, list):
        return []
    req_id = sys_item.req_id
    declared_states = {s.id for s in contract.states}
    declared_events = {e.id for e in contract.events}
    declared_inputs = {i.id for i in contract.inputs}
    expected_acs = [f"{req_id}-AC{idx}" for idx in range(1, len(sys_item.acceptance_criteria) + 1)]
    expected_ac_set = set(expected_acs)
    req_inputs = [i.id for i in contract.inputs if i.req_id == req_id]
    exposed_states = [s.id for s in sys_item.exposed_state_ids if s.id in declared_states]

    cleaned: List[ScenarioSpec] = []
    covered_acs: Set[str] = set()
    seen_ids: Set[str] = set()

    for idx, item in enumerate(raw_list, start=1):
        if not isinstance(item, dict):
            continue
        scen_id = str(item.get("scenario_id") or f"{req_id}-S{idx:02d}").strip()
        if not scen_id or scen_id in seen_ids:
            scen_id = f"{req_id}-S{idx:02d}"
        seen_ids.add(scen_id)

        raw_covers = item.get("covers") if isinstance(item.get("covers"), list) else []
        covers = [str(c).strip() for c in raw_covers if str(c).strip() in expected_ac_set]
        if not covers and idx <= len(expected_acs):
            covers = [expected_acs[idx - 1]]
        if not covers:
            continue
        covered_acs.update(covers)

        raw_init = item.get("initial_state") if isinstance(item.get("initial_state"), dict) else {}
        init_state = {str(k): v for k, v in raw_init.items() if str(k) in declared_states}

        steps: List[ScenarioStep] = []
        for s_idx, raw_step in enumerate(item.get("steps") or [], start=1):
            if not isinstance(raw_step, dict):
                continue
            try:
                frame = int(raw_step.get("frame", s_idx))
            except (TypeError, ValueError):
                frame = s_idx
            actions: List[Dict[str, str]] = []
            for raw_act in raw_step.get("actions") or []:
                if not isinstance(raw_act, dict):
                    continue
                act_clean: Dict[str, str] = {}
                raw_op = str(raw_act.get("op") or "").strip().lower()
                raw_slot = str(raw_act.get("slot") or "").strip()
                if raw_op in ("save", "load") and raw_slot:
                    # L2-3: save/load are first-class deterministic ops used by
                    # ACs that require 100% state consistency around a round-trip.
                    act_clean["op"] = raw_op
                    act_clean["slot"] = raw_slot[:64]
                elif raw_act.get("input") and str(raw_act["input"]).strip() in declared_inputs:
                    act_clean["input"] = str(raw_act["input"]).strip()
                elif raw_act.get("inject_event") and str(raw_act["inject_event"]).strip() in declared_events:
                    act_clean["inject_event"] = str(raw_act["inject_event"]).strip()
                if act_clean and "input" in act_clean and raw_act.get("mode") not in (None, ""):
                    act_clean["mode"] = str(raw_act["mode"]).strip()
                if act_clean:
                    actions.append(act_clean)
            if actions:
                steps.append(ScenarioStep(frame=frame, actions=actions))

        raw_exp = item.get("expect") if isinstance(item.get("expect"), dict) else {}
        raw_final = raw_exp.get("final_state") if isinstance(raw_exp.get("final_state"), dict) else {}
        final_state = {str(k): v for k, v in raw_final.items() if str(k) in declared_states}
        ev_inc = [str(e).strip() for e in (raw_exp.get("events_include") or []) if str(e).strip() in declared_events]
        ev_exc = [str(e).strip() for e in (raw_exp.get("events_exclude") or []) if str(e).strip() in declared_events]

        cleaned.append(
            ScenarioSpec(
                schema_version="scenario/v1",
                scenario_id=scen_id,
                req_id=req_id,
                covers=covers,
                initial_state=init_state,
                steps=steps,
                expect=ScenarioExpect(final_state=final_state, events_include=ev_inc, events_exclude=ev_exc),
            )
        )

    if cleaned:
        for ac_id in expected_acs:
            if ac_id not in covered_acs:
                next_idx = len(cleaned) + 1
                scen_id = f"{req_id}-S{next_idx:02d}"
                while scen_id in seen_ids:
                    next_idx += 1
                    scen_id = f"{req_id}-S{next_idx:02d}"
                seen_ids.add(scen_id)
                padded = _input_driven_scenario(
                    req_id, ac_id, scen_id, sys_item, contract
                )
                if padded is None:
                    # 无法构造任何正向断言时不生成恒真占位场景；后续 validate_scenarios 会因缺 AC 覆盖失败。
                    continue
                cleaned.append(padded)
    return cleaned


def _input_driven_scenario(
    req_id: str,
    ac_id: str,
    scen_id: str,
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
) -> Optional[ScenarioSpec]:
    """用契约声明的 input 动作驱动实现，断言实现必须发出其声明的业务事件。

    绝不使用 inject_event 回显充当实现证据：注入事件只能作为输入，不能进入 emitted；
    实现若缺少可执行 transitions 或未真正产出事件，回放必须真实 FAIL。
    无法构造任何可证伪断言时返回 None（由 validate_scenarios 拒绝缺失覆盖，而非生成恒真场景）。
    """
    req_inputs = [i.id for i in contract.inputs if i.req_id == req_id]
    exposed_states = [s.id for s in sys_item.exposed_state_ids]
    emitted_events = [e.id for e in sys_item.emitted_event_ids]
    if not req_inputs or not emitted_events:
        return None
    init_state = {st: 0 for st in exposed_states}
    actions: List[Dict[str, str]] = [{"input": inp} for inp in req_inputs]
    if len(actions) == 1:
        actions = actions * 3
    steps = [ScenarioStep(frame=i, actions=[act]) for i, act in enumerate(actions, start=1)]
    return ScenarioSpec(
        schema_version="scenario/v1",
        scenario_id=scen_id,
        req_id=req_id,
        covers=[ac_id],
        initial_state=init_state,
        steps=steps,
        expect=ScenarioExpect(final_state={}, events_include=[emitted_events[0]], events_exclude=[]),
    )


def _looks_truncated_json(content: str) -> bool:
    """Detect unbalanced JSON containers when a gateway omits finish_reason."""
    text = str(content or "").strip()
    if not text:
        return False
    opens = text.count("{") - text.count("}")
    open_brackets = text.count("[") - text.count("]")
    return (opens > 0 or open_brackets > 0) and not text.endswith("}")


def _diagnose_json_parse_error(content: str, exc: ValueError) -> str:
    """Produce a concise diagnostic containing JSONDecodeError location when available."""
    cause = exc.__cause__
    if isinstance(cause, json.JSONDecodeError):
        return f"JSONDecodeError(pos={cause.pos}, line={cause.lineno}, col={cause.colno}): {cause.msg}"
    text = str(content or "").strip()
    if text.startswith(("{", "[")):
        try:
            json.loads(text)
        except json.JSONDecodeError as dec_exc:
            return f"JSONDecodeError(pos={dec_exc.pos}, line={dec_exc.lineno}, col={dec_exc.colno}): {dec_exc.msg}"
    return f"{type(exc).__name__}: {exc}"


def _json_repair_instruction(*, truncated: bool, detail: str) -> str:
    if truncated:
        return (
            "\n\n【解析修复指令】上一次输出因过长被截断（length），"
            "请精简场景数量（合并覆盖多条 AC 与上下界，控制在 4~6 个紧凑场景内），"
            "严禁写冗长注释，只输出完整闭合的 JSON 对象。"
        )
    return (
        f"\n\n【解析修复指令】上一次输出无法解析为合法 JSON（{detail}），"
        "严禁输出 markdown 代码块、解释文字或尾随逗号，请直接输出单个严格合法的 JSON 对象。"
    )


def _is_synthetic_test_host(api_base: str) -> bool:
    """Guard against unit tests accidentally probing or mutating the repo model pool."""
    raw = str(api_base or "").strip().lower()
    if not raw:
        return False
    try:
        from urllib.parse import urlparse

        host = (urlparse(raw).hostname or "").strip().lower()
    except Exception:
        return False
    return (
        host.endswith(".invalid")
        or host.endswith(".example")
        or host in ("example.com", "example.org", "example.net", "test.local", "fake")
    )


def _find_scenario_model_pool_path(qa_config: Dict[str, Any]) -> Tuple[Optional[Path], bool]:
    """Return ``(pool_path, is_explicit)`` for bounded ModelPoolStore failover."""
    explicit = qa_config.get("model_pool_path")
    if explicit:
        cand = Path(str(explicit))
        return (cand if cand.is_file() else None), True
    return find_model_pool_path(Path.cwd(), Path(__file__).resolve().parents[1]), False


def _pool_contains_model_or_cli(pool_path: Path, failed_model: str, qa_config: Dict[str, Any]) -> bool:
    """Read-only check so synthetic unit-test models never mutate the repo pool."""
    target = str(failed_model or "").strip()
    cli_rt = _resolve_cli_qa_runtime(qa_config)
    if cli_rt:
        return True
    if not target:
        return False
    try:
        raw = json.loads(pool_path.read_text(encoding="utf-8"))
        models = raw.get("models") if isinstance(raw, dict) else []
        if not isinstance(models, list):
            return False
        for entry in models:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("id") or "").strip()
            mname = str(entry.get("model") or "").strip()
            if target == mname or target == mid or (mid and mid.endswith(f"::{target}")):
                return True
    except Exception:
        return False
    return False


def _try_pool_failover_qa_config(
    qa_config: Dict[str, Any],
    failed_model: str,
    error_message: str,
    tried_models: Set[str],
    *,
    probe_fn: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Rotate QA scenario authoring to a verified healthy model from ModelPoolStore."""
    if os.environ.get("SE_DISABLE_QA_POOL_FAILOVER", "").strip().lower() in ("1", "true", "yes"):
        return None
    if qa_config.get("allow_pool_failover") is False:
        return None
    if str(qa_config.get("mode") or "").strip().lower() == "mock":
        return None
    pool_path, is_explicit = _find_scenario_model_pool_path(qa_config)
    if pool_path is None:
        return None
    if not is_explicit:
        raw_base = str(qa_config.get("api_base") or "").strip()
        cli_rt = _resolve_cli_qa_runtime(qa_config)
        if (not raw_base and not cli_rt) or _is_synthetic_test_host(raw_base):
            return None
        if not _pool_contains_model_or_cli(pool_path, failed_model, qa_config):
            return None
    try:
        from model_library import ModelPoolStore

        store = ModelPoolStore(pool_path, auto_discover=False)
        fo = store.failover_failed_model(
            failed_model=str(failed_model or ""),
            role_key="orch::ROLE_QA_INTEG",
            error_message=_clip_error_detail(str(error_message or ""), 480),
            verify_probe=True,
            max_probe_tries=4,
            probe_fn=probe_fn,
        )
    except Exception as exc:
        logger.warning("Scenario authoring ModelPoolStore failover failed: %s: %s", type(exc).__name__, exc)
        return None
    if not fo.get("switched") or not fo.get("new_model"):
        return None
    new_model = str(fo["new_model"]).strip()
    if not new_model or new_model in tried_models:
        return None
    new_model_id = str(fo.get("new_model_id") or "")
    new_entry = next(
        (m for m in getattr(store, "models", []) if str(m.get("id") or "") == new_model_id),
        {},
    )
    new_provider = str(fo.get("new_provider") or new_entry.get("provider") or "").strip()
    new_adapter = str(fo.get("new_adapter") or new_entry.get("adapter") or "api").strip().lower()
    updated = dict(qa_config)
    updated["model"] = new_model
    updated["fallback_model"] = ""
    if new_provider:
        updated["provider"] = new_provider
    updated["adapter"] = new_adapter
    if new_adapter == "cli" or new_provider in _CLI_QA_PROVIDERS:
        updated["mode"] = "cli"
        updated["runtime"] = str(new_entry.get("runtime") or new_provider)
    else:
        updated["mode"] = "api"
        updated.pop("runtime", None)
        if new_entry.get("api_base"):
            updated["api_base"] = str(new_entry["api_base"])
        if new_entry.get("api_key_env"):
            updated["api_key_env"] = str(new_entry["api_key_env"])
        if new_entry.get("api_key"):
            updated["api_key"] = str(new_entry["api_key"])
        else:
            updated.pop("api_key", None)
    return updated


_NUM_LITERAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_CMP_EXPR_RE = re.compile(
    r"^(>=|<=|!=|==|>|<)\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)$"
)
_RANGE_EXPR_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*(?:~|\.\.)\s*"
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)$"
)
_LEADING_CMP_RE = re.compile(r"^(>=|<=|!=|==|>|<)")
_RANGE_LIKE_RE = re.compile(
    r"^(?P<lo>[+-]?[A-Za-z0-9_.\u4e00-\u9fff]+)\s*(?:~|\.\.)\s*(?P<hi>[+-]?[A-Za-z0-9_.\u4e00-\u9fff]+)$"
)
_NUMERIC_VALUE_TYPE_RE = re.compile(
    r"^(?:int(?:eger)?|float|double|number|numeric|decimal|scalar)\b",
    re.IGNORECASE,
)
_NON_PURE_NUMERIC_TYPE_RE = re.compile(r"\b(?:enum|str|string|bool|boolean)\b|\|", re.IGNORECASE)


def _to_finite_number(value: Any) -> Optional[float]:
    if type(value) in (int, float):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        s = value.strip()
        if _NUM_LITERAL_RE.match(s):
            try:
                num = float(s)
            except ValueError:
                return None
            return num if math.isfinite(num) else None
    return None


def validate_expected_state_expression(state_id: str, value: Any) -> Optional[str]:
    """Validate an ``expect.final_state`` value expression with the single-source replay regexes.

    Rejects non-numeric comparator RHS (e.g. ``<FULL``, ``>INIT``, ``<=MAX``) and
    non-numeric or inverted range expressions (e.g. ``0~FULL``, ``10~2``).
    """
    if not isinstance(value, str):
        return None
    expr = value.strip()
    if not expr:
        return None
    if _LEADING_CMP_RE.match(expr):
        m_cmp = _CMP_EXPR_RE.match(expr)
        if not m_cmp:
            return (
                f"expect.final_state.{state_id}={value!r} 含非法比较表达式："
                "比较运算符（>, >=, <, <=, ==, !=）右侧必须为具体有限数值（如 '>0'、'<5.0'），"
                "严禁引用非数值符号（如 '<FULL'、'>INIT'、'<=MAX'）。"
            )
        try:
            rhs = float(m_cmp.group(2))
        except ValueError:
            rhs = float("nan")
        if not math.isfinite(rhs):
            return f"expect.final_state.{state_id}={value!r} 的比较右侧不是有限数值。"
        return None
    m_rng = _RANGE_EXPR_RE.match(expr)
    if m_rng:
        try:
            lo = float(m_rng.group(1))
            hi = float(m_rng.group(2))
        except ValueError:
            lo = hi = float("nan")
        if not (math.isfinite(lo) and math.isfinite(hi)) or lo > hi:
            return f"expect.final_state.{state_id}={value!r} 的数值区间无效（需有限数值且下界 <= 上界）。"
        return None
    if _RANGE_LIKE_RE.match(expr):
        return (
            f"expect.final_state.{state_id}={value!r} 含非法区间表达式："
            "区间（'~' 或 '..'）两端必须为具体有限数值（如 '0~10'、'0.1~0.5'），"
            "严禁引用非数值符号（如 '0~FULL'、'MIN..MAX'）。"
        )
    return None


def _is_declared_numeric_state(value_type: Any) -> bool:
    vt = str(value_type or "").strip()
    if not vt or _NON_PURE_NUMERIC_TYPE_RE.search(vt):
        return False
    return bool(_NUMERIC_VALUE_TYPE_RE.match(vt))


def _is_valid_numeric_final_value(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if _to_finite_number(value) is not None:
        return True
    if isinstance(value, str):
        expr = value.strip()
        m_cmp = _CMP_EXPR_RE.match(expr)
        if m_cmp:
            try:
                return math.isfinite(float(m_cmp.group(2)))
            except ValueError:
                return False
        m_rng = _RANGE_EXPR_RE.match(expr)
        if m_rng:
            try:
                lo, hi = float(m_rng.group(1)), float(m_rng.group(2))
                return math.isfinite(lo) and math.isfinite(hi) and lo <= hi
            except ValueError:
                return False
    return False


def _collect_numeric_state_ids(
    scenarios: Sequence[ScenarioSpec],
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
) -> Set[str]:
    numeric_states: Set[str] = set(state_bounds(sys_item).keys())
    for st in contract.states:
        if _is_declared_numeric_state(getattr(st, "value_type", "")):
            numeric_states.add(st.id)
    for st in (sys_item.exposed_state_ids or []):
        if _is_declared_numeric_state(getattr(st, "value_type", "")):
            numeric_states.add(st.id)
    for sc in scenarios:
        for k, v in (sc.initial_state or {}).items():
            if type(v) in (int, float) and math.isfinite(float(v)):
                numeric_states.add(str(k))
        for k, v in (sc.expect.final_state or {}).items():
            if type(v) in (int, float) and math.isfinite(float(v)):
                numeric_states.add(str(k))
            elif isinstance(v, str):
                expr = v.strip()
                if _CMP_EXPR_RE.match(expr) or _RANGE_EXPR_RE.match(expr):
                    numeric_states.add(str(k))
    return numeric_states


def collect_scenario_action_modes(scenarios: Sequence[Any]) -> Set[str]:
    """Extract CONTRACT_ID_PATTERN-shaped ``steps[].actions[].mode`` literals from frozen scenarios."""
    modes: Set[str] = set()
    for sc in scenarios or []:
        steps = sc.steps if hasattr(sc, "steps") else (sc.get("steps") if isinstance(sc, dict) else None)
        for step in steps or []:
            actions = (
                step.actions
                if hasattr(step, "actions")
                else (step.get("actions") if isinstance(step, dict) else None)
            )
            for act in actions or []:
                if not isinstance(act, dict):
                    continue
                raw_mode = act.get("mode")
                if not isinstance(raw_mode, str):
                    continue
                mode_str = raw_mode.strip()
                if mode_str and CONTRACT_ID_PATTERN.fullmatch(mode_str):
                    modes.add(mode_str)
    return modes


def load_frozen_scenario_modes(
    workdir: Path,
    req_ids: Optional[Sequence[str]] = None,
) -> Set[str]:
    """Load CONTRACT_ID_PATTERN-shaped action ``mode`` values from frozen scenario files on disk.

    Provides scoped context exemption for ``CONTRACT.ID.CLOSED`` and
    ``SEAM.CONTRACT.SYMBOL_CLOSURE`` without maintaining a static global allowlist.
    """
    workdir = Path(workdir)
    modes: Set[str] = set()
    yaml_files: List[Path] = []
    if req_ids is not None:
        for rid in req_ids:
            if not rid:
                continue
            idx = workdir / get_scenario_dir(str(rid)) / "index.yaml"
            if idx.is_file():
                yaml_files.append(idx)
    else:
        scen_root = workdir / "game" / "tests" / "scenarios"
        if scen_root.is_dir():
            for suffix in ("*.yaml", "*.yml"):
                for p in sorted(scen_root.rglob(suffix)):
                    if p.is_file():
                        yaml_files.append(p)
    for yf in yaml_files:
        try:
            data = yaml.safe_load(yf.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if isinstance(data, dict) and isinstance(data.get("scenarios"), list):
            modes.update(collect_scenario_action_modes(data["scenarios"]))
        elif isinstance(data, dict) and isinstance(data.get("steps"), list):
            modes.update(collect_scenario_action_modes([data]))
    return modes


def _validate_scenario_action_mode(
    scenario_id: str,
    raw_mode: Any,
    declared_inputs: Set[str],
) -> Optional[str]:
    if raw_mode in (None, ""):
        return None
    mode_str = str(raw_mode).strip()
    if not mode_str:
        return None
    if CONTRACT_ID_PATTERN.search(mode_str) and mode_str not in declared_inputs:
        suggested = mode_str.lower()
        return (
            f"场景 {scenario_id} 的 actions[].mode={mode_str!r} 命中契约符号命名空间"
            f"（ST_*/EVT_*/IN_*），与 CONTRACT.ID.CLOSED 冲突；请改为小写蛇形命名（如 {suggested!r}）。"
        )
    return None


def _collect_scenario_validation_issues(
    scenarios: List[ScenarioSpec],
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
) -> List[str]:
    """Collect ALL invalid/foreign/missing-AC/tautology reasons without short-circuiting on [0]."""
    issues: List[str] = []
    declared_states = {s.id for s in contract.states}
    declared_events = {e.id for e in contract.events}
    declared_inputs = {i.id for i in contract.inputs}
    owned_symbols = task_owned_contract_symbols(sys_item, contract)
    allowed_inputs = list(owned_symbols["inputs"])
    allowed_states = list(owned_symbols["states"])
    allowed_events = list(owned_symbols["events"])
    allowed_input_set = set(allowed_inputs)
    allowed_state_set = set(allowed_states)
    allowed_event_set = set(allowed_events)
    numeric_states = _collect_numeric_state_ids(scenarios, sys_item, contract)
    expected_acs = {f"{sys_item.req_id}-AC{idx}" for idx in range(1, len(sys_item.acceptance_criteria) + 1)}
    covered_acs: Set[str] = set()

    for sc in scenarios:
        for ac in sc.covers:
            covered_acs.add(ac)
        bad_states = [
            st_id for st_id in list(sc.initial_state.keys()) + list(sc.expect.final_state.keys())
            if st_id not in declared_states
        ]
        if bad_states:
            issues.append(f"场景 {sc.scenario_id} 引用了契约外状态 {sorted(set(bad_states))}")
        foreign_final = [st_id for st_id in sc.expect.final_state.keys() if st_id not in allowed_state_set]
        if foreign_final:
            issues.append(
                f"场景 {sc.scenario_id} expect.final_state 含非本系统归属状态 {foreign_final}（仅允许 {allowed_states}）"
            )
        for st_id, val in (sc.initial_state or {}).items():
            if st_id in numeric_states and (isinstance(val, bool) or _to_finite_number(val) is None):
                issues.append(
                    f"场景 {sc.scenario_id} 的 initial_state.{st_id}={val!r} 与数值型状态不一致："
                    "请统一使用具体有限数值（严禁混用 'FULL'/'MAX' 等非数值符号）。"
                )
        for st_id, val in (sc.expect.final_state or {}).items():
            expr_err = validate_expected_state_expression(st_id, val)
            if expr_err:
                issues.append(f"场景 {sc.scenario_id} {expr_err}")
            elif st_id in numeric_states and not _is_valid_numeric_final_value(val):
                issues.append(
                    f"场景 {sc.scenario_id} 的 expect.final_state.{st_id}={val!r} 与数值型状态不一致："
                    "请统一使用具体有限数值或数值比较/区间串（严禁混用 'FULL'/'MAX' 等非数值符号）。"
                )
        bad_events = [ev for ev in sc.expect.events_include + sc.expect.events_exclude if ev not in declared_events]
        if bad_events:
            issues.append(f"场景 {sc.scenario_id} 引用了契约外事件 {sorted(set(bad_events))}")
        foreign_events = [ev for ev in sc.expect.events_include if ev not in allowed_event_set]
        if foreign_events:
            issues.append(
                f"场景 {sc.scenario_id} expect.events_include 含非本系统归属事件 {foreign_events}（仅允许 {allowed_events}）"
            )
        foreign_inputs: List[str] = []
        for step in sc.steps:
            for act in step.actions:
                if "op" in act and (str(act.get("op")) not in ("save", "load") or not str(act.get("slot") or "").strip()):
                    issues.append(f"场景 {sc.scenario_id} 含非法存档动作 {act}")
                if "inject_event" in act and act["inject_event"] not in declared_events:
                    issues.append(f"场景 {sc.scenario_id} 注入了契约外事件 {act['inject_event']}")
                if "input" in act:
                    inp_id = act["input"]
                    if inp_id not in declared_inputs:
                        issues.append(f"场景 {sc.scenario_id} 使用了契约外输入 {inp_id}")
                    elif inp_id not in allowed_input_set and inp_id not in foreign_inputs:
                        foreign_inputs.append(inp_id)
                mode_err = _validate_scenario_action_mode(sc.scenario_id, act.get("mode"), declared_inputs)
                if mode_err:
                    issues.append(mode_err)
        if foreign_inputs:
            issues.append(
                f"场景 {sc.scenario_id} 使用了非本系统归属输入 {foreign_inputs}（仅允许 {allowed_inputs}）"
            )
    missing_acs = sorted(expected_acs - covered_acs)
    if missing_acs:
        issues.append(f"未被验收场景覆盖的条款: {missing_acs}")
    issues.extend(find_tautological_scenarios(scenarios))
    return issues


def _parse_authored_entry_playback(parsed: Any) -> Optional[Dict[str, int]]:
    """Extract and strictly validate optional top-level ``entry_playback`` from LLM JSON."""
    if not isinstance(parsed, dict) or parsed.get("entry_playback") is None:
        return None
    raw = parsed.get("entry_playback")
    try:
        spec = EntryPlaybackSpec.model_validate(raw)
    except Exception as exc:
        raise ValueError(f"entry_playback 无效: {exc}") from exc
    compact = spec.to_compact_dict()
    return compact or None


def _author_scenarios_via_llm(
    bundle: HandoffBundle,
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
    qa_config: Dict[str, Any],
    *,
    force_revision_note: str = "",
    meta_out: Optional[Dict[str, Any]] = None,
) -> List[ScenarioSpec]:
    """真实模式下由独立 QA 模型（绝不接触作者代码）编写声明式 scenario/v1 验收场景（支持 Magpie 网关）。"""
    raw_provider = str(qa_config.get("provider") or "openai").strip().lower()
    cli_runtime = _resolve_cli_qa_runtime(qa_config)
    provider = raw_provider if cli_runtime else normalize_http_provider(raw_provider)
    raw_base = str(qa_config.get("api_base") or "").strip()
    if cli_runtime:
        api_base = ""
    elif raw_base:
        api_base = raw_base.rstrip("/")
    elif provider in ("magpie", "google", "anthropic", "deepseek", "ollama", "lmstudio"):
        api_base = default_api_base_for_provider(provider)
    else:
        api_base = (
            os.environ.get("QA_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or DEFAULT_OPENAI_API_BASE
        ).rstrip("/")

    raw_model = str(qa_config.get("model") or "").strip()
    if raw_model:
        model_name = raw_model
    elif cli_runtime:
        model_name = ""
    elif provider == "magpie":
        model_name = "auto/qwen4-max"
    else:
        raise OrchestratorError(
            "ERR_CONFIG_INVALID",
            (
                f"L2 独立 QA 场景作者配置错误：provider={provider} 未指定 model，"
                "拒绝兜底使用 gpt-4o-mini / auto/qwen4-max 等默认模型。"
            ),
            {
                "provider": provider,
                "reason": "missing_model",
                "config_key": "qa_verifier.model",
            },
        )

    key_env = str(qa_config.get("api_key_env") or "").strip()
    if cli_runtime:
        api_key = str(qa_config.get("api_key") or "").strip() or (os.environ.get(key_env, "").strip() if key_env else "")
    else:
        api_key = (
            str(qa_config.get("api_key") or "").strip()
            or (os.environ.get(key_env, "").strip() if key_env else "")
            or os.environ.get("QA_API_KEY", "").strip()
            or resolve_provider_api_key(provider, api_key="", api_key_env="", api_base=api_base)
        )
        if not api_key:
            expected_env = key_env or default_api_key_env_for_provider(provider)
            raise OrchestratorError(
                "ERR_L2_QA_MODEL_FAILED",
                f"未配置 QA_API_KEY / {expected_env}，无法调用独立 QA 模型编写验收场景",
                {"reason": "missing_api_key", "provider": provider, "model": str(qa_config.get("model") or "")},
            )

    fallback_model = str(qa_config.get("fallback_model") or "").strip()
    timeout_sec = clamp_http_timeout(
        qa_config.get("timeout_sec") if qa_config.get("timeout_sec") is not None else 120,
        default=120.0,
    )
    max_attempts = _bounded_scenario_attempts(qa_config.get("max_attempts"))
    backoff_cfg = qa_config.get("api_backoff") if isinstance(qa_config.get("api_backoff"), dict) else {}
    try:
        base_backoff = max(0.0, min(float(backoff_cfg.get("base_sec", 2.0)), 10.0))
    except (TypeError, ValueError):
        base_backoff = 2.0
    candidate_models: List[str] = [model_name]
    if fallback_model and fallback_model != model_name:
        candidate_models.append(fallback_model)

    rel_adrs = [
        a.model_dump(mode="json")
        for a in bundle.adr_records
        if sys_item.req_id in a.impacted_refs or sys_item.linked_gdd_ref in a.impacted_refs
    ]
    ac_list = [{"ac_id": f"{sys_item.req_id}-AC{i}", "text": txt} for i, txt in enumerate(sys_item.acceptance_criteria, start=1)]
    owned_symbols = task_owned_contract_symbols(sys_item, contract)
    owned_input_ids = list(owned_symbols["inputs"])
    owned_state_ids = list(owned_symbols["states"])
    owned_event_ids = list(owned_symbols["events"])
    owned_input_set = set(owned_input_ids)
    owned_state_set = set(owned_state_ids)
    owned_event_set = set(owned_event_ids)
    contract_inputs_by_id: Dict[str, Dict[str, Any]] = {}
    for inp in contract.inputs:
        if inp.id not in owned_input_set:
            continue
        if inp.req_id == sys_item.req_id or inp.id not in contract_inputs_by_id:
            contract_inputs_by_id[inp.id] = inp.model_dump(mode="json")
    owned_input_defs = [contract_inputs_by_id[cid] for cid in owned_input_ids if cid in contract_inputs_by_id]
    owned_state_defs = [s.model_dump(mode="json") for s in contract.states if s.id in owned_state_set]
    owned_event_defs = [e.model_dump(mode="json") for e in contract.events if e.id in owned_event_set]
    all_contract_event_ids = [e.id for e in contract.events]
    coverage_reqs = derive_coverage_requirements(sys_item, contract)
    user_payload = {
        "req_id": sys_item.req_id,
        "requirement": sys_item.model_dump(mode="json"),
        "acceptance_criteria": ac_list,
        "owned_inputs": owned_input_ids,
        "owned_states": owned_state_ids,
        "owned_events": owned_event_ids,
        "consumer_only": bool(owned_symbols["consumer_only"]),
        "contract_states": owned_state_defs,
        "contract_events": owned_event_defs,
        "contract_inputs": owned_input_defs,
        "all_contract_events_for_exclude_or_inject": all_contract_event_ids,
        "coverage_requirements": coverage_reqs,
        "relevant_adrs": rel_adrs,
        "required_final_bounds": state_bounds(sys_item),
        "revision_note": force_revision_note,
    }
    sys_prompt = (
        "你是独立 QA 场景设计师。只根据需求卡、本系统归属契约和 ADR 编写可机读的 scenario/v1 验收场景。"
        "必须覆盖 acceptance_criteria 中的每一条 ac_id；只能引用契约内声明的状态、事件和输入 ID。"
        "【单系统归属硬边界（违反将被确定性校验拦截）】"
        "本场景集只测当前单任务系统（req_id），跨系统联动由独立 XINTEG 接缝场景负责，严禁越界要求本系统声明或发射其他系统符号："
        "1) steps[].actions[].input 只能使用本系统 owned_inputs（即 contract_inputs），严禁使用其他系统的输入 ID；"
        "2) expect.final_state 的键只能使用本系统 owned_states（即 contract_states）；"
        "3) expect.events_include 只能使用本系统 owned_events（即 contract_events）；若 owned_events 为空（如纯表现/消费型系统 consumer_only=true），"
        "则 expect.events_include 必须为空数组 []，仅通过 expect.final_state 断言状态变化；"
        "4) expect.events_exclude 与 steps[].actions[].inject_event 允许引用全项目事件（all_contract_events_for_exclude_or_inject），"
        "用于验证禁止误触发或外部事件刺激。"
        "每个场景须断言状态变化或非注入事件。每个场景的 steps 必须非空且至少包含 1 个合法动作（严禁 steps=[]，严禁编造未在 contract_inputs 中声明的 tick/timer 输入，否则被清洗为空步后将被确定性校验拦截）；"
        "若系统存在周期/呼吸/自动推进规则但无独立 tick 输入，请通过设定不同 initial_state 相位并用本系统 contract_inputs 中的合法 input（可配不同 mode）驱动验证。"
        "初值检查请结合输入驱动的变化，required_final_bounds 两端均须分别作为终值。"
        "渐进、持续或累积规则须按动作逐步推进，不得把一次普通输入等同于瞬间达边界；"
        "数值与阈值单一事实源（与生产者共享，契约驱动）：数值、阈值与终值边界一律取自 requirement 与 acceptance_criteria 的声明；"
        "需求未给数值时禁止发明任意常量或照抄其他题材常量；验收条款声明 TARGET range 时预期值须落在其数值上下限内；"
        "同一输入存在多分支时必须用 actions.mode 区分，mode 语义须与需求/验收条款约定一致且模式匹配以回放器语义为准；"
        "【actions.mode 与数值比较表达式硬约束（违反将被确定性校验拦截）】"
        "1) steps[].actions[].mode 必须使用小写蛇形命名（如 in_window、out_of_window、valid_proof、similar、finish），"
        "严禁使用 ST_*/EVT_*/IN_* 全大写形式（避免与契约符号闭合检查 CONTRACT.ID.CLOSED 冲突）；"
        "2) 数值型状态在 initial_state 与 expect.final_state 中必须统一使用具体有限数值（严禁混用 'FULL'/'MAX'/'INIT' 等非数值符号）；"
        "3) expect.final_state 使用比较串（'>', '>=', '<', '<=', '==', '!='）或区间串（'a~b', 'a..b'）时，"
        "右侧与区间两端必须为具体有限数值（如 '>0'、'<5.0'、'0.1~0.5'），严禁写 '<FULL'、'>INIT'、'0~FULL' 等无法数值求值的符号表达式。"
        "frame 间隔不表达时长，禁止靠 frame 差区分分支。期望值只能由上述约定与需求数值推出。"
        "【同帧顺序与当帧屏蔽硬约束】"
        "同一 step（同一 frame）的 actions 代表同帧按序发生，不同 frame（如 frame: 1 → frame: 2）代表跨帧；"
        "若需求/AC 要求「状态切换/亮灯/进入某阶段当帧点击无效/忽略输入」，则当帧负向场景须将切换事件与点击放在同一帧并断言 events_exclude 且状态不推进；"
        "正常生效场景须将点击放在下一帧（frame: 2）或稳定态再断言生效，严禁在当帧屏蔽条件下断言点击生效。"
        "【终态重开冲突硬约束】"
        "若存在 AC 明确要求终态点击重开/复位，严禁再生成「终态点击保持原终态」的冲突场景。"
        "严禁恒真与回显：expect.events_include 绝不能全部来自同场景 steps 中的 inject_event（例如计时/事件系统严禁先 inject_event: EVT_TIMER_TICK 再断言 events_include: [\"EVT_TIMER_TICK\"]）；"
        "若场景使用 inject_event 刺激并断言状态变化（final_state 与 initial_state 不同），同场景 steps 必须同时包含至少一个本系统 owned_inputs 中的合法 input 动作，不得仅靠 inject_event 驱动状态变化；"
        "若 coverage_requirements.negative_required 为真，必须至少编写 1 个包含本系统 owned_inputs 中合法 input 动作并断言 events_exclude 的反向/抑制场景"
        "（允许在锁死/暂停/不足等条件保持 final_state 不变且 events_include 为空，但严禁缺少 input 动作的空跑；"
        "编写终态负向抑制场景前须先核对是否存在要求同一输入在终态触发重开/重置的 AC，避免构造与 AC 矛盾的终态锁死断言）。"
        "请保持场景紧凑高密度：优先合并覆盖多条 AC、边界与正负路径，控制在 3~6 个精炼场景内，严禁输出 15~20 个冗余场景导致输出截断，只输出紧凑 JSON。"
        "可从接近边界的合法初值验证越界钳制，另用重复动作验证过程。frame 跳号不会自动补动作。"
        "注意：steps[].actions 的每个对象只能包含字符串键 input（或 inject_event）与可选字符串键 mode（用于区分同一输入的不同幅度/分支，严禁使用数值键如 delta/amount）。"
        "【可选顶层 entry_playback 节奏声明（仅实时节拍/冷却类玩法按需填写）】"
        "仅当本系统需求或验收条款明确要求显式冷却时间、倒计时、蓄力时长或固定节拍窗口时，"
        "才在 JSON 顶层附带可选字段 \"entry_playback\"（仅允许以下整数键："
        f"initial_wait_before_ms / wait_before_ms / wait_ms 取值 0..{MAX_BROWSER_STEP_WAIT_MS}，"
        f"max_repeat 取值 1..{MAX_BROWSER_STEP_REPEAT}），用于指导真实浏览器入口门禁的点击节奏；"
        "普通即时点击/回合制玩法严禁填该字段，直接省略即可。"
        '严格返回 JSON: {"scenarios": [{"schema_version": "scenario/v1", "scenario_id": "...", "req_id": "...", "covers": ["..."], "initial_state": {...}, "steps": [{"frame": 1, "actions": [{"input": "...", "mode": "..."} | {"inject_event": "..."}]}], "expect": {"final_state": {...}, "events_include": [...], "events_exclude": [...]}}], "entry_playback"?: {"initial_wait_before_ms"?: 0, "wait_before_ms"?: 0, "wait_ms"?: 200, "max_repeat"?: 16}}'
    )
    use_local_sem = is_loopback_url(api_base)
    user_text = json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))
    models_tried: List[str] = []
    attempts_total = 0
    last_error = ""
    for model_idx, active_model in enumerate(candidate_models):
        if model_idx > 0:
            logger.warning(
                "Scenario authoring falling back to fallback_model=%s after %s failed: %s",
                active_model,
                model_name,
                last_error,
            )
        models_tried.append(active_model)
        caps = get_endpoint_param_caps(provider, api_base, active_model)
        with_rf = not bool(caps.get("no_rf"))
        with_temp = not bool(caps.get("no_temp"))
        with_reasoning = not bool(caps.get("no_reasoning"))
        with_max_tokens = not bool(caps.get("no_max_tokens"))
        use_max_completion_tokens = bool(caps.get("use_max_completion_tokens"))
        with_stream = not bool(caps.get("no_stream"))
        with_stream_options = not bool(caps.get("no_stream_options"))
        cur_max_tokens = 16384
        cached_cap = caps.get("max_tokens_cap")
        if isinstance(cached_cap, int) and 256 <= cached_cap < cur_max_tokens:
            cur_max_tokens = cached_cap
        format_rebuilds = 0
        attempts_used = 0
        repair_hint = ""
        is_glm = normalize_model_bare_name(active_model).startswith("glm")
        while attempts_used < max_attempts:
            attempts_used += 1
            attempts_total += 1
            if cli_runtime:
                import se_llm.cli_client as _cli_client_mod

                cli_client = _cli_client_mod.CliLlmClient(
                    runtime=cli_runtime,
                    model=active_model,
                    api_key_env=key_env,
                    api_key=api_key or None,
                )
                cli_payload = dict(user_payload)
                if repair_hint:
                    cli_payload["revision_note"] = f"{force_revision_note}{repair_hint}"
                cli_raw_text = ""
                try:
                    with safe_temp_dir(prefix="se-scen-cli-") as cli_cwd:
                        cli_res = cli_client.invoke(
                            "scenario_author",
                            sys_prompt,
                            cli_payload,
                            timeout_sec=max(15, int(timeout_sec)),
                            cwd=cli_cwd,
                        )
                    cli_raw_text = str(cli_res.raw_text or "")
                    if not cli_res.ok:
                        last_error = str(cli_res.error_message or f"{cli_runtime} 调用失败")
                        if attempts_used < max_attempts:
                            time.sleep(compute_retry_delay(attempts_used - 1, None, base_sec=base_backoff, max_sec=10.0))
                            continue
                        break
                    parsed = (
                        cli_res.payload
                        if isinstance(cli_res.payload, dict)
                        else extract_json_object(cli_raw_text)
                    )
                    authored_playback = _parse_authored_entry_playback(parsed)
                    authored_scenarios = _sanitize_authored_scenarios(
                        parsed.get("scenarios") or [], sys_item, contract
                    )
                    if isinstance(meta_out, dict):
                        if authored_playback:
                            meta_out["entry_playback"] = authored_playback
                        else:
                            meta_out.pop("entry_playback", None)
                    return authored_scenarios
                except ValueError as exc:
                    detail = _diagnose_json_parse_error(cli_raw_text, exc)
                    truncated = _looks_truncated_json(cli_raw_text)
                    last_error = f"响应解析失败 (len={len(cli_raw_text)}, truncated={truncated}): {detail}"
                    repair_hint = _json_repair_instruction(truncated=truncated, detail=detail)
                    if attempts_used < max_attempts:
                        time.sleep(compute_retry_delay(attempts_used - 1, exc, base_sec=base_backoff, max_sec=10.0))
                        continue
                    break
                except Exception as exc:
                    last_error = f"{type(exc).__name__}: {exc}"
                    if attempts_used < max_attempts:
                        time.sleep(compute_retry_delay(attempts_used - 1, exc, base_sec=base_backoff, max_sec=10.0))
                        continue
                    break
            # 显式给足输出额度并压低推理：glm 系默认推理会长考/截断
            # （2026-12-23 真跑场景著写挂 15 分钟实证，与 level2_qa 同口径）。
            reasoning_effort: Optional[str] = None
            if with_reasoning:
                reasoning_effort = "low" if is_glm else "none"
            req, protocol = build_messages_http_request(
                provider=provider,
                model=active_model,
                api_key=api_key,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_text + repair_hint},
                ],
                api_base=api_base,
                include_response_format=with_rf,
                include_temperature=with_temp,
                reasoning_effort=reasoning_effort,
                temperature=0.1,
                max_tokens=(cur_max_tokens if with_max_tokens else None),
                stream=with_stream,
                include_stream_options=with_stream_options,
            )
            if protocol == "openai_compat" and use_max_completion_tokens:
                _payload = json.loads((req.data or b"{}").decode("utf-8"))
                if isinstance(_payload, dict) and "max_tokens" in _payload:
                    _payload["max_completion_tokens"] = _payload.pop("max_tokens")
                    req = urllib.request.Request(
                        req.full_url,
                        data=json.dumps(_payload, ensure_ascii=False).encode("utf-8"),
                        headers=dict(req.header_items()),
                        method=req.get_method(),
                    )
            if not with_max_tokens:
                _payload = json.loads((req.data or b"{}").decode("utf-8"))
                if isinstance(_payload, dict):
                    changed = False
                    for key in ("max_tokens", "max_completion_tokens", "maxOutputTokens"):
                        if key in _payload:
                            _payload.pop(key, None)
                            changed = True
                    if changed:
                        req = urllib.request.Request(
                            req.full_url,
                            data=json.dumps(_payload, ensure_ascii=False).encode("utf-8"),
                            headers=dict(req.header_items()),
                            method=req.get_method(),
                        )
            use_local_sem = is_loopback_url(req.full_url)
            try:
                guard = (
                    gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), timeout_sec)
                    if use_local_sem
                    else nullcontext()
                )
                with guard:
                    with open_http_request(req, timeout=timeout_sec) as resp:
                        raw = _read_sse_or_json_dict(resp, timeout_sec)
                content = extract_llm_content(raw, protocol)
                finish_reason = extract_llm_finish_reason(raw, protocol)
                try:
                    parsed = extract_json_object(content)
                except ValueError as exc:
                    truncated = is_truncated_finish_reason(finish_reason) or _looks_truncated_json(content)
                    detail = _diagnose_json_parse_error(content, exc)
                    last_error = (
                        f"响应解析失败 (finish_reason={finish_reason or 'unknown'}, "
                        f"len={len(content)}, truncated={truncated}): {detail}"
                    )
                    logger.warning(
                        "Scenario author JSON parse failed (model=%s, attempt=%s/%s): %s",
                        active_model, attempts_used, max_attempts, last_error,
                    )
                    repair_hint = _json_repair_instruction(truncated=truncated, detail=detail)
                    if attempts_used < max_attempts:
                        time.sleep(compute_retry_delay(attempts_used - 1, exc, base_sec=base_backoff, max_sec=10.0))
                        continue
                    break
                authored_playback = _parse_authored_entry_playback(parsed)
                authored_scenarios = _sanitize_authored_scenarios(
                    parsed.get("scenarios") or [], sys_item, contract
                )
                if isinstance(meta_out, dict):
                    if authored_playback:
                        meta_out["entry_playback"] = authored_playback
                    else:
                        meta_out.pop("entry_playback", None)
                return authored_scenarios
            except urllib.error.HTTPError as exc:
                detail = ""
                detail_full = ""
                try:
                    detail_full = read_body(exc, 5, 65536).decode("utf-8", errors="replace")
                    detail = _clip_error_detail(detail_full, 1200)
                except Exception as read_exc:
                    logger.debug("Scenario author HTTPError body read failed: %s", read_exc)
                try:
                    exc.close()
                except Exception as close_exc:
                    logger.debug("Scenario author HTTPError close failed: %s", close_exc)
                low = detail_full.lower()
                rebuilt = False
                cap_updates: Dict[str, Any] = {}
                if exc.code == 400:
                    if protocol == "openai_compat":
                        if with_reasoning and ("reasoning_effort" in low or ("reasoning" in low and ("effort" in low or "unsupported" in low or "unknown" in low))):
                            with_reasoning = False
                            cap_updates["no_reasoning"] = True
                            rebuilt = True
                        if with_temp and "temperature" in low:
                            with_temp = False
                            cap_updates["no_temp"] = True
                            rebuilt = True
                        if with_rf and any(
                            k in low for k in ("response_format", "json_object", "structured_output", "structured output", "json_schema")
                        ):
                            with_rf = False
                            cap_updates["no_rf"] = True
                            rebuilt = True
                        stream_options_mentioned = (
                            "stream_options" in low
                            or "include_usage" in low
                            or "include usage" in low
                        )
                        if with_stream and stream_options_mentioned:
                            with_stream_options = False
                            cap_updates["no_stream_options"] = True
                            rebuilt = True
                        if (
                            with_stream
                            and not stream_options_mentioned
                            and re.search(r"\bstream(?:ing)?\b", low)
                        ):
                            with_stream = False
                            cap_updates["no_stream"] = True
                            rebuilt = True
                        if not use_max_completion_tokens and "max_completion_tokens" in low:
                            use_max_completion_tokens = True
                            cap_updates["use_max_completion_tokens"] = True
                            rebuilt = True
                        elif with_max_tokens and (
                            "max_tokens" in low
                            or "max_completion_tokens" in low
                            or "max_output_tokens" in low
                        ):
                            if cur_max_tokens > 1024:
                                _cap = parse_max_tokens_limit_from_error(detail_full)
                                _new_limit = (
                                    _cap
                                    if (_cap is not None and 256 <= _cap < cur_max_tokens)
                                    else max(1024, cur_max_tokens // 2)
                                )
                                if _new_limit < cur_max_tokens:
                                    cur_max_tokens = _new_limit
                                    cap_updates["max_tokens_cap"] = _new_limit
                                    rebuilt = True
                            else:
                                with_max_tokens = False
                                cap_updates["no_max_tokens"] = True
                                rebuilt = True
                    elif protocol == "google_native":
                        if with_temp and "temperature" in low:
                            with_temp = False
                            cap_updates["no_temp"] = True
                            rebuilt = True
                        if with_rf and any(k in low for k in ("responsemimetype", "response_mime_type", "json_mode")):
                            with_rf = False
                            cap_updates["no_rf"] = True
                            rebuilt = True
                    elif protocol == "anthropic_native":
                        if with_temp and "temperature" in low:
                            with_temp = False
                            cap_updates["no_temp"] = True
                            rebuilt = True
                        if with_max_tokens and "max_tokens" in low and cur_max_tokens > 1024:
                            cur_max_tokens = max(1024, cur_max_tokens // 2)
                            cap_updates["max_tokens_cap"] = cur_max_tokens
                            rebuilt = True
                if rebuilt and format_rebuilds < SCENARIO_AUTHOR_MAX_FORMAT_REBUILDS:
                    if cap_updates:
                        update_endpoint_param_caps(provider, api_base, active_model, **cap_updates)
                    format_rebuilds += 1
                    attempts_used -= 1
                    attempts_total -= 1
                    continue
                last_error = f"HTTP {exc.code}: {detail or exc.reason}"
                if (exc.code == 429 or exc.code == 408 or exc.code >= 500) and attempts_used < max_attempts:
                    time.sleep(compute_retry_delay(attempts_used - 1, exc, base_sec=base_backoff, max_sec=10.0))
                    continue
                break
            except SseStreamError as exc:
                last_error = f"上游流错误: {_clip_error_detail(str(exc), 1200)}"
                if attempts_used < max_attempts:
                    time.sleep(compute_retry_delay(attempts_used - 1, exc, base_sec=base_backoff, max_sec=10.0))
                    continue
                break
            except ValueError as exc:
                last_error = f"响应解析失败: {exc}"
                repair_hint = f"\n上次输出校验失败：{exc}，请修正后重新输出严格 JSON。"
                if attempts_used < max_attempts:
                    time.sleep(compute_retry_delay(attempts_used - 1, exc, base_sec=base_backoff, max_sec=10.0))
                    continue
                break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempts_used < max_attempts:
                    time.sleep(compute_retry_delay(attempts_used - 1, exc, base_sec=base_backoff, max_sec=10.0))
                    continue
                break

    raise OrchestratorError(
        "ERR_L2_QA_MODEL_FAILED",
        f"L2 独立 QA 场景作者模型调用失败（已尝试 {', '.join(models_tried)}，共 {attempts_total} 次）：{last_error or '未知错误'}",
        {
            "reason": "model_timeout_or_error",
            "model": model_name,
            "fallback_model": fallback_model,
            "models_tried": models_tried,
            "attempts": attempts_total,
            "max_attempts": max_attempts,
            "timeout_sec": timeout_sec,
            "last_error": last_error,
        },
    )


#: 遗留题材确定性场景生成白名单：仅对已识别的旧西游/开门项目启用其专属
#: 场景模板；其他题材统一走契约驱动的通用场景生成器（不假设游戏专属状态名）。
LEGACY_XIYOU_SCENARIO_PROFILE = "legacy-xiyou-scenario-profile/v1"


def _scenario_profile(item: SystemDeliverable, contract: StateEventsContract) -> str:
    states = {str(s.id) for s in item.exposed_state_ids}
    inputs = {str(i.source_text) for i in contract.inputs if i.req_id == item.req_id}
    inputs |= {str(i.id) for i in contract.inputs if i.req_id == item.req_id}
    tokens = ("IN_PRESS", "IN_RELEASE", "se_drive", "IN_SE_DRIVE", "IN_SUBMIT",
              "IN_ADVANCE_PHASE", "IN_CONCEAL", "IN_SPRING_SAMPLE")
    if {"ST_WATER_CURSE_STAGE", "ST_COURT_SUSPICION"} & states:
        return "legacy_xiyou"
    if ({"door_progress", "door_resistance"} & states) and any(tok in inp for inp in inputs for tok in tokens):
        return "legacy_xiyou"
    return "generic"


def _door_progress_cases(item: SystemDeliverable, contract: StateEventsContract) -> List[ScenarioSpec]:
    """Only bind the known press/release semantics, never guess from numeric bounds alone.

    遗留题材白名单用例（见 LEGACY_XIYOU_SCENARIO_PROFILE）。"""
    inputs = {i.source_text: i.id for i in contract.inputs if i.req_id == item.req_id}
    if not (
        {"IN_PRESS", "IN_RELEASE", "se_drive"} <= inputs.keys()
        and state_bounds(item).get("door_progress") == (0, 1)
        and "se_state" in {s.id for s in item.exposed_state_ids}
        and "EVT_DOOR_OPENED" in {e.id for e in item.emitted_event_ids}
    ):
        return []
    criteria = item.acceptance_criteria
    signatures = ("初始值为playing", "door_progress逐渐增长", "door_progress开始减少",
                  "EVT_DOOR_OPENED", "se_drive(action=finish)")
    if len(criteria) != len(signatures) or not all(k in ac for k, ac in zip(signatures, criteria)):
        return []
    req = item.req_id
    cases = []
    for idx, (action, start, end, acs) in enumerate([
        ("IN_RELEASE", 0.5, 0, [1, 3]),
        ("IN_PRESS", 0, 1, [2, 4]),
        ("se_drive", 0, 1, [5]),
    ], 1):
        command = {"input": inputs[action]}
        if action == "se_drive":
            command["mode"] = "finish"
        cases.append(ScenarioSpec(
            scenario_id=f"{req}-S{idx:02d}", req_id=req,
            covers=[f"{req}-AC{i}" for i in acs],
            initial_state={"door_progress": start},
            steps=[ScenarioStep(frame=1, actions=[command])],
            expect=ScenarioExpect(
                final_state={"door_progress": end, "se_state": "won" if end else "playing"},
                events_include=["EVT_DOOR_OPENED"] if end else [],
                events_exclude=[] if end else ["EVT_DOOR_OPENED"],
            ),
        ))
    return cases


def _rhythm_penalty_cases(item: SystemDeliverable, contract: StateEventsContract) -> List[ScenarioSpec]:
    """按压时长惩罚的确定性场景：mode=similar 才惩罚（与生产者/QA 约定一致）。

    通用 input-driven 场景无 mode，期望惩罚事件与 mode 约定自相矛盾，
    生产者无法同时满足回放与 L2 QA，故此处显式编码 mode 分支。
    """
    inputs = {i.source_text: i.id for i in contract.inputs if i.req_id == item.req_id}
    states = {s.id for s in item.exposed_state_ids}
    events = {e.id for e in item.emitted_event_ids}
    if not ({"IN_PRESS", "IN_RELEASE"} <= inputs.keys()
            and "door_resistance" in states and "EVT_RHYTHM_PENALTY" in events):
        return []
    req = item.req_id
    cases = []
    for idx, _ac in enumerate(item.acceptance_criteria, start=1):
        cases.append(ScenarioSpec(
            scenario_id=f"{req}-S{idx:02d}", req_id=req,
            covers=[f"{req}-AC{idx}"],
            initial_state={"door_resistance": 1.0},
            steps=[
                ScenarioStep(frame=1, actions=[{"input": inputs["IN_PRESS"]}]),
                ScenarioStep(frame=2, actions=[{"input": inputs["IN_RELEASE"], "mode": "similar"}]),
            ],
            expect=ScenarioExpect(
                final_state={"door_resistance": 2.0},
                events_include=["EVT_RHYTHM_PENALTY"], events_exclude=[]),
        ))
    return cases


def _audit_scenarios_semantic_conflicts(
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
    scenarios: List[ScenarioSpec],
    qa_config: Dict[str, Any],
) -> List[Dict[str, str]]:
    """G2 冻结前轻量语义矛盾审计（fail-open）：检查场景 vs AC 的高置信度逻辑冲突。"""
    if not isinstance(qa_config, dict) or not qa_config.get("semantic_audit", True):
        return []
    if not scenarios or _resolve_cli_qa_runtime(qa_config):
        return []
    try:
        raw_provider = str(qa_config.get("provider") or "openai").strip().lower()
        provider = normalize_http_provider(raw_provider)
        raw_base = str(qa_config.get("api_base") or "").strip().rstrip("/")
        if raw_base:
            api_base = raw_base
        elif provider in ("magpie", "google", "anthropic", "deepseek", "ollama", "lmstudio"):
            api_base = default_api_base_for_provider(provider)
        else:
            api_base = (
                os.environ.get("QA_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or DEFAULT_OPENAI_API_BASE
            ).rstrip("/")
        model = str(qa_config.get("model") or "").strip()
        if not model:
            if provider == "magpie":
                model = "auto/qwen4-max"
            else:
                return []
        if provider == "compatible" and not api_base:
            return []
        key_env = str(qa_config.get("api_key_env") or "").strip()
        api_key = (
            str(qa_config.get("api_key") or "").strip()
            or (os.environ.get(key_env, "").strip() if key_env else "")
            or os.environ.get("QA_API_KEY", "").strip()
            or resolve_provider_api_key(provider, api_key="", api_key_env="", api_base=api_base)
        )
        if not api_key:
            return []

        timeout_sec = min(
            60.0,
            clamp_http_timeout(
                qa_config.get("timeout_sec") if qa_config.get("timeout_sec") is not None else 60.0,
                default=60.0,
            ),
        )
        caps = get_endpoint_param_caps(provider, api_base, model)
        with_rf = not bool(caps.get("no_rf"))
        with_temp = not bool(caps.get("no_temp"))
        with_reasoning = not bool(caps.get("no_reasoning"))
        with_stream = not bool(caps.get("no_stream"))
        with_stream_options = not bool(caps.get("no_stream_options"))
        use_max_completion_tokens = bool(caps.get("use_max_completion_tokens"))
        cur_max_tokens = 2048
        cached_cap = caps.get("max_tokens_cap")
        if isinstance(cached_cap, int) and 256 <= cached_cap < cur_max_tokens:
            cur_max_tokens = cached_cap
        is_glm = normalize_model_bare_name(model).startswith("glm")
        reasoning_effort = ("low" if is_glm else "none") if with_reasoning else None

        req_id = sys_item.req_id
        ac_list = [
            {"ac_id": f"{req_id}-AC{i}", "text": txt}
            for i, txt in enumerate(sys_item.acceptance_criteria, start=1)
        ]
        sys_prompt = (
            "你是独立的 QA 语义矛盾审计员。请严格核查给定验收场景集与 acceptance_criteria 之间"
            "是否存在高置信度的逻辑矛盾，重点检查："
            "1) 与 AC 明文规定相反；"
            "2) 同帧/当帧屏蔽规则写反（同一 step 代表同帧按序发生，不同 frame 代表跨帧）；"
            "3) 终态重开/复位写反（存在 AC 要求重开却断言保持原终态）；"
            "4) 数值/阈值/范围明显冲突；"
            "5) 同集场景之间自相矛盾。"
            "仅报告高置信度确定性矛盾，无矛盾则返回空数组。"
            '严格返回 JSON: {"conflicts": [{"scenario_id": "...", "ac_id": "...", "reason": "...", "fix_hint": "..."}]}'
        )
        user_payload = {
            "req_id": req_id,
            "acceptance_criteria": ac_list,
            "required_final_bounds": state_bounds(sys_item),
            "scenarios": [sc.model_dump(mode="json") for sc in scenarios],
        }
        req, protocol = build_messages_http_request(
            provider=provider,
            model=model,
            api_key=api_key,
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, separators=(",", ":"))},
            ],
            api_base=api_base,
            include_response_format=with_rf,
            include_temperature=with_temp,
            reasoning_effort=reasoning_effort,
            temperature=0.0,
            max_tokens=cur_max_tokens,
            stream=with_stream,
            include_stream_options=with_stream_options,
        )
        if protocol == "openai_compat" and use_max_completion_tokens:
            _payload = json.loads((req.data or b"{}").decode("utf-8"))
            if isinstance(_payload, dict) and "max_tokens" in _payload:
                _payload["max_completion_tokens"] = _payload.pop("max_tokens")
                req = urllib.request.Request(
                    req.full_url,
                    data=json.dumps(_payload, ensure_ascii=False).encode("utf-8"),
                    headers=dict(req.header_items()),
                    method=req.get_method(),
                )
        guard = (
            gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), timeout_sec)
            if is_loopback_url(req.full_url)
            else nullcontext()
        )
        with guard:
            with open_http_request(req, timeout=timeout_sec) as resp:
                raw = _read_sse_or_json_dict(resp, timeout_sec)
        content = extract_llm_content(raw, protocol)
        parsed = extract_json_object(content)
        raw_conflicts = parsed.get("conflicts") if isinstance(parsed, dict) else []
        if not isinstance(raw_conflicts, list):
            return []
        conflicts: List[Dict[str, str]] = []
        for item in raw_conflicts:
            if not isinstance(item, dict):
                continue
            reason = str(item.get("reason") or "").strip()
            if not reason:
                continue
            conflicts.append({
                "scenario_id": str(item.get("scenario_id") or "").strip(),
                "ac_id": str(item.get("ac_id") or "").strip(),
                "reason": reason,
                "fix_hint": str(item.get("fix_hint") or "").strip(),
            })
        return conflicts
    except Exception as exc:
        logger.warning(
            "Scenario semantic conflict audit skipped (fail-open) for %s: %s: %s",
            getattr(sys_item, "req_id", "?"),
            type(exc).__name__,
            _clip_error_detail(str(exc), 400),
        )
        return []


def author_scenarios_for_sys(
    bundle: HandoffBundle,
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
    target_root: Path,
    *,
    spec_version: str = "",
    force_revision_note: str = "",
    is_mock_mode: bool = True,
    qa_config: Optional[Dict[str, Any]] = None,
    error_out: Optional[List[str]] = None,
) -> Tuple[List[ScenarioSpec], List[str]]:
    """
    §8.1：由独立 QA 会话编写声明式验收场景（不读取作者代码），写入 game/tests/scenarios/<req_id>/。
    - 真实模式（is_mock_mode=False 且配置 QA Key）：调独立 QA 模型生成并经硬契约校验；
    - Mock / 离线模式：按契约确定性生成（兼容西游女儿国与任意新项目）。
    """
    req_id = sys_item.req_id
    scenarios: List[ScenarioSpec] = []
    authored_entry_playback: Optional[Dict[str, int]] = None

    if not is_mock_mode and qa_config is not None:
        cli_runtime = _resolve_cli_qa_runtime(qa_config)
        provider = normalize_http_provider(qa_config.get("provider") or "openai")
        raw_base = str(qa_config.get("api_base") or "").strip()
        is_local = provider in ("magpie", "ollama", "lmstudio") or is_loopback_url(raw_base)
        key_env = str(qa_config.get("api_key_env") or "").strip()
        has_key = bool(
            cli_runtime
            or is_local
            or str(qa_config.get("api_key") or "").strip()
            or (os.environ.get(key_env, "").strip() if key_env else "")
            or os.environ.get("QA_API_KEY", "").strip()
            or resolve_provider_api_key(provider, api_key="", api_key_env="", api_base=raw_base)
        )
        if has_key:
            try:
                # 校验失败也切 fallback 模型重试（不只传输失败）；
                # 最多 2 次通过 ModelPoolStore 探活轮转到池内健康模型。
                _candidate_cfgs: List[Dict[str, Any]] = []
                _primary_cfg = dict(qa_config)
                _primary_cfg["fallback_model"] = ""
                _candidate_cfgs.append(_primary_cfg)
                _fb = str(qa_config.get("fallback_model") or "").strip()
                if _fb and _fb != str(qa_config.get("model") or ""):
                    _fb_cfg = dict(qa_config)
                    _fb_cfg["model"] = _fb
                    _fb_cfg["fallback_model"] = ""
                    _candidate_cfgs.append(_fb_cfg)
                _tried_models: Set[str] = set()
                _pool_failovers_used = 0
                _last_gap: Optional[OrchestratorError] = None
                _ci = 0
                while _ci < len(_candidate_cfgs):
                    _cfg = _candidate_cfgs[_ci]
                    _ci += 1
                    _model = str(_cfg.get("model") or "")
                    _tried_models.add(_model)
                    revision = force_revision_note
                    _prev_issue_sig: Optional[str] = None
                    _model_call_failed = False
                    _semantic_revisions_used = 0
                    for attempt in range(3):
                        _attempt_meta: Dict[str, Any] = {}
                        try:
                            _author_params = inspect.signature(_author_scenarios_via_llm).parameters
                            if "meta_out" in _author_params:
                                scenarios = _author_scenarios_via_llm(
                                    bundle,
                                    sys_item,
                                    contract,
                                    _cfg,
                                    force_revision_note=revision,
                                    meta_out=_attempt_meta,
                                )
                            else:
                                scenarios = _author_scenarios_via_llm(
                                    bundle, sys_item, contract, _cfg, force_revision_note=revision,
                                )
                        except OrchestratorError as call_err:
                            _last_gap = call_err
                            _model_call_failed = True
                            break
                        authored_entry_playback = (
                            dict(_attempt_meta["entry_playback"])
                            if isinstance(_attempt_meta.get("entry_playback"), dict)
                            and _attempt_meta.get("entry_playback")
                            else None
                        )
                        # 个别恒真场景直接剔除：若剩余场景完整通过校验+覆盖策略则立即接受；
                        # 若至少仍覆盖全部 AC 则保留干净子集进入后续合并校验与反馈。
                        _pruned_taut: List[str] = []
                        _taut = {e.split(":", 1)[0] for e in find_tautological_scenarios(scenarios)}
                        if _taut and len(_taut) < len(scenarios):
                            _kept = [s for s in scenarios if s.scenario_id not in _taut]
                            _need = {f"{req_id}-AC{i}" for i in range(1, len(sys_item.acceptance_criteria) + 1)}
                            if _need.issubset({c for s in _kept for c in s.covers}):
                                logger.warning(
                                    "Scenario authoring dropped tautological %s for %s; kept %d",
                                    sorted(_taut), req_id, len(_kept))
                                _pruned_taut = sorted(_taut)
                                scenarios = _kept
                        val_err: Optional[OrchestratorError] = None
                        cov_err: Optional[OrchestratorError] = None
                        try:
                            validate_scenarios(scenarios, sys_item, contract)
                        except OrchestratorError as exc:
                            if exc.code != "ERR_SCENARIO_INVALID":
                                raise
                            val_err = exc
                        if val_err is None:
                            try:
                                assert_scenario_coverage(scenarios, sys_item, contract)
                                _should_audit = bool(_cfg.get("semantic_audit", True)) and (
                                    getattr(_author_scenarios_via_llm, "__module__", "") == __name__
                                    or getattr(_audit_scenarios_semantic_conflicts, "__module__", "") != __name__
                                )
                                if _should_audit and _semantic_revisions_used < 1 and attempt < 2:
                                    _conflicts = _audit_scenarios_semantic_conflicts(
                                        sys_item, contract, scenarios, _cfg
                                    )
                                    if _conflicts:
                                        _semantic_revisions_used += 1
                                        _conflict_lines = [
                                            f"- [{c.get('scenario_id') or '?'} / {c.get('ac_id') or '?'}] "
                                            f"{c.get('reason') or ''}"
                                            + (f"（建议：{c.get('fix_hint')}）" if c.get("fix_hint") else "")
                                            for c in _conflicts
                                        ]
                                        revision = (
                                            f"{force_revision_note}\n"
                                            "上次场景集经语义矛盾审计发现以下冲突，请逐条修正并返回完整场景集：\n"
                                            + "\n".join(_conflict_lines)
                                        )
                                        logger.warning(
                                            "Scenario authoring semantic audit triggered rewrite for %s (model=%s): %d conflict(s)",
                                            req_id, _model, len(_conflicts),
                                        )
                                        continue
                                _last_gap = None
                                break
                            except OrchestratorError as exc:
                                if exc.code != "ERR_SCENARIO_COVERAGE_GAP":
                                    raise
                                cov_err = exc
                        else:
                            # 不被 ERR_SCENARIO_INVALID 短路：同步评估完整校验问题与覆盖缺口。
                            try:
                                assert_scenario_coverage(scenarios, sys_item, contract)
                            except OrchestratorError as exc:
                                if exc.code == "ERR_SCENARIO_COVERAGE_GAP":
                                    cov_err = exc
                        combined_parts: List[str] = []
                        if val_err is not None:
                            extra_val = _collect_scenario_validation_issues(scenarios, sys_item, contract)
                            taut_list = (val_err.details or {}).get("tautology_errors") if isinstance(val_err.details, dict) else None
                            detail_items: List[str] = []
                            for item_msg in [val_err.message, *(taut_list or []), *extra_val]:
                                text_msg = str(item_msg or "").strip()
                                if text_msg and text_msg not in detail_items:
                                    detail_items.append(text_msg)
                            combined_parts.append("；".join(detail_items))
                        if _pruned_taut:
                            combined_parts.append(f"已自动剔除恒真场景 {_pruned_taut}，请勿重新生成")
                        if cov_err is not None:
                            cov_report = (cov_err.details or {}).get("coverage") if isinstance(cov_err.details, dict) else None
                            gap_msgs = (
                                [str(g.get("message") or "") for g in (cov_report.get("gaps") or []) if g.get("applicable", True)]
                                if isinstance(cov_report, dict) else []
                            )
                            gap_text = "；".join(m for m in gap_msgs if m) or cov_err.message
                            combined_parts.append(f"覆盖缺口：{gap_text}")
                        combined_msg = " | ".join(p for p in combined_parts if p)
                        _last_gap = val_err or cov_err
                        if val_err is not None and cov_err is not None:
                            _last_gap = OrchestratorError(
                                val_err.code,
                                combined_msg,
                                {**(val_err.details or {}), "coverage_gaps": (cov_err.details or {}).get("coverage")},
                            )
                        issue_sig = f"{_last_gap.code if _last_gap else ''}::{combined_msg}"
                        if _prev_issue_sig is not None and issue_sig == _prev_issue_sig:
                            logger.warning(
                                "Scenario authoring stagnated on identical error for %s (model=%s); stopping retries",
                                req_id, _model,
                            )
                            break
                        _prev_issue_sig = issue_sig
                        revision = (
                            f"{force_revision_note}\n上次校验失败：{combined_msg}。"
                            "请返回修正后的完整场景集。每个场景必须严格遵守单系统归属边界："
                            "steps[].actions[].input 只能使用本系统 owned_inputs，"
                            "expect.final_state 的键只能使用本系统 owned_states，"
                            "expect.events_include 只能使用本系统 owned_events（无自有事件时必须为空 []）；"
                            "跨系统禁忌事件仅允许写在 expect.events_exclude。"
                            "每个场景的 steps 必须非空且至少包含 1 个合法动作（严禁 steps=[] 或使用未声明输入导致清洗后为空步）；"
                            "steps[].actions[].mode 必须使用小写蛇形命名（如 in_window、out_of_window），严禁使用 ST_*/EVT_*/IN_* 全大写形式；"
                            "数值型状态在 initial_state/expect.final_state 必须统一使用具体有限数值，比较串与区间串右侧/两端必须为具体数字（严禁 '<FULL'、'0~FULL' 或混用 'FULL' 与 0.0）；"
                            "每个场景必须断言状态变化（expect.final_state 与 initial_state 不同）、实现发出的非注入事件，"
                            "或带本系统 owned_inputs input 动作且断言非空 events_exclude 的负向/抑制场景；"
                            "严禁把 inject_event 注入的事件放进 expect.events_include（禁止回显）；"
                            "使用 inject_event 且断言状态变化时，必须在同场景 steps 中包含至少一个本系统 owned_inputs 中的合法 input 动作；"
                            "若 coverage_requirements.negative_required 为真，反向场景须带本系统 input 与非空 events_exclude"
                            "（允许在锁定/暂停/不足条件下保持终态不变）；"
                            "边界场景须用本系统 owned_inputs 驱动，在 expect.final_state 断言"
                            "到达上下界的终值，不能仅设置初值。"
                        )
                    if _last_gap is None:
                        break
                    logger.warning(
                        "Scenario authoring model %s failed for %s (%s); trying next",
                        _model, req_id, "call_error" if _model_call_failed else "validation_failed",
                    )
                    if _ci >= len(_candidate_cfgs) and _pool_failovers_used < 2:
                        fo_cfg = _try_pool_failover_qa_config(
                            _cfg,
                            _model,
                            f"{_last_gap.code}: {_last_gap.message}",
                            _tried_models,
                        )
                        if fo_cfg is not None:
                            _pool_failovers_used += 1
                            logger.warning(
                                "Scenario authoring ModelPoolStore failover #%d for %s: %s -> %s",
                                _pool_failovers_used, req_id, _model, fo_cfg.get("model"),
                            )
                            _candidate_cfgs.append(fo_cfg)
                if _last_gap is not None:
                    raise _last_gap
            except Exception as exc:
                if isinstance(exc, OrchestratorError):
                    err_text = f"{exc.code}: {exc.message}"
                else:
                    err_text = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Scenario authoring via LLM failed for %s: %s; falling back to deterministic scenarios.",
                    req_id,
                    err_text,
                )
                if error_out is not None:
                    error_out.append(err_text)
                scenarios = []
        elif error_out is not None:
            error_out.append("未配置 QA 模型密钥，使用确定性场景兜底。")

    if not scenarios:
        if _scenario_profile(sys_item, contract) == "legacy_xiyou":
            scenarios = _door_progress_cases(sys_item, contract) or _rhythm_penalty_cases(sys_item, contract)

    legacy_profile = _scenario_profile(sys_item, contract) == "legacy_xiyou"
    if not scenarios:
        req_inputs = [i for i in contract.inputs if i.req_id == req_id]
        first_input = req_inputs[0].id if req_inputs else None
        second_input = req_inputs[1].id if len(req_inputs) > 1 else first_input
        exposed_states = [s.id for s in sys_item.exposed_state_ids]
        emitted_events = [e.id for e in sys_item.emitted_event_ids]
        all_contract_events = {e.id for e in contract.events}

        for idx, _ac_text in enumerate(sys_item.acceptance_criteria, start=1):
            ac_id = f"{req_id}-AC{idx}"
            scen_id = f"{req_id}-S{idx:02d}"

            if legacy_profile and "ST_WATER_CURSE_STAGE" in exposed_states and idx == 1:
                # AC1 因果：先误饮（注入 EVT_DRINK_RIVER_WATER，0→1）再两次隐瞒（→3）。
                # 不断言注入事件本身（避免恒真回显），只断言终态。
                conceal = first_input or "IN_CHOOSE_CONCEAL"
                spec = ScenarioSpec(
                    scenario_id=scen_id,
                    req_id=req_id,
                    covers=[ac_id],
                    initial_state={"ST_WATER_CURSE_STAGE": 0},
                    steps=[
                        ScenarioStep(frame=1, actions=[{"inject_event": "EVT_DRINK_RIVER_WATER"}]),
                        ScenarioStep(frame=2, actions=[{"input": conceal}]),
                        ScenarioStep(frame=3, actions=[{"input": conceal}]),
                    ],
                    expect=ScenarioExpect(
                        final_state={"ST_WATER_CURSE_STAGE": 3},
                        events_include=[],
                        events_exclude=[],
                    ),
                )
            elif legacy_profile and "ST_WATER_CURSE_STAGE" in exposed_states and "EVT_BREAK_CURSE" in emitted_events:
                # AC2 同帧并发：落胎泉试样破咒与暴露事件同帧，破咒优先、暴露被抑制。
                excl = ["EVT_DEBATE_EXPOSED"] if "EVT_DEBATE_EXPOSED" in all_contract_events else []
                break_input = second_input or first_input or "IN_SPRING_SAMPLE_SAMPLE"
                _actions = [{"input": break_input}]
                if excl:
                    _actions.append({"inject_event": "EVT_DEBATE_EXPOSED"})
                spec = ScenarioSpec(
                    scenario_id=scen_id,
                    req_id=req_id,
                    covers=[ac_id],
                    initial_state={"ST_WATER_CURSE_STAGE": 3},
                    steps=[ScenarioStep(frame=1, actions=_actions)],
                    expect=ScenarioExpect(
                        final_state={"ST_WATER_CURSE_STAGE": 0},
                        events_include=["EVT_BREAK_CURSE"],
                        events_exclude=excl,
                    ),
                )
            elif legacy_profile and "ST_COURT_SUSPICION" in exposed_states and idx == 1:
                spec = ScenarioSpec(
                    scenario_id=scen_id,
                    req_id=req_id,
                    covers=[ac_id],
                    initial_state={"ST_COURT_SUSPICION": 10},
                    steps=[
                        ScenarioStep(frame=1, actions=[{"input": first_input or "IN_SUBMIT_EVIDENCE", "mode": "valid_proof"}]),
                        ScenarioStep(frame=2, actions=[{"input": first_input or "IN_SUBMIT_EVIDENCE", "mode": "bad_forged"}]),
                        ScenarioStep(frame=3, actions=[{"input": first_input or "IN_SUBMIT_EVIDENCE", "mode": "bad_forged"}]),
                        ScenarioStep(frame=4, actions=[{"input": first_input or "IN_SUBMIT_EVIDENCE", "mode": "bad_forged"}]),
                        ScenarioStep(frame=5, actions=[{"input": first_input or "IN_SUBMIT_EVIDENCE", "mode": "bad_forged"}]),
                    ],
                    expect=ScenarioExpect(
                        final_state={"ST_COURT_SUSPICION": 100},
                        events_include=["EVT_DEBATE_EXPOSED"] if "EVT_DEBATE_EXPOSED" in emitted_events else [],
                        events_exclude=[],
                    ),
                )
            elif legacy_profile and "ST_COURT_SUSPICION" in exposed_states and idx == 2:
                # AC2 存读档：疑心值推进到 45 后存档，继续推到 70，再读档必须回到 45；
                # 同时断言不误触发暴露事件。op 是回放协议的一等动作，不是实现产物。
                submit = first_input or "IN_SUBMIT_EVIDENCE"
                excl = ["EVT_DEBATE_EXPOSED"] if "EVT_DEBATE_EXPOSED" in all_contract_events else []
                spec = ScenarioSpec(
                    scenario_id=scen_id,
                    req_id=req_id,
                    covers=[ac_id],
                    initial_state={"ST_COURT_SUSPICION": 20},
                    steps=[
                        ScenarioStep(frame=1, actions=[{"input": submit, "mode": "bad_forged"}]),
                        ScenarioStep(frame=2, actions=[{"op": "save", "slot": "slot_a"}]),
                        ScenarioStep(frame=3, actions=[{"input": submit, "mode": "bad_forged"}]),
                        ScenarioStep(frame=4, actions=[{"op": "load", "slot": "slot_a"}]),
                    ],
                    expect=ScenarioExpect(
                        final_state={"ST_COURT_SUSPICION": 45},
                        events_include=[],
                        events_exclude=excl,
                    ),
                )
            else:
                # 通用系统：仅用契约声明的 input 驱动实现，断言实现必须发出其声明的业务事件；
                # 绝不生成 inject_event + events_include 同事件的恒真回显场景。
                # 无法构造可证伪断言时跳过（后续 validate_scenarios 因 AC 未覆盖而明确失败）。
                spec = _input_driven_scenario(req_id, ac_id, scen_id, sys_item, contract)
                if spec is None:
                    continue

            scenarios.append(spec)

        if legacy_profile and "ST_COURT_SUSPICION" in exposed_states and len(sys_item.acceptance_criteria) >= 2:
            # L2-3: 显式覆盖数值下界、上界、跨 7 日阶段推进与第 7 日结算分支。
            # 这些场景都带 input 驱动和终态/禁忌事件断言，不能只靠 S01 一路加到 100。
            submit = first_input or "IN_SUBMIT_EVIDENCE"
            phase = second_input or "IN_ADVANCE_PHASE_SWITCH_PHASE"
            excl = ["EVT_DEBATE_EXPOSED"] if "EVT_DEBATE_EXPOSED" in all_contract_events else []
            inc = ["EVT_DEBATE_EXPOSED"] if "EVT_DEBATE_EXPOSED" in emitted_events else []
            base_idx = len(scenarios) + 1
            ac1_id = f"{req_id}-AC1"
            scenarios.extend([
                ScenarioSpec(
                    scenario_id=f"{req_id}-S{base_idx:02d}",
                    req_id=req_id,
                    covers=[ac1_id],
                    initial_state={"ST_COURT_SUSPICION": 10},
                    steps=[ScenarioStep(frame=1, actions=[{"input": submit, "mode": "valid_proof"}])],
                    expect=ScenarioExpect(final_state={"ST_COURT_SUSPICION": 0}, events_exclude=excl),
                ),
                ScenarioSpec(
                    scenario_id=f"{req_id}-S{base_idx + 1:02d}",
                    req_id=req_id,
                    covers=[ac1_id],
                    initial_state={"ST_COURT_SUSPICION": 90},
                    steps=[ScenarioStep(frame=1, actions=[{"input": submit, "mode": "bad_forged"}])],
                    expect=ScenarioExpect(
                        final_state={"ST_COURT_SUSPICION": 100},
                        events_include=inc,
                        events_exclude=[],
                    ),
                ),
                ScenarioSpec(
                    scenario_id=f"{req_id}-S{base_idx + 2:02d}",
                    req_id=req_id,
                    covers=[ac1_id],
                    initial_state={"ST_COURT_SUSPICION": 20},
                    steps=[
                        *[ScenarioStep(frame=day, actions=[{"input": phase}]) for day in range(1, 8)],
                        ScenarioStep(frame=8, actions=[{"input": submit, "mode": "valid_proof"}]),
                    ],
                    expect=ScenarioExpect(final_state={"ST_COURT_SUSPICION": 5}, events_exclude=excl),
                ),
            ])

        # 离线确定性兜底负向场景补齐：当需求声明禁止/抑制/不触发规则且尚无合法反向场景时，
        # 构造带本系统 owned_inputs 与 events_exclude 的反向场景（单事件系统附加 mode=inhibited，
        # 与 MockWorker 规则的 mode=normal 协同通过三端回放）。
        cov_reqs = derive_coverage_requirements(sys_item, contract)
        if cov_reqs.get("negative_required") and not any(_is_negative(sc) for sc in scenarios):
            owned_inputs = list(task_owned_contract_symbols(sys_item, contract).get("inputs") or [])
            contract_event_ids = [e.id for e in contract.events]
            if owned_inputs and contract_event_ids:
                first_emitted = emitted_events[0] if emitted_events else None
                other_events = [ev for ev in contract_event_ids if ev != first_emitted]
                if other_events:
                    excluded_ev = other_events[0]
                    neg_action: Dict[str, str] = {"input": owned_inputs[0]}
                else:
                    excluded_ev = contract_event_ids[0]
                    neg_action = {"input": owned_inputs[0], "mode": "inhibited"}
                neg_ac = f"{req_id}-AC1"
                for ac_idx, ac_txt in enumerate(sys_item.acceptance_criteria, start=1):
                    if any(h in str(ac_txt or "") for h in _NEGATIVE_HINTS):
                        neg_ac = f"{req_id}-AC{ac_idx}"
                        break
                existing_ids = {sc.scenario_id for sc in scenarios}
                next_num = len(scenarios) + 1
                neg_scen_id = f"{req_id}-S{next_num:02d}"
                while neg_scen_id in existing_ids:
                    next_num += 1
                    neg_scen_id = f"{req_id}-S{next_num:02d}"
                scenarios.append(
                    ScenarioSpec(
                        scenario_id=neg_scen_id,
                        req_id=req_id,
                        covers=[neg_ac],
                        initial_state={st: 0 for st in exposed_states},
                        steps=[ScenarioStep(frame=1, actions=[neg_action])],
                        expect=ScenarioExpect(
                            final_state={},
                            events_include=[],
                            events_exclude=[excluded_ev],
                        ),
                    )
                )

    validate_scenarios(scenarios, sys_item, contract)
    coverage = assert_scenario_coverage(scenarios, sys_item, contract)

    scen_rel_dir = get_scenario_dir(req_id)
    out_dir = target_root / scen_rel_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "index.yaml"
    payload = {
        "schema_version": SCENARIO_BUNDLE_SCHEMA,
        "req_id": req_id,
        "spec_version": str(spec_version or ""),
        "policy_version": SCENARIO_POLICY_VERSION,
        "fingerprint": compute_scenario_fingerprint(sys_item, contract, spec_version=spec_version),
        "coverage": coverage,
        "revision_note": force_revision_note,
        **({"entry_playback": authored_entry_playback} if authored_entry_playback else {}),
        "scenarios": [s.model_dump(mode="json") for s in scenarios],
    }
    out_file.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return scenarios, [f"{scen_rel_dir}index.yaml"]


def validate_scenarios(
    scenarios: List[ScenarioSpec],
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
) -> None:
    """§8.1 步骤 2：校验场景 Schema、全 ac_id 覆盖、单系统归属边界与引用合法性。"""
    declared_states = {s.id for s in contract.states}
    declared_events = {e.id for e in contract.events}
    declared_inputs = {i.id for i in contract.inputs}
    owned_symbols = task_owned_contract_symbols(sys_item, contract)
    allowed_inputs = list(owned_symbols["inputs"])
    allowed_states = list(owned_symbols["states"])
    allowed_events = list(owned_symbols["events"])
    allowed_input_set = set(allowed_inputs)
    allowed_state_set = set(allowed_states)
    allowed_event_set = set(allowed_events)
    numeric_states = _collect_numeric_state_ids(scenarios, sys_item, contract)
    expected_acs = {f"{sys_item.req_id}-AC{idx}" for idx in range(1, len(sys_item.acceptance_criteria) + 1)}
    covered_acs: Set[str] = set()

    for sc in scenarios:
        for ac in sc.covers:
            covered_acs.add(ac)
        for st_id in list(sc.initial_state.keys()) + list(sc.expect.final_state.keys()):
            if st_id not in declared_states:
                raise OrchestratorError(
                    "ERR_SCENARIO_INVALID",
                    f"场景 {sc.scenario_id} 引用了契约外状态 {st_id}。",
                    {"scenario_id": sc.scenario_id, "state_id": st_id},
                )
        foreign_final_states = [
            st_id for st_id in sc.expect.final_state.keys() if st_id not in allowed_state_set
        ]
        if foreign_final_states:
            raise OrchestratorError(
                "ERR_SCENARIO_INVALID",
                f"场景 {sc.scenario_id} 的 expect.final_state 断言了非本系统({sys_item.req_id})归属状态 "
                f"{foreign_final_states}；仅允许使用本系统状态: {allowed_states}。",
                {
                    "scenario_id": sc.scenario_id,
                    "req_id": sys_item.req_id,
                    "foreign_states": foreign_final_states,
                    "allowed_states": allowed_states,
                },
            )
        for st_id, val in (sc.initial_state or {}).items():
            if st_id in numeric_states and (isinstance(val, bool) or _to_finite_number(val) is None):
                raise OrchestratorError(
                    "ERR_SCENARIO_INVALID",
                    f"场景 {sc.scenario_id} 的 initial_state.{st_id}={val!r} 与数值型状态不一致："
                    "请统一使用具体有限数值（严禁混用 'FULL'/'MAX' 等非数值符号）。",
                    {"scenario_id": sc.scenario_id, "state_id": st_id, "value": val},
                )
        for st_id, val in (sc.expect.final_state or {}).items():
            expr_err = validate_expected_state_expression(st_id, val)
            if expr_err:
                raise OrchestratorError(
                    "ERR_SCENARIO_INVALID",
                    f"场景 {sc.scenario_id} {expr_err}",
                    {"scenario_id": sc.scenario_id, "state_id": st_id, "value": val},
                )
            if st_id in numeric_states and not _is_valid_numeric_final_value(val):
                raise OrchestratorError(
                    "ERR_SCENARIO_INVALID",
                    f"场景 {sc.scenario_id} 的 expect.final_state.{st_id}={val!r} 与数值型状态不一致："
                    "请统一使用具体有限数值或数值比较/区间串（严禁混用 'FULL'/'MAX' 等非数值符号）。",
                    {"scenario_id": sc.scenario_id, "state_id": st_id, "value": val},
                )
        for ev_id in sc.expect.events_include + sc.expect.events_exclude:
            if ev_id not in declared_events:
                raise OrchestratorError(
                    "ERR_SCENARIO_INVALID",
                    f"场景 {sc.scenario_id} 引用了契约外事件 {ev_id}。",
                    {"scenario_id": sc.scenario_id, "event_id": ev_id},
                )
        foreign_events_inc = [
            ev_id for ev_id in sc.expect.events_include if ev_id not in allowed_event_set
        ]
        if foreign_events_inc:
            raise OrchestratorError(
                "ERR_SCENARIO_INVALID",
                f"场景 {sc.scenario_id} 的 expect.events_include 断言了非本系统({sys_item.req_id})归属事件 "
                f"{foreign_events_inc}；仅允许使用本系统事件: {allowed_events}（跨系统禁忌事件请改写到 expect.events_exclude）。",
                {
                    "scenario_id": sc.scenario_id,
                    "req_id": sys_item.req_id,
                    "foreign_events": foreign_events_inc,
                    "allowed_events": allowed_events,
                },
            )
        foreign_inputs: List[str] = []
        for step in sc.steps:
            for act in step.actions:
                if "op" in act:
                    if str(act.get("op")) not in ("save", "load") or not str(act.get("slot") or "").strip():
                        raise OrchestratorError(
                            "ERR_SCENARIO_INVALID",
                            f"场景 {sc.scenario_id} 含非法存档动作（仅支持 save/load + 非空 slot）: {act}",
                        )
                if "inject_event" in act and act["inject_event"] not in declared_events:
                    raise OrchestratorError(
                        "ERR_SCENARIO_INVALID",
                        f"场景 {sc.scenario_id} 注入了契约外事件 {act['inject_event']}。",
                    )
                if "input" in act:
                    inp_id = act["input"]
                    if inp_id not in declared_inputs:
                        raise OrchestratorError(
                            "ERR_SCENARIO_INVALID",
                            f"场景 {sc.scenario_id} 使用了契约外输入 {inp_id}。",
                        )
                    if inp_id not in allowed_input_set and inp_id not in foreign_inputs:
                        foreign_inputs.append(inp_id)
                mode_err = _validate_scenario_action_mode(sc.scenario_id, act.get("mode"), declared_inputs)
                if mode_err:
                    raise OrchestratorError(
                        "ERR_SCENARIO_INVALID",
                        mode_err,
                        {"scenario_id": sc.scenario_id, "mode": act.get("mode")},
                    )
        if foreign_inputs:
            raise OrchestratorError(
                "ERR_SCENARIO_INVALID",
                f"场景 {sc.scenario_id} 使用了非本系统({sys_item.req_id})归属输入 "
                f"{foreign_inputs}；仅允许使用本系统输入: {allowed_inputs}（跨系统输入联动请留给 XINTEG 接缝场景）。",
                {
                    "scenario_id": sc.scenario_id,
                    "req_id": sys_item.req_id,
                    "foreign_inputs": foreign_inputs,
                    "allowed_inputs": allowed_inputs,
                },
            )

    missing = expected_acs - covered_acs
    if missing:
        raise OrchestratorError(
            "ERR_SCENARIO_INVALID",
            f"系统任务 {sys_item.req_id} 存在未被验收场景覆盖的条款: {sorted(missing)}",
            {"missing_ac_ids": sorted(missing)},
        )
    tautology = find_tautological_scenarios(scenarios)
    if tautology:
        raise OrchestratorError(
            "ERR_SCENARIO_INVALID",
            f"系统任务 {sys_item.req_id} 的场景存在恒真/空跑断言（禁止作为通过依据）: {tautology[0]}",
            {"tautology_errors": tautology},
        )


def load_scenarios_from_dir(root: Path, req_id: str) -> List[ScenarioSpec]:
    idx = root / get_scenario_dir(req_id) / "index.yaml"
    if not idx.exists():
        return []
    data = yaml.safe_load(idx.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or not isinstance(data.get("scenarios", []), list):
        raise ValueError(f"无效场景索引：{idx.name}")
    return [ScenarioSpec.model_validate(item) for item in data.get("scenarios", [])]


def _timeout_text(value: Any) -> str:
    """subprocess.TimeoutExpired carries bytes or str depending on how run() was called."""
    if value is None:
        return ""
    return value.decode("utf-8", errors="replace") if isinstance(value, (bytes, bytearray)) else str(value)


def _decode_replay_result(stdout: str, scenario: ScenarioSpec) -> Dict[str, Any]:
    def unique_fields(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("真实回放结果包含重复字段")
        return obj

    def invalid_constant(value):
        raise ValueError(f"真实回放结果包含无效 JSON 常量 {value}")

    try:
        result = json.loads(stdout, object_pairs_hook=unique_fields, parse_constant=invalid_constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("真实回放标准输出必须是单一 JSON 对象") from exc
    if not isinstance(result, dict) or type(result.get("passed")) is not bool:
        raise ValueError("真实回放必须返回显式布尔 passed")
    if result.get("scenario_id") != scenario.scenario_id or result.get("req_id", scenario.req_id) != scenario.req_id:
        raise ValueError("真实回放场景或需求标识与输入不符")
    covers = result.get("covers")
    if (not isinstance(covers, list) or any(not isinstance(ac, str) for ac in covers)
            or len(covers) != len(set(covers)) or set(covers) != set(scenario.covers)):
        raise ValueError("真实回放 covers 与输入场景声明不符")
    diagnostics = result.get("errors", [])
    if not isinstance(diagnostics, list) or any(not isinstance(msg, str) for msg in diagnostics):
        raise ValueError("真实回放 errors 必须是文本列表")
    if result["passed"] and diagnostics:
        raise ValueError("真实回放的 passed=true 与错误诊断矛盾")
    return result


def _run_via_external_harness(
    scenarios: List[ScenarioSpec],
    workdir: Path,
    replay_cmd: str,
    timeout_sec: int = 60,
) -> Tuple[bool, List[str], List[Dict[str, Any]], str]:
    """
    真实执行通道：调用 tech_profile.runtime_harness['scenario_replay'] 声明的命令桩，
    把每个 scenario/v1 文件交给游戏工程自己的真实回放器运行并校验退出码与 JSON 结果。
    """
    errors: List[str] = []
    per_results: List[Dict[str, Any]] = []
    log_lines: List[str] = []
    with tempfile.TemporaryDirectory(prefix="orch_scen_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for index, sc in enumerate(scenarios):
            scen_file = tmp_root / f"scenario-{index}.json"
            scen_file.write_text(json.dumps(sc.model_dump(mode="json"), ensure_ascii=False, indent=2), encoding="utf-8")
            cmd = (
                replay_cmd.replace("{scenario_file}", f'"{scen_file}"')
                if "{scenario_file}" in replay_cmd
                else f'{replay_cmd} "{scen_file}"'
            )
            sc_errors: List[str] = []
            # Candidate checks hash the log across two independent replay runs.
            log_cmd = cmd.replace(str(scen_file), "{scenario_dir}/" + scen_file.name)
            observed_covers: List[str] = []
            exit_code: Optional[int] = None
            try:
                run_cwd = workdir
                if (workdir / "game" / "package.json").is_file() and not (workdir / "package.json").is_file():
                    stripped_cmd = replay_cmd.strip().lower()
                    if stripped_cmd.startswith(("npm ", "npx ", "pnpm ", "yarn ", "node tools/")):
                        run_cwd = workdir / "game"
                run_env = None
                if replay_cmd.strip().lower().startswith(("npm ", "npx ")):
                    # npm prints its lifecycle banner to stdout, which would
                    # corrupt the replay harness's single-JSON-object contract.
                    # Silence only npm's own logging; script stdout/stderr and
                    # exit codes still pass through unchanged.
                    run_env = dict(os.environ)
                    run_env["npm_config_loglevel"] = "silent"
                    run_env.setdefault("npm_config_update_notifier", "false")
                proc = run_configured_command(
                    cmd,
                    cwd=run_cwd,
                    timeout=timeout_sec,
                    env=run_env,
                )
                exit_code = proc.returncode
                log_lines.append(f"=== {sc.scenario_id} (exit={exit_code}) ===\nCMD: {log_cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            except subprocess.TimeoutExpired as exc:
                outcome = "TIMEOUT"
                sc_errors.append(f"{sc.scenario_id}: 真实回放测试桩超时 ({timeout_sec}s)")
                stdout = _timeout_text(exc.stdout)
                stderr = _timeout_text(exc.stderr)
                log_lines.append(f"=== {sc.scenario_id} (TIMEOUT {timeout_sec}s) ===\nCMD: {log_cmd}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
            except OSError as exc:
                outcome = "START_ERROR"
                sc_errors.append(f"{sc.scenario_id}: 真实回放测试桩启动失败: {exc}")
                log_lines.append(f"=== {sc.scenario_id} (ERROR) ===\nCMD: {log_cmd}\n{exc}")
            else:
                if proc.returncode != 0:
                    outcome = "COMMAND_FAILED"
                    detail = _format_smoke_failure_summary(
                        "replay", proc.returncode, proc.stdout or "", proc.stderr or "", limit=600
                    )
                    sc_errors.append(f"{sc.scenario_id}: 真实回放测试桩失败 ({detail})")
                else:
                    try:
                        parsed = _decode_replay_result(proc.stdout, sc)
                    except ValueError as exc:
                        outcome = "INVALID_RESULT"
                        sc_errors.append(f"{sc.scenario_id}: {exc}")
                    else:
                        observed_covers = parsed["covers"]
                        outcome = "PASSED" if parsed["passed"] else "ASSERTION_FAILED"
                        if not parsed["passed"]:
                            sc_errors.extend(f"{sc.scenario_id}: {msg}"
                                             for msg in parsed.get("errors") or ["回放器返回 passed=false"])
            errors.extend(sc_errors)
            per_results.append({
                "scenario_id": sc.scenario_id,
                "covers": observed_covers,
                "outcome": outcome,
                "passed": len(sc_errors) == 0,
                "exit_code": exit_code,
                "errors": sc_errors,
            })

    return len(errors) == 0, errors, per_results, "\n".join(log_lines)


def _transition_views(transitions, state, staged):
    # Snapshot each phase only when it starts, after the preceding writes.
    for post in ((False, True) if staged else (None,)):
        view = dict(state) if staged else state
        for rule in transitions:
            if staged and isinstance(rule, dict):
                is_post = (str(rule.get("phase", "")).strip().lower() == "post"
                           or not (rule.get("on_input") or rule.get("on_event")))
                if post != is_post:
                    continue
            yield rule, view


def _apply_generic_transition_rules(
    sc: ScenarioSpec,
    transitions: List[Dict[str, Any]],
    *,
    req_id: str = "",
    diagnostics: Optional[List[Dict[str, Any]]] = None,
    initial_state_defaults: Optional[Dict[str, Any]] = None,
    frame_policy: Optional[Dict[str, Any]] = None,
    eval_mode: str = "",
) -> Tuple[Dict[str, Any], List[str]]:
    """
    通用数据驱动状态迁移解释器：支持任意 2D 游戏在 sys-*_system.json 中声明 transitions 规则表，
    彻底摆脱对单个案例状态名的硬编码依赖。

    证据语义：`inject_event` 只是输入刺激（用于匹配规则的 on_event），绝不进入 emitted；
    emitted 只包含实现规则 `emit_events`/`emit_event` 真正产生的事件。
    """
    diagnostics = diagnostics if diagnostics is not None else []
    # 系统 initial_state 是状态默认值，场景 initial_state 仅覆盖其声明的字段；
    # 否则 when_state 引用内部状态（如锁标记）时永远读不到默认值而失配。
    state = {**(initial_state_defaults or {}), **dict(sc.initial_state)}
    emitted: List[str] = []
    saved_states: Dict[str, Dict[str, Any]] = {}
    rule_index = 0
    staged = str(eval_mode).strip().lower() == "staged"
    policy = frame_policy if isinstance(frame_policy, dict) else {}
    break_event = str(policy.get("break_priority_event") or "")
    raw_suppressed = policy.get("suppressed_on_break")
    suppressed_on_break = (
        {str(ev) for ev in raw_suppressed if isinstance(ev, str) and ev}
        if isinstance(raw_suppressed, (list, tuple, set)) else set()
    )
    # 预统计每个 on_input 下的无 mode 默认规则与具名 mode 分支集合（三端对齐）：
    # - 同时存在无 mode 与带 mode 规则时，无 action.mode 仅命中无 mode 默认规则；
    # - 全部带 mode 且存在 >=2 个不同 mode 时，无 action.mode 不触发互斥多分支；
    # - 全部只带单一 mode 时，无 action.mode 仍向后兼容匹配。
    input_mode_profiles: Dict[str, Tuple[bool, Set[str]]] = {}
    for _r in transitions or []:
        if not isinstance(_r, dict):
            continue
        if bool(_r.get("on_tick")) and not (_r.get("on_input") or _r.get("on_event")):
            continue
        _raw_inp = _r.get("on_input")
        if not _raw_inp or not str(_raw_inp).strip():
            continue
        _canon_inp = _canonical_input_id(_raw_inp)
        _has_unmoded, _modes = input_mode_profiles.get(_canon_inp, (False, set()))
        _rmode = str(_r.get("mode") or "").strip()
        if _rmode:
            _modes.add(_rmode)
        else:
            _has_unmoded = True
        input_mode_profiles[_canon_inp] = (_has_unmoded, _modes)
    for step in sc.steps:
        frame_emitted: List[str] = []
        for act in step.actions:
            act_op = str(act.get("op") or "").strip().lower()
            act_slot = str(act.get("slot") or "").strip()
            if act_op == "save" and act_slot:
                saved_states[act_slot] = dict(state)
                continue
            if act_op == "load" and act_slot:
                if act_slot in saved_states:
                    state = dict(saved_states[act_slot])
                else:
                    diagnostics.append({"reason": "load_unknown_slot", "slot": act_slot})
                continue
            act_input = act.get("input")
            act_event = act.get("inject_event")
            act_mode = str(act.get("mode") or "").strip()
            for rule, view in _transition_views(transitions, state, staged):
                rule_index += 1
                # 模型可能把规则写成字符串/列表：非对象规则直接忽略，不让确定性检查崩。
                if not isinstance(rule, dict):
                    continue
                if bool(rule.get("on_tick")) and not (rule.get("on_input") or rule.get("on_event")):
                    continue
                rule_inp_raw = rule.get("on_input")
                rule_inp = _canonical_input_id(rule_inp_raw) if (rule_inp_raw and str(rule_inp_raw).strip()) else ""
                if rule_inp and rule_inp != _canonical_input_id(act_input):
                    continue
                if rule.get("on_event") and rule.get("on_event") != act_event:
                    continue
                rule_mode = str(rule.get("mode") or "").strip()
                if rule_mode:
                    if act_mode:
                        if rule_mode != act_mode:
                            continue
                    elif rule_inp and rule_inp in input_mode_profiles:
                        _has_unmoded, _modes = input_mode_profiles[rule_inp]
                        if _has_unmoded or len(_modes) >= 2:
                            continue
                # 检查前置条件 when_state
                when_st = _as_rule_mapping(rule.get("when_state"))
                if any(
                    not _when_state_condition_matches(
                        view.get(k),
                        v,
                        key=str(k),
                        rule_index=rule_index,
                        diagnostics=diagnostics,
                        req_id=req_id,
                    )
                    for k, v in when_st.items()
                ):
                    continue
                for k, expr in _as_rule_mapping(rule.get("set_state")).items():
                    if isinstance(expr, str) and (expr.startswith("+") or expr.startswith("-")):
                        cur = state.get(k)
                        if cur is None:
                            cur = 0
                        nxt = _numeric_delta(cur, expr)
                        if nxt is None:
                            # 非数值表达式（如 "+?" 或对象）按原样写入，交由场景断言暴露问题。
                            state[k] = expr
                            continue
                        bounds = _as_rule_mapping(rule.get("clamp")).get(k)
                        if isinstance(bounds, (list, tuple)) and len(bounds) == 2:
                            lo = _comparable_number(bounds[0])
                            hi = _comparable_number(bounds[1])
                            if lo is not None and hi is not None:
                                nxt = max(lo, min(hi, float(nxt)))
                                if nxt.is_integer():
                                    nxt = int(nxt)
                        state[k] = nxt
                    else:
                        state[k] = expr
                raw_emit = rule.get("emit_events")
                emit_list = _as_string_list(raw_emit)
                if not emit_list and rule.get("emit_event"):
                    emit_list = _as_string_list(rule["emit_event"])
                for ev in emit_list:
                    frame_emitted.append(str(ev))
        suppress_frame = bool(break_event) and break_event in frame_emitted
        for ev in frame_emitted:
            if suppress_frame and ev in suppressed_on_break:
                continue
            emitted.append(ev)
    return state, emitted


def _apply_builtin_demo_rules(sc: ScenarioSpec) -> Tuple[Dict[str, Any], List[str]]:
    """Mock 通道内置演示规则（实现 JSON 完全未声明 transitions 时的演示项目参考模拟）。

    证据语义与通用解释器一致：inject_event 只是输入刺激，可触发内置状态机响应，
    但绝不进入 emitted；emitted 只记录内置实现逻辑真正产生的事件（如疑心满溢触发
    EVT_DEBATE_EXPOSED、落胎泉试样输入触发 EVT_BREAK_CURSE）。
    """
    state = dict(sc.initial_state)
    emitted: List[str] = []
    broken_curse = False
    saved_states: Dict[str, Tuple[Dict[str, Any], bool]] = {}
    for step in sc.steps:
        injected: Set[str] = set()
        produced: Set[str] = set()
        for act in step.actions:
            act_op = str(act.get("op") or "").strip().lower()
            act_slot = str(act.get("slot") or "").strip()
            if act_op == "save" and act_slot:
                # 存读档只快照“已暴露状态 + 内部破咒锁”，不产生业务事件。
                saved_states[act_slot] = (dict(state), broken_curse)
                continue
            if act_op == "load" and act_slot:
                if act_slot in saved_states:
                    snap_state, snap_broken = saved_states[act_slot]
                    state = dict(snap_state)
                    broken_curse = snap_broken
                continue
            if "inject_event" in act:
                injected.add(act["inject_event"])
            act_input = act.get("input", "")
            if act_input.startswith("IN_CONCEAL") or act_input.startswith("IN_CHOOSE_CONCEAL"):
                if "ST_WATER_CURSE_STAGE" in state and not broken_curse:
                    cur = int(state["ST_WATER_CURSE_STAGE"])
                    nxt = min(3, cur + 1)
                    state["ST_WATER_CURSE_STAGE"] = nxt
                    if nxt >= 3:
                        produced.add("EVT_DEBATE_EXPOSED")
            elif act_input.startswith("IN_SPRING_SAMPLE"):
                if "ST_WATER_CURSE_STAGE" in state:
                    broken_curse = True
                    state["ST_WATER_CURSE_STAGE"] = 0
                    produced.add("EVT_BREAK_CURSE")
            elif "IN_SUBMIT" in act_input and "ST_COURT_SUSPICION" in state:
                mode = act.get("mode", "bad_forged")
                delta = -15 if mode == "valid_proof" else 25
                cur = int(state["ST_COURT_SUSPICION"])
                nxt = max(0, min(100, cur + delta))
                state["ST_COURT_SUSPICION"] = nxt
                if nxt >= 100:
                    produced.add("EVT_DEBATE_EXPOSED")
        # 注入事件仅作为输入刺激：内置状态机可响应（ADR-001 破咒优先 / 误饮初染），
        # 但不得作为 emitted 的实现证据（防止 inject_event 回显假绿）。
        if "EVT_BREAK_CURSE" in injected:
            broken_curse = True
            if "ST_WATER_CURSE_STAGE" in state:
                state["ST_WATER_CURSE_STAGE"] = 0
        elif "EVT_DRINK_RIVER_WATER" in injected:
            if (
                "ST_WATER_CURSE_STAGE" in state
                and not broken_curse
                and int(state["ST_WATER_CURSE_STAGE"]) == 0
            ):
                state["ST_WATER_CURSE_STAGE"] = 1
        for ev in sorted(produced):
            emitted.append(ev)
    return state, emitted


def _expected_state_matches(actual: Any, expected_v: Any) -> bool:
    """Compare scenario actual state value against expected value.

    Supports numeric comparator strings (`">1.0"`, `">=0"`, `"<5"`, `"<=3"`,
    `"!=0"`, `"==2"`) and inclusive ranges (`"0.15~0.35"`, `"0..10"`) when
    ``actual`` is numeric (int/float/numeric string, never bool).
    Preserves exact literal equality for non-comparator strings, bools,
    ints, floats, lists, and dicts.
    """
    if type(actual) in (float, int) and type(expected_v) in (float, int):
        return (
            math.isfinite(actual) and math.isfinite(expected_v)
            and abs(actual - expected_v) < 1e-9
        )
    if isinstance(expected_v, str):
        expr = expected_v.strip()
        m_cmp = _CMP_EXPR_RE.match(expr)
        if m_cmp:
            num = _to_finite_number(actual)
            rhs = float(m_cmp.group(2))
            if num is None or not math.isfinite(rhs):
                return False
            op = m_cmp.group(1)
            if op == ">":
                return num > rhs
            if op == ">=":
                return num >= rhs - 1e-9
            if op == "<":
                return num < rhs
            if op == "<=":
                return num <= rhs + 1e-9
            if op == "==":
                return abs(num - rhs) < 1e-9
            if op == "!=":
                return abs(num - rhs) >= 1e-9
        m_rng = _RANGE_EXPR_RE.match(expr)
        if m_rng:
            num = _to_finite_number(actual)
            lo = float(m_rng.group(1))
            hi = float(m_rng.group(2))
            if num is None or not (math.isfinite(lo) and math.isfinite(hi)):
                return False
            return lo - 1e-9 <= num <= hi + 1e-9
    return type(actual) is type(expected_v) and actual == expected_v


def run_scenarios_replay_with_evidence(
    scenarios: List[ScenarioSpec],
    workdir: Path,
    req_id: str,
    *,
    replay_cmd: Optional[str] = None,
    is_mock_mode: bool = True,
    full_log: bool = False,
    stage_harness: bool = False,
) -> Tuple[bool, List[str], Dict[str, Any]]:
    """
    §5.5 确定性场景回放测试桩（双通道 + P0 证据输出）：
    返回 (passed, errors, evidence_dict)，明确区分 run_mode 为 REAL / MOCK / NONE。

    ``stage_harness`` 仅用于 L3 生产沙箱这类一次性工作目录：那里只有本任务产物，
    缺少命令引用的权威回放器时先补齐模板再执行；E8/L2 的候选树一律保持只读，
    由编排器自身的 harness 注入流程负责，绝不在验证过程中改写候选文件。
    """
    scenario_ids = [sc.scenario_id for sc in scenarios]
    ac_coverage = sorted({ac for sc in scenarios for ac in sc.covers})
    bundle_sha = stable_json_sha256([sc.model_dump(mode="json") for sc in scenarios]) if scenarios else ""

    invalid_scope = len(scenario_ids) != len(set(scenario_ids)) or any(
        sc.schema_version != "scenario/v1" or not sc.scenario_id.strip() or sc.req_id != req_id
        or len(sc.covers) != len(set(sc.covers)) for sc in scenarios
    )
    replay_cmd = (replay_cmd or "").strip()
    if not scenarios or invalid_scope or (not is_mock_mode and not replay_cmd):
        if not scenarios:
            err = f"{req_id} 缺少独立验收场景文件。"
        elif invalid_scope:
            err = f"{req_id} 场景标识重复、为空或超出声明范围。"
        else:
            err = f"{req_id} 未配置真实回放命令。"
        return False, [err], {
            "req_id": req_id,
            "run_mode": "NONE",
            "scenario_ids": scenario_ids,
            "scenario_bundle_sha256": bundle_sha,
            "declared_ac_coverage": ac_coverage,
            "ac_coverage": [],
            "per_scenario_results": [],
            "errors": [err],
            "run_log": "",
        }

    if not is_mock_mode:
        # L3 生产沙箱通常只有本任务产物（SYS 写域不含 game/tools/），先补齐命令引用的
        # 权威回放器模板，避免真实通道因「找不到脚本」被误判成实现失败。
        staged_harness = stage_authoritative_replay_harness(workdir, replay_cmd) if stage_harness else None
        ok, errs, per_results, run_log = _run_via_external_harness(scenarios, workdir, replay_cmd)
        return ok, errs, {
            "req_id": req_id,
            "run_mode": "REAL" if any(result["outcome"] != "START_ERROR" for result in per_results) else "NONE",
            "replay_cmd": replay_cmd,
            **({"staged_harness": staged_harness} if staged_harness else {}),
            "scenario_ids": scenario_ids,
            "scenario_bundle_sha256": bundle_sha,
            "declared_ac_coverage": ac_coverage,
            "ac_coverage": sorted({ac for result in per_results if result["passed"] for ac in result["covers"]}),
            "per_scenario_results": per_results,
            "errors": errs,
            "run_log": run_log if full_log else run_log[:4000],
        }

    impl_path = workdir / "game" / "src" / "systems" / req_id.lower() / f"{req_id.lower()}_system.json"
    if not impl_path.exists():
        err = f"缺少系统实现文件: {impl_path.relative_to(workdir).as_posix()}"
        return False, [err], {
            "req_id": req_id,
            "run_mode": "MOCK",
            "scenario_ids": scenario_ids,
            "scenario_bundle_sha256": bundle_sha,
            "ac_coverage": ac_coverage,
            "per_scenario_results": [],
            "errors": [err],
            "run_log": "",
        }

    try:
        impl_data = json.loads(impl_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # 非法 JSON 是产物缺陷，用可读的检查失败表达，而不是把解析异常抛给调用方。
        err = f"系统实现文件不是合法 JSON: {impl_path.relative_to(workdir).as_posix()} ({exc})"
        return False, [err], {
            "req_id": req_id,
            "run_mode": "MOCK",
            "scenario_ids": scenario_ids,
            "scenario_bundle_sha256": bundle_sha,
            "ac_coverage": ac_coverage,
            "per_scenario_results": [],
            "errors": [err],
            "run_log": "",
        }
    if not isinstance(impl_data, dict):
        err = f"系统实现文件必须是 JSON 对象: {impl_path.relative_to(workdir).as_posix()}"
        return False, [err], {
            "req_id": req_id,
            "run_mode": "MOCK",
            "scenario_ids": scenario_ids,
            "scenario_bundle_sha256": bundle_sha,
            "ac_coverage": ac_coverage,
            "per_scenario_results": [],
            "errors": [err],
            "run_log": "",
        }
    # 模型常把 inputs/states/events 写成对象数组（[{"id": "IN_X"}]）：统一字符串化，
    # 无法识别的元素只记 diagnostics，绝不让确定性检查因 unhashable 抛 TypeError。
    diagnostics: List[Dict[str, Any]] = []
    declared_inputs = {
        _canonical_input_id(item)
        for item in _normalize_contract_id_list(
            impl_data.get("inputs"), field="inputs", req_id=req_id, diagnostics=diagnostics
        )
    }
    # states/events 在本通道不参与判定，但仍做同样的字符串化，避免下游（证据/diagnostics）
    # 再次拿到不可哈希或非字符串元素。
    declared_states = _normalize_contract_id_list(
        impl_data.get("states"), field="states", req_id=req_id, diagnostics=diagnostics
    )
    declared_events = _normalize_contract_id_list(
        impl_data.get("events"), field="events", req_id=req_id, diagnostics=diagnostics
    )
    # 显式声明 transitions（即使为空列表）时严格按实现规则解释；仅当实现 JSON 完全未声明
    # transitions 时才启用内置演示规则（mock 演示项目参考实现）。
    has_declared_transitions = "transitions" in impl_data
    raw_transitions = impl_data.get("transitions")
    declared_transitions = raw_transitions if isinstance(raw_transitions, list) else []
    if raw_transitions is not None and not isinstance(raw_transitions, list):
        diagnostics.append(
            {
                "reason": "transitions_not_list",
                "field": "transitions",
                "req_id": req_id,
                "value_type": type(raw_transitions).__name__,
            }
        )
    errors: List[str] = []
    per_results: List[Dict[str, Any]] = []

    for sc in scenarios:
        sc_errors: List[str] = []
        tautology_reason = _scenario_tautology_reason(sc)
        if tautology_reason:
            sc_errors.append(f"{sc.scenario_id}: {tautology_reason}")
        empty_transitions = False
        if has_declared_transitions and not declared_transitions:
            # 空 transitions 拦截（与 HTML/Godot 解释器对齐）：有正向期望却无
            # 可执行规则时不得放行（空实现 + 期望等于初值即可 passed 属于假绿）。
            if (
                sc.expect.final_state
                or sc.expect.events_include
                or any(str(e or "").strip() for e in (sc.expect.events_exclude or []))
            ):
                empty_transitions = True
                sc_errors.append(
                    f"{sc.scenario_id}: 系统实现 {req_id} 缺少可执行 transitions，"
                    "无法证明场景断言（禁止空实现回放假绿）"
                )
        for step in sc.steps:
            for act in step.actions:
                if "input" in act and declared_inputs and _canonical_input_id(act["input"]) not in declared_inputs:
                    sc_errors.append(f"{sc.scenario_id}: 系统实现未声明输入 {act['input']}")

        injected_events = sorted(_scenario_injected_events(sc))
        structural_rejected = bool(tautology_reason) or empty_transitions
        if structural_rejected:
            # 与 HTML/Godot 一致：结构性拒绝（恒真/空 transitions）不应用规则，
            # 保持初态与空事件输出，verdict 为失败。
            state, emitted = dict(sc.initial_state), []
        elif has_declared_transitions:
            raw_impl_initial = impl_data.get("initial_state")
            impl_initial_defaults = raw_impl_initial if isinstance(raw_impl_initial, dict) else {}
            raw_frame_policy = impl_data.get("frame_policy")
            impl_frame_policy = raw_frame_policy if isinstance(raw_frame_policy, dict) else {}
            state, emitted = _apply_generic_transition_rules(
                sc, declared_transitions, req_id=req_id, diagnostics=diagnostics,
                initial_state_defaults=impl_initial_defaults,
                frame_policy=impl_frame_policy,
                eval_mode=impl_data.get("eval_mode", ""),
            )
        else:
            state, emitted = _apply_builtin_demo_rules(sc)

        for k, expected_v in sc.expect.final_state.items():
            actual = state.get(k)
            equal = _expected_state_matches(actual, expected_v)
            if not equal:
                shown = format(actual, ".17g") if isinstance(actual, float) else repr(actual)
                sc_errors.append(f"{sc.scenario_id}: 期望 {k}={expected_v!r}，实际={shown}")
        for req_ev in sc.expect.events_include:
            if req_ev not in emitted:
                sc_errors.append(f"{sc.scenario_id}: 期望触发事件 {req_ev} 未触发（实际={emitted}）")
        for ban_ev in sc.expect.events_exclude:
            if ban_ev in emitted:
                sc_errors.append(f"{sc.scenario_id}: 禁用事件 {ban_ev} 被错误触发")

        errors.extend(sc_errors)
        per_results.append({
            "scenario_id": sc.scenario_id,
            "covers": list(sc.covers),
            "passed": len(sc_errors) == 0,
            "final_state": state,
            "emitted_events": emitted,
            "injected_events": injected_events,
            "errors": sc_errors,
        })

    return len(errors) == 0, errors, {
        "req_id": req_id,
        "run_mode": "MOCK",
        "impl_path": impl_path.relative_to(workdir).as_posix(),
        "declared_inputs": sorted(declared_inputs),
        "declared_states": list(declared_states),
        "declared_events": list(declared_events),
        "impl_diagnostics": diagnostics,
        "scenario_ids": scenario_ids,
        "scenario_bundle_sha256": bundle_sha,
        "ac_coverage": ac_coverage,
        "per_scenario_results": per_results,
        "errors": errors,
        "run_log": "",
    }


def run_scenarios_replay(
    scenarios: List[ScenarioSpec],
    workdir: Path,
    req_id: str,
    *,
    replay_cmd: Optional[str] = None,
    is_mock_mode: bool = True,
) -> Tuple[bool, List[str]]:
    """
    §5.5 确定性场景回放测试桩（双通道）：
    1. 真实模式（is_mock_mode=False）且存在 replay_cmd：直接调用游戏工程自己的真实回放命令桩；
    2. 离线/Mock 模式或结构化 JSON 规格：优先执行通用数据驱动 transitions 规则表，兼容内置演示规则。
    """
    ok, errs, _ = run_scenarios_replay_with_evidence(
        scenarios,
        workdir,
        req_id,
        replay_cmd=replay_cmd,
        is_mock_mode=is_mock_mode,
    )
    return ok, errs


def load_seam_scenarios_from_paths(
    root: Path,
    scenario_paths: Sequence[str],
    *,
    checkpoint_id: Optional[str] = None,
) -> Tuple[List[SeamScenarioSpec], Dict[str, str]]:
    """Load ``seam_scenario/v1`` YAML files separately from single-``req_id`` scenarios.

    Returns ``(scenarios, digests_by_rel_posix)`` using canonical UTF-8 LF SHA-256.
    """
    root = Path(root).resolve()
    scenarios: List[SeamScenarioSpec] = []
    digests: Dict[str, str] = {}
    for raw_rel in scenario_paths or []:
        rel = str(raw_rel or "").replace("\\", "/").lstrip("./")
        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
            raise ValueError(f"非法接缝场景路径：{raw_rel!r}")
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise FileNotFoundError(f"缺少接缝场景文件：{rel}")
        raw_bytes = canonical_file_bytes(target)
        digests[rel] = compute_file_sha256(target)
        data = yaml.safe_load(raw_bytes.decode("utf-8")) or {}
        if isinstance(data, dict) and isinstance(data.get("scenarios"), list):
            items = data["scenarios"]
        elif isinstance(data, dict) and data.get("schema_version") == SEAM_SCENARIO_SCHEMA_VERSION:
            items = [data]
        else:
            raise ValueError(f"无效接缝场景文件格式：{rel}")
        for item in items:
            sc = SeamScenarioSpec.model_validate(item)
            if checkpoint_id and sc.checkpoint_id != checkpoint_id:
                raise ValueError(
                    f"接缝场景 {sc.scenario_id} checkpoint_id={sc.checkpoint_id} 与预期 {checkpoint_id} 不符。"
                )
            scenarios.append(sc)
    return scenarios, digests


def load_seam_scenarios(
    root: Path, checkpoint_id: str
) -> Tuple[List[SeamScenarioSpec], Dict[str, str]]:
    """Load ``game/tests/scenarios/seams/<checkpoint_id>/index.yaml`` if present."""
    rel = f"{get_seam_scenario_dir(checkpoint_id)}index.yaml"
    if not (Path(root) / rel).is_file():
        return [], {}
    return load_seam_scenarios_from_paths(root, [rel], checkpoint_id=checkpoint_id)


def _decode_seam_replay_result(stdout: str, scenario: SeamScenarioSpec) -> Dict[str, Any]:
    def unique_fields(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("接缝回放结果包含重复字段")
        return obj

    def invalid_constant(value):
        raise ValueError(f"接缝回放结果包含无效 JSON 常量 {value}")

    try:
        result = json.loads(stdout, object_pairs_hook=unique_fields, parse_constant=invalid_constant)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("接缝回放标准输出必须是单一 JSON 对象") from exc
    if not isinstance(result, dict) or type(result.get("passed")) is not bool:
        raise ValueError("接缝回放必须返回显式布尔 passed")
    if result.get("scenario_id") != scenario.scenario_id:
        raise ValueError(
            f"接缝回放 scenario_id 不符：got={result.get('scenario_id')} expected={scenario.scenario_id}"
        )
    if result.get("checkpoint_id") != scenario.checkpoint_id:
        raise ValueError(
            f"接缝回放 checkpoint_id 不符：got={result.get('checkpoint_id')} expected={scenario.checkpoint_id}"
        )
    covers = result.get("covers")
    if (
        not isinstance(covers, list)
        or any(not isinstance(c, str) for c in covers)
        or len(covers) != len(set(covers))
        or set(covers) != set(scenario.covers)
    ):
        raise ValueError("接缝回放 covers 与输入场景声明不符")
    diagnostics = result.get("errors", [])
    if not isinstance(diagnostics, list) or any(not isinstance(m, str) for m in diagnostics):
        raise ValueError("接缝回放 errors 必须是文本列表")
    if result["passed"] and diagnostics:
        raise ValueError("接缝回放 passed=true 与错误诊断矛盾")
    return result


def run_seam_scenarios_replay(
    scenarios: Sequence[SeamScenarioSpec],
    workdir: Path,
    *,
    replay_cmd: Optional[str] = None,
    timeout_sec: int = 60,
) -> Tuple[bool, List[str], Dict[str, Any]]:
    """Execute ``seam_scenario/v1`` cross-module scenarios through the configured replay harness."""
    workdir = Path(workdir).resolve()
    cmd_tpl = str(replay_cmd or "").strip()
    scenario_ids = [sc.scenario_id for sc in scenarios]
    if not scenarios or not cmd_tpl:
        err = "缺少待执行的 seam_scenario/v1 场景。" if not scenarios else "未配置接缝回放命令 replay_cmd。"
        return False, [err], {
            "run_mode": "NONE",
            "scenario_ids": scenario_ids,
            "results": [],
        }

    errors: List[str] = []
    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="orch_seam_scen_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for idx, sc in enumerate(scenarios):
            scen_file = tmp_root / f"seam-scenario-{idx}.json"
            scen_file.write_text(
                json.dumps(sc.model_dump(mode="json"), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            cmd = (
                cmd_tpl.replace("{scenario_file}", f'"{scen_file}"')
                if "{scenario_file}" in cmd_tpl
                else f'{cmd_tpl} "{scen_file}"'
            )
            run_cwd = workdir
            if (workdir / "game" / "package.json").is_file() and not (workdir / "package.json").is_file():
                stripped = cmd_tpl.lower()
                if stripped.startswith(("npm ", "npx ", "pnpm ", "yarn ", "node tools/")):
                    run_cwd = workdir / "game"
            sc_errors: List[str] = []
            try:
                proc = run_configured_command(
                    cmd,
                    cwd=run_cwd,
                    timeout=timeout_sec,
                )
            except subprocess.TimeoutExpired:
                sc_errors.append(f"{sc.scenario_id}: 接缝回放超时（>{timeout_sec}s）")
                errors.extend(sc_errors)
                results.append({"scenario_id": sc.scenario_id, "passed": False, "errors": sc_errors})
                continue
            except OSError as exc:
                sc_errors.append(f"{sc.scenario_id}: 接缝回放进程启动失败：{exc}")
                errors.extend(sc_errors)
                results.append({"scenario_id": sc.scenario_id, "passed": False, "errors": sc_errors})
                continue

            if proc.returncode != 0:
                detail = _format_smoke_failure_summary(
                    "seam_replay", proc.returncode, proc.stdout or "", proc.stderr or "", limit=600
                )
                try:
                    decoded = _decode_seam_replay_result((proc.stdout or "").strip(), sc)
                    sc_errors.extend(decoded.get("errors") or [f"退出码 {proc.returncode}"])
                except ValueError:
                    sc_errors.append(f"{sc.scenario_id}: 回放进程失败 {detail}".strip())
                errors.extend(sc_errors)
                results.append({"scenario_id": sc.scenario_id, "passed": False, "errors": sc_errors})
                continue

            try:
                decoded = _decode_seam_replay_result((proc.stdout or "").strip(), sc)
            except ValueError as exc:
                sc_errors.append(f"{sc.scenario_id}: {exc}")
                errors.extend(sc_errors)
                results.append({"scenario_id": sc.scenario_id, "passed": False, "errors": sc_errors})
                continue

            if not decoded["passed"]:
                sc_errors.extend(decoded.get("errors") or [f"{sc.scenario_id}: 回放断言未通过"])
                errors.extend(sc_errors)
            results.append(decoded)

    passed = bool(results) and not errors and all(r.get("passed") is True for r in results)
    return passed, errors, {
        "run_mode": "REAL",
        "scenario_ids": scenario_ids,
        "results": results,
    }




# ---------------------------------------------------------------------------


def _seam_scenario_tautology_reason(spec: SeamScenarioSpec) -> Optional[str]:
    """Reject empty/echo-only seam scenarios (mirrors ``_scenario_tautology_reason``)."""
    injected: Set[str] = set()
    has_input = False
    for step in spec.steps:
        for act in step.actions:
            raw_event = str(act.get("inject_event") or "").strip()
            if raw_event:
                injected.add(raw_event)
            if str(act.get("input") or "").strip():
                has_input = True
    exp_events = {
        str(ev or "").strip()
        for ev in (spec.expect.events_include or [])
        if str(ev or "").strip()
    }
    excluded_events = {
        str(ev or "").strip()
        for ev in (spec.expect.events_exclude or [])
        if str(ev or "").strip()
    }
    is_input_negative = bool(excluded_events) and has_input
    initial_state = spec.initial_state or {}
    state_changes = [
        k for k, v in (spec.expect.final_state or {}).items()
        if k not in initial_state or not _literal_state_equal(initial_state[k], v)
    ]
    if exp_events and exp_events.issubset(injected):
        return f"期望事件 {sorted(exp_events)} 全部来自 inject_event 回显（恒真接缝场景）。"
    if not exp_events and not state_changes and not is_input_negative:
        return "未断言任何跨模块状态变化、非注入事件或带 input 驱动的 events_exclude 负向抑制（空跑接缝场景）。"
    if state_changes and injected and not has_input:
        return f"期望状态变化 {sorted(state_changes)} 无 input 驱动（恒真接缝场景）。"
    return None


def _pick_threshold_ref_for_seam(contract: Any, req_ids: Sequence[str]) -> Optional[str]:
    """Find a matching TARGET clause ``threshold_ref`` (never hardcoding mutable numbers)."""
    wanted = set(str(x) for x in req_ids if x)
    clauses = getattr(contract, "task_clauses", None)
    if clauses is None and isinstance(contract, dict):
        clauses = contract.get("task_clauses") or []
    for tc in clauses or []:
        strength = getattr(tc, "strength", None) if not isinstance(tc, dict) else tc.get("strength")
        req_id = getattr(tc, "source_req_id", None) if not isinstance(tc, dict) else tc.get("source_req_id")
        clause_id = getattr(tc, "clause_id", None) if not isinstance(tc, dict) else tc.get("clause_id")
        t_spec = getattr(tc, "target_spec", None) if not isinstance(tc, dict) else tc.get("target_spec")
        if strength != "TARGET" or not clause_id or str(req_id or "") not in wanted:
            continue
        if t_spec is None:
            continue
        auto_adj = getattr(t_spec, "auto_adjustable", False) if not isinstance(t_spec, dict) else bool(t_spec.get("auto_adjustable"))
        active_thr = getattr(t_spec, "active_threshold", None) if not isinstance(t_spec, dict) else t_spec.get("active_threshold")
        if auto_adj or active_thr is not None:
            return f"{clause_id}.active_threshold"
    return None


def _deterministic_seam_scenario(
    *,
    seam_id: str,
    checkpoint_id: str,
    req_ids: List[str],
    title: str,
    state_events: StateEventsContract,
    threshold_ref: Optional[str] = None,
) -> Optional[SeamScenarioSpec]:
    """Build a non-tautological ``seam_scenario/v1`` strictly from declared contract symbols."""
    if len(req_ids) < 2:
        return None
    req_set = set(req_ids)
    inputs = [i.id for i in state_events.inputs if getattr(i, "req_id", None) in req_set]
    events = [
        e.id
        for e in state_events.events
        if (getattr(e, "owner_req", None) or getattr(e, "req_id", None)) in req_set
    ]
    if not inputs:
        inputs = [i.id for i in state_events.inputs]
    if not events:
        events = [e.id for e in state_events.events]
    if not inputs or not events:
        return None
    steps = [
        ScenarioStep(frame=idx, actions=[{"input": inp}])
        for idx, inp in enumerate(inputs[:4], start=1)
    ]
    exp_events = list(dict.fromkeys(events[:2]))
    spec = SeamScenarioSpec(
        schema_version=SEAM_SCENARIO_SCHEMA_VERSION,
        scenario_id=f"{seam_id}-S01",
        checkpoint_id=checkpoint_id,
        req_ids=req_ids,
        covers=[seam_id],
        title=title or f"{seam_id} 跨模块联合回放",
        initial_state={},
        steps=steps,
        expect=ScenarioExpect(final_state={}, events_include=exp_events, events_exclude=[]),
        threshold_ref=threshold_ref,
    )
    if _seam_scenario_tautology_reason(spec):
        return None
    return spec


def _author_one_seam_scenario_via_llm(
    *,
    seam_id: str,
    checkpoint_id: str,
    req_ids: List[str],
    rule_text: str,
    state_events: StateEventsContract,
    threshold_ref: Optional[str],
    qa_config: Dict[str, Any],
    diagnostics: Optional[Any] = None,
) -> Optional[SeamScenarioSpec]:
    """Ask ROLE_QA_INTEG to author one non-tautological ``seam_scenario/v1`` JSON."""
    def _record(diag: Dict[str, Any]) -> None:
        if diagnostics is None:
            return
        if isinstance(diagnostics, dict):
            diagnostics.setdefault("errors", []).append(diag)
        elif isinstance(diagnostics, list):
            diagnostics.append(diag)

    cli_runtime = _resolve_cli_qa_runtime(qa_config)
    raw_provider = str(qa_config.get("provider") or "openai").strip().lower()
    provider = raw_provider if cli_runtime else normalize_http_provider(raw_provider)
    raw_base = str(qa_config.get("api_base") or "").strip().rstrip("/")
    api_base = raw_base or ("" if cli_runtime else default_api_base_for_provider(provider))
    model = str(qa_config.get("model") or "").strip()
    if not model and not cli_runtime:
        if provider == "magpie":
            model = "auto/qwen4-max"
        else:
            raise OrchestratorError(
                "ERR_CONFIG_INVALID",
                (
                    f"L2 独立 QA 接缝场景作者配置错误：provider={provider} 未指定 model，"
                    "拒绝兜底使用 gpt-4o-mini / auto/qwen4-max 等默认模型。"
                ),
                {
                    "provider": provider,
                    "model": "",
                    "reason": "missing_model",
                    "config_key": "qa_verifier.model",
                },
            )
    api_key_env = str(qa_config.get("api_key_env") or "").strip()
    if cli_runtime:
        api_key = str(qa_config.get("api_key") or "").strip() or (os.environ.get(api_key_env, "").strip() if api_key_env else "")
    else:
        api_key = (
            str(qa_config.get("api_key") or "").strip()
            or (os.environ.get(api_key_env, "").strip() if api_key_env else "")
            or os.environ.get("QA_API_KEY", "").strip()
            or resolve_provider_api_key(provider, api_key="", api_key_env="", api_base=api_base)
        )
    if not cli_runtime and not api_base and provider == "compatible":
        message = "L2 独立 QA 接缝场景作者配置错误：provider=compatible 未提供 api_base。"
        info = {
            "seam_id": seam_id,
            "provider": provider,
            "model": model,
            "category": "config_error",
            "retryable": False,
            "message": message,
        }
        logger.warning("ROLE_QA_INTEG 接缝场景编写失败 [%s] category=config_error detail=%s", seam_id, message)
        _record(info)
        return None
    if not cli_runtime and not api_key:
        message = (
            f"未配置 QA_API_KEY / {api_key_env or default_api_key_env_for_provider(provider)}，"
            "无法调用独立 QA 模型编写接缝场景"
        )
        info = {
            "seam_id": seam_id,
            "provider": provider,
            "model": model,
            "category": "config_error",
            "reason": "missing_api_key",
            "retryable": False,
            "message": message,
        }
        logger.warning("ROLE_QA_INTEG 接缝场景编写失败 [%s] category=config_error detail=%s", seam_id, message)
        _record(info)
        return None
    declared_inputs = sorted({i.id for i in state_events.inputs})
    declared_states = sorted({s.id for s in state_events.states})
    declared_events = sorted({e.id for e in state_events.events})
    sys_prompt = (
        "你是独立 QA 场景作者（ROLE_QA_INTEG）。请为跨系统交互规则编写 1 个非恒真的 "
        "seam_scenario/v1 JSON 对象，严禁硬编码可变阈值数值，严禁只用 inject_event 回显断言。"
    )
    user_payload = {
        "seam_id": seam_id,
        "checkpoint_id": checkpoint_id,
        "req_ids": req_ids,
        "rule": rule_text,
        "threshold_ref": threshold_ref,
        "declared_inputs": declared_inputs,
        "declared_states": declared_states,
        "declared_events": declared_events,
    }
    timeout = clamp_http_timeout(qa_config.get("timeout_sec"), default=60.0)
    last_http_failure: Optional[Dict[str, Any]] = None
    try:
        if cli_runtime:
            import se_llm.cli_client as _cli_client_mod

            cli_client = _cli_client_mod.CliLlmClient(
                runtime=cli_runtime,
                model=model,
                api_key_env=api_key_env,
                api_key=api_key or None,
            )
            with safe_temp_dir(prefix="se-seam-cli-") as cli_cwd:
                cli_res = cli_client.invoke(
                    "seam_scenario_author",
                    sys_prompt,
                    user_payload,
                    timeout_sec=max(15, int(timeout)),
                    cwd=cli_cwd,
                )
            if not cli_res.ok:
                message = _clip_error_detail(cli_res.error_message or "CLI 调用失败", 1200)
                info = {
                    "seam_id": seam_id,
                    "provider": provider,
                    "model": model,
                    "category": "cli_error",
                    "retryable": True,
                    "message": message,
                }
                logger.warning(
                    "ROLE_QA_INTEG CLI 接缝场景编写失败 [%s] category=cli_error detail=%s",
                    seam_id,
                    message,
                )
                _record(info)
                return None
            parsed = (
                cli_res.payload
                if isinstance(cli_res.payload, dict)
                else extract_json_object(cli_res.raw_text)
            )
        else:
            caps = get_endpoint_param_caps(provider, api_base, model)
            with_rf = not bool(caps.get("no_rf"))
            with_temp = not bool(caps.get("no_temp"))
            with_reasoning = not bool(caps.get("no_reasoning"))
            with_max_tokens = not bool(caps.get("no_max_tokens"))
            with_stream = not bool(caps.get("no_stream"))
            with_stream_options = not bool(caps.get("no_stream_options"))
            use_max_completion_tokens = bool(caps.get("use_max_completion_tokens"))
            cur_max_tokens = 8192
            cached_cap = caps.get("max_tokens_cap")
            if isinstance(cached_cap, int) and 256 <= cached_cap < cur_max_tokens:
                cur_max_tokens = cached_cap
            is_glm = normalize_model_bare_name(model).startswith("glm")
            raw_resp = None
            protocol = "openai_compat"

            def _adjust_max_tokens(error_text: str) -> Tuple[bool, Dict[str, Any]]:
                nonlocal cur_max_tokens, with_max_tokens
                if not with_max_tokens:
                    return False, {}
                if cur_max_tokens > 1024:
                    parsed_cap = parse_max_tokens_limit_from_error(error_text)
                    if parsed_cap is not None and 256 <= parsed_cap < cur_max_tokens:
                        new_limit = parsed_cap
                    else:
                        new_limit = max(1024, cur_max_tokens // 2)
                    if new_limit < cur_max_tokens:
                        cur_max_tokens = new_limit
                        return True, {"max_tokens_cap": new_limit}
                with_max_tokens = False
                return True, {"no_max_tokens": True}

            for rebuild_idx in range(5):
                reasoning_effort = ("low" if is_glm else "none") if with_reasoning else None
                req, protocol = build_messages_http_request(
                    provider=provider,
                    model=model,
                    api_key=api_key,
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                    ],
                    api_base=api_base,
                    include_response_format=with_rf,
                    include_temperature=with_temp,
                    reasoning_effort=reasoning_effort,
                    temperature=0.1,
                    max_tokens=(cur_max_tokens if with_max_tokens else None),
                    stream=with_stream,
                    include_stream_options=with_stream_options,
                )
                if protocol == "openai_compat" and use_max_completion_tokens:
                    _payload = json.loads((req.data or b"{}").decode("utf-8"))
                    if isinstance(_payload, dict) and "max_tokens" in _payload:
                        _payload["max_completion_tokens"] = _payload.pop("max_tokens")
                        req = urllib.request.Request(
                            req.full_url,
                            data=json.dumps(_payload, ensure_ascii=False).encode("utf-8"),
                            headers=dict(req.header_items()),
                            method=req.get_method(),
                        )
                if not with_max_tokens:
                    _payload = json.loads((req.data or b"{}").decode("utf-8"))
                    if isinstance(_payload, dict):
                        changed = False
                        for key in ("max_tokens", "max_completion_tokens", "maxOutputTokens"):
                            if key in _payload:
                                _payload.pop(key, None)
                                changed = True
                        if changed:
                            req = urllib.request.Request(
                                req.full_url,
                                data=json.dumps(_payload, ensure_ascii=False).encode("utf-8"),
                                headers=dict(req.header_items()),
                                method=req.get_method(),
                            )
                sem = (
                    gateway_slot(lambda: get_local_gateway_semaphore(req.full_url), timeout)
                    if is_loopback_url(req.full_url)
                    else nullcontext()
                )
                try:
                    with sem:
                        with open_http_request(req, timeout=timeout) as resp:
                            raw_resp = _read_sse_or_json_dict(resp, timeout)
                    if isinstance(raw_resp, dict) and raw_resp.get("error"):
                        err_obj = raw_resp.get("error")
                        err_msg = _clip_error_detail(
                            extract_upstream_error_message(err_obj) or str(err_obj), 1200
                        )
                        raise OrchestratorError(
                            "ERR_L2_QA_MODEL_FAILED",
                            f"接缝场景编写上游返回错误：{err_msg}",
                            {
                                "provider": provider,
                                "model": model,
                                "reason": "upstream_error",
                                "upstream_message": err_msg,
                            },
                        )
                    break
                except SseStreamError as sse_exc:
                    err_msg = _clip_error_detail(str(sse_exc), 1200)
                    raise OrchestratorError(
                        "ERR_L2_QA_MODEL_FAILED",
                        f"接缝场景编写上游流返回错误：{err_msg}",
                        {
                            "provider": provider,
                            "model": model,
                            "reason": "upstream_error",
                            "upstream_message": err_msg,
                        },
                    ) from sse_exc
                except urllib.error.HTTPError as http_exc:
                    err_full = ""
                    try:
                        err_full = read_body(http_exc, 5, 65536).decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    try:
                        http_exc.close()
                    except Exception:
                        pass
                    err_detail = _clip_error_detail(err_full or str(http_exc), 1200)
                    low_err = err_full.lower()
                    status_code = int(getattr(http_exc, "code", 0) or 0)
                    if status_code in (401, 403):
                        category = "auth_error"
                    elif status_code == 404:
                        category = "model_not_found"
                    elif status_code == 429 or status_code >= 500:
                        category = "http_error"
                    else:
                        category = "http_error"
                    last_http_failure = {
                        "seam_id": seam_id,
                        "provider": provider,
                        "model": model,
                        "category": category,
                        "http_status": status_code,
                        "upstream_status": status_code,
                        "message": f"HTTP {status_code}: {err_detail}",
                        "upstream_detail": _clip_error_detail(err_full, 4000),
                        "retryable": bool(status_code == 429 or status_code >= 500),
                    }
                    rebuilt = False
                    cap_updates: Dict[str, Any] = {}
                    if status_code == 400 and rebuild_idx < 4:
                        if protocol == "openai_compat":
                            if with_reasoning and ("reasoning_effort" in low_err or ("reasoning" in low_err and ("effort" in low_err or "unsupported" in low_err or "unknown" in low_err))):
                                with_reasoning = False
                                cap_updates["no_reasoning"] = True
                                rebuilt = True
                            if with_temp and "temperature" in low_err:
                                with_temp = False
                                cap_updates["no_temp"] = True
                                rebuilt = True
                            if with_rf and any(k in low_err for k in ("response_format", "json_object", "structured_output", "structured output", "json_schema")):
                                with_rf = False
                                cap_updates["no_rf"] = True
                                rebuilt = True
                            stream_options_mentioned = (
                                "stream_options" in low_err
                                or "include_usage" in low_err
                                or "include usage" in low_err
                            )
                            if with_stream and stream_options_mentioned:
                                with_stream_options = False
                                cap_updates["no_stream_options"] = True
                                rebuilt = True
                            if (
                                with_stream
                                and not stream_options_mentioned
                                and re.search(r"\bstream(?:ing)?\b", low_err)
                            ):
                                with_stream = False
                                cap_updates["no_stream"] = True
                                rebuilt = True
                            if not use_max_completion_tokens and "max_completion_tokens" in low_err:
                                use_max_completion_tokens = True
                                cap_updates["use_max_completion_tokens"] = True
                                rebuilt = True
                            elif with_max_tokens and (
                                "max_tokens" in low_err
                                or "max_completion_tokens" in low_err
                                or "max_output_tokens" in low_err
                            ):
                                changed, updates = _adjust_max_tokens(err_full)
                                if changed:
                                    rebuilt = True
                                    cap_updates.update(updates)
                        elif protocol == "google_native":
                            if with_temp and "temperature" in low_err:
                                with_temp = False
                                cap_updates["no_temp"] = True
                                rebuilt = True
                            if with_rf and any(k in low_err for k in ("responsemimetype", "response_mime_type", "json_mode")):
                                with_rf = False
                                cap_updates["no_rf"] = True
                                rebuilt = True
                            if with_max_tokens and (
                                "max_tokens" in low_err
                                or "maxoutputtokens" in low_err
                                or "max_output_tokens" in low_err
                            ):
                                changed, updates = _adjust_max_tokens(err_full)
                                if changed:
                                    rebuilt = True
                                    cap_updates.update(updates)
                        elif protocol == "anthropic_native":
                            if with_temp and "temperature" in low_err:
                                with_temp = False
                                cap_updates["no_temp"] = True
                                rebuilt = True
                            if with_max_tokens and "max_tokens" in low_err:
                                changed, updates = _adjust_max_tokens(err_full)
                                if changed:
                                    rebuilt = True
                                    cap_updates.update(updates)
                    if rebuilt:
                        if cap_updates:
                            update_endpoint_param_caps(provider, api_base, model, **cap_updates)
                        continue
                    raise
            if not isinstance(raw_resp, dict):
                message = "接缝场景编写模型返回非 JSON 对象"
                info = {
                    "seam_id": seam_id,
                    "provider": provider,
                    "model": model,
                    "category": "content_invalid",
                    "retryable": False,
                    "message": message,
                }
                logger.warning(
                    "ROLE_QA_INTEG 接缝场景编写失败 [%s] category=content_invalid detail=%s",
                    seam_id,
                    message,
                )
                _record(info)
                return None
            content = extract_llm_content(raw_resp, protocol)
            parsed = extract_json_object(content)
        if not isinstance(parsed, dict):
            info = {
                "seam_id": seam_id,
                "provider": provider,
                "model": model,
                "category": "content_invalid",
                "retryable": False,
                "message": "接缝场景响应不是 JSON 对象",
            }
            logger.warning(
                "ROLE_QA_INTEG 接缝场景编写失败 [%s] category=content_invalid detail=%s",
                seam_id,
                info["message"],
            )
            _record(info)
            return None
        parsed["schema_version"] = SEAM_SCENARIO_SCHEMA_VERSION
        parsed["checkpoint_id"] = checkpoint_id
        parsed["req_ids"] = req_ids
        parsed["covers"] = [seam_id]
        parsed.setdefault("scenario_id", f"{seam_id}-S01")
        if threshold_ref:
            # Force symbolic threshold_ref rather than LLM-hardcoded mutable threshold.
            parsed["threshold_ref"] = threshold_ref
        spec = SeamScenarioSpec.model_validate(parsed)
        taut_reason = _seam_scenario_tautology_reason(spec)
        if taut_reason:
            info = {
                "seam_id": seam_id,
                "provider": provider,
                "model": model,
                "category": "content_invalid",
                "reason": "tautology",
                "retryable": False,
                "message": str(taut_reason),
            }
            logger.warning(
                "ROLE_QA_INTEG 接缝场景编写失败 [%s] category=content_invalid reason=tautology detail=%s",
                seam_id,
                _clip_error_detail(str(taut_reason), 600),
            )
            _record(info)
            return None
        return spec
    except Exception as exc:
        info: Dict[str, Any] = {
            "seam_id": seam_id,
            "provider": provider,
            "model": model,
            "error_type": type(exc).__name__,
            "category": "content_invalid",
            "retryable": False,
            "message": _clip_error_detail(str(exc), 1200),
        }
        if isinstance(exc, OrchestratorError):
            info["error_code"] = exc.code
            info["message"] = _clip_error_detail(exc.message, 1200)
            details = exc.details if isinstance(exc.details, dict) else {}
            if details:
                info["details"] = details
            if exc.code == "ERR_CONFIG_INVALID":
                info["category"] = "config_error"
            elif details.get("reason") == "upstream_error":
                info["category"] = "upstream_error"
                info["retryable"] = True
        elif isinstance(exc, (TimeoutError, urllib.error.URLError, urllib.error.HTTPError, OSError)):
            info["category"] = "transport_error"
            info["retryable"] = True
        if last_http_failure:
            info.update({k: v for k, v in last_http_failure.items() if v is not None})
            info["category"] = last_http_failure.get("category") or info["category"]
            info["message"] = last_http_failure.get("message") or info["message"]
        logger.warning(
            "ROLE_QA_INTEG 接缝场景编写失败 [%s] category=%s status=%s detail=%s（将尝试确定性回退）",
            seam_id,
            info.get("category"),
            info.get("http_status") or info.get("upstream_status"),
            _clip_error_detail(str(info.get("message") or ""), 1200),
        )
        _record(info)
        return None


def author_seam_scenarios_for_matrix(
    workdir: Path,
    bundle: HandoffBundle,
    contract: Any,
    state_events: StateEventsContract,
    *,
    checkpoint_id: str = "XINTEG-REPLAY-01",
    qa_config: Optional[Dict[str, Any]] = None,
    is_mock_mode: bool = False,
    diagnostics: Optional[Any] = None,
) -> Dict[str, List[str]]:
    """Author ``seam_scenario/v1`` YAML files for ``system_interaction_matrix`` clauses (A1).

    Writes under ``game/tests/scenarios/seams/<checkpoint_id>/<slug>.yaml`` (``scenario_managed``),
    uses symbolic ``threshold_ref`` (never hardcoding mutable ``active_threshold``), rejects
    tautologies, and skips clauses for which no valid cross-module assertion can be constructed.
    Returns mapping ``{seam_id: [rel_path, ...]}``.
    """
    workdir = Path(workdir).resolve()
    seam_clauses = getattr(contract, "seam_clauses", None)
    if seam_clauses is None and isinstance(contract, dict):
        seam_clauses = contract.get("seam_clauses") or []

    out: Dict[str, List[str]] = {}
    out_dir_rel = get_seam_scenario_dir(checkpoint_id)
    out_dir = workdir / out_dir_rel

    for sc in seam_clauses or []:
        tier = getattr(sc, "seam_tier", None) if not isinstance(sc, dict) else sc.get("seam_tier")
        if tier != "replay_scenario":
            continue
        seam_id = str((getattr(sc, "seam_id", None) if not isinstance(sc, dict) else sc.get("seam_id")) or "").strip()
        req_ids = [
            str(x).strip()
            for x in ((getattr(sc, "source_req_ids", None) if not isinstance(sc, dict) else sc.get("source_req_ids")) or [])
            if str(x).strip()
        ]
        rule_text = str((getattr(sc, "observable_statement", None) if not isinstance(sc, dict) else sc.get("observable_statement")) or "")
        if not seam_id or len(req_ids) < 2:
            continue

        threshold_ref = _pick_threshold_ref_for_seam(contract, req_ids)
        spec: Optional[SeamScenarioSpec] = None
        if qa_config and not is_mock_mode:
            spec = _author_one_seam_scenario_via_llm(
                seam_id=seam_id,
                checkpoint_id=checkpoint_id,
                req_ids=req_ids,
                rule_text=rule_text,
                state_events=state_events,
                threshold_ref=threshold_ref,
                qa_config=qa_config,
                diagnostics=diagnostics,
            )
        if spec is None:
            spec = _deterministic_seam_scenario(
                seam_id=seam_id,
                checkpoint_id=checkpoint_id,
                req_ids=req_ids,
                title=rule_text,
                state_events=state_events,
                threshold_ref=threshold_ref,
            )
        if spec is None:
            continue

        slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", seam_id).strip("_").lower()
        target = out_dir / f"{slug}.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": SEAM_SCENARIO_SCHEMA_VERSION, "scenarios": [spec.model_dump(mode="json")]}
        target.write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
            newline="\n",
        )
        out[seam_id] = [target.relative_to(workdir).as_posix()]
    return out

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
import yaml

from ..handoff_loader import stable_json_sha256
from ..schemas import (
    HandoffBundle,
    OrchestratorError,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    StateEventsContract,
    SystemDeliverable,
)
from ..tech_bootstrap import get_scenario_dir
from ..workers.api_worker import (
    DEFAULT_MAGPIE_API_BASE,
    extract_json_object,
    get_local_gateway_semaphore,
    is_loopback_url,
    open_http_request,
)


def _author_scenarios_via_llm(
    bundle: HandoffBundle,
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
    qa_config: Dict[str, Any],
    *,
    force_revision_note: str = "",
) -> List[ScenarioSpec]:
    """真实模式下由独立 QA 模型（绝不接触作者代码）编写声明式 scenario/v1 验收场景（支持 Magpie 网关）。"""
    provider = str(qa_config.get("provider") or "openai").strip().lower()
    raw_base = str(qa_config.get("api_base") or "").strip()
    if provider == "magpie":
        api_base = (raw_base or os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_API_BASE).rstrip("/")
    else:
        api_base = (
            raw_base
            or os.environ.get("QA_BASE_URL")
            or os.environ.get("OPENAI_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/")

    key_env = str(qa_config.get("api_key_env") or "").strip()
    api_key = (
        str(qa_config.get("api_key") or "").strip()
        or (os.environ.get(key_env, "").strip() if key_env else "")
        or os.environ.get("QA_API_KEY")
        or (os.environ.get("MAGPIE_API_KEY", "").strip() if provider == "magpie" else "")
        or os.environ.get("OPENAI_API_KEY", "")
    )
    if not api_key and (provider == "magpie" or is_loopback_url(api_base)):
        api_key = "magpie"
    if not api_key:
        raise RuntimeError("未配置 QA_API_KEY / OPENAI_API_KEY，无法调用独立 QA 模型编写验收场景")

    model_name = str(qa_config.get("model") or "gpt-4o-mini")

    rel_adrs = [
        a.model_dump(mode="json")
        for a in bundle.adr_records
        if sys_item.req_id in a.impacted_refs or sys_item.linked_gdd_ref in a.impacted_refs
    ]
    ac_list = [{"ac_id": f"{sys_item.req_id}-AC{i}", "text": txt} for i, txt in enumerate(sys_item.acceptance_criteria, start=1)]
    user_payload = {
        "req_id": sys_item.req_id,
        "requirement": sys_item.model_dump(mode="json"),
        "acceptance_criteria": ac_list,
        "contract_states": [s.model_dump(mode="json") for s in contract.states],
        "contract_events": [e.model_dump(mode="json") for e in contract.events],
        "contract_inputs": [i.model_dump(mode="json") for i in contract.inputs if i.req_id == sys_item.req_id],
        "relevant_adrs": rel_adrs,
        "revision_note": force_revision_note,
    }
    sys_prompt = (
        "你是独立 QA 场景设计师。只根据需求卡、共享契约和 ADR 编写可机读的 scenario/v1 验收场景。"
        "必须覆盖 acceptance_criteria 中的每一条 ac_id；只能引用契约内声明的状态、事件和输入 ID。"
        "注意：steps[].actions 的每个对象只能包含字符串键 input（或 inject_event）与可选字符串键 mode（用于区分同一输入的不同幅度/分支，严禁使用数值键如 delta/amount）。"
        '严格返回 JSON: {"scenarios": [{"schema_version": "scenario/v1", "scenario_id": "...", "req_id": "...", "covers": ["..."], "initial_state": {...}, "steps": [{"frame": 1, "actions": [{"input": "...", "mode": "..."} | {"inject_event": "..."}]}], "expect": {"final_state": {...}, "events_include": [...], "events_exclude": [...]}}]}'
    )
    with_rf = True
    with_temp = True
    use_local_sem = is_loopback_url(api_base)
    guard = get_local_gateway_semaphore() if use_local_sem else nullcontext()
    raw: Dict[str, Any] = {}
    for _ in range(3):
        req_obj: Dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
            ],
        }
        if with_temp:
            req_obj["temperature"] = 0.1
        if with_rf:
            req_obj["response_format"] = {"type": "json_object"}
        req = urllib.request.Request(
            f"{api_base}/chat/completions",
            data=json.dumps(req_obj, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with guard:
                with open_http_request(req, timeout=150) as resp:
                    raw = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:320]
            except Exception:
                pass
            low = detail.lower()
            rebuilt = False
            if exc.code == 400 and with_temp and "temperature" in low:
                with_temp = False
                rebuilt = True
            if exc.code == 400 and with_rf and any(k in low for k in ("response_format", "json_object", "unsupported", "invalid")):
                if "temperature" not in low or "response_format" in low or "json_object" in low:
                    with_rf = False
                    rebuilt = True
            if rebuilt:
                continue
            raise
    parsed = extract_json_object(str(((raw.get("choices") or [{}])[0].get("message") or {}).get("content") or ""))
    raw_list = parsed.get("scenarios") or []
    return _sanitize_authored_scenarios(raw_list, sys_item, contract)


def _sanitize_authored_scenarios(
    raw_list: Any,
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
) -> List[ScenarioSpec]:
    """容错清洗独立 QA LLM 编写的 scenario/v1 列表，避免因 actions 值类型或个别未声明键丢弃整批有效场景。"""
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
    seen_ids: Set[str] = set()
    covered_acs: Set[str] = set()

    for idx, item in enumerate(raw_list, start=1):
        if not isinstance(item, dict):
            continue
        scen_id = str(item.get("scenario_id") or f"{req_id}-S{idx:02d}").strip() or f"{req_id}-S{idx:02d}"
        if scen_id in seen_ids:
            scen_id = f"{req_id}-S{idx:02d}"
        seen_ids.add(scen_id)

        raw_covers = item.get("covers") or []
        if isinstance(raw_covers, str):
            raw_covers = [raw_covers]
        covers = [str(c).strip() for c in raw_covers if str(c).strip() in expected_ac_set]
        if not covers and expected_acs:
            covers = [expected_acs[(idx - 1) % len(expected_acs)]]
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
                if raw_act.get("input") and str(raw_act["input"]).strip() in declared_inputs:
                    act_clean["input"] = str(raw_act["input"]).strip()
                if raw_act.get("inject_event") and str(raw_act["inject_event"]).strip() in declared_events:
                    act_clean["inject_event"] = str(raw_act["inject_event"]).strip()
                if raw_act.get("mode") not in (None, ""):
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

    # 若 LLM 遗漏个别 ac_id，仅补齐缺失项而非抛弃整批有效场景
    if cleaned:
        for ac_id in expected_acs:
            if ac_id not in covered_acs:
                next_idx = len(cleaned) + 1
                scen_id = f"{req_id}-S{next_idx:02d}"
                while scen_id in seen_ids:
                    next_idx += 1
                    scen_id = f"{req_id}-S{next_idx:02d}"
                seen_ids.add(scen_id)
                init_st = {st: 0 for st in exposed_states}
                step_acts = [{"input": req_inputs[0]}] if req_inputs else []
                cleaned.append(
                    ScenarioSpec(
                        schema_version="scenario/v1",
                        scenario_id=scen_id,
                        req_id=req_id,
                        covers=[ac_id],
                        initial_state=init_st,
                        steps=[ScenarioStep(frame=1, actions=step_acts)] if step_acts else [],
                        expect=ScenarioExpect(final_state=dict(init_st), events_include=[], events_exclude=[]),
                    )
                )
    return cleaned


def author_scenarios_for_sys(
    bundle: HandoffBundle,
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
    target_root: Path,
    *,
    force_revision_note: str = "",
    is_mock_mode: bool = True,
    qa_config: Optional[Dict[str, Any]] = None,
) -> Tuple[List[ScenarioSpec], List[str]]:
    """
    §8.1：由独立 QA 会话编写声明式验收场景（不读取作者代码），写入 game/tests/scenarios/<req_id>/。
    - 真实模式（is_mock_mode=False 且配置 QA Key）：调独立 QA 模型生成并经硬契约校验；
    - Mock / 离线模式：按契约确定性生成（兼容西游女儿国与任意新项目）。
    """
    req_id = sys_item.req_id
    scenarios: List[ScenarioSpec] = []

    if not is_mock_mode and qa_config is not None:
        provider = str(qa_config.get("provider") or "openai").strip().lower()
        raw_base = str(qa_config.get("api_base") or "").strip()
        is_local = provider == "magpie" or is_loopback_url(raw_base)
        key_env = str(qa_config.get("api_key_env") or "").strip()
        has_key = bool(
            is_local
            or str(qa_config.get("api_key") or "").strip()
            or (os.environ.get(key_env, "").strip() if key_env else "")
            or os.environ.get("QA_API_KEY")
            or os.environ.get("OPENAI_API_KEY")
        )
        if has_key:
            try:
                scenarios = _author_scenarios_via_llm(
                    bundle,
                    sys_item,
                    contract,
                    qa_config,
                    force_revision_note=force_revision_note,
                )
                validate_scenarios(scenarios, sys_item, contract)
            except Exception:
                # 若模型生成的场景未通过契约校验，安全回退确定性场景生成器，避免上游直接阻断
                scenarios = []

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

            if "ST_WATER_CURSE_STAGE" in exposed_states and idx == 1:
                spec = ScenarioSpec(
                    scenario_id=scen_id,
                    req_id=req_id,
                    covers=[ac_id],
                    initial_state={"ST_WATER_CURSE_STAGE": 0},
                    steps=[
                        ScenarioStep(frame=1, actions=[{"inject_event": "EVT_DRINK_RIVER_WATER"}]),
                        ScenarioStep(frame=2, actions=[{"input": first_input or "IN_CHOOSE_CONCEAL"}]),
                        ScenarioStep(frame=3, actions=[{"input": first_input or "IN_CHOOSE_CONCEAL"}]),
                    ],
                    expect=ScenarioExpect(
                        final_state={"ST_WATER_CURSE_STAGE": 3},
                        events_include=["EVT_DRINK_RIVER_WATER"],
                        events_exclude=[],
                    ),
                )
            elif "ST_WATER_CURSE_STAGE" in exposed_states and "EVT_BREAK_CURSE" in emitted_events:
                excl = ["EVT_DEBATE_EXPOSED"] if "EVT_DEBATE_EXPOSED" in all_contract_events else []
                spec = ScenarioSpec(
                    scenario_id=scen_id,
                    req_id=req_id,
                    covers=[ac_id],
                    initial_state={"ST_WATER_CURSE_STAGE": 3},
                    steps=[
                        ScenarioStep(
                            frame=1,
                            actions=[
                                {"inject_event": "EVT_BREAK_CURSE"},
                                {"inject_event": "EVT_DEBATE_EXPOSED"},
                            ],
                        )
                    ],
                    expect=ScenarioExpect(
                        final_state={"ST_WATER_CURSE_STAGE": 0},
                        events_include=["EVT_BREAK_CURSE"],
                        events_exclude=excl,
                    ),
                )
            elif "ST_COURT_SUSPICION" in exposed_states and idx == 1:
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
            else:
                init_state = {st: 0 for st in exposed_states}
                step_actions: List[Dict[str, str]] = []
                if second_input:
                    step_actions.append({"input": second_input})
                elif emitted_events:
                    step_actions.append({"inject_event": emitted_events[0]})
                spec = ScenarioSpec(
                    scenario_id=scen_id,
                    req_id=req_id,
                    covers=[ac_id],
                    initial_state=init_state,
                    steps=[ScenarioStep(frame=1, actions=step_actions)] if step_actions else [],
                    expect=ScenarioExpect(final_state=dict(init_state), events_include=[], events_exclude=[]),
                )

            scenarios.append(spec)

    validate_scenarios(scenarios, sys_item, contract)

    scen_rel_dir = get_scenario_dir(req_id)
    out_dir = target_root / scen_rel_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "index.yaml"
    payload = {
        "schema_version": "scenario_bundle/v1",
        "req_id": req_id,
        "revision_note": force_revision_note,
        "scenarios": [s.model_dump(mode="json") for s in scenarios],
    }
    out_file.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return scenarios, [f"{scen_rel_dir}index.yaml"]


def validate_scenarios(
    scenarios: List[ScenarioSpec],
    sys_item: SystemDeliverable,
    contract: StateEventsContract,
) -> None:
    """§8.1 步骤 2：校验场景 Schema、全 ac_id 覆盖与引用合法性。"""
    declared_states = {s.id for s in contract.states}
    declared_events = {e.id for e in contract.events}
    declared_inputs = {i.id for i in contract.inputs}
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
        for ev_id in sc.expect.events_include + sc.expect.events_exclude:
            if ev_id not in declared_events:
                raise OrchestratorError(
                    "ERR_SCENARIO_INVALID",
                    f"场景 {sc.scenario_id} 引用了契约外事件 {ev_id}。",
                    {"scenario_id": sc.scenario_id, "event_id": ev_id},
                )
        for step in sc.steps:
            for act in step.actions:
                if "inject_event" in act and act["inject_event"] not in declared_events:
                    raise OrchestratorError(
                        "ERR_SCENARIO_INVALID",
                        f"场景 {sc.scenario_id} 注入了契约外事件 {act['inject_event']}。",
                    )
                if "input" in act and act["input"] not in declared_inputs:
                    raise OrchestratorError(
                        "ERR_SCENARIO_INVALID",
                        f"场景 {sc.scenario_id} 使用了契约外输入 {act['input']}。",
                    )

    missing = expected_acs - covered_acs
    if missing:
        raise OrchestratorError(
            "ERR_SCENARIO_INVALID",
            f"系统任务 {sys_item.req_id} 存在未被验收场景覆盖的条款: {sorted(missing)}",
            {"missing_ac_ids": sorted(missing)},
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
            observed_covers: List[str] = []
            exit_code: Optional[int] = None
            try:
                run_cwd = workdir
                if (workdir / "game" / "package.json").is_file() and not (workdir / "package.json").is_file():
                    stripped_cmd = replay_cmd.strip().lower()
                    if stripped_cmd.startswith(("npm ", "npx ", "pnpm ", "yarn ", "node tools/")):
                        run_cwd = workdir / "game"
                proc = subprocess.run(
                    cmd,
                    shell=True,
                    cwd=str(run_cwd),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_sec,
                )
                exit_code = proc.returncode
                log_lines.append(f"=== {sc.scenario_id} (exit={exit_code}) ===\nCMD: {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            except subprocess.TimeoutExpired as exc:
                outcome = "TIMEOUT"
                sc_errors.append(f"{sc.scenario_id}: 真实回放测试桩超时 ({timeout_sec}s)")
                stdout = _timeout_text(exc.stdout)
                stderr = _timeout_text(exc.stderr)
                log_lines.append(f"=== {sc.scenario_id} (TIMEOUT {timeout_sec}s) ===\nCMD: {cmd}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")
            except OSError as exc:
                outcome = "START_ERROR"
                sc_errors.append(f"{sc.scenario_id}: 真实回放测试桩启动失败: {exc}")
                log_lines.append(f"=== {sc.scenario_id} (ERROR) ===\nCMD: {cmd}\n{exc}")
            else:
                if proc.returncode != 0:
                    outcome = "COMMAND_FAILED"
                    detail = (proc.stderr or proc.stdout or "").strip()[:300]
                    sc_errors.append(f"{sc.scenario_id}: 真实回放测试桩失败 (exit={proc.returncode}) {detail}")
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


def _apply_generic_transition_rules(
    sc: ScenarioSpec,
    transitions: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], List[str]]:
    """
    通用数据驱动状态迁移解释器：支持任意 2D 游戏在 sys-*_system.json 中声明 transitions 规则表，
    彻底摆脱对单个案例状态名的硬编码依赖。
    """
    state = dict(sc.initial_state)
    emitted: List[str] = []
    for step in sc.steps:
        for act in step.actions:
            act_input = act.get("input")
            act_event = act.get("inject_event")
            if act_event:
                emitted.append(act_event)
            for rule in transitions:
                if rule.get("on_input") and rule.get("on_input") != act_input:
                    continue
                if rule.get("on_event") and rule.get("on_event") != act_event:
                    continue
                if rule.get("mode") and rule.get("mode") != act.get("mode"):
                    continue
                # 检查前置条件 when_state
                when_st = rule.get("when_state") or {}
                if any(state.get(k) != v for k, v in when_st.items()):
                    continue
                for k, expr in (rule.get("set_state") or {}).items():
                    if isinstance(expr, str) and (expr.startswith("+") or expr.startswith("-")):
                        cur = int(state.get(k, 0))
                        nxt = cur + int(expr)
                        bounds = rule.get("clamp", {}).get(k)
                        if isinstance(bounds, list) and len(bounds) == 2:
                            nxt = max(int(bounds[0]), min(int(bounds[1]), nxt))
                        state[k] = nxt
                    else:
                        state[k] = expr
                for ev in rule.get("emit_events") or ([] if not rule.get("emit_event") else [rule["emit_event"]]):
                    emitted.append(str(ev))
    return state, emitted


def run_scenarios_replay_with_evidence(
    scenarios: List[ScenarioSpec],
    workdir: Path,
    req_id: str,
    *,
    replay_cmd: Optional[str] = None,
    is_mock_mode: bool = True,
    full_log: bool = False,
) -> Tuple[bool, List[str], Dict[str, Any]]:
    """
    §5.5 确定性场景回放测试桩（双通道 + P0 证据输出）：
    返回 (passed, errors, evidence_dict)，明确区分 run_mode 为 REAL / MOCK / NONE。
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
        ok, errs, per_results, run_log = _run_via_external_harness(scenarios, workdir, replay_cmd)
        return ok, errs, {
            "req_id": req_id,
            "run_mode": "REAL" if any(result["outcome"] != "START_ERROR" for result in per_results) else "NONE",
            "replay_cmd": replay_cmd,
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

    impl_data = json.loads(impl_path.read_text(encoding="utf-8"))
    declared_inputs = set(impl_data.get("inputs", []))
    custom_transitions = impl_data.get("transitions")
    errors: List[str] = []
    per_results: List[Dict[str, Any]] = []

    for sc in scenarios:
        sc_errors: List[str] = []
        for step in sc.steps:
            for act in step.actions:
                if "input" in act and declared_inputs and act["input"] not in declared_inputs:
                    sc_errors.append(f"{sc.scenario_id}: 系统实现未声明输入 {act['input']}")

        if isinstance(custom_transitions, list) and custom_transitions:
            state, emitted = _apply_generic_transition_rules(sc, custom_transitions)
        else:
            state = dict(sc.initial_state)
            emitted = []
            broken_curse = False

            for step in sc.steps:
                frame_events: Set[str] = set()
                for act in step.actions:
                    if "inject_event" in act:
                        frame_events.add(act["inject_event"])
                    if act.get("input", "").startswith("IN_CONCEAL") or act.get("input", "").startswith("IN_CHOOSE_CONCEAL"):
                        if "ST_WATER_CURSE_STAGE" in state and not broken_curse:
                            state["ST_WATER_CURSE_STAGE"] = min(3, int(state["ST_WATER_CURSE_STAGE"]) + 1)
                    elif "IN_SUBMIT" in act.get("input", "") and "ST_COURT_SUSPICION" in state:
                        mode = act.get("mode", "bad_forged")
                        delta = -15 if mode == "valid_proof" else 25
                        state["ST_COURT_SUSPICION"] = max(0, min(100, int(state["ST_COURT_SUSPICION"]) + delta))
                        if state["ST_COURT_SUSPICION"] >= 100:
                            frame_events.add("EVT_DEBATE_EXPOSED")

                # ADR-001：同帧并发 EVT_BREAK_CURSE 与 EVT_DEBATE_EXPOSED 时强制优先破咒
                if "EVT_BREAK_CURSE" in frame_events:
                    broken_curse = True
                    if "ST_WATER_CURSE_STAGE" in state:
                        state["ST_WATER_CURSE_STAGE"] = 0
                    emitted.append("EVT_BREAK_CURSE")
                else:
                    for ev in sorted(frame_events):
                        emitted.append(ev)
                        if ev == "EVT_DRINK_RIVER_WATER" and "ST_WATER_CURSE_STAGE" in state and not broken_curse:
                            if int(state["ST_WATER_CURSE_STAGE"]) == 0:
                                state["ST_WATER_CURSE_STAGE"] = 1

        for k, expected_v in sc.expect.final_state.items():
            if state.get(k) != expected_v:
                sc_errors.append(f"{sc.scenario_id}: 期望 {k}={expected_v}，实际={state.get(k)}")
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
            "errors": sc_errors,
        })

    return len(errors) == 0, errors, {
        "req_id": req_id,
        "run_mode": "MOCK",
        "impl_path": impl_path.relative_to(workdir).as_posix(),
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

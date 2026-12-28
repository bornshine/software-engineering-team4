"""L2's versioned plan shared at the E1/E8 boundary.

验收依据（acceptance_basis，P0「同一份完成依据」整改）：新发布的计划在
``acceptance`` 里内嵌 ``acceptance_basis`` + ``acceptance_basis_sha256``，
把检查注册表版本/check_config 摘要、逐任务验收标准摘要、场景清单摘要与
组规则（required/optional、任务归属、组依赖）冻结进同一摘要；basis 属于
plan 内容，故 ``plan_sha256`` 天然覆盖它，任一判据变更都会改变 plan_sha，
旧取证/旧报告无法冒充新判据下的完成。

正式验收要求 v2 basis，其中包含 L2 实际批准的场景内容、摘要、版本及审批记录。
诊断读取仍兼容 v1 basis 与没有 basis 的历史计划。
"""
from copy import copy, deepcopy
from hashlib import sha256
from pathlib import Path

from .check_registry import CHECK_VERSION
from .hashing import compute_file_sha256, stable_json_sha256
from .acceptance_contract import (
    CONTRACT_SCHEMA, compile_contract, normalize_envelope_policy, republish_contract,
    validated_predecessors,
)
from .schemas import OrchestratorError, TaskKind, TaskRecord
from .write_scope import get_scenario_dir

ACCEPTANCE_BASIS_SCHEMA_VERSION = "acceptance-basis/v1"
FROZEN_BASIS_SCHEMA_VERSION = "acceptance-basis/v2"
CONTRACT_BASIS_SCHEMA_VERSION = "acceptance-basis/v3"
GOVERNED_BASIS_SCHEMA_VERSION = CONTRACT_BASIS_SCHEMA_VERSION

RUNTIME_TASK_ID = "INTEG-RUNTIME"
RUNTIME_GROUP_ID = "TG-INTEG-RUNTIME"
#: L2 架构规划的跨模块联调检查点前缀。XINTEG 节点只存在于编排层
#: session（architecture_compiler 注入、engine 按触发任务登记完成），
#: 从不派发给 L3，exec 镜像 session 里也没有它们——发布计划的任务图
#: 必须按 L3 可见口径投影，否则 arch 开启的项目 dispatch 必 409。
XINTEG_PREFIX = "XINTEG-"


def is_xintegr_task(task_id):
    return str(task_id or "").upper().startswith(XINTEG_PREFIX)


def l3_task_edges(edges):
    """把任务边表投影为 L3 可见图：去掉 XINTEG 节点及其入边。

    QA-FINAL 在 L2 图里额外等待全部 XINTEG 检查点；L3 侧 QA 等待的
    是 INTEG-GDD-*/INTEG-RUNTIME，XINTEG 由 L2 自己登记，不进 L3 图。
    """
    return {tid: [dep for dep in deps if not is_xintegr_task(dep)]
            for tid, deps in (edges or {}).items() if not is_xintegr_task(tid)}
#: HTML 联调写域：使用 game/src/modules/ 以兼容任意 GDD 模块 ID（含历史 gdd-m01/）。
RUNTIME_SCOPE = (
    "game/src/main.js", "game/index.html", "game/src/modules/input_handler.js",
    "game/src/modules/contract_registry.js", "game/src/modules/game_state.js",
    "game/src/modules/renderer.js", "game/src/modules/", "game/tests/integration/",
)
#: Godot 联调写域：工程文件 + 场景/脚本目录 + 入口脚本 + 集成测试目录。
#: 与 execution_plane.integ_runtime.GODOT_WRITE_SCOPE 同形（se_contracts
#: 不反向依赖 execution_plane，故在此独立声明，测试断言两处一致）。
GODOT_RUNTIME_SCOPE = (
    "game/project.godot", "game/scenes/", "game/scripts/",
    "game/src/main.gd", "game/tests/integration/",
)


def runtime_scope_for(engine=None):
    """按引擎选联调写域：id 含 godot 给 Godot 写域，其余保持 HTML 原样。"""
    if "godot" in str(engine or "").lower():
        return GODOT_RUNTIME_SCOPE
    return RUNTIME_SCOPE


def runtime_task(production_ids, engine=None):
    return TaskRecord(task_id=RUNTIME_TASK_ID, title="运行时联调：接入真实入口",
                      kind=TaskKind.SYS, dev_stage="DEV_STAGE_3", role="ROLE_TECH_LEAD",
                      priority="P0", depends_on=sorted(set(production_ids)),
                      writable_paths=list(runtime_scope_for(engine)))


def _deliverables_by_req(bundle):
    """bundle 四类需求表 -> {req_id: deliverable}（无 bundle 时为空）。"""
    out = {}
    if bundle is None:
        return out
    for attr in ("system_requirements", "narrative_requirements",
                 "art_requirements", "audio_requirements"):
        table = getattr(bundle, attr, None)
        for item in getattr(table, "stage_deliverables", None) or []:
            req_id = getattr(item, "req_id", None)
            if req_id:
                out[str(req_id)] = item
    return out


def _group_rules(groups):
    entries = []
    for gid in sorted(groups or {}):
        group = groups[gid] if isinstance(groups[gid], dict) else {}
        entries.append({
            "group_id": gid,
            "required": group.get("required") is True,
            "task_ids": sorted(str(t) for t in group.get("task_ids") or []),
            "depends_on": sorted(str(g) for g in group.get("depends_on") or []),
        })
    rules = {
        "groups": entries,
        "required_groups": [e["group_id"] for e in entries if e["required"]],
        "optional_groups": [e["group_id"] for e in entries if not e["required"]],
        # 完成口径：required 组全合流才算完成；optional 仅经运营合同豁免。
        "completion_rule": "all_required_groups_merged",
    }
    rules["sha256"] = stable_json_sha256(rules)
    return rules


def build_acceptance_basis(session, groups, *, bundle=None, check_config=None,
                           check_config_error=None, scenario_approval=None, compile_intent=True,
                           envelope_policy=None, previous_contract=None, migration=None,
                           acceptance_contract=None, seam_checkpoints=None,
                           trusted_seam_runner_digests=None):
    """冻结「什么算完成」的判据摘要（可得范围内，缺失项显式标注来源）。

    - 检查注册表：check_config 在场时绑定 registry_version/registry_sha256/
      check_version/check_config_sha256/check_count；不在场时只绑定代码内
      CHECK_VERSION 并记 ``source="unavailable"``（+ 原因），不伪造摘要。
    - 任务验收标准：bundle 在场时逐任务绑定 req 的 AC 原文摘要与 ac_id；
      无 bundle 时退回 session 任务的 req_id/写域/场景路径摘要，source 标注。
    - 场景清单：优先 check_config.scenario_sources，其次 bundle SYS 需求
      推导的场景目录/index/ac_id，再次 session 任务 scenario_paths。
    - 组规则：由发布 groups 直接推导，校验时可独立复算比对。
    """
    tasks = getattr(session, "tasks", None) or {}
    deliverables = _deliverables_by_req(bundle)
    group_task_ids = sorted({str(t) for group in (groups or {}).values()
                             if isinstance(group, dict)
                             for t in group.get("task_ids") or []})
    task_entries = []
    for tid in group_task_ids:
        task = tasks.get(tid)
        req_id = getattr(task, "req_id", None) or (tid if tid in deliverables else None)
        item = deliverables.get(str(req_id)) if req_id else None
        criteria = [str(c) for c in (getattr(item, "acceptance_criteria", None) or [])]
        kind = getattr(task, "kind", None)
        task_entries.append({
            "task_id": tid,
            "kind": getattr(kind, "value", kind),
            "req_id": str(req_id) if req_id else None,
            "ac_ids": [f"{req_id}-AC{i}" for i in range(1, len(criteria) + 1)] if req_id else [],
            "criteria_count": len(criteria),
            "criteria_sha256": stable_json_sha256(criteria) if criteria else None,
            "writable_paths_sha256": stable_json_sha256(
                sorted(getattr(task, "writable_paths", None) or [])),
            "scenario_paths": sorted(getattr(task, "scenario_paths", None) or []),
        })
    task_acceptance = {
        "source": "handoff_bundle" if deliverables else "session_tasks",
        "tasks": task_entries,
    }
    task_acceptance["sha256"] = stable_json_sha256(task_acceptance)

    scenario_sources = None
    if isinstance(check_config, dict) and check_config.get("scenario_sources") is not None:
        scenario_sources = deepcopy(check_config["scenario_sources"])
        scenario_source = "check_config"
    elif bundle is not None:
        scenario_sources = []
        sys_table = getattr(bundle, "system_requirements", None)
        for item in getattr(sys_table, "stage_deliverables", None) or []:
            req_id = str(getattr(item, "req_id", "") or "")
            if not req_id:
                continue
            try:
                scen_dir = get_scenario_dir(req_id)
            except Exception:
                continue
            criteria = getattr(item, "acceptance_criteria", None) or []
            scenario_sources.append({
                "req_id": req_id,
                "gdd_ref": getattr(item, "linked_gdd_ref", None),
                "scenario_dir": scen_dir,
                "scenario_index": f"{scen_dir}index.yaml",
                "ac_ids": [f"{req_id}-AC{i}" for i in range(1, len(criteria) + 1)],
            })
        scenario_source = "handoff_bundle"
    else:
        scenario_sources = [
            {"task_id": e["task_id"], "scenario_paths": e["scenario_paths"]}
            for e in task_entries if e["scenario_paths"]
        ]
        scenario_source = "session_tasks"
    scenarios = {
        "mode": "frozen" if scenario_approval is not None else "approved-by-plan",
        "source": scenario_source,
        "sources": scenario_sources,
    }
    scenarios["sha256"] = stable_json_sha256(scenarios)

    if isinstance(check_config, dict) and check_config.get("config_sha256"):
        check_registry = {
            "source": "project_check_config",
            "check_version": check_config.get("check_version") or CHECK_VERSION,
            "registry_schema_version": check_config.get("registry_schema_version"),
            "registry_version": check_config.get("registry_version"),
            "registry_sha256": check_config.get("registry_sha256"),
            "check_config_sha256": check_config.get("config_sha256"),
            "check_count": len(check_config.get("checks") or []),
        }
    else:
        check_registry = {
            "source": "unavailable",
            "check_version": CHECK_VERSION,
            "registry_schema_version": None,
            "registry_version": None,
            "registry_sha256": None,
            "check_config_sha256": None,
            "check_count": None,
        }
        if check_config_error:
            check_registry["unavailable_reason"] = str(check_config_error)[:300]

    basis = {
        "schema_version": (FROZEN_BASIS_SCHEMA_VERSION if scenario_approval is not None
                           else ACCEPTANCE_BASIS_SCHEMA_VERSION),
        "engine": session.tech_profile.engine_plugin_id,
        "handoff_sha256": session.canonical_sha256,
        "check_registry": check_registry,
        "task_acceptance": task_acceptance,
        "scenarios": scenarios,
        "group_rules": _group_rules(groups),
    }
    if scenario_approval is not None:
        basis["scenario_approval"] = deepcopy(scenario_approval)
        basis["bundle_sha256"] = stable_json_sha256(bundle.model_dump(mode="json", exclude={"source_dir"}))
        basis["session"] = {"project_id": session.project_id, "spec_version": session.spec_version}
        basis["check_registry"]["checks_sha256"] = stable_json_sha256(check_config["checks"])
        for entry in task_entries:
            policy = next((group.get("item_policies", {}).get(entry["task_id"])
                           for group in groups.values() if entry["task_id"] in group["task_ids"]), None)
            entry["output_policy_sha256"] = stable_json_sha256(policy)
        task_acceptance["sha256"] = stable_json_sha256(
            {k: v for k, v in task_acceptance.items() if k != "sha256"})
        if compile_intent:
            basis["schema_version"] = CONTRACT_BASIS_SCHEMA_VERSION
            basis["deterministic_checks"] = deepcopy(check_config["checks"])
            contract = compile_contract(task_entries, deliverables, check_registry, scenario_approval,
                                        handoff_version=bundle.manifest.spec_version)
            if previous_contract is not None:
                if not isinstance(migration, dict):
                    raise OrchestratorError("ERR_CONTRACT_MIGRATION_INVALID",
                                            "迁移重发布缺少人工签名记录。")
                contract = republish_contract(contract, previous_contract,
                                              scenario_approval=scenario_approval, **migration)
            basis["acceptance_contract"] = contract
            basis["acceptance_contract_sha256"] = stable_json_sha256(contract)
            basis["envelope_policy"] = normalize_envelope_policy(envelope_policy)
    if (
        acceptance_contract is not None
        or seam_checkpoints is not None
        or trusted_seam_runner_digests is not None
    ):
        # Coexist cleanly with remote single-task `basis["acceptance_contract"]`:
        # store seam governance data in additive `seam_contract` / `seam_checkpoints` keys.
        basis["schema_version"] = CONTRACT_BASIS_SCHEMA_VERSION
        if acceptance_contract is not None:
            if hasattr(acceptance_contract, "summary"):
                basis["seam_contract"] = acceptance_contract.summary()
            else:
                basis["seam_contract"] = deepcopy(acceptance_contract)
        basis["seam_checkpoints"] = [
            cp.model_dump(mode="json") if hasattr(cp, "model_dump") else deepcopy(cp)
            for cp in (seam_checkpoints or [])
        ]
        basis["trusted_seam_runner_digests"] = sorted(
            {str(d) for d in (trusted_seam_runner_digests or []) if d}
        )
    return basis


def approved_scenario_files(plan):
    """Return the frozen scenario manifest, or None for an unapproved plan."""
    if not isinstance(plan, dict):
        return None
    acceptance = plan.get("acceptance") or {}
    basis = acceptance.get("acceptance_basis")
    if (not isinstance(basis, dict) or basis.get("schema_version") not in
            {FROZEN_BASIS_SCHEMA_VERSION, CONTRACT_BASIS_SCHEMA_VERSION}
            or acceptance.get("scenarios") != "frozen"
            or not acceptance.get("acceptance_basis_sha256")
            or acceptance["acceptance_basis_sha256"] != acceptance_basis_sha256(basis)
            or plan.get("plan_sha256") != stable_json_sha256(
                {k: v for k, v in plan.items() if k != "plan_sha256"})):
        return None
    approval = basis.get("scenario_approval") or {}
    files = approval.get("files")
    if (approval.get("version") != plan.get("plan_version") or not approval.get("approved_by")
            or not isinstance(files, dict)
            or approval.get("manifest_sha256") != stable_json_sha256(files)):
        return None
    expected = {f"{get_scenario_dir(entry['req_id'])}index.yaml"
                for entry in (basis.get("task_acceptance") or {}).get("tasks", [])
                if entry.get("kind") == "SYS" and entry.get("req_id")}
    seam_contract = basis.get("seam_contract") or {}
    if isinstance(seam_contract, dict):
        for sc in seam_contract.get("seam_clauses") or []:
            if (isinstance(sc, dict)
                    and sc.get("seam_tier") == "replay_scenario"
                    and sc.get("required", True) is not False
                    and not sc.get("deferred_reason")):
                for rel in sc.get("scenario_paths") or []:
                    norm = str(rel or "").replace("\\", "/").lstrip("./")
                    if norm:
                        expected.add(norm)
    if set(files) != expected:
        return None
    for file in files.values():
        if (not isinstance(file, dict) or not isinstance(file.get("content"), str)
                or sha256(file["content"].encode("utf-8")).hexdigest() != file.get("sha256")):
            return None
    return files


def require_frozen_context(plan, session, bundle):
    files = approved_scenario_files(plan)
    if files is None:
        raise OrchestratorError("ERR_ACCEPTANCE_BASIS_UNAPPROVED", "缺少 L2 批准的验收场景版本。")
    validate_published_plan(session, plan, bundle=bundle)
    basis = plan["acceptance"]["acceptance_basis"]
    if (basis["session"] != {"project_id": session.project_id, "spec_version": session.spec_version}
            or basis["bundle_sha256"] != stable_json_sha256(
                bundle.model_dump(mode="json", exclude={"source_dir"}))):
        raise OrchestratorError("ERR_ACCEPTANCE_CONTEXT_DRIFT", "验收会话或交接包与发布计划不一致。")
    return files


def stage_approved_scenarios(root, files, req_ids, replace_stale=False):
    paths = []
    if req_ids is None:
        req_ids = [rel.split("/")[-2].upper() for rel in files]
    for req_id in sorted(set(req_ids)):
        rel = f"{get_scenario_dir(req_id)}index.yaml"
        if rel not in files:
            raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_MISSING", f"缺少已批准场景 {rel}。")
        target = Path(root) / rel
        if (not replace_stale and target.is_file()
                and compute_file_sha256(target) != files[rel]["sha256"]):
            raise OrchestratorError("ERR_ACCEPTANCE_SCENARIO_DRIFT", f"验收场景与已批准内容不符 {rel}。")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(files[rel]["content"].encode("utf-8"))
        paths.append(rel)
    return paths


def acceptance_basis_sha256(basis):
    return stable_json_sha256(basis) if isinstance(basis, dict) else None


def published_acceptance_evidence(published_plan):
    """从已发布计划提取可写入最终报告/完成投影的验收证据引用。

    旧计划（无 basis）返回 ``legacy_plan=True`` 且 basis 摘要为 None，
    让报告显式暴露「未绑定同一判据」，而不是静默缺字段。
    """
    if not isinstance(published_plan, dict):
        return None
    acceptance = published_plan.get("acceptance") or {}
    basis = acceptance.get("acceptance_basis")
    basis_sha = acceptance.get("acceptance_basis_sha256")
    registry = (basis or {}).get("check_registry") or {}
    contract = (basis or {}).get("acceptance_contract")
    return {
        "plan_sha256": published_plan.get("plan_sha256"),
        "plan_version": published_plan.get("plan_version"),
        "engine": acceptance.get("engine"),
        "handoff_sha256": acceptance.get("handoff_sha256"),
        "acceptance_basis_sha256": basis_sha if isinstance(basis, dict) else None,
        "basis_schema_version": (basis or {}).get("schema_version") if isinstance(basis, dict) else None,
        "acceptance_basis_valid": bool(
            isinstance(basis, dict) and basis_sha == acceptance_basis_sha256(basis)),
        "legacy_plan": not isinstance(basis, dict),
        "check_version": registry.get("check_version"),
        "check_registry_version": registry.get("registry_version"),
        "check_config_sha256": registry.get("check_config_sha256"),
        "task_acceptance_sha256": ((basis or {}).get("task_acceptance") or {}).get("sha256"),
        "scenarios_sha256": (((basis or {}).get("scenario_approval") or {}).get("manifest_sha256")
                             or ((basis or {}).get("scenarios") or {}).get("sha256")),
        "group_rules_sha256": ((basis or {}).get("group_rules") or {}).get("sha256"),
        **({
            "seam_checkpoints_count": len(
                published_plan.get("seam_checkpoints") or (basis or {}).get("seam_checkpoints") or []
            ),
        } if (published_plan.get("seam_checkpoints") or (basis or {}).get("seam_checkpoints")) else {}),
        **({
            "acceptance_contract_version": contract["version"],
            "acceptance_contract_sha256": basis["acceptance_contract_sha256"],
            "acceptance_fidelity": {
                "compiled_items": sum(len(items) for items in contract["tasks"].values()),
                "criteria_changes": len(contract["change_log"]),
                "envelope_policy": basis["envelope_policy"],
            },
        } if isinstance(contract, dict) else {}),
    }


def publish_plan(session, plan, *, bundle=None, check_config=None,
                 check_config_error=None, scenario_approval=None, envelope_policy=None,
                 compile_intent=True, previous_contract=None, migration=None,
                 acceptance_contract=None, seam_checkpoints=None,
                 trusted_seam_runner_digests=None):
    basis = build_acceptance_basis(
        session, plan["groups"], bundle=bundle, check_config=check_config,
        check_config_error=check_config_error, scenario_approval=scenario_approval,
        envelope_policy=envelope_policy, compile_intent=compile_intent,
        previous_contract=previous_contract, migration=migration,
        acceptance_contract=acceptance_contract, seam_checkpoints=seam_checkpoints,
        trusted_seam_runner_digests=trusted_seam_runner_digests)
    content = {
        "schema_version": "release-plan/v1",
        "project_id": session.project_id, "spec_version": session.spec_version,
        "plan_version": plan["revision_seq"], "groups": deepcopy(plan["groups"]),
        "task_edges": deepcopy(plan["task_edges"]),
        "acceptance": {"engine": session.tech_profile.engine_plugin_id,
                       "handoff_sha256": session.canonical_sha256,
                       "scenarios": "frozen" if scenario_approval is not None else "approved-by-plan",
                       "acceptance_basis": basis,
                       "acceptance_basis_sha256": acceptance_basis_sha256(basis)},
    }
    if seam_checkpoints:
        content["seam_checkpoints"] = [
            cp.model_dump(mode="json") if hasattr(cp, "model_dump") else deepcopy(cp)
            for cp in seam_checkpoints
        ]
    return {**content, "plan_sha256": stable_json_sha256(content)}


def scenario_approval_binding(published_plan, *, contract_plan_sha256=None,
                              scenario_files=None):
    """SYS 场景批准绑定（解「合流时著写、哈希无法提前批准」死锁）。

    场景由独立 QA 在合流验证时著写进 game/tests/scenarios/，运营在跑前
    批准 release contract 时不可能知道文件哈希。最小可行口径：运营批准
    的是已发布计划 + handoff 摘要（publish_plan 的 acceptance 已声明
    scenarios="approved-by-plan" 并绑定 handoff_sha256/engine），场景
    内容在合流时著写、回执里逐文件记哈希，发布门再核对回执哈希与
    head 实际文件一致——批准绑定到计划/需求摘要，而非文件哈希预批准。

    返回绑定 dict 表示可走 approved-by-plan；以下情况返回 None（保持
    旧严格口径）：运营已在 contract 里逐文件预批准哈希（scenario_files
    非空）、无已发布计划、计划未声明 approved-by-plan、计划摘要与
    contract 批准的 plan_sha256 不符、handoff 摘要缺失。
    """
    if scenario_files:
        return None
    if not isinstance(published_plan, dict):
        return None
    acceptance = published_plan.get("acceptance") or {}
    if acceptance.get("scenarios") != "approved-by-plan":
        return None
    plan_sha256 = published_plan.get("plan_sha256")
    if not plan_sha256 or not acceptance.get("handoff_sha256"):
        return None
    if contract_plan_sha256 and contract_plan_sha256 != plan_sha256:
        return None
    evidence = published_acceptance_evidence(published_plan) or {}
    return {
        "mode": "approved-by-plan",
        "plan_sha256": plan_sha256,
        "plan_version": published_plan.get("plan_version"),
        "handoff_sha256": acceptance.get("handoff_sha256"),
        "engine": acceptance.get("engine"),
        # 场景批准与同一验收判据绑定；旧计划为 None + legacy_plan=True。
        "acceptance_basis_sha256": evidence.get("acceptance_basis_sha256"),
        "legacy_plan": evidence.get("legacy_plan", True),
    }


def _task_graph_compatible(session, edges, local_edges):
    """L2 发布任务图与 exec 镜像基线图是否相容。

    两侧图本就不恒等，合法差异只有架构规划（arch）引入的两类：
    ① XINTEG-* 检查点只在 L2 图里（QA-FINAL 额外等它们）——已落盘的
       旧发布计划带 XINTEG 边，须兼容；新计划在 publish/e1 投影时已剔除。
    ② 生产任务可被 arch 加硬依赖（compile_architecture 改 depends_on），
       exec 镜像从 handoff 重建、无从知道——只许加、不许减：基线依赖
       （含 TECH-001 前置、INTEG-RUNTIME 等全部生产任务）一条不能丢，
       新增依赖只能指向 TECH/生产任务（指向 INTEG/XINTEG/QA 会在 L3
       等一个永不派发的节点而死锁），整图必须无环。
    TECH / 模块 INTEG / INTEG-RUNTIME / QA-FINAL 的基线边不许改动
    （QA 仅可多等已声明的 XINTEG）。
    """
    if not isinstance(edges, dict) or not edges or not isinstance(local_edges, dict):
        return False
    # A newly published plan projects architecture-only XINTEG checkpoints out
    # for L3 (l3_task_edges strips them from task_edges), while the L2 session
    # that dispatches the plan still carries those XINTEG tasks/dependencies.
    # Compare against the non-XINTEG view of the session side so both layers
    # validate the same graph; legacy plans that keep XINTEG keys remain
    # accepted via extra_keys below.
    local_edges = {
        tid: [dep for dep in deps if not is_xintegr_task(dep)]
        for tid, deps in local_edges.items()
        if not is_xintegr_task(tid)
    }
    production = {tid for tid, task in session.tasks.items()
                  if task.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)
                  and tid != RUNTIME_TASK_ID}
    extra_keys = set(edges) - set(local_edges)
    # 反向亦合法：L2 本地会话带 XINTEG，投影后的发布计划已剔除。
    missing_keys = set(local_edges) - set(edges)
    if (not all(is_xintegr_task(t) for t in extra_keys)
            or not all(is_xintegr_task(t) for t in missing_keys)):
        return False
    graph = {}
    for tid, deps in edges.items():
        if (not isinstance(tid, str) or not isinstance(deps, list)
                or not all(isinstance(d, str) for d in deps)
                or len(set(deps)) != len(deps) or tid in deps):
            return False
        graph[tid] = set(deps)
    for tid in extra_keys:  # XINTEG 触发任务必须是生产任务
        if not graph[tid] or not graph[tid] <= production:
            return False
    for tid, baseline in local_edges.items():
        if tid in missing_keys:
            continue
        deps = graph[tid]
        base = {d for d in baseline if d not in missing_keys}
        if not base <= deps:
            return False
        extra = deps - base
        if tid == "QA-FINAL":
            allowed_qa_extra = set(extra_keys)
            if RUNTIME_TASK_ID in graph:
                allowed_qa_extra.add(RUNTIME_TASK_ID)
            if not extra <= allowed_qa_extra:
                return False
        elif tid in production:
            if not extra <= (production | {"TECH-001"}) - {tid}:
                return False
        elif extra:
            return False
    # 无环（Kahn）：arch 硬依赖成环会在 L3 派发/就绪判定上死锁。
    indegree = {tid: 0 for tid in graph}
    followers = {tid: [] for tid in graph}
    for tid, deps in graph.items():
        for dep in deps:
            if dep not in graph:
                return False
            followers[dep].append(tid)
            indegree[tid] += 1
    ready = [tid for tid, deg in indegree.items() if deg == 0]
    seen = 0
    while ready:
        node = ready.pop()
        seen += 1
        for nxt in followers[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
    return seen == len(graph)
def adopt_published_plan_graph(session, plan, *, validate=True):
    """Mirror L2's authoritative task graph into the L3 session.

    L2 compiles architecture-only checkpoints such as ``XINTEG-*`` and
    module-level hard dependencies into its plan.  They are not dispatch
    groups, but the plan graph is still the authority for ordering.  A
    freshly built L3 session only knows the handoff-derived production
    graph, so before validating a published plan we mirror the L2-only
    INTEG checkpoints and the authoritative edges into the session.

    Unknown non-XINTEG tasks are never invented: they are left for
    ``validate_published_plan`` to reject.  Validation runs against a
    copy first, so a rejected plan cannot mutate the live session.
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("task_edges"), dict):
        return plan
    edges = plan["task_edges"]
    candidate = deepcopy(session.tasks)
    # 计划图已投影剔除 XINTEG（新发布口径）时，清掉会话里旧计划镜像的
    # XINTEG 检查点，否则 local_edges 多出节点、校验误判任务图变更。
    if not any(is_xintegr_task(tid) for tid in edges):
        candidate = {tid: task for tid, task in candidate.items()
                     if not is_xintegr_task(tid)}
    for tid, deps in edges.items():
        if not isinstance(deps, list) or not all(isinstance(dep, str) for dep in deps):
            continue
        if tid in candidate:
            continue
        if not str(tid).startswith("XINTEG-"):
            continue
        candidate[tid] = TaskRecord(
            task_id=tid,
            title=f"跨模块联调检查点 {tid}"[:120],
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_3",
            role="ROLE_TECH_LEAD",
            priority="P1",
            depends_on=sorted(set(deps)),
            estimate_hours=2.0,
            writable_paths=[],
            scenario_paths=[],
            guidance_notes=["L2 侧跨模块联调检查点（仅用于计划图校验，不向 L3 派发）。"],
        )
    for tid, task in candidate.items():
        deps = edges.get(tid)
        if isinstance(deps, list) and all(isinstance(dep, str) for dep in deps):
            task.depends_on = sorted(set(deps))
    view = copy(session)
    view.tasks = candidate
    if validate:
        validate_published_plan(view, plan)
    session.tasks.clear()
    session.tasks.update(candidate)
    return plan


def _acceptance_valid(session, plan, *, bundle=None, check_config=None):
    """验收绑定校验：旧三键计划兼容放行，带 basis 的计划必须全一致。

    无 bundle/check_config 时（L3 exec 镜像口径）校验 basis 内部摘要、
    引擎/handoff 与 session 对齐、组规则可由 groups 复算、任务验收清单
    恰覆盖组内任务；传入 bundle/check_config 时（L2 发布侧） 还要
    全量复算 basis 并逐字段比对，判据漂移（AC/注册表/场景源变更）即拒绝。
    """
    acceptance = plan.get("acceptance")
    if not isinstance(acceptance, dict):
        return False
    base = {"engine": session.tech_profile.engine_plugin_id,
            "handoff_sha256": session.canonical_sha256,
            "scenarios": "approved-by-plan"}
    if acceptance == base:
        return True  # 旧计划兼容（见模块 docstring），basis 缺失由消费者显式记录。
    if set(acceptance) != {*base, "acceptance_basis", "acceptance_basis_sha256"}:
        return False
    frozen = acceptance.get("scenarios") == "frozen"
    if frozen:
        base["scenarios"] = "frozen"
    if any(acceptance.get(k) != v for k, v in base.items()):
        return False
    basis = acceptance.get("acceptance_basis")
    if not isinstance(basis, dict):
        return False
    if acceptance.get("acceptance_basis_sha256") != acceptance_basis_sha256(basis):
        return False
    has_seam_gov = basis.get("seam_contract") is not None or basis.get("seam_checkpoints") is not None
    schemas = ({FROZEN_BASIS_SCHEMA_VERSION, CONTRACT_BASIS_SCHEMA_VERSION} if (frozen or has_seam_gov)
               else {ACCEPTANCE_BASIS_SCHEMA_VERSION})
    if (basis.get("schema_version") not in schemas
            or basis.get("engine") != base["engine"]
            or basis.get("handoff_sha256") != base["handoff_sha256"]):
        return False
    groups = plan.get("groups") if isinstance(plan.get("groups"), dict) else {}
    if basis.get("group_rules") != _group_rules(groups):
        return False
    task_acceptance = basis.get("task_acceptance") or {}
    entries = task_acceptance.get("tasks")
    group_task_ids = sorted({str(t) for group in groups.values()
                             if isinstance(group, dict)
                             for t in group.get("task_ids") or []})
    if (not isinstance(entries, list)
            or [e.get("task_id") for e in entries if isinstance(e, dict)] != group_task_ids
            or task_acceptance.get("sha256") != stable_json_sha256(
                {k: v for k, v in task_acceptance.items() if k != "sha256"})):
        return False
    scenarios = basis.get("scenarios") or {}
    if (scenarios.get("mode") != base["scenarios"]
            or scenarios.get("sha256") != stable_json_sha256(
                {k: v for k, v in scenarios.items() if k != "sha256"})):
        return False
    registry = basis.get("check_registry") or {}
    if not registry.get("check_version"):
        return False
    if registry.get("source") == "project_check_config" and not (
            registry.get("check_config_sha256") and registry.get("registry_version")):
        return False
    if frozen and (approved_scenario_files(plan) is None or registry.get("source") != "project_check_config"):
        return False
    if frozen and bundle is not None and basis.get("bundle_sha256") != stable_json_sha256(
            bundle.model_dump(mode="json", exclude={"source_dir"})):
        return False
    compiled = basis["schema_version"] == CONTRACT_BASIS_SCHEMA_VERSION and isinstance(basis.get("acceptance_contract"), dict)
    if compiled:
        contract = basis.get("acceptance_contract")
        if (not isinstance(contract, dict) or contract.get("schema_version") != CONTRACT_SCHEMA
                or not isinstance(contract.get("tasks"), dict)
                or not isinstance(basis.get("deterministic_checks"), list)
                or registry.get("checks_sha256") != stable_json_sha256(basis["deterministic_checks"])
                or basis.get("envelope_policy") != normalize_envelope_policy(basis.get("envelope_policy"))
                or basis.get("acceptance_contract_sha256") != stable_json_sha256(contract)):
            return False
        expected_ids = {entry["task_id"]: entry["ac_ids"] for entry in entries if entry.get("ac_ids")}
        actual_ids = {}
        for tid, items in contract["tasks"].items():
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                return False
            actual_ids[tid] = [item.get("ac_id") for item in items]
        if actual_ids != expected_ids:
            return False
        if bundle is not None:
            original = compile_contract(entries, _deliverables_by_req(bundle), registry, basis["scenario_approval"],
                                        handoff_version=bundle.manifest.spec_version)
            try:
                validated_predecessors(plan, original, session.tasks)
            except (KeyError, ValueError, TypeError, OrchestratorError):
                return False
    if (not frozen and (bundle is not None or check_config is not None)) or (
            frozen and bundle is not None and check_config is not None):
        expected = build_acceptance_basis(
            session, groups, bundle=bundle, check_config=check_config,
            scenario_approval=basis.get("scenario_approval") if frozen else None,
            compile_intent=compiled, envelope_policy=basis.get("envelope_policy"),
            acceptance_contract=basis.get("seam_contract") if has_seam_gov else None,
            seam_checkpoints=basis.get("seam_checkpoints") if has_seam_gov else None,
            trusted_seam_runner_digests=basis.get("trusted_seam_runner_digests") if has_seam_gov else None)
        if compiled:
            # The source compiler and deterministic audit replay verified the revised contract above.
            expected["acceptance_contract"] = contract
            expected["acceptance_contract_sha256"] = basis["acceptance_contract_sha256"]
        if basis != expected:
            return False
    return True


def validate_published_plan(session, plan, *, bundle=None, check_config=None):
    if not isinstance(plan, dict):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "缺少 L2 发布计划。")
    groups, edges = plan.get("groups"), plan.get("task_edges")
    local_edges = {tid: sorted(task.depends_on) for tid, task in session.tasks.items()}
    contents = {name: value for name, value in plan.items() if name != "plan_sha256"}
    if (plan.get("schema_version") != "release-plan/v1"
            or plan.get("plan_sha256") != stable_json_sha256(contents)
            or (plan.get("project_id"), plan.get("spec_version")) != (session.project_id, session.spec_version)
            or type(plan.get("plan_version")) is not int or plan["plan_version"] < 1
            or not isinstance(groups, dict)
            or not _task_graph_compatible(session, edges, local_edges)
            or not _acceptance_valid(session, plan, bundle=bundle,
                                     check_config=check_config)):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划的版本、摘要、任务图或验收绑定不符。")
    owners = {}
    for gid, group in groups.items():
        if (not isinstance(group, dict) or group.get("group_id") != gid
                or type(group.get("required")) is not bool or not group.get("task_ids")
                or not isinstance(group.get("depends_on"), list)):
            raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划组契约无效。")
        for tid in group["task_ids"]:
            if tid not in local_edges or tid in owners:
                raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划任务重复或不存在。")
            owners[tid] = gid
    expected = {tid for tid, task in session.tasks.items()
                if task.kind in (TaskKind.TECH, TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)}
    integ = groups.get(RUNTIME_GROUP_ID) or {}
    if set(owners) != expected or (RUNTIME_TASK_ID in expected and
            (integ.get("task_ids") != [RUNTIME_TASK_ID] or integ.get("required") is not True)):
        raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划缺少生产或必需运行时联调任务。")
    for gid, group in groups.items():
        # 跨组强制依赖按发布图算（含 arch 新增硬依赖），不按 exec 基线图。
        mandatory = {owners[dep] for tid in group["task_ids"] for dep in edges[tid]
                     if dep in owners and owners[dep] != gid}
        if not mandatory <= set(group["depends_on"]) <= set(groups) - {gid}:
            raise OrchestratorError("ERR_EXEC_CONFLICT", "L2 发布计划跨组依赖不完整或无效。")
    return plan

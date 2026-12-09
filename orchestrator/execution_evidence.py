"""Run and bind the two formal E8 checks to a frozen execution package."""

from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import yaml

from .check_registry import is_production_pass, validate_evidence_record
from .execution_integration import IntegrationError, _blob_digest, _checked_target, _git
from .handoff_loader import compute_file_sha256
from .schemas import CheckEvidenceRecord, OrchestratorError, TaskKind
from .verifier.scenario_runner import load_scenarios_from_dir, run_scenarios_replay_with_evidence, validate_scenarios

E8_GATE_VERSION = "execution-e8/v1"
BUILD_CHECK = "INTEG.BUILD.SMOKE"
REPLAY_CHECK = "INTEG.SCENARIO.REPLAY"
REQUIRED_CHECKS = {BUILD_CHECK, REPLAY_CHECK}


def replay_scope(plan, session, group):
    """Select systems from the module, its effective DAG, and upstream execution groups."""
    pending_groups = [group["group_id"]]
    seen_groups = set()
    pending_tasks = [f'INTEG-{group["manifest"]["groups"][0]["gdd_ref"]}']
    while pending_groups:
        gid = pending_groups.pop()
        if gid in seen_groups:
            continue
        seen_groups.add(gid)
        entry = plan["groups"][gid]
        pending_tasks.extend(entry["task_ids"])
        pending_groups.extend(entry["depends_on"])
    seen_tasks = set()
    while pending_tasks:
        tid = pending_tasks.pop()
        if tid in seen_tasks:
            continue
        seen_tasks.add(tid)
        pending_tasks.extend(plan["task_edges"].get(tid, ()))
    return sorted(tid for tid in seen_tasks if session.tasks[tid].kind == TaskKind.SYS)


def e8_target(session, group, receipt, check_config, scope, run_id):
    return {
        "project_id": session.project_id, "spec_version": session.spec_version, "stage": "E8_RECEIPT",
        "group_id": group["group_id"], "module_id": group["manifest"]["groups"][0]["gdd_ref"],
        "authorization_id": group["manifest"]["authorization_id"],
        "revision_seq": group["manifest"]["revision_seq"],
        "candidate_id": receipt["candidate_id"], "package_sha256": receipt["package_sha256"],
        "integration_base": receipt["integration_base"], "candidate_commit": receipt["candidate_commit"],
        "candidate_tree": receipt["candidate_tree"], "check_config_sha256": check_config["config_sha256"],
        "included_sys_tasks": scope, "gate_version": E8_GATE_VERSION, "run_id": run_id,
    }


def run_e8_checks(manager, session, bundle, receipt, target, check_config):
    git = manager.git_for(session.project_id)
    run_id = target["run_id"]
    version = check_config["check_version"]
    enabled = {check["id"] for check in check_config["checks"] if check["applicable"]}
    if not REQUIRED_CHECKS <= enabled or not target["included_sys_tasks"]:
        raise IntegrationError("E8_CHECK_CONFIG", "检查配置缺少模块生产验收范围。")
    with TemporaryDirectory(prefix="se-e8-checks-") as tmp:
        root = Path(tmp) / "candidate"
        if not git.create_worktree(root, target["candidate_commit"]):
            raise IntegrationError("E8_WORKTREE", "无法为正式 E8 建立隔离候选工作树。")
        try:
            _check_worktree(git, root, target)
            _, build, _ = manager.run_build_and_smoke(
                session, target_dir=root, stage="E8_RECEIPT", target_id=f"e8_{run_id}",
                is_mock_mode=False, require_both=True, candidate_commit=target["candidate_commit"],
                candidate_tree=target["candidate_tree"], integration_base=target["integration_base"],
            )
            build = build.model_copy(update={"target": target, "check_version": version})
            _check_worktree(git, root, target)
            replay = _run_module_replay(manager, git, root, session, bundle, target, check_config)
            _check_worktree(git, root, target)
        finally:
            git.remove_worktree(root)

    records = [build.model_dump(mode="json"), replay.model_dump(mode="json")]
    records = manager.store.guard.redact_obj(records)
    archive = manager.store.write_evidence_json(
        session.project_id, "E8_RECEIPT", f"e8_{run_id}.json", {"target": target, "checks": records}
    )
    archived_sha256 = compute_file_sha256(manager.store.project_dir(session.project_id) / archive)
    failed = [r["check_id"] for r in records if validate_evidence_record(r) or not is_production_pass(r)]
    if failed:
        raise IntegrationError("E8_REAL_CHECKS", "正式 E8 的构建、冒烟或模块回放未通过。",
                               {"failed_checks": failed, "archive": archive, "target": target, "checks": records})
    return {
        **receipt,
        "verification": [*receipt["verification"],
                         {**records[0], "detail": "同候选真实构建和冒烟通过"},
                         {**records[1], "detail": "同候选真实模块回放通过"}],
        "e8_evidence": {"run_id": run_id, "archive": archive, "archive_sha256": archived_sha256},
    }


def _check_worktree(git, root, target):
    if (_git(git, ["rev-parse", "HEAD"], cwd=root) != target["candidate_commit"]
            or _git(git, ["rev-parse", "HEAD^{tree}"], cwd=root) != target["candidate_tree"]
            or _git(git, ["status", "--porcelain", "--untracked-files=no"], cwd=root)):
        raise IntegrationError("E8_CHECK_TREE_CHANGED", "检查工作区的候选提交或受控文件已改变。")


def _run_module_replay(manager, git, root, session, bundle, target, check_config):
    sources = {row["req_id"]: row for row in check_config["scenario_sources"]}
    requirements = {item.req_id: item for item in bundle.system_requirements.stage_deliverables}
    entries, errors = [], []
    for tid in target["included_sys_tasks"]:
        req_id = session.tasks[tid].req_id
        source = sources.get(req_id)
        try:
            if not source:
                raise ValueError("缺少项目登记的场景来源。")
            path = source["scenario_index"]
            index = _checked_target(root, path, [source["scenario_dir"]])
            sha = _blob_digest(git, target["candidate_commit"], path)
            if not sha or not index.is_file() or compute_file_sha256(index) != sha:
                raise ValueError("缺少与候选 Git 对象匹配的独立场景索引。")
            scenarios = load_scenarios_from_dir(root, req_id)
            validate_scenarios(scenarios, requirements[req_id], session.state_events)
            if not scenarios or {ac for sc in scenarios for ac in sc.covers} != set(source["ac_ids"]):
                raise ValueError("候选场景不完整或超出声明条款范围。")
        except (ValueError, OSError, yaml.YAMLError, OrchestratorError, IntegrationError) as exc:
            errors.append(f"{tid}: {exc}")
            continue
        ok, failures, evidence = run_scenarios_replay_with_evidence(
            scenarios, root, req_id, replay_cmd=check_config["commands"]["scenario_replay"],
            is_mock_mode=False, full_log=True,
        )
        log = evidence.pop("run_log")
        if log:
            log_name = f'e8_{target["run_id"]}_replay_{len(entries) + 1}.log'
            evidence["run_log_path"] = manager.store.write_evidence_log(session.project_id, log_name, log)
        entries.append({**evidence, "task_id": tid, "scenario_index_path": path, "scenario_index_sha256": sha})
        if not ok:
            errors.extend(failures)

    real = bool(entries) and all(entry["run_mode"] == "REAL" for entry in entries)
    complete = len(entries) == len(target["included_sys_tasks"]) and real
    return CheckEvidenceRecord(
        check_id=REPLAY_CHECK, target=target, check_version=check_config["check_version"],
        result=("FAIL" if errors else "PASS") if complete else "NOT_RUN",
        run_mode="REAL" if complete else "NONE",
        evidence={"module_id": target["module_id"], "included_sys_tasks": target["included_sys_tasks"],
                  "replay_entries": entries, "errors": errors},
    )


def verify_e8_checks(manager, session, group, receipt, check_config, scope):
    """Accept only the two proofs produced for this package and check configuration."""
    evidence = receipt.get("e8_evidence") or {}
    run_id = evidence.get("run_id")
    if not isinstance(run_id, str) or len(run_id) != 32 or any(ch not in "0123456789abcdef" for ch in run_id):
        raise IntegrationError("E8_EVIDENCE_STALE", "缺少当前正式 E8 证据，请重新技术接收。")
    target = e8_target(session, group, receipt, check_config, scope, run_id)
    records = [rec for rec in receipt["verification"] if rec["check_id"] in REQUIRED_CHECKS]
    if (len(records) != len(REQUIRED_CHECKS) or {rec["check_id"] for rec in records} != REQUIRED_CHECKS
            or any(validate_evidence_record(rec) or not is_production_pass(rec)
                   or rec["target"] != target or rec["check_version"] != check_config["check_version"] for rec in records)):
        raise IntegrationError("E8_EVIDENCE_STALE", "正式 E8 证据与当前包、候选或检查配置不符。")
    checks = {record["check_id"]: record["evidence"] for record in records}
    if not _complete_run(checks[BUILD_CHECK], checks[REPLAY_CHECK], check_config, scope):
        raise IntegrationError("E8_EVIDENCE_STALE", "正式 E8 缺少构建、冒烟或完整的逐场景结果。")
    expected = f"evidence/E8_RECEIPT/e8_{run_id}.json"
    archive = manager.store.project_dir(session.project_id) / expected
    if (evidence.get("archive") != expected or not archive.is_file()
            or compute_file_sha256(archive) != evidence.get("archive_sha256")):
        raise IntegrationError("E8_EVIDENCE_STALE", "正式 E8 归档缺失或摘要已变化。")


def _complete_run(build, replay, config, scope):
    if build.get("exit_codes") != {"build": 0, "smoke": 0} or not build.get("build_and_smoke_log_path"):
        return False
    entries = replay.get("replay_entries", [])
    if not entries or [entry.get("task_id") for entry in entries] != scope:
        return False
    expected = {source["req_id"]: source["ac_ids"] for source in config["scenario_sources"]}
    for entry in entries:
        rows = entry.get("per_scenario_results", [])
        declared = expected.get(entry.get("req_id"))
        if (entry.get("run_mode") != "REAL" or not entry.get("run_log_path") or not rows or declared is None
                or entry.get("ac_coverage") != sorted(declared)
                or [row.get("scenario_id") for row in rows] != entry.get("scenario_ids")
                or not all(row.get("passed") is True and row.get("outcome") == "PASSED"
                           and row.get("exit_code") == 0 for row in rows)):
            return False
    return True

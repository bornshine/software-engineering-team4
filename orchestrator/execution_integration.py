"""Stage verified execution packages and fast-forward the local project sandbox."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from .context_packer import pack_task_context
from .execution_artifacts import artifact_bytes
from .handoff_loader import compute_file_sha256
from .tech_bootstrap import get_scenario_dir
from .verifier import author_scenarios_for_sys, run_level1_checks
from .workers import MockWorker
from .workspace_manager import _snapshot_tree, is_path_allowed


class IntegrationError(Exception):
    def __init__(self, code, detail, evidence=None):
        super().__init__(detail)
        self.code = code
        self.evidence = evidence or {}


CONTRACT_PATHS = ("contracts/tech_profile.yaml", "contracts/state_events.json", "contracts/asset_schemas.json")


def _git(git, args, *, cwd=None):
    ok, output = git._run_git(args, cwd=cwd)
    if not ok:
        raise IntegrationError("GIT_ERROR", output or "项目沙箱 Git 操作失败。")
    return output


def _main_head(git):
    if not (git.repo_dir / ".git").is_dir():
        raise IntegrationError("PROJECT_REPO", "独立的本地项目 Git 沙箱不存在。")
    if Path(_git(git, ["rev-parse", "--show-toplevel"])).resolve() != git.repo_dir:
        raise IntegrationError("PROJECT_REPO", "当前 Git 根目录与项目沙箱不一致。")
    if _git(git, ["symbolic-ref", "--short", "HEAD"]) != "main":
        raise IntegrationError("PROJECT_BRANCH", "项目沙箱须检出本地 main。")
    return _git(git, ["rev-parse", "HEAD"])


def _clean_main(git):
    head = _main_head(git)
    dirty = _git(git, ["status", "--porcelain", "--untracked-files=all"])
    if dirty:
        raise IntegrationError("PROJECT_DIRTY", "主工程存在本地改动，请先处理再重试。", {"git_status": dirty})
    return head


def _checked_target(root, path, scope):
    target = root / path
    if not is_path_allowed(path, scope) or not target.resolve().is_relative_to(root.resolve()):
        raise IntegrationError("WRITE_SCOPE", f"文件超出写域：{path}")
    for node in (target, *target.parents):
        if node == root:
            break
        if node.is_symlink() or node.is_junction():
            raise IntegrationError("PATH_LINK", f"集成路径包含链接：{path}")
    return target


def _import_file(root, path, data, sha, scope, previous_blob):
    target = _checked_target(root, path, scope)
    if target.exists():
        if not target.is_file():
            raise IntegrationError("FILE_CONFLICT", f"工程路径已被占用：{path}", {"path": path})
        if compute_file_sha256(target) != sha:
            if not previous_blob(path):
                raise IntegrationError("FILE_CONFLICT", f"工程已有不同内容：{path}", {"path": path})
            target.write_bytes(data)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if compute_file_sha256(target) != sha:
        raise IntegrationError("FILE_DIGEST", f"导入文件校验失败：{path}")


def check_delta_workspace(manager, session):
    _clean_main(manager.git_for(session.project_id))


def prepare_package(manager, session, bundle, group):
    git = manager.git_for(session.project_id)
    base = _clean_main(git)
    package = group["delivery"]
    for dep in group["upstream"].values():
        reachable, _ = git._run_git(["merge-base", "--is-ancestor", dep["candidate_commit"], base])
        if not reachable:
            raise IntegrationError("UPSTREAM_GIT", "上游生效提交已脱离当前工程基线。")
    previous = group.get("previous_delivery", {}).get("candidate_commit")
    previous_paths = set()
    if previous and git._run_git(["merge-base", "--is-ancestor", previous, base])[0]:
        previous_paths = set(_git(git, ["diff-tree", "--no-commit-id", "--name-only", "-r", previous]).splitlines())
    candidate_ref = f'refs/exec-candidates/{package["candidate_id"]}-{base}'
    # The temporary checkout has the same Git objects and committed baseline as the
    # main project, and is removed regardless of the check outcome.
    attempt_root = manager.attempts_root(session.project_id)
    attempt_root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="exec-", dir=attempt_root) as temp:
        workdir = Path(temp) / "candidate"
        if not git.create_worktree(workdir, base):
            raise IntegrationError("WORKTREE_CREATE", "无法创建基于工程 HEAD 的隔离候选工作树。")
        try:
            def previous_blob_matches(path):
                if path not in previous_paths:
                    return False
                found, previous_blob = git._run_git(["rev-parse", "--verify", f"{previous}:{path}"])
                return found and _git(git, ["hash-object", "--", path], cwd=workdir) == previous_blob

            verification = _validate_package(manager, session, bundle, group, workdir, previous_blob_matches)
            if _clean_main(git) != base:
                raise IntegrationError("BASE_CHANGED", "技术接收时工程 HEAD 已变化，请重新接收。")
            stage = ["game", *CONTRACT_PATHS] if group.get("carried_from_spec") else ["game"]
            _git(git, ["add", "-A", "--", *stage], cwd=workdir)
            # Keep a receipt-specific commit even if all already imported bytes match.
            _git(git, ["commit", "--allow-empty", "-m",
                       f'Execution package {group["group_id"]} {package["package_sha256"]}'], cwd=workdir)
            commit = _git(git, ["rev-parse", "HEAD"], cwd=workdir)
            tree = _git(git, ["rev-parse", "HEAD^{tree}"], cwd=workdir)
            exists, pinned = git._run_git(["rev-parse", "--verify", candidate_ref])
            if exists:
                if _git(git, ["rev-parse", f"{pinned}^{{tree}}"]) != tree:
                    raise IntegrationError("CANDIDATE_CONFLICT", "同一包和基线已有不同的候选树。")
                commit = pinned
            else:
                _git(git, ["update-ref", candidate_ref, commit, "0" * len(commit)])
            return {"integration_base": base, "candidate_commit": commit, "candidate_tree": tree,
                    "verification": verification, "check_version": "execution-integration/v1"}
        finally:
            git.remove_worktree(workdir)


def _validate_package(manager, session, bundle, group, root, previous_blob):
    tracked_before = _snapshot_tree(root)
    allowed = ["game/src/generated/"]
    if group.get("carried_from_spec"):
        for path in CONTRACT_PATHS:
            _checked_target(root, path, CONTRACT_PATHS)
        manager.write_contracts_to_main(session, workspace=root)
        allowed.extend(CONTRACT_PATHS)
    paths = []
    for item in group["items"].values():
        scope = item["write_scope"]
        allowed.extend(scope)
        for file in item["versions"][-1]["files"]:
            _import_file(root, file["path"], artifact_bytes(file), file["sha256"], scope, previous_blob)
            paths.append(file["path"])
        if item["discipline"] != "system" or item.get("derived"):
            continue
        sys_id = item["req_id"]
        scenario_dir = get_scenario_dir(sys_id)
        allowed.append(scenario_dir)
        system = next(s for s in bundle.system_requirements.stage_deliverables if s.req_id == sys_id)
        with TemporaryDirectory(prefix="se-scenarios-") as scenario_temp:
            scenario_root = Path(scenario_temp)
            _, files = author_scenarios_for_sys(bundle, system, session.state_events, scenario_root)
            for path in files:
                source = scenario_root / path
                _import_file(root, path, source.read_bytes(), compute_file_sha256(source), [scenario_dir], previous_blob)

    gdd_ref = group["manifest"]["groups"][0]["gdd_ref"]
    integration = session.tasks.get(f"INTEG-{gdd_ref}")
    if integration is None:
        raise IntegrationError("INTEG_MISSING", f"未找到 {gdd_ref} 的项目联调节点。")
    allowed.extend(integration.writable_paths)
    with TemporaryDirectory(prefix="se-integ-") as integ_temp:
        source = Path(integ_temp)
        ctx = pack_task_context(session, bundle, integration)
        ctx["injected_faults"] = []
        binding = MockWorker(integration.role).run(ctx, source, 30).manifest
        if binding is None:
            raise IntegrationError("INTEG_MANIFEST", "无法生成模块联调绑定。")
        for file in binding.files:
            _import_file(root, file.path, (source / file.path).read_bytes(), file.sha256, integration.writable_paths, previous_blob)

    # Replay the existing INTEG checks on the combined project tree. INTEG itself
    # remains a legacy DAG gate when other production disciplines are still due.
    report = run_level1_checks(session, bundle, integration, binding, root, [f.path for f in binding.files])
    if not report.passed or report.manual_required:
        raise IntegrationError("INTEG_L1_FAILED", "联调复验未通过。", report.model_dump(mode="json"))

    gen_dir = root / "game/src/generated"
    if any(node.is_symlink() or node.is_junction() for node in (gen_dir, gen_dir.parent, gen_dir.parent.parent)):
        raise IntegrationError("PATH_LINK", "工程汇总目录包含链接。")
    if gen_dir.exists() and any(entry.is_symlink() or entry.is_junction() for entry in gen_dir.iterdir()):
        raise IntegrationError("PATH_LINK", "工程汇总文件包含链接。")
    manager.regenerate_shared_generated_files(session, workspace=root)
    after = _snapshot_tree(root)
    changes = {path for path in tracked_before.keys() | after.keys() if tracked_before.get(path) != after.get(path)}
    unexpected = sorted(path for path in changes if not is_path_allowed(path, allowed))
    if unexpected:
        raise IntegrationError("WRITE_SCOPE", "候选包含非授权工程写入。", {"paths": unexpected})
    return [
        {"check_id": "PACKAGE.DIGEST.v1", "result": "PASS", "detail": f"实际导入并复核 {len(paths)} 个产物文件",
         "evidence": {"paths": sorted(paths)}},
        {"check_id": "PACKAGE.BINDINGS.v1", "result": "PASS", "detail": "已复验落地绑定和版本闭合"},
        {"check_id": "INTEG.L1.v1", "result": "PASS", "detail": "联调绑定与程序场景复跑通过",
         "evidence": {"task_id": integration.task_id, **report.model_dump(mode="json")}},
        {"check_id": "PROJECT.BUILD", "result": "NOT_RUN", "detail": "模拟产物路径未运行项目构建或冒烟"},
    ]


def publish_package(manager, session, receipt):
    git = manager.git_for(session.project_id)
    head = _main_head(git)
    commit = receipt["candidate_commit"]
    base = receipt["integration_base"]
    if (_git(git, ["rev-parse", f"{commit}^"]) != base
            or _git(git, ["rev-parse", f"{commit}^{{tree}}"]) != receipt["candidate_tree"]):
        raise IntegrationError("CANDIDATE_CHANGED", "冻结的候选提交与技术回执不符。")
    already_merged, _ = git._run_git(["merge-base", "--is-ancestor", commit, head])
    if already_merged:
        return
    head = _clean_main(git)
    if head != base:
        raise IntegrationError("BASE_CHANGED", "工程 HEAD 已变化，请重新技术接收并确认新版候选。",
                               {"expected": base, "actual": head})
    _git(git, ["merge", "--ff-only", "--no-overwrite-ignore", commit])
    if _git(git, ["rev-parse", "HEAD"]) != commit:
        raise IntegrationError("MERGE_VERIFY", "工程 HEAD 与候选提交不一致。")

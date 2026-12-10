"""Stage verified execution packages and fast-forward the local project sandbox."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .context_packer import pack_task_context
from .execution_artifacts import artifact_bytes
from .handoff_loader import TEXT_SUFFIXES, canonical_content_bytes, compute_file_sha256
from .schemas import ArtifactFile, ArtifactManifest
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
GENERATED_PATHS = tuple(f"game/src/generated/{name}.json" for name in
                        ("narrative_index", "art_index", "audio_index", "modules_registry"))
TREE_CHECK_VERSION = "execution-integration/v2"


def _git(git, args, *, cwd=None):
    ok, output = git._run_git(args, cwd=cwd)
    if not ok:
        raise IntegrationError("GIT_ERROR", output or "项目沙箱 Git 操作失败。")
    return output


def _git_bytes(git, args):
    try:
        result = subprocess.run(["git", *args], cwd=git.repo_dir, capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise IntegrationError("GIT_ERROR", str(exc)) from exc
    if result.returncode:
        raise IntegrationError("GIT_ERROR", result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def _blob_digest(git, commit, path):
    entry = _git_bytes(git, ["--literal-pathspecs", "ls-tree", "-z", commit, "--", path])
    if not entry:
        return None
    metadata, _, name = entry.rstrip(b"\x00").partition(b"\t")
    mode, kind, oid = metadata.split()
    if name != path.encode("utf-8") or kind != b"blob" or mode not in (b"100644", b"100755"):
        return None
    raw = _git_bytes(git, ["cat-file", "blob", oid.decode("ascii")])
    try:
        return hashlib.sha256(canonical_content_bytes(Path(path), raw)).hexdigest()
    except UnicodeDecodeError:
        return None


def _verify_candidate_files(git, commit, expected):
    for path, sha in sorted(expected.items()):
        actual = _blob_digest(git, commit, path)
        if actual != sha:
            raise IntegrationError("CANDIDATE_FILE_DIGEST", f"候选提交缺少文件或摘要不符：{path}",
                                   {"path": path, "expected": sha, "actual": actual})


def _receipt_files(receipt):
    return {path: digest for item in receipt["items"].values() for path, digest in item["files"].items()}


def _stage_outputs(git, workdir, stage, expected):
    _git(git, ["add", "-A", "--", *stage], cwd=workdir)
    # Keep exact bytes for authorized formats such as SVG, without restaging unrelated
    # files or overriding ignore rules for paths that were omitted by the regular add.
    exact = [path for path in expected if Path(path).suffix.lower() not in TEXT_SUFFIXES
             and git._run_git(["--literal-pathspecs", "ls-files", "--error-unmatch", "--", path], cwd=workdir)[0]]
    if exact:
        _git(git, ["-c", "core.autocrlf=false", "--literal-pathspecs", "add", "--renormalize", "--", *exact], cwd=workdir)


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


def _import_file(root, path, data, sha, scope, can_replace, owner, *, generated=False):
    target = _checked_target(root, path, scope)
    if target.exists() and not target.is_file():
        raise IntegrationError("FILE_CONFLICT", f"工程路径已被占用：{path}", {"path": path})
    current = compute_file_sha256(target) if target.is_file() else None
    historical_match = can_replace(path, owner, current, generated)
    if historical_match is False or current not in (None, sha) and historical_match is not True:
        raise IntegrationError("FILE_CONFLICT", f"工程文件与历史受管内容不符：{path}", {"path": path})
    if current != sha:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if compute_file_sha256(target) != sha:
        raise IntegrationError("FILE_DIGEST", f"导入文件校验失败：{path}")


def check_delta_workspace(manager, session):
    _clean_main(manager.git_for(session.project_id))


def _managed_file_matcher(git, base, history):
    by_commit = {receipt["candidate_commit"]: receipt for receipt in history}
    if not by_commit:
        return lambda path, owner, current, generated: None
    commits = _git(git, ["rev-list", "--first-parent", base]).splitlines()
    receipts = [by_commit[commit] for commit in commits if commit in by_commit]
    legacy_changes = {}

    def can_replace(path, owner, current, generated):
        for receipt in receipts:
            commit = receipt["candidate_commit"]
            expected = receipt["items"].get(owner, {}).get("files", {}).get(path)
            if generated:
                expected = receipt.get("managed_outputs", {}).get(owner, {}).get(path)
                if "managed_outputs" not in receipt:
                    if commit not in legacy_changes:
                        legacy_changes[commit] = set(_git(git, ["diff-tree", "--no-commit-id", "--name-only", "-r", commit]).splitlines())
                    if path in legacy_changes[commit]:
                        expected = _blob_digest(git, commit, path)
            if expected is None:
                continue
            # The latest receipt owning this path is definitive. Never search for an older matching copy.
            return (expected == current == _blob_digest(git, base, path)
                    and expected == _blob_digest(git, commit, path))
        return None

    return can_replace


def prepare_package(manager, session, bundle, group, history=(), *, formal=False):
    git = manager.git_for(session.project_id)
    base = _clean_main(git)
    package = group["delivery"]
    for dep in group["upstream"].values():
        reachable, _ = git._run_git(["merge-base", "--is-ancestor", dep["candidate_commit"], base])
        if not reachable:
            raise IntegrationError("UPSTREAM_GIT", "上游生效提交已脱离当前工程基线。")
    can_replace = _managed_file_matcher(git, base, history)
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
            verification, expected, managed = _validate_package(manager, session, bundle, group, workdir, can_replace,
                                                                  formal=formal)
            if _clean_main(git) != base:
                raise IntegrationError("BASE_CHANGED", "技术接收时工程 HEAD 已变化，请重新接收。")
            stage = ["game", *CONTRACT_PATHS] if group.get("carried_from_spec") else ["game"]
            _stage_outputs(git, workdir, stage, expected)
            # Keep a receipt-specific commit even if all already imported bytes match.
            _git(git, ["commit", "--allow-empty", "-m",
                       f'Execution package {group["group_id"]} {package["package_sha256"]}'], cwd=workdir)
            commit = _git(git, ["rev-parse", "HEAD"], cwd=workdir)
            tree = _git(git, ["rev-parse", "HEAD^{tree}"], cwd=workdir)
            _verify_candidate_files(git, commit, expected)
            exists, pinned = git._run_git(["rev-parse", "--verify", candidate_ref])
            if exists:
                if _git(git, ["rev-parse", f"{pinned}^{{tree}}"]) != tree:
                    raise IntegrationError("CANDIDATE_CONFLICT", "同一包和基线已有不同的候选树。")
                commit = pinned
            else:
                _git(git, ["update-ref", candidate_ref, commit, "0" * len(commit)])
            return {"integration_base": base, "candidate_commit": commit, "candidate_tree": tree,
                    "verification": verification, "check_version": TREE_CHECK_VERSION,
                    "tree_files": expected, "managed_outputs": managed}
        finally:
            git.remove_worktree(workdir)


def _validate_package(manager, session, bundle, group, root, can_replace, *, formal=False):
    tracked_before = _snapshot_tree(root)
    allowed = ["game/src/generated/"]
    if group.get("carried_from_spec"):
        for path in CONTRACT_PATHS:
            _checked_target(root, path, CONTRACT_PATHS)
        manager.write_contracts_to_main(session, workspace=root)
        allowed.extend(CONTRACT_PATHS)
    paths = []
    managed = {}
    order = group["delivery"].get("merge_ai", {}).get("order") or group["items"]
    for task_id in order:
        item = group["items"][task_id]
        scope = item["write_scope"]
        allowed.extend(scope)
        for file in item["versions"][-1]["files"]:
            _import_file(root, file["path"], artifact_bytes(file), file["sha256"], scope, can_replace, item["task_id"])
            paths.append(file["path"])
        if formal or item["discipline"] != "system" or item.get("derived"):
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
                sha = compute_file_sha256(source)
                _import_file(root, path, source.read_bytes(), sha, [scenario_dir], can_replace, item["task_id"], generated=True)
                managed.setdefault(item["task_id"], {})[path] = sha

    gdd_ref = group["manifest"]["groups"][0]["gdd_ref"]
    integration = session.tasks.get(f"INTEG-{gdd_ref}")
    if integration is None:
        raise IntegrationError("INTEG_MISSING", f"未找到 {gdd_ref} 的项目联调节点。")
    allowed.extend(integration.writable_paths)
    if formal:
        path = f"game/src/modules/{gdd_ref.lower()}/module_binding.json"
        target = _checked_target(root, path, integration.writable_paths)
        if not target.is_file() or tracked_before.get(path) != compute_file_sha256(target):
            raise IntegrationError("INTEG_MANIFEST", "正式 E8 需要编排方预先提交的模块绑定。", {"path": path})
        binding = ArtifactManifest(task_id=integration.task_id, attempt=1,
                                   files=[ArtifactFile(path=path, sha256=compute_file_sha256(target))])
        managed.setdefault(integration.task_id, {})[path] = binding.files[0].sha256
    else:
        with TemporaryDirectory(prefix="se-integ-") as integ_temp:
            source = Path(integ_temp)
            ctx = pack_task_context(session, bundle, integration)
            ctx["injected_faults"] = []
            binding = MockWorker(integration.role).run(ctx, source, 30).manifest
            if binding is None:
                raise IntegrationError("INTEG_MANIFEST", "无法生成模块联调绑定。")
            for file in binding.files:
                _import_file(root, file.path, (source / file.path).read_bytes(), file.sha256, integration.writable_paths,
                             can_replace, integration.task_id, generated=True)
                managed.setdefault(integration.task_id, {})[file.path] = file.sha256

    # Replay the existing INTEG checks on the combined project tree. INTEG itself
    # remains a legacy DAG gate when other production disciplines are still due.
    report = run_level1_checks(session, bundle, integration, binding, root, [f.path for f in binding.files],
                               run_integ_replay=not formal)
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
    expected = _receipt_files(group["delivery"])
    expected.update({path: sha for outputs in managed.values() for path, sha in outputs.items()})
    required = (*GENERATED_PATHS, *CONTRACT_PATHS) if group.get("carried_from_spec") else GENERATED_PATHS
    for path in required:
        target = _checked_target(root, path, required)
        if not target.is_file():
            raise IntegrationError("REQUIRED_OUTPUT", f"缺少必需的编排生成文件：{path}", {"path": path})
        expected[path] = compute_file_sha256(target)
    checks = [
        {"check_id": "PACKAGE.DIGEST.v1", "result": "PASS", "detail": f"实际导入并复核 {len(paths)} 个产物文件",
         "evidence": {"paths": sorted(paths)}},
        {"check_id": "PACKAGE.GIT_TREE.v2", "result": "PASS", "detail": "核对 Git 提交中的包文件和必需生成文件",
         "evidence": {"file_count": len(expected)}},
        {"check_id": "PACKAGE.BINDINGS.v1", "result": "PASS", "detail": "已复验落地绑定和版本闭合"},
        {"check_id": "INTEG.L1.v1", "result": "PASS", "run_mode": "REAL" if formal else "MOCK",
         "detail": "联调绑定已核验" if formal else "模拟联调绑定与程序场景复跑通过",
         "evidence": {"task_id": integration.task_id, **report.model_dump(mode="json")}},
    ]
    if not formal:
        checks.append({"check_id": "PROJECT.BUILD", "result": "NOT_RUN", "run_mode": "NONE",
                       "detail": "模拟产物路径未运行项目构建或冒烟"})
    return checks, expected, managed


def verify_prepared_package(manager, session, receipt):
    git = manager.git_for(session.project_id)
    if _clean_main(git) != receipt["integration_base"]:
        raise IntegrationError("BASE_CHANGED", "工程 HEAD 已变化，请重新技术接收。")
    commit = receipt["candidate_commit"]
    if (_git(git, ["rev-parse", f"{commit}^"]) != receipt["integration_base"]
            or _git(git, ["rev-parse", f"{commit}^{{tree}}"]) != receipt["candidate_tree"]):
        raise IntegrationError("CANDIDATE_CHANGED", "证据对应的候选提交已变化。")
    _verify_candidate_files(git, commit, receipt["tree_files"])


def publish_package(manager, session, receipt):
    git = manager.git_for(session.project_id)
    head = _main_head(git)
    commit = receipt["candidate_commit"]
    base = receipt["integration_base"]
    if (_git(git, ["rev-parse", f"{commit}^"]) != base
            or _git(git, ["rev-parse", f"{commit}^{{tree}}"]) != receipt["candidate_tree"]):
        raise IntegrationError("CANDIDATE_CHANGED", "冻结的候选提交与技术回执不符。")
    expected = receipt.get("tree_files", {})
    if receipt.get("check_version") != TREE_CHECK_VERSION or not set(GENERATED_PATHS) <= expected.keys():
        raise IntegrationError("CANDIDATE_TREE_UNVERIFIED", "旧技术回执缺少 Git 文件核验，请重新技术接收。")
    if any(expected.get(path) != sha for path, sha in _receipt_files(receipt).items()):
        raise IntegrationError("CANDIDATE_TREE_UNVERIFIED", "候选树文件清单与交付清单不符。")
    _verify_candidate_files(git, commit, expected)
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

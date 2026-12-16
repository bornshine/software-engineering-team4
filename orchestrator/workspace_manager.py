"""Pure L2 Verification & Main Git Workspace Manager (zero production attempt workspaces).

Responsibilities:
1. Main project sandbox Git repository (`workspace/<project_id>/`).
2. Read-only / candidate isolated `git worktree` checkouts for E8 technical reception,
   build+smoke, and QA-FINAL (never used for L3 production!).
3. Authoritative contract persistence (`contracts/`), deterministic shared index generation
   (`game/src/generated/*.json`), and deterministic module binding registration
   (`game/src/modules/<gdd_slug>/module_binding.json`, Option 2B).
4. Deprecated task tombstoning (`archive/<spec_version>/`) and build+smoke execution with logs.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Dict, Iterator, List, Optional, Tuple
import yaml

from se_contracts.check_registry import CHECK_VERSION
from se_contracts.hashing import compute_file_sha256
from se_contracts.schemas import CheckEvidenceRecord, GitCommitEntry, SessionState, TaskKind, TaskStatus
from se_contracts.state_owner import atomic_write_text, force_rmtree
from se_contracts.write_scope import get_scenario_dir, is_path_allowed

from .git_sandbox import GitSandbox
from .state_store import StateStore


def _snapshot_tree(root: Path) -> Dict[str, str]:
    """Compute canonical SHA-256 snapshot for all files under root excluding .git."""
    snap: Dict[str, str] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        snap[rel] = compute_file_sha256(p)
    return snap


class WorkspaceManager:
    """L2 Main Git workspace & isolated verification checkout controller."""

    def __init__(self, workspace_root: Path, store: StateStore) -> None:
        self.workspace_root = workspace_root.resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.store = store

    def main_workspace(self, project_id: str) -> Path:
        return self.workspace_root / project_id

    def verification_root(self, project_id: str) -> Path:
        root = self.store.project_dir(project_id) / "verify_worktrees"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def git_for(self, project_id: str) -> GitSandbox:
        return GitSandbox(self.main_workspace(project_id))

    def ensure_project_workspace(self, session: SessionState) -> Optional[GitCommitEntry]:
        git = self.git_for(session.project_id)
        init_commit = git.ensure_initialized(session.project_id, session.spec_version)
        if init_commit is not None:
            session.git_commits.append(init_commit)
        return init_commit

    def cleanup_all_verify_worktrees(self, project_id: str) -> int:
        root = self.store.project_dir(project_id) / "verify_worktrees"
        if not root.exists():
            return 0
        git = self.git_for(project_id)
        cleaned = 0
        for entry in list(root.iterdir()):
            if entry.is_dir():
                git.remove_worktree(entry)
                cleaned += 1
        force_rmtree(root)
        return cleaned

    @contextmanager
    def isolated_checkout(self, project_id: str, commit_ref: str = "HEAD", *, prefix: str = "verify-") -> Iterator[Path]:
        """Context manager creating a temporary isolated git worktree for verification/E8/QA-FINAL."""
        git = self.git_for(project_id)
        vroot = self.verification_root(project_id)
        with TemporaryDirectory(prefix=prefix, dir=vroot) as temp:
            workdir = Path(temp) / "wt"
            if not git.create_worktree(workdir, commit_ref):
                shutil.copytree(self.main_workspace(project_id), workdir, ignore=shutil.ignore_patterns(".git"))
                try:
                    yield workdir
                finally:
                    force_rmtree(workdir)
                return
            try:
                yield workdir
            finally:
                git.remove_worktree(workdir)

    def sync_scenarios_to_main(self, project_id: str, req_id: str, source_root: Path) -> List[str]:
        """Copy QA-authored independent acceptance scenarios into main game/tests/scenarios/<req_id>/."""
        rel_dir = get_scenario_dir(req_id)
        src = source_root / rel_dir
        dst = self.main_workspace(project_id) / rel_dir
        if not src.exists():
            return []
        if dst.exists():
            force_rmtree(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst)
        return [f"{rel_dir}{p.name}" for p in sorted(dst.glob("*")) if p.is_file()]

    def write_deterministic_module_binding(
        self,
        session: SessionState,
        gdd_ref: str,
        *,
        workspace: Optional[Path] = None,
    ) -> str:
        """Option 2B: deterministically register module_binding.json without invoking any LLM worker."""
        target_ws = workspace or self.main_workspace(session.project_id)
        slug = gdd_ref.lower()
        rel = f"game/src/modules/{slug}/module_binding.json"
        events = [e.id for e in (session.state_events.events if session.state_events else [])]
        children = sorted(
            t.task_id
            for t in session.tasks.values()
            if t.gdd_ref == gdd_ref and t.kind in (TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)
        )
        payload = {
            "gdd_id": gdd_ref,
            "spec_version": session.spec_version,
            "bound_events": events,
            "children": children,
            "generated_by": "orchestrator_deterministic_registry",
        }
        atomic_write_text(target_ws / rel, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        return rel

    def regenerate_shared_generated_files(self, session: SessionState, *, workspace: Optional[Path] = None) -> None:
        """Deterministically aggregate per-task indices into game/src/generated/*.json."""
        main_ws = workspace or self.main_workspace(session.project_id)
        gen_dir = main_ws / "game" / "src" / "generated"
        gen_dir.mkdir(parents=True, exist_ok=True)

        def _collect_yaml_indices(base_rel: str, key: str) -> List[Any]:
            base = main_ws / base_rel
            items: List[Any] = []
            if not base.exists():
                return items
            for sub in sorted(base.iterdir()):
                if not sub.is_dir():
                    continue
                for fname in ("index.yaml", "index.json"):
                    idx_file = sub / fname
                    if idx_file.exists():
                        data = yaml.safe_load(idx_file.read_text(encoding="utf-8")) or {}
                        entries = data.get(key) if isinstance(data, dict) else data
                        if isinstance(entries, list):
                            items.extend(entries)
                        break
            return items

        narrative_lines = _collect_yaml_indices("game/data/narrative", "items")
        art_assets = _collect_yaml_indices("game/assets/art", "items")
        audio_assets = _collect_yaml_indices("game/assets/audio", "items")

        modules: List[Dict[str, Any]] = []
        for task in sorted(session.tasks.values(), key=lambda t: t.task_id):
            if task.kind == TaskKind.INTEG and task.gdd_ref:
                mod_slug = task.gdd_ref.lower()
                if task.state == TaskStatus.SUCCEEDED or (main_ws / "game" / "src" / "modules" / mod_slug / "module_binding.json").is_file():
                    modules.append(
                        {
                            "gdd_id": task.gdd_ref,
                            "task_id": task.task_id,
                            "module_dir": f"game/src/modules/{mod_slug}/",
                        }
                    )

        atomic_write_text(
            gen_dir / "narrative_index.json",
            json.dumps({"items": narrative_lines}, ensure_ascii=False, indent=2) + "\n",
        )
        atomic_write_text(
            gen_dir / "art_index.json",
            json.dumps({"items": art_assets}, ensure_ascii=False, indent=2) + "\n",
        )
        atomic_write_text(
            gen_dir / "audio_index.json",
            json.dumps({"items": audio_assets}, ensure_ascii=False, indent=2) + "\n",
        )
        atomic_write_text(
            gen_dir / "modules_registry.json",
            json.dumps({"modules": modules}, ensure_ascii=False, indent=2) + "\n",
        )

    def write_contracts_to_main(self, session: SessionState, *, workspace: Optional[Path] = None) -> None:
        """Persist authoritative tech_profile / state_events / asset_schemas under contracts/."""
        main_ws = workspace or self.main_workspace(session.project_id)
        cdir = main_ws / "contracts"
        cdir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            cdir / "tech_profile.yaml",
            yaml.safe_dump(session.tech_profile.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        )
        if session.state_events is not None:
            atomic_write_text(
                cdir / "state_events.json",
                json.dumps(session.state_events.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            )
        if session.asset_schemas is not None:
            atomic_write_text(
                cdir / "asset_schemas.json",
                json.dumps(session.asset_schemas.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            )

    def run_build_and_smoke(
        self,
        session: SessionState,
        *,
        target_dir: Path,
        stage: str,
        target_id: str,
        attempt: int = 1,
        is_mock_mode: bool = True,
        force_run: bool = False,
        candidate_commit: Optional[str] = None,
        candidate_tree: Optional[str] = None,
        integration_base: Optional[str] = None,
        timeout_sec: int = 120,
        require_both: bool = False,
    ) -> Tuple[bool, CheckEvidenceRecord, Optional[str]]:
        """Execute check #24 INTEG.BUILD.SMOKE and archive full logs."""
        harness = session.tech_profile.runtime_harness or {}
        build_cmd = str(harness.get("build") or "").strip()
        smoke_cmd = str(harness.get("smoke") or harness.get("unit_test") or "").strip()
        target_info: Dict[str, Any] = {
            "project_id": session.project_id,
            "spec_version": session.spec_version,
            "stage": stage,
            "target_id": target_id,
            "attempt": attempt,
            **({"integration_base": integration_base} if integration_base else {}),
            **({"candidate_commit": candidate_commit} if candidate_commit else {}),
            **({"candidate_tree": candidate_tree} if candidate_tree else {}),
        }

        if is_mock_mode and not force_run:
            rec = CheckEvidenceRecord(
                check_id="INTEG.BUILD.SMOKE",
                target=target_info,
                result="NOT_RUN",
                evidence={
                    "reason": "mock_mode_skipped_real_build_smoke",
                    "build_cmd": build_cmd,
                    "smoke_cmd": smoke_cmd,
                },
                check_version=CHECK_VERSION,
                run_mode="NONE",
            )
            return True, rec, None

        if (not build_cmd and not smoke_cmd) or (require_both and not (build_cmd and smoke_cmd)):
            rec = CheckEvidenceRecord(
                check_id="INTEG.BUILD.SMOKE",
                target=target_info,
                result="NOT_RUN",
                evidence={"reason": "build_or_smoke_command_missing", "build_cmd": build_cmd, "smoke_cmd": smoke_cmd},
                check_version=CHECK_VERSION,
                run_mode="NONE",
            )
            return True, rec, None

        run_cwd = target_dir
        if (target_dir / "game" / "package.json").is_file() and not (target_dir / "package.json").is_file():
            run_cwd = target_dir / "game"

        if not force_run and not (run_cwd / "package.json").is_file() and (
            build_cmd.startswith("npm ") or smoke_cmd.startswith("npm ")
        ):
            rec = CheckEvidenceRecord(
                check_id="INTEG.BUILD.SMOKE",
                target=target_info,
                result="NOT_RUN",
                evidence={
                    "reason": "package_json_not_found_for_npm_command",
                    "checked_dir": run_cwd.as_posix(),
                    "build_cmd": build_cmd,
                    "smoke_cmd": smoke_cmd,
                },
                check_version=CHECK_VERSION,
                run_mode="NONE",
            )
            return True, rec, None

        steps: List[Tuple[str, str]] = []
        pkg_file = run_cwd / "package.json"
        if pkg_file.is_file() and not (run_cwd / "node_modules").exists():
            try:
                pkg_meta = json.loads(pkg_file.read_text(encoding="utf-8"))
                has_deps = isinstance(pkg_meta, dict) and bool(pkg_meta.get("dependencies") or pkg_meta.get("devDependencies"))
            except Exception:
                has_deps = False
            if has_deps:
                steps.append(("npm_install", "npm install --no-audit --no-fund"))
        if build_cmd:
            steps.append(("build", build_cmd))
        if smoke_cmd:
            steps.append(("smoke", smoke_cmd))

        log_chunks: List[str] = [
            f"# INTEG.BUILD.SMOKE stage={stage} target={target_id} attempt={attempt}",
            f"# cwd={run_cwd.as_posix()}",
        ]
        exit_codes: Dict[str, Optional[int]] = {}
        ok_all = True
        fail_summary = ""

        for label, cmd in steps:
            try:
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
                exit_codes[label] = proc.returncode
                log_chunks.append(
                    f"\n=== {label.upper()} (exit={proc.returncode}) ===\nCMD: {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
                )
                if proc.returncode != 0:
                    ok_all = False
                    cleaned_err = "\n".join(
                        ln for ln in (proc.stderr or "").splitlines() if not ln.lstrip().startswith("npm notice")
                    ).strip()
                    diag = "\n".join(x for x in (cleaned_err, (proc.stdout or "").strip()) if x).strip()
                    fail_summary = f"{label} exit={proc.returncode}: {(diag or (proc.stderr or '').strip())[:360]}"
                    break
            except subprocess.TimeoutExpired:
                exit_codes[label] = None
                ok_all = False
                fail_summary = f"{label} timeout after {timeout_sec}s"
                log_chunks.append(f"\n=== {label.upper()} (TIMEOUT {timeout_sec}s) ===\nCMD: {cmd}")
                break
            except Exception as exc:
                exit_codes[label] = None
                ok_all = False
                fail_summary = f"{label} error: {exc}"
                log_chunks.append(f"\n=== {label.upper()} (ERROR) ===\nCMD: {cmd}\n{exc}")
                break

        safe_target = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in target_id)
        log_name = f"{stage.lower()}_{safe_target}_attempt{attempt}_build_smoke.log"
        log_rel = self.store.write_evidence_log(session.project_id, log_name, "\n".join(log_chunks) + "\n")

        rec = CheckEvidenceRecord(
            check_id="INTEG.BUILD.SMOKE",
            target=target_info,
            result="PASS" if ok_all else "FAIL",
            evidence={
                "cwd": run_cwd.relative_to(target_dir).as_posix() if run_cwd != target_dir else ".",
                "build_and_smoke_commands": {"build": build_cmd, "smoke": smoke_cmd},
                "exit_codes": exit_codes,
                "build_and_smoke_log_path": log_rel,
                **({"error": fail_summary} if fail_summary else {}),
            },
            check_version=CHECK_VERSION,
            run_mode="REAL",
        )
        return ok_all, rec, log_rel
    def archive_deprecated_task(
        self,
        session: SessionState,
        req_id: str,
        writable_paths: List[str],
        to_version: str,
    ) -> Tuple[Optional[str], Optional[GitCommitEntry]]:
        """Move deprecated requirement directories to archive/<spec_version>/ and commit."""
        main_ws = self.main_workspace(session.project_id)
        arch_root = main_ws / "archive" / to_version
        moved_any = False
        for rel_dir in writable_paths:
            src = main_ws / rel_dir.rstrip("/")
            if src.exists():
                dst = arch_root / rel_dir.rstrip("/")
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    force_rmtree(dst)
                shutil.move(str(src), str(dst))
                moved_any = True

        self.regenerate_shared_generated_files(session)
        git = self.git_for(session.project_id)
        commit, sync_ok = git.commit_all(
            f"[{to_version}] deprecate {req_id}",
            task_id=req_id,
            spec_version=to_version,
        )
        if not sync_ok:
            session.git_sync_pending = True
        return (f"archive/{to_version}" if moved_any else None), commit

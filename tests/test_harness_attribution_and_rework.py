"""Tests for platform-managed harness attribution, force_rework_pending, and L3 busy/live-status state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request, urlopen

from execution_plane import StandaloneExecutionRuntime
from execution_plane.release_evidence import (
    _PLATFORM_MANAGED_HARNESS_PATHS,
    build_candidate_receipt,
)
from execution_plane.server import ExecutionHTTPServer, ExecutionRequestHandler
from execution_plane.total_verify import (
    _PLATFORM_MANAGED_RUNTIME_RELS,
    VerifyOutcome,
    _register_managed_file,
    _verify_in_worktree,
    head_tree,
    main_head,
    run_git,
)
from se_contracts.git_sandbox import GitSandbox
from se_contracts.hashing import compute_file_sha256, stable_json_sha256
from se_contracts.integration import IntegrationError
from se_contracts.integration_workspace import WorkspaceManager
from se_contracts.schemas import HandoffBundle, SessionState, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

SINGLE_TECH_TEMPLATE = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-HR-A
    checkpoint: TG-HR-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
"""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _capture_live_status(rt, project_id: str) -> dict:
    captured: dict = {}

    class _Handler:
        server = type("Srv", (), {"runtime": rt})()

        def _send_json(self, code: int, data: dict) -> None:
            captured["code"] = code
            captured["data"] = data

        def _send_error_json(self, code: int, err_code: str, msg: str, details=None) -> None:
            raise AssertionError(f"unexpected error {code} {err_code}: {msg}")

    ExecutionRequestHandler._live_status(_Handler(), project_id)
    assert captured.get("code") == 200
    return captured["data"]


def _http_post_json(url: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Origin": url.split("/api/")[0]},
    )
    with urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_get_json(url: str) -> tuple[int, dict]:
    with urlopen(url, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


class HarnessAttributionTest(unittest.TestCase):
    def _init_repo(self, root: Path) -> tuple[GitSandbox, str]:
        repo = root / "repo"
        repo.mkdir(parents=True, exist_ok=True)
        git = GitSandbox(repo)
        run_git(git, ["init", "-b", "main"])
        run_git(git, ["config", "user.email", "test@example.com"])
        run_git(git, ["config", "user.name", "Test"])
        (repo / "README.md").write_text("seed\n", encoding="utf-8")
        run_git(git, ["add", "README.md"])
        run_git(git, ["commit", "-m", "init"])
        return git, main_head(git)

    def _make_candidate_commit(self, git: GitSandbox, files: dict[str, str], msg: str = "cand") -> tuple[str, str]:
        for rel, content in files.items():
            fp = git.repo_dir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
        run_git(git, ["add", "-A"])
        run_git(git, ["commit", "-m", msg])
        commit = main_head(git)
        return commit, head_tree(git, commit)

    def test_release_evidence_allows_all_platform_managed_runtimes(self):
        expected_paths = {
            "game/tools/scenario_replay.gd",
            "game/tools/scenario_replay.mjs",
            "game/tools/rule_runtime.gd",
            "game/tools/rule_runtime.mjs",
            "game/src/platform/rule_runtime.mjs",
            "game/src/platform/html5_media_runtime.mjs",
        }
        self.assertEqual(_PLATFORM_MANAGED_HARNESS_PATHS, expected_paths)

        with tempfile.TemporaryDirectory(prefix="hr-attr-") as tmp:
            git, base = self._init_repo(Path(tmp))
            declared_src = "export const ok = true;\n"
            files = {
                "game/src/main.js": declared_src,
                "game/tools/rule_runtime.mjs": "// runtime mjs\n",
                "game/tools/rule_runtime.gd": "# runtime gd\n",
                "game/src/platform/rule_runtime.mjs": "// platform runtime\n",
                "game/src/platform/html5_media_runtime.mjs": "// media runtime\n",
            }
            commit, tree = self._make_candidate_commit(git, files)
            declared_sha = _sha256_bytes(declared_src.encode("utf-8"))
            outcome = VerifyOutcome(
                verdict="TECH_ACCEPTED",
                integration_base=base,
                candidate_commit=commit,
                candidate_tree=tree,
                managed_outputs=[],  # Intentionally omit to verify _PLATFORM_MANAGED_HARNESS_PATHS fallback
                tree_files={},
                verification=[],
            )
            group_entry = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "release_authorization": {"authorization_id": "auth-1", "graph_sha256": "a" * 64},
            }
            artifacts = {
                "TECH-001": {
                    "version": 1,
                    "files": [{"path": "game/src/main.js", "sha256": declared_sha}],
                }
            }
            row = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "package_sha256": "b" * 64,
                "candidate_id": "cand-1",
            }
            receipt = build_candidate_receipt(git, row, outcome, group_entry, artifacts, [], {})
            changes = receipt["changes"]
            self.assertEqual(changes["game/src/main.js"]["writer"], "artifact")
            for runtime_rel in (
                "game/tools/rule_runtime.mjs",
                "game/tools/rule_runtime.gd",
                "game/src/platform/rule_runtime.mjs",
                "game/src/platform/html5_media_runtime.mjs",
            ):
                self.assertEqual(changes[runtime_rel]["writer"], "merger_managed")

    def test_release_evidence_still_rejects_unauthorized_producer_file(self):
        with tempfile.TemporaryDirectory(prefix="hr-rogue-") as tmp:
            git, base = self._init_repo(Path(tmp))
            declared_src = "export const ok = true;\n"
            files = {
                "game/src/main.js": declared_src,
                "game/src/rogue.js": "export const bad = true;\n",
            }
            commit, tree = self._make_candidate_commit(git, files)
            declared_sha = _sha256_bytes(declared_src.encode("utf-8"))
            outcome = VerifyOutcome(
                verdict="TECH_ACCEPTED",
                integration_base=base,
                candidate_commit=commit,
                candidate_tree=tree,
                managed_outputs=[],
                tree_files={},
                verification=[],
            )
            group_entry = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "release_authorization": {"authorization_id": "auth-1", "graph_sha256": "a" * 64},
            }
            artifacts = {
                "TECH-001": {
                    "version": 1,
                    "files": [{"path": "game/src/main.js", "sha256": declared_sha}],
                }
            }
            row = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "package_sha256": "b" * 64,
                "candidate_id": "cand-1",
            }
            with self.assertRaises(IntegrationError) as ctx:
                build_candidate_receipt(git, row, outcome, group_entry, artifacts, [], {})
            self.assertEqual((ctx.exception.evidence or {}).get("reason"), "unattributed_candidate_change")
            self.assertEqual((ctx.exception.evidence or {}).get("path"), "game/src/rogue.js")

    def test_register_managed_file_and_bootstrap_scan_include_platform_runtimes(self):
        with tempfile.TemporaryDirectory(prefix="hr-tv-") as tmp:
            workdir = Path(tmp)
            expected: dict[str, str] = {}
            managed: dict[str, str] = {}
            for rel in _PLATFORM_MANAGED_RUNTIME_RELS:
                fp = workdir / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(f"// {rel}\n", encoding="utf-8", newline="\n")
                _register_managed_file(workdir, rel, expected, managed)
            for rel in _PLATFORM_MANAGED_RUNTIME_RELS:
                self.assertIn(rel, expected)
                self.assertIn(rel, managed)
                self.assertEqual(expected[rel], compute_file_sha256(workdir / rel))

    def test_verify_in_worktree_registers_sibling_and_bootstrap_runtimes_on_web_canvas_ts(self):
        with tempfile.TemporaryDirectory(prefix="hr-wt-") as tmp:
            root = Path(tmp)
            git, base = self._init_repo(root)
            workdir = git.repo_dir

            # Create a minimal fake manager, session, bundle to exercise steps 1 & 4.
            class _FakeManager:
                def write_contracts_to_main(self, _sess, workspace):
                    for rel in ("contracts/tech_profile.yaml", "contracts/state_events.json", "contracts/asset_schemas.json"):
                        fp = workspace / rel
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        fp.write_text("{}", encoding="utf-8")

                def regenerate_shared_generated_files(self, _sess, workspace):
                    for rel in (
                        "game/src/generated/narrative_index.json",
                        "game/src/generated/audio_index.json",
                        "game/src/generated/art_index.json",
                    ):
                        fp = workspace / rel
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        fp.write_text("{}", encoding="utf-8")

            session = SimpleNamespace(
                project_id="p1",
                spec_version="v1",
                tech_profile=SimpleNamespace(
                    engine_plugin_id="web-canvas-ts",
                    runtime_harness={"scenario_replay": "node tools/scenario_replay.mjs {scenario_file}"},
                ),
                tasks={"TECH-001": SimpleNamespace(task_id="TECH-001", title="Bootstrap", kind=SimpleNamespace(value="TECH"), owner_req="", writable_paths=["game/src/main.js"], acceptance_criteria=[], depends_on=[])},
            )
            bundle = SimpleNamespace(requirements={}, gdd={}, canon={})

            # Simulate web-canvas-ts plugin writing runtime files without returning them.
            def _fake_inject(_sess, ws):
                for rel in _PLATFORM_MANAGED_RUNTIME_RELS:
                    if rel.endswith(".gd"):
                        continue
                    fp = ws / rel
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(f"// injected {rel}\n", encoding="utf-8", newline="\n")
                return []

            outcome = VerifyOutcome(verdict="PENDING", integration_base=base)
            fake_l1 = SimpleNamespace(
                passed=True,
                failed_checks=[],
                model_dump=lambda mode="json": {"passed": True, "details": {"changed_files": ["game/src/main.js"]}},
            )
            with patch("execution_plane.total_verify.inject_authoritative_replay_harness", side_effect=_fake_inject), \
                 patch("execution_plane.total_verify._validate_bindings"), \
                 patch("execution_plane.total_verify._ensure_scenarios", return_value={}), \
                 patch("execution_plane.total_verify._decode_file_bytes", side_effect=lambda entry, _bs: entry["text"].encode("utf-8")), \
                 patch("execution_plane.total_verify.run_level1_checks", return_value=fake_l1), \
                 patch("execution_plane.total_verify.GENERATED_PATHS", ()), \
                 patch("execution_plane.total_verify.CONTRACT_PATHS", ()):
                # Abort right after MERGE.GENERATED is appended by raising inside the artifact check?
                # Better: let _verify_in_worktree run with empty artifacts & stop at candidate commit creation.
                # Verify step 1 + step 4 recorded all JS runtime files in outcome.verification MERGE.GENERATED.
                group_entry = {
                    "group_id": "TG-BOOTSTRAP-TECH",
                    "group_kind": "bootstrap",
                    "task_ids": ["TECH-001"],
                    "item_policies": {},
                }
                art_file = workdir / "game/src/main.js"
                art_file.parent.mkdir(parents=True, exist_ok=True)
                art_text = "export const boot = 1;\n"
                art_file.write_text(art_text, encoding="utf-8", newline="\n")
                artifacts = {
                    "TECH-001": {
                        "version": 1,
                        "files": [{"path": "game/src/main.js", "sha256": _sha256_bytes(art_text.encode("utf-8")), "text": art_text}],
                    }
                }
                try:
                    _verify_in_worktree(
                        _FakeManager(), git, workdir, base, session, bundle,
                        group_entry=group_entry, artifacts=artifacts,
                        package_sha256="c" * 64, candidate_id="cand-wt",
                        qa_config=None, blob_store=None, manifest_payload=None,
                        remove_paths=None, is_mock=True, outcome=outcome,
                    )
                except AttributeError:
                    pass
                merge_gen = next(
                    (v for v in outcome.verification if v.get("check_id") == "MERGE.GENERATED"),
                    None,
                )
                self.assertIsNotNone(merge_gen, f"MERGE.GENERATED missing: {outcome.verification}")
                managed_list = set((merge_gen.get("evidence") or {}).get("managed_outputs") or [])
                self.assertIn("game/tools/scenario_replay.mjs", managed_list)
                self.assertIn("game/tools/rule_runtime.mjs", managed_list)
                self.assertIn("game/src/platform/rule_runtime.mjs", managed_list)
                self.assertIn("game/src/platform/html5_media_runtime.mjs", managed_list)


class ForceReworkAndBusyStateTest(unittest.TestCase):
    def _new_runtime(self, template_text: str = SINGLE_TECH_TEMPLATE):
        tmp = tempfile.TemporaryDirectory(prefix="hr-rw-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "template.yaml"
        tpl.write_text(template_text, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        sess = rt._sessions[PROJECT]
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
        return rt

    def _event_count(self, rt) -> int:
        with closing(rt.service._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM execution_events WHERE project_id=? AND spec_version=?",
                (PROJECT, SPEC),
            ).fetchone()
            return int(row[0] or 0)

    def _seed_total_reject_pending_review(self, rt, group_id: str, *, code: str, reason: str, evidence: dict | None = None):
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            grp = plan["dispatched"][group_id]
            first_tid = next(iter(grp["items"]))
            item = grp["items"][first_tid]
            item["state"] = "APPROVED"
            item["claim"] = None
            item["autorun_retry_count"] = 2
            item["machine_failure_streak"] = 2
            item["versions"] = [{
                "version": 1,
                "sha256": "1" * 64,
                "files": [{"path": "game/src/main.js", "sha256": "2" * 64, "text": "export const x = 1;\n"}],
                "checks": [],
            }]
            grp["candidate"] = {
                "candidate_id": "cand-seed-1",
                "package_sha256": "3" * 64,
                "items": {first_tid: {"version": 1, "sha256": "1" * 64, "files": ["game/src/main.js"]}},
            }
            grp["delivery"] = {
                "status": "TECH_REJECTED",
                "candidate_id": "cand-seed-1",
                "package_sha256": "3" * 64,
                "failure": {
                    "code": code,
                    "detail": reason,
                    "evidence": evidence or {},
                },
            }
            grp["last_total_rejection"] = {
                "status": "TECH_REJECTED",
                "failure": {
                    "code": code,
                    "detail": reason,
                    "evidence": evidence or {},
                },
                "package_sha256": "3" * 64,
            }
            grp["pending_review"] = {
                "review_id": "rev-seed-1",
                "stage": "total_reject",
                "reason": reason,
                "failure_code": code,
                "candidate_id": "cand-seed-1",
                "package_sha256": "3" * 64,
                "proposed_scope": None,
                "proposed_task_id": None,
                "proposed_evidence": None,
            }
            rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(PROJECT)
        return first_tid

    def test_force_rework_resolves_non_auto_reworkable_pending_review_and_emits_events(self):
        rt = self._new_runtime()
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-HR-A", "spec_version": SPEC, "command_id": "d-1"})
        tid = self._seed_total_reject_pending_review(
            rt,
            "TG-HR-A",
            code="E8_RELEASE_EVIDENCE",
            reason="unattributed_candidate_change: game/tools/rule_runtime.mjs",
            evidence={"reason": "unattributed_candidate_change", "path": "game/tools/rule_runtime.mjs"},
        )

        # Default (force_rework_pending=False): stays paused, 0 new events.
        ev_before = self._event_count(rt)
        res_default = rt.autorun_group(PROJECT, group_id="TG-HR-A", approve_pending=False, allow_live=False)
        self.assertEqual(self._event_count(rt), ev_before)
        self.assertIsNotNone(res_default["snapshot"]["groups"]["TG-HR-A"]["pending_review"])

        # Explicit operator button (force_rework_pending=True): resolves pending_review,
        # triggers rework, resets retry counters, emits new events, and re-runs items.
        res_force = rt.autorun_group(
            PROJECT,
            group_id="TG-HR-A",
            approve_pending=False,
            allow_live=False,
            force_rework_pending=True,
        )
        self.assertGreater(self._event_count(rt), ev_before)
        actions = [s.get("action") for s in res_force.get("steps") or []]
        self.assertIn("human_triggered_rework", actions)
        hr_step = next(s for s in res_force["steps"] if s.get("action") == "human_triggered_rework")
        self.assertEqual(hr_step["task_ids"], [tid])
        self.assertIn("claim", actions)
        self.assertIn("submit", actions)
        grp_after = res_force["snapshot"]["groups"]["TG-HR-A"]
        self.assertIsNone(grp_after.get("pending_review"))
        feedback = grp_after["items"][tid].get("feedback") or []
        self.assertTrue(any("unattributed_candidate_change" in str(f) for f in feedback))

    def test_force_rework_handles_tech_rejected_without_pending_review(self):
        rt = self._new_runtime()
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-HR-A", "spec_version": SPEC, "command_id": "d-2"})
        tid = self._seed_total_reject_pending_review(
            rt,
            "TG-HR-A",
            code="E8_MERGE_VERIFY",
            reason="generic merge verify error",
        )
        # Clear pending_review so only delivery.status == TECH_REJECTED remains.
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, key)
            plan["dispatched"]["TG-HR-A"]["pending_review"] = None
            rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(PROJECT)

        ev_before = self._event_count(rt)
        res = rt.autorun_group(
            PROJECT,
            group_id="TG-HR-A",
            approve_pending=False,
            allow_live=False,
            force_rework_pending=True,
        )
        self.assertGreater(self._event_count(rt), ev_before)
        actions = [s.get("action") for s in res.get("steps") or []]
        self.assertIn("human_triggered_rework", actions)
        self.assertIn("claim", actions)
        self.assertIn("submit", actions)
        grp_after = res["snapshot"]["groups"]["TG-HR-A"]
        self.assertEqual(grp_after["items"][tid]["autorun_retry_count"], 0)

    def test_suspended_req_defect_is_not_auto_reworked_even_when_forced(self):
        rt = self._new_runtime()
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-HR-A", "spec_version": SPEC, "command_id": "d-3"})
        self._seed_total_reject_pending_review(
            rt,
            "TG-HR-A",
            code="SUSPENDED_REQ_DEFECT",
            reason="需求矛盾无法同时满足",
        )
        ev_before = self._event_count(rt)
        res = rt.autorun_group(
            PROJECT,
            group_id="TG-HR-A",
            approve_pending=False,
            allow_live=False,
            force_rework_pending=True,
        )
        self.assertEqual(self._event_count(rt), ev_before)
        self.assertEqual(res.get("steps"), [])
        self.assertIn("SUSPENDED_REQ_DEFECT", str(res.get("stopped_reason") or ""))
        self.assertIsNotNone(res["snapshot"]["groups"]["TG-HR-A"].get("pending_review"))

    def test_http_autorun_forwards_force_rework_pending(self):
        rt = self._new_runtime()
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-HR-A", "spec_version": SPEC, "command_id": "d-http"})
        self._seed_total_reject_pending_review(
            rt,
            "TG-HR-A",
            code="E8_RELEASE_EVIDENCE",
            reason="unattributed_candidate_change: game/tools/rule_runtime.mjs",
        )
        server = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        url = f"http://127.0.0.1:{port}/api/projects/{PROJECT}/execution/autorun"

        status, ticket = _http_post_json(
            url,
            {"group_id": "TG-HR-A", "approve_pending": False, "force_rework_pending": True},
        )
        self.assertEqual(status, 202)
        job_url = f"http://127.0.0.1:{port}/api/projects/{PROJECT}/execution/jobs/{ticket['job_id']}"
        job = {}
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            _, job = _http_get_json(job_url)
            if job.get("status") not in ("queued", "running"):
                break
            time.sleep(0.1)
        self.assertIn(job.get("status"), ("succeeded", "failed"), f"job still {job}")
        actions = [s.get("action") for s in ((job.get("result") or {}).get("steps") or [])]
        self.assertIn("human_triggered_rework", actions)

    def test_live_status_and_snapshot_expose_busy_and_active_autoruns(self):
        rt = self._new_runtime()
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-HR-A", "spec_version": SPEC, "command_id": "d-busy"})

        idle_ls = _capture_live_status(rt, PROJECT)
        self.assertFalse(idle_ls["busy"])
        self.assertEqual(idle_ls["active_autoruns"], [])
        idle_snap = json.loads(rt.get_snapshot_json(PROJECT).decode("utf-8"))
        self.assertFalse(idle_snap["busy"])
        self.assertEqual(idle_snap["active_autoruns"], [])

        token = rt._autorun_enter(PROJECT, group_id="TG-HR-A", label="正在执行 TG-HR-A")
        try:
            busy_ls = _capture_live_status(rt, PROJECT)
            self.assertTrue(busy_ls["busy"])
            self.assertEqual(len(busy_ls["active_autoruns"]), 1)
            ar = busy_ls["active_autoruns"][0]
            self.assertEqual(ar["group_id"], "TG-HR-A")
            self.assertEqual(ar["label"], "正在执行 TG-HR-A")
            self.assertIn("started_at", ar)
            self.assertIn("elapsed_sec", ar)
            # Synthesized executing entry lights up the top live strip while LLM runs.
            self.assertTrue(any(e.get("group_id") == "TG-HR-A" and e.get("status") == "RUNNING" for e in busy_ls["executing"]))

            busy_snap = json.loads(rt.get_snapshot_json(PROJECT).decode("utf-8"))
            self.assertTrue(busy_snap["busy"])
            self.assertEqual(len(busy_snap["active_autoruns"]), 1)
        finally:
            rt._autorun_exit(PROJECT, token)

        done_ls = _capture_live_status(rt, PROJECT)
        self.assertFalse(done_ls["busy"])
        self.assertEqual(done_ls["active_autoruns"], [])
        done_snap = json.loads(rt.get_snapshot_json(PROJECT).decode("utf-8"))
        self.assertFalse(done_snap["busy"])
        self.assertEqual(done_snap["active_autoruns"], [])


if __name__ == "__main__":
    unittest.main()

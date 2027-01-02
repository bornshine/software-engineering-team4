"""Regression tests for Item 27 plan A track 2.

Covers:
1. total_verify fast-fails with E8_BUILD_OVERWROTE_CANDIDATE when build
   overwrites a candidate file (before L2 QA);
2. total_verify cleans undeclared build caches (node_modules/package-lock)
   before the candidate commit;
3. _service_produce extracts structured total-rejection feedback for
   INTEG-RUNTIME (L2 QA, build smoke, build overwrite, real entry);
4. _service_total attributes a single-task group's unattributed total
   rejection to that sole task with confidence >= 0.8 (multi-task stays safe);
5. build_item_diagnostic_summary consumes group_rejection, classifies
   build_overwrite and fills failed_highlights from total-merger rejections;
6. total_merger._project_qa_summary projects l2_findings and infers real
   suggested_reject_groups generically by path/write_scope/task ownership;
7. read-only (SQLite mode=ro) verification against local proj-de635b when
   present (skipped otherwise; never writes the database).
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane._service_produce import (
    _TOTAL_REJECTION_FEEDBACK_MAX_CHARS,
    _extract_total_rejection_feedback,
)
from execution_plane._service_review import build_item_diagnostic_summary
from execution_plane._service_total import _ServiceTotalMixin
from execution_plane.total_merger import TotalMerger
from execution_plane.total_verify import (
    VerifyOutcome,
    _verify_in_worktree,
    head_tree,
    main_head,
    run_git,
    tree_files_of_commit,
)
from se_contracts.git_sandbox import GitSandbox
from se_contracts.hashing import compute_file_sha256
from se_contracts.integration import IntegrationError

ROOT = Path(__file__).resolve().parents[1]
REAL_DB = ROOT / ".execution_plane" / "execution.sqlite3"


class _FakeBuildRecord:
    def __init__(self, result: str = "PASS", evidence: dict | None = None):
        self.result = result
        self.evidence = evidence or {"note": "ok"}

    def model_dump(self, mode: str = "json") -> dict:
        return {
            "check_id": "INTEG.BUILD.SMOKE",
            "result": self.result,
            "detail": "ok",
            "evidence": dict(self.evidence),
        }


class _OverwriteGuardHarness(unittest.TestCase):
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

    def _session_and_bundle(self):
        session = SimpleNamespace(
            project_id="p1",
            spec_version="v1",
            tech_profile=SimpleNamespace(
                engine_plugin_id="web-canvas-ts",
                runtime_harness={},
            ),
            tasks={
                "TECH-001": SimpleNamespace(
                    task_id="TECH-001",
                    title="Bootstrap",
                    kind=SimpleNamespace(value="TECH"),
                    owner_req="",
                    writable_paths=["game/src/main.js"],
                    acceptance_criteria=[],
                    depends_on=[],
                )
            },
            state_events=None,
        )
        bundle = SimpleNamespace(requirements={}, gdd={}, canon={})
        return session, bundle

    def _artifact(self, text: str) -> dict:
        return {
            "TECH-001": {
                "version": 1,
                "files": [{
                    "path": "game/src/main.js",
                    "sha256": compute_file_sha256_bytes(text.encode("utf-8")),
                    "text": text,
                }],
            }
        }

    def _run_verify(self, root: Path, *, build_hook):
        git, base = self._init_repo(root)
        workdir = root / "candidate"
        self.assertTrue(git.create_worktree(workdir, base))
        session, bundle = self._session_and_bundle()
        artifact_text = "export const candidate = 'declared';\n"
        artifacts = self._artifact(artifact_text)

        class _FakeManager:
            def write_contracts_to_main(self, _sess, workspace):
                return None

            def regenerate_shared_generated_files(self, _sess, workspace):
                return None

            def run_build_and_smoke(self, *args, **kwargs):
                return build_hook(workdir)

        outcome = VerifyOutcome(verdict="PENDING", integration_base=base)
        fake_l1 = SimpleNamespace(
            passed=True,
            failed_checks=[],
            model_dump=lambda mode="json": {
                "passed": True,
                "details": {"changed_files": ["game/src/main.js"]},
            },
        )
        l2_review = {
            "reports": {"TECH-001": {"decision": "PASS"}},
            "requirement_defects": [],
            "errors": {},
            "failures": [],
        }
        group_entry = {
            "group_id": "TG-GUARD-TEST",
            "group_kind": "bootstrap",
            "task_ids": ["TECH-001"],
            "item_policies": {},
        }
        try:
            with patch(
                "execution_plane.total_verify.inject_authoritative_replay_harness",
                return_value=[],
            ), patch(
                "execution_plane.total_verify._validate_bindings"
            ), patch(
                "execution_plane.total_verify._ensure_scenarios",
                return_value={},
            ), patch(
                "execution_plane.total_verify._decode_file_bytes",
                side_effect=lambda entry, _bs: entry["text"].encode("utf-8"),
            ), patch(
                "execution_plane.total_verify.run_level1_checks",
                return_value=fake_l1,
            ), patch(
                "execution_plane.total_verify.GENERATED_PATHS", ()
            ), patch(
                "execution_plane.total_verify.CONTRACT_PATHS", ()
            ), patch(
                "execution_plane.total_verify._lean_verify_enabled",
                return_value=False,
            ), patch(
                "execution_plane.total_verify.run_l2_group_reviews",
                return_value=l2_review,
            ):
                _verify_in_worktree(
                    _FakeManager(), git, workdir, base, session, bundle,
                    group_entry=group_entry,
                    artifacts=artifacts,
                    package_sha256="c" * 64,
                    candidate_id="cand-wt",
                    qa_config=None,
                    blob_store=None,
                    manifest_payload=None,
                    remove_paths=None,
                    is_mock=True,
                    outcome=outcome,
                )
        finally:
            try:
                git.remove_worktree(workdir)
            except Exception:
                pass
        return outcome, workdir, artifact_text, git

    def test_build_overwrite_fast_fails_before_l2_qa(self):
        with tempfile.TemporaryDirectory(prefix="guard-ow-") as tmp:
            root = Path(tmp)
            original = "export const candidate = 'declared';\n"
            overwritten = "// stale skeleton written by legacy build.mjs\n"

            def hook(workdir):
                (workdir / "game/src/main.js").write_text(overwritten, encoding="utf-8", newline="\n")
                return True, _FakeBuildRecord("PASS"), "log"

            # _run_verify patches run_l2_group_reviews; duplicate patch here to
            # assert it was never invoked before the guard raised.
            git, base = self._init_repo(root)
            workdir = root / "candidate"
            self.assertTrue(git.create_worktree(workdir, base))
            session, bundle = self._session_and_bundle()
            artifacts = self._artifact(original)

            class _FakeManager:
                def write_contracts_to_main(self, _sess, workspace):
                    return None

                def regenerate_shared_generated_files(self, _sess, workspace):
                    return None

                def run_build_and_smoke(self, *args, **kwargs):
                    return hook(workdir)

            outcome = VerifyOutcome(verdict="PENDING", integration_base=base)
            fake_l1 = SimpleNamespace(
                passed=True,
                failed_checks=[],
                model_dump=lambda mode="json": {
                    "passed": True,
                    "details": {"changed_files": ["game/src/main.js"]},
                },
            )
            l2_mock = unittest.mock.MagicMock(side_effect=AssertionError("L2 QA must not run"))
            try:
                with patch(
                    "execution_plane.total_verify.inject_authoritative_replay_harness",
                    return_value=[],
                ), patch(
                    "execution_plane.total_verify._validate_bindings"
                ), patch(
                    "execution_plane.total_verify._ensure_scenarios",
                    return_value={},
                ), patch(
                    "execution_plane.total_verify._decode_file_bytes",
                    side_effect=lambda entry, _bs: entry["text"].encode("utf-8"),
                ), patch(
                    "execution_plane.total_verify.run_level1_checks",
                    return_value=fake_l1,
                ), patch(
                    "execution_plane.total_verify.GENERATED_PATHS", ()
                ), patch(
                    "execution_plane.total_verify.CONTRACT_PATHS", ()
                ), patch(
                    "execution_plane.total_verify._lean_verify_enabled",
                    return_value=False,
                ), patch(
                    "execution_plane.total_verify.run_l2_group_reviews",
                    l2_mock,
                ):
                    with self.assertRaises(IntegrationError) as ctx:
                        _verify_in_worktree(
                            _FakeManager(), git, workdir, base, session, bundle,
                            group_entry={
                                "group_id": "TG-GUARD-TEST",
                                "group_kind": "bootstrap",
                                "task_ids": ["TECH-001"],
                                "item_policies": {},
                            },
                            artifacts=artifacts,
                            package_sha256="d" * 64,
                            candidate_id="cand-ow",
                            qa_config=None,
                            blob_store=None,
                            manifest_payload=None,
                            remove_paths=None,
                            is_mock=True,
                            outcome=outcome,
                        )
            finally:
                try:
                    git.remove_worktree(workdir)
                except Exception:
                    pass
            err = ctx.exception
            self.assertEqual(err.code, "E8_BUILD_OVERWROTE_CANDIDATE")
            self.assertIn("构建脚本覆写了任务提交的候选文件", str(err))
            self.assertIn("game/src/main.js", str(err))
            l2_mock.assert_not_called()
            evidence = dict(err.evidence or {})
            self.assertEqual(evidence.get("stage"), "build_smoke")
            files = evidence.get("overwritten_files") or []
            self.assertEqual(len(files), 1)
            item = files[0]
            self.assertEqual(item.get("path"), "game/src/main.js")
            self.assertEqual(
                item.get("expected_sha256"),
                compute_file_sha256_bytes(original.encode("utf-8")),
            )
            self.assertEqual(
                item.get("actual_sha256"),
                compute_file_sha256_bytes(overwritten.encode("utf-8")),
            )
            self.assertEqual(item.get("expected_sha256") != item.get("actual_sha256"), True)

    def test_undeclared_node_modules_and_lock_cleaned_before_commit(self):
        with tempfile.TemporaryDirectory(prefix="guard-cache-") as tmp:
            root = Path(tmp)

            def hook(workdir):
                nm = workdir / "game/node_modules/pkg/index.js"
                nm.parent.mkdir(parents=True, exist_ok=True)
                nm.write_text("module.exports = 1;\n", encoding="utf-8")
                root_nm = workdir / "node_modules/rootdep/index.js"
                root_nm.parent.mkdir(parents=True, exist_ok=True)
                root_nm.write_text("module.exports = 2;\n", encoding="utf-8")
                (workdir / "game/package-lock.json").write_text(
                    '{"lockfileVersion": 3}\n', encoding="utf-8"
                )
                return True, _FakeBuildRecord("PASS"), "log"

            outcome, workdir, _text, git = self._run_verify(root, build_hook=hook)
            self.assertEqual(outcome.verdict, "TECH_ACCEPTED")
            self.assertFalse((workdir / "game/node_modules").exists())
            self.assertFalse((workdir / "node_modules").exists())
            self.assertFalse((workdir / "game/package-lock.json").exists())
            actual_tree = tree_files_of_commit(git, outcome.candidate_commit)
            self.assertIn("game/src/main.js", actual_tree)
            self.assertNotIn("game/node_modules/pkg/index.js", actual_tree)
            self.assertNotIn("node_modules/rootdep/index.js", actual_tree)
            self.assertNotIn("game/package-lock.json", actual_tree)
            self.assertNotIn("game/node_modules/pkg/index.js", outcome.tree_files)


def compute_file_sha256_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


class _IntegTotalFeedbackTest(unittest.TestCase):
    def test_extract_feedback_from_l2_qa_build_smoke_and_overwrite(self):
        qa_rejection = {
            "status": "TECH_REJECTED",
            "failure": {
                "code": "E8_L2_QA_FAILED",
                "detail": "[INTEG-RUNTIME] QA 判定未通过",
                "evidence": {
                    "l2_reports": {
                        "INTEG-RUNTIME": {
                            "decision": "FAIL",
                            "findings": [{
                                "ac_id": "AC2",
                                "failure_category": "ENTRY_CONTRACT",
                                "failing_symbol_or_path": "game/src/main.gd",
                                "evidence": "missing art feedback assertion",
                                "fix_hint": "assert art_index resolution",
                            }],
                        }
                    }
                },
            },
        }
        text = "\n".join(_extract_total_rejection_feedback(qa_rejection, is_integ_runtime=True))
        for expected in (
            "E8_L2_QA_FAILED",
            "QA 判定未通过",
            "[AC2]",
            "ENTRY_CONTRACT",
            "game/src/main.gd",
            "missing art feedback assertion",
            "assert art_index resolution",
        ):
            self.assertIn(expected, text)

        smoke_rejection = {
            "failure": {
                "code": "E8_BUILD_SMOKE_FAILED",
                "detail": "构建冒烟失败",
                "evidence": {
                    "build_smoke": {
                        "evidence": {
                            "error": "node build.mjs exited 1",
                            "stderr": "SyntaxError: Unexpected token at build.mjs:3",
                            "stdout": "building...",
                        }
                    }
                },
            }
        }
        smoke_text = "\n".join(_extract_total_rejection_feedback(smoke_rejection, is_integ_runtime=True))
        self.assertIn("E8_BUILD_SMOKE_FAILED", smoke_text)
        self.assertIn("node build.mjs exited 1", smoke_text)
        self.assertIn("SyntaxError: Unexpected token", smoke_text)
        self.assertIn("building...", smoke_text)

        overwrite_rejection = {
            "failure": {
                "code": "E8_BUILD_OVERWROTE_CANDIDATE",
                "detail": "构建脚本覆写候选文件",
                "evidence": {
                    "stage": "build_smoke",
                    "overwritten_files": [{
                        "path": "game/src/main.js",
                        "expected_sha256": "a" * 64,
                        "actual_sha256": "b" * 64,
                    }],
                },
            }
        }
        overwrite_text = "\n".join(
            _extract_total_rejection_feedback(overwrite_rejection, is_integ_runtime=True)
        )
        self.assertIn("E8_BUILD_OVERWROTE_CANDIDATE", overwrite_text)
        self.assertIn("game/src/main.js", overwrite_text)
        self.assertIn("a" * 64, overwrite_text)
        self.assertIn("b" * 64, overwrite_text)
        self.assertIn("构建脚本", overwrite_text)
        self.assertLessEqual(len(overwrite_text), _TOTAL_REJECTION_FEEDBACK_MAX_CHARS)

    def test_extract_feedback_real_entry_and_length_bound(self):
        rejection = {
            "failure": {
                "code": "REAL_ENTRY_FAILED",
                "detail": "真实入口未到终局",
                "evidence": {
                    "real_entry": {
                        "failed_step": "se_drive(finish)",
                        "reason": "state stayed playing after finish",
                    }
                },
            }
        }
        text = "\n".join(_extract_total_rejection_feedback(rejection, is_integ_runtime=True))
        self.assertIn("REAL_ENTRY_FAILED", text)
        self.assertIn("se_drive(finish)", text)
        self.assertIn("state stayed playing after finish", text)

        huge = {
            "failure": {
                "code": "E8_L2_QA_FAILED",
                "detail": "x" * 5000,
                "evidence": {
                    "l2_reports": {
                        "T": {
                            "findings": [{
                                "ac_id": f"AC{i}",
                                "failure_category": "ENTRY_CONTRACT",
                                "path": f"game/src/file{i}.js",
                                "evidence": "e" * 2000,
                                "fix_hint": "f" * 1000,
                            } for i in range(12)]
                        }
                    }
                },
            }
        }
        bounded = "\n".join(_extract_total_rejection_feedback(huge, is_integ_runtime=True))
        self.assertLessEqual(len(bounded), _TOTAL_REJECTION_FEEDBACK_MAX_CHARS)


class _SingleTaskAttributionTest(unittest.TestCase):
    def _proposal(self, *, items: dict, failure: dict) -> dict:
        from execution_plane import service as _service_module  # noqa: F401

        mixin = _ServiceTotalMixin()
        group = {
            "state_revision": 3,
            "candidate": {
                "candidate_id": "cand-1",
                "package_sha256": "p" * 64,
                "items": {
                    tid: {"files": list(files)}
                    for tid, files in items.items()
                },
            },
            "delivery": {"managed_outputs": [], "verification": []},
        }
        return mixin._total_rework_proposal(group, {"verification": []}, failure)

    def test_single_task_group_auto_attributed_for_total_failures(self):
        cases = [
            (
                "E8_BUILD_SMOKE_FAILED",
                {
                    "code": "E8_BUILD_SMOKE_FAILED",
                    "detail": "构建冒烟失败: node build.mjs exited 1",
                    "evidence": {"build_smoke": {"evidence": {"error": "node build.mjs exited 1"}}},
                },
            ),
            (
                "E8_BUILD_OVERWROTE_CANDIDATE",
                {
                    "code": "E8_BUILD_OVERWROTE_CANDIDATE",
                    "detail": "构建脚本覆写了任务提交的候选文件",
                    "evidence": {"stage": "build_smoke", "overwritten_files": [
                        {"path": "game/src/main.js", "expected_sha256": "a" * 64,
                         "actual_sha256": "b" * 64}
                    ]},
                },
            ),
            (
                "REAL_ENTRY_FAILED",
                {
                    "code": "REAL_ENTRY_FAILED",
                    "detail": "真实入口失败: 未到达 won",
                    "evidence": {"real_entry": {"failed_step": "finish", "reason": "playing"}},
                },
            ),
        ]
        for _name, failure in cases:
            proposal = self._proposal(
                items={"INTEG-RUNTIME": ["game/src/main.js"]},
                failure=failure,
            )
            self.assertEqual(proposal.get("scope"), "item")
            self.assertEqual(proposal.get("target_task_id"), "INTEG-RUNTIME")
            self.assertGreaterEqual(proposal.get("confidence"), 0.8)
            self.assertTrue(proposal.get("reason"))
            self.assertTrue(proposal.get("evidence"))
            self.assertEqual(proposal.get("failure_code"), failure["code"])

    def test_multi_task_group_without_attribution_stays_conservative(self):
        proposal = self._proposal(
            items={
                "SYS-A": ["game/src/systems/a/index.js"],
                "SYS-B": ["game/src/systems/b/index.js"],
            },
            failure={
                "code": "E8_BUILD_SMOKE_FAILED",
                "detail": "generic unlocalized build failure",
                "evidence": {"build_smoke": {"evidence": {"error": "exit 1"}}},
            },
        )
        self.assertIsNone(proposal.get("scope"))
        self.assertIsNone(proposal.get("target_task_id"))
        self.assertLess(proposal.get("confidence"), 0.6)


class _DiagnosticSummaryGroupRejectionTest(unittest.TestCase):
    def test_build_overwrite_category_and_highlights(self):
        rejection = {
            "status": "TECH_REJECTED",
            "failure": {
                "code": "E8_BUILD_OVERWROTE_CANDIDATE",
                "detail": "构建脚本覆写了任务提交的候选文件",
                "evidence": {
                    "stage": "build_smoke",
                    "overwritten_files": [{
                        "path": "game/src/main.js",
                        "expected_sha256": "a" * 64,
                        "actual_sha256": "b" * 64,
                    }],
                },
            },
        }
        summary = build_item_diagnostic_summary(
            {"task_id": "INTEG-RUNTIME", "versions": []},
            group_rejection=rejection,
        )
        self.assertEqual(summary["category"], "build_overwrite")
        self.assertIn("构建脚本覆写了任务提交的产物文件", summary["headline_zh"])
        self.assertTrue(summary["recommended_action"])
        highlights = summary["failed_highlights"]
        self.assertTrue(highlights)
        self.assertTrue(any("game/src/main.js" in h for h in highlights))
        self.assertTrue(any("构建脚本" in h for h in highlights))

    def test_total_rejection_fills_highlights_when_local_checks_pass(self):
        rejection = {
            "failure": {
                "code": "E8_L2_QA_FAILED",
                "detail": "总合流 L2 QA 判定失败",
                "evidence": {
                    "l2_reports": {
                        "INTEG-RUNTIME": {
                            "findings": [{
                                "ac_id": "AC2",
                                "failure_category": "ENTRY_CONTRACT",
                                "path": "game/src/main.gd",
                                "evidence": "缺少美术反馈断言",
                                "fix_hint": "补充 art 反馈断言",
                            }]
                        }
                    }
                },
            }
        }
        summary = build_item_diagnostic_summary(
            {"task_id": "INTEG-RUNTIME", "versions": []},
            group_rejection=rejection,
        )
        self.assertTrue(summary["failed_highlights"])
        joined = " ".join(summary["failed_highlights"])
        self.assertIn("game/src/main.gd", joined)
        self.assertIn("缺少美术反馈断言", joined)
        # Backward-compatible positional/keyword call without group_rejection.
        legacy = build_item_diagnostic_summary({"task_id": "T", "versions": []})
        self.assertIn("category", legacy)


class _QaSummaryProjectionTest(unittest.TestCase):
    def _published_plan(self) -> dict:
        return {
            "published_plan": {
                "plan_sha256": "p" * 64,
                "groups": {
                    "TG-ART": {
                        "group_id": "TG-ART",
                        "group_kind": "production",
                        "gdd_ref": "GDD-ALPHA",
                        "task_ids": ["ART-ALPHA"],
                        "item_policies": {
                            "ART-ALPHA": {
                                "task_id": "ART-ALPHA",
                                "write_scope": ["game/assets/art/alpha/"],
                            }
                        },
                    },
                    "TG-SYS": {
                        "group_id": "TG-SYS",
                        "group_kind": "production",
                        "gdd_ref": "GDD-BETA",
                        "task_ids": ["SYS-BETA"],
                        "item_policies": {
                            "SYS-BETA": {
                                "task_id": "SYS-BETA",
                                "write_scope": ["game/src/systems/beta/"],
                            }
                        },
                    },
                    "TG-ENTRY-RUNTIME": {
                        "group_id": "TG-ENTRY-RUNTIME",
                        "group_kind": "integration",
                        "task_ids": ["INTEG-ENTRY"],
                        "item_policies": {
                            "INTEG-ENTRY": {
                                "task_id": "INTEG-ENTRY",
                                "write_scope": ["game/src/main.*", "game/scenes/main.*"],
                            }
                        },
                    },
                },
            }
        }

    def _report(self) -> dict:
        return {
            "schema_version": "qa_final_report/v2",
            "project_id": "proj-synthetic",
            "spec_version": "v1.0.0",
            "passed": False,
            "release_eligible": False,
            "blocking_reasons": ["l2_qa_failed"],
            "release_blockers": [],
            "verification_mode": "real",
            "rework_generation": 0,
            "l2_report": {
                "decision": "FAIL",
                "reviewer_model": "reviewer-x",
                "summary": "S" * 900,
                "notes": ["N" * 500, "note two", "note three"],
                "findings": [
                    {
                        "ac_id": "AC-1",
                        "failure_category": "ENTRY_CONTRACT",
                        "defect_type": "IMPLEMENTATION",
                        "failing_symbol_or_path": "game/src/main.js",
                        "evidence": "entry wiring missing",
                        "fix_hint": "wire entry correctly",
                        "suspect_upstream_task_id": "NOT-A-GROUP-PLACEHOLDER",
                    },
                    {
                        "ac_id": "AC-2",
                        "failure_category": "STATE_INDISTINCT",
                        "defect_type": "IMPLEMENTATION",
                        "failing_symbol_or_path": "game/assets/art/alpha/a.svg",
                        "evidence": "placeholder art",
                        "fix_hint": "redraw alpha art",
                        "suspect_upstream_task_id": "INTEG-GDD-PLACEHOLDER",
                    },
                    {
                        "ac_id": "AC-3",
                        "failure_category": "STATE_INDISTINCT",
                        "defect_type": "IMPLEMENTATION",
                        "failing_symbol_or_path": "unmapped/unknown.bin",
                        "evidence": "unmapped artifact",
                        "fix_hint": "ask owner",
                        "suspect_upstream_task_id": "SYS-BETA",
                    },
                ],
            },
        }

    def test_projection_exposes_findings_and_generic_groups(self):
        with tempfile.TemporaryDirectory(prefix="qa-proj-") as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda pid, spec: self._published_plan(),
            )
            row = {
                "project_id": "proj-synthetic",
                "spec_version": "v1.0.0",
                "qa_final_report": self._report(),
                "rework_generation": 0,
                "expected_groups": ["TG-ART", "TG-SYS", "TG-ENTRY-RUNTIME"],
            }
            qa = merger._project_qa_summary(row)
        self.assertIsNotNone(qa)
        self.assertEqual(qa.get("reviewer_model"), "reviewer-x")
        self.assertEqual(qa.get("l2_decision"), "FAIL")
        self.assertLessEqual(len(qa.get("l2_summary") or ""), 600)
        self.assertEqual(len(qa.get("l2_notes") or []), 3)
        for note in qa.get("l2_notes") or []:
            self.assertLessEqual(len(note), 300)
        findings = qa.get("l2_findings") or []
        self.assertEqual(len(findings), 3)
        required_keys = {
            "ac_id", "category", "severity", "path", "detail", "evidence",
            "suggested_fix", "suspect_upstream_task_id", "group_id",
        }
        for finding in findings:
            self.assertEqual(set(finding.keys()), required_keys)
        by_ac = {f["ac_id"]: f for f in findings}
        self.assertEqual(by_ac["AC-1"]["group_id"], "TG-ENTRY-RUNTIME")
        self.assertEqual(by_ac["AC-2"]["group_id"], "TG-ART")
        self.assertEqual(by_ac["AC-3"]["group_id"], "TG-SYS")
        self.assertEqual(by_ac["AC-1"]["suspect_upstream_task_id"], "NOT-A-GROUP-PLACEHOLDER")
        self.assertEqual(by_ac["AC-1"]["suggested_fix"], "wire entry correctly")
        self.assertEqual(
            qa.get("suggested_reject_groups"),
            ["TG-ART", "TG-SYS", "TG-ENTRY-RUNTIME"],
        )

    def test_proj_de635b_read_only_projection_if_present(self):
        if not REAL_DB.is_file():
            self.skipTest("local proj-de635b sqlite database not present")
        uri = f"file:{REAL_DB.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            row_raw = conn.execute(
                "SELECT * FROM total_integration WHERE project_id=? AND spec_version=?",
                ("proj-de635b", "v1.0.0"),
            ).fetchone()
            if row_raw is None:
                self.skipTest("proj-de635b row not present in local database")
            row = dict(row_raw)
            if not row.get("qa_final_report"):
                self.skipTest("proj-de635b has no qa_final_report yet")
            row["qa_final_report"] = json.loads(row["qa_final_report"])
            plan_row = conn.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                ("proj-de635b", "v1.0.0"),
            ).fetchone()
            if plan_row is None:
                self.skipTest("proj-de635b execution_plans row not present")
            state = json.loads(plan_row["state"])
            pkg_rows = conn.execute(
                "SELECT group_id FROM total_packages WHERE project_id=? AND spec_version=?",
                ("proj-de635b", "v1.0.0"),
            ).fetchall()
        finally:
            conn.close()

        raw_report = row["qa_final_report"] if isinstance(row.get("qa_final_report"), dict) else {}
        raw_l2 = raw_report.get("l2_report") if isinstance(raw_report.get("l2_report"), dict) else {}
        raw_findings = [
            f for f in (raw_l2.get("findings") or []) if isinstance(f, dict)
        ]
        if raw_report.get("passed") is not False or not raw_findings:
            self.skipTest("proj-de635b latest qa_final_report is not a failed report with findings")

        valid_groups = set()
        pub = state.get("published_plan") if isinstance(state.get("published_plan"), dict) else {}
        for grp_map in (pub.get("groups"), state.get("groups")):
            if isinstance(grp_map, dict):
                valid_groups.update(str(gid).strip() for gid in grp_map if str(gid).strip())
        for pr in pkg_rows:
            gid = str(pr["group_id"] or "").strip()
            if gid:
                valid_groups.add(gid)

        with tempfile.TemporaryDirectory(prefix="qa-de635b-ro-") as tmp:
            merger = TotalMerger(
                tmp,
                release_plan_provider=lambda pid, spec: state,
            )
            qa = merger._project_qa_summary(row)
        self.assertIsNotNone(qa)
        findings = qa.get("l2_findings") or []
        self.assertEqual(len(findings), min(len(raw_findings), 25))
        required_fields = ("ac_id", "category", "path", "detail", "group_id")
        for finding in findings:
            for key in required_fields:
                self.assertIn(key, finding)
        suggested = qa.get("suggested_reject_groups") or []
        self.assertEqual(len(suggested), len(set(suggested)))
        finding_groups_dedup = list(dict.fromkeys(
            str(f.get("group_id") or "").strip()
            for f in findings
            if str(f.get("group_id") or "").strip()
        ))
        if suggested:
            for gid in suggested:
                self.assertIn(gid, valid_groups)
            if len(finding_groups_dedup) <= 1:
                self.assertEqual(suggested, finding_groups_dedup)
            else:
                self.assertEqual(set(suggested), set(finding_groups_dedup))
        else:
            self.assertEqual(finding_groups_dedup, [])


if __name__ == "__main__":
    unittest.main()

"""Item 45 Batch 1 regression tests.

Covers:
1. Single-source ``group_smoke_req_ids`` shared by L2/L3 for SYS groups,
   TG-INTEG-RUNTIME, TG-BOOTSTRAP-TECH, pure asset groups, empty group and
   QA-FINAL (``smoke_req_ids=None`` callers);
2. Godot ``UNIT_TEST_TEMPLATE`` ``SE_SMOKE_REQ_IDS`` scope filtering (with a
   real headless Godot run when the engine CLI is available);
3. Authority-gated RELEASED projection settlement: stale
   ``activation_pending_e8_settlement`` is cleared after completion and never
   re-appears, while non-RELEASED unsettled deliveries still report;
4. ``extract_failed_candidate_files`` structured-first + failure-line parsing:
   ``passed: true`` files are never collected into ``target_files``.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from orchestrator.delegation_contract import evidence_sha256
from se_contracts.hashing import stable_json_sha256
from se_contracts.integration_workspace import (
    SMOKE_SCOPE_ISOLATION_TOKEN,
    SYS_TASK_ID_RE,
    group_smoke_req_ids,
)
from se_contracts.schemas import TaskKind, TaskRecord, ProjectState
from execution_plane.total_verify import extract_failed_candidate_files

ROOT = Path(__file__).resolve().parents[1]
PLUGINS_DIR = ROOT / "plugins" / "engines"
GODOT_CANDIDATES = (
    Path(r"D:\Godot_v4.7.2-stable_win64.exe\Godot_v4.7.2-stable_win64_console.exe"),
)


def _sys_task(task_id: str, req_id: str | None = None) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        kind=TaskKind.SYS,
        role="system",
        title=task_id,
        priority="P0",
        dev_stage="DEV_STAGE_1",
        req_id=req_id,
        writable_paths=[f"game/src/systems/{task_id.lower()}/"],
    )


def _tech_task(task_id: str = "TECH-001") -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        kind=TaskKind.TECH,
        role="tech",
        title=task_id,
        priority="P0",
        dev_stage="DEV_STAGE_1",
        writable_paths=["game/"],
    )


def _asset_task(task_id: str, kind: TaskKind) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        kind=kind,
        role=kind.value.lower(),
        title=task_id,
        priority="P1",
        dev_stage="DEV_STAGE_1",
        writable_paths=["game/assets/"],
    )


def _scope_session() -> SimpleNamespace:
    tasks = {
        "SYS-001": _sys_task("SYS-001", "SYS-001"),
        "SYS-002": _sys_task("SYS-002", "sys-002"),
        "TECH-001": _tech_task("TECH-001"),
        "ART-001": _asset_task("ART-001", TaskKind.ART),
        "AUD-001": _asset_task("AUD-001", TaskKind.AUD),
        "NAR-001": _asset_task("NAR-001", TaskKind.NAR),
    }
    return SimpleNamespace(project_id="item45-scope", tasks=tasks)


class GroupSmokeScopeSingleSourceTests(unittest.TestCase):
    def test_shared_helper_branches(self) -> None:
        session = _scope_session()
        self.assertEqual(
            group_smoke_req_ids(
                session,
                {"task_ids": ["SYS-001", "ART-001", "AUD-001", "NAR-001"]},
            ),
            ["SYS-001"],
        )
        self.assertEqual(
            group_smoke_req_ids(
                session,
                {"group_id": "TG-INTEG-RUNTIME", "task_ids": ["INTEG-RUNTIME"]},
            ),
            ["INTEG-RUNTIME", "SYS-001", "SYS-002"],
        )
        # group_id alone marks the runtime-integration group.
        self.assertEqual(
            group_smoke_req_ids(
                session,
                {"group_id": "TG-INTEG-RUNTIME", "task_ids": ["SYS-002"]},
            ),
            ["INTEG-RUNTIME", "SYS-001", "SYS-002"],
        )
        self.assertEqual(
            group_smoke_req_ids(
                session,
                {"group_id": "TG-BOOTSTRAP-TECH", "task_ids": ["TECH-001"]},
            ),
            ["TECH-001"],
        )
        self.assertEqual(
            group_smoke_req_ids(
                session,
                {"task_ids": ["ART-001", "AUD-001", "NAR-001"]},
            ),
            ["ART-001", "AUD-001", "NAR-001"],
        )
        self.assertEqual(
            group_smoke_req_ids(session, {}), [SMOKE_SCOPE_ISOLATION_TOKEN]
        )
        # Missing session still yields an explicit non-empty token.
        self.assertEqual(
            group_smoke_req_ids(None, {"task_ids": ["TECH-001"]}), ["TECH-001"]
        )
        self.assertTrue(SYS_TASK_ID_RE.fullmatch("SYS-007"))
        self.assertFalse(SYS_TASK_ID_RE.fullmatch("SYS-7"))

    def test_l2_receiver_delegates_to_single_source_and_callers_align(self) -> None:
        from orchestrator import e8_receiver

        self.assertIs(e8_receiver._group_smoke_req_ids, group_smoke_req_ids)
        e8_source = Path(e8_receiver.__file__).read_text(encoding="utf-8")
        self.assertIn("from se_contracts.integration_workspace import", e8_source)
        self.assertNotIn("def _group_smoke_req_ids(", e8_source)

        total_verify_src = (ROOT / "execution_plane" / "total_verify.py").read_text(
            encoding="utf-8"
        )
        self.assertEqual(
            total_verify_src.count("smoke_req_ids=group_smoke_req_ids(session, group_entry)"),
            2,
        )

        qa_final_calls = [
            ROOT / "execution_plane" / "_merger_qa_final.py",
            ROOT / "orchestrator" / "_engine_reception.py",
        ]
        for path in qa_final_calls:
            source = path.read_text(encoding="utf-8")
            self.assertRegex(
                source,
                r'run_build_and_smoke\([\s\S]{0,900}?smoke_req_ids=None',
                f"{path.name} QA-FINAL must keep full smoke scope (None)",
            )
        seam_src = (ROOT / "execution_plane" / "server.py").read_text(encoding="utf-8")
        self.assertRegex(
            seam_src,
            r'stage="SEAM"[\s\S]{0,400}?smoke_req_ids=None',
            "_seam_build_smoke_runner must stay total-tree full scope (None)",
        )


def _load_godot_plugin():
    path = PLUGINS_DIR / "godot4-2d" / "plugin.py"
    spec = importlib.util.spec_from_file_location("_item45_godot_plugin", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _find_godot() -> str:
    for candidate in GODOT_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    for name in ("godot4", "godot", "godot.exe", "godot4.exe"):
        found = shutil.which(name)
        if found:
            return found
    return ""


class GodotUnitTestScopeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plugin = _load_godot_plugin()
        cls.template = cls.plugin.UNIT_TEST_TEMPLATE

    def test_template_reads_se_smoke_req_ids_with_tri_engine_parity(self) -> None:
        template = self.template
        for needle in (
            'OS.get_environment("SE_SMOKE_REQ_IDS")',
            "_smoke_scope_ids",
            "_path_contains_req_id",
            "_test_in_smoke_scope",
            "skipped_out_of_scope",
            "scoped_req_ids",
            "INTEG-RUNTIME",
            "integ-runtime",
            'category == "systems"',
        ):
            self.assertIn(needle, template, needle)

    @unittest.skipUnless(_find_godot(), "local Godot 4 console executable not available")
    def test_real_godot_headless_scope_filtering(self) -> None:
        godot = _find_godot()
        with tempfile.TemporaryDirectory(prefix="item45-godot-scope-") as tmp:
            game = Path(tmp) / "game"
            (game / "scenes").mkdir(parents=True)
            (game / "src" / "systems" / "sys-001").mkdir(parents=True)
            (game / "tools").mkdir(parents=True)
            (game / "tests" / "systems" / "sys-001").mkdir(parents=True)
            (game / "tests" / "systems" / "sys-002").mkdir(parents=True)
            (game / "tests" / "integration").mkdir(parents=True)
            (game / "project.godot").write_text(
                'config_version=5\n\n[application]\n\nconfig/name="Item45Scope"\n'
                'run/main_scene="res://scenes/main.tscn"\n'
                'config/features=PackedStringArray("4.2", "GL Compatibility")\n',
                encoding="utf-8",
            )
            (game / "scenes" / "main.tscn").write_text(
                '[gd_scene format=3]\n\n[node name="Main" type="Node2D"]\n',
                encoding="utf-8",
            )
            (game / "src" / "main.gd").write_text("extends Node2D\n", encoding="utf-8")
            (game / "src" / "systems" / "sys-001" / "sys-001_system.json").write_text(
                json.dumps({"req_id": "SYS-001", "states": ["ST_X"]}) + "\n",
                encoding="utf-8",
            )
            (game / "tools" / "run_unit_tests.gd").write_text(
                self.template, encoding="utf-8"
            )
            for rel in (
                "tests/systems/sys-001/test_ok.gd",
                "tests/systems/sys-002/test_other.gd",
            ):
                (game / rel).write_text(
                    "extends RefCounted\n\nfunc run() -> Dictionary:\n"
                    '\treturn {"passed": true, "errors": []}\n',
                    encoding="utf-8",
                )
            # This downstream integration test fails: it must only run when the
            # scope includes INTEG-RUNTIME or the env is empty (full run).
            (game / "tests" / "integration" / "runtime_integration.gd").write_text(
                "extends RefCounted\n\nfunc run() -> Dictionary:\n"
                '\treturn {"passed": false, "reason": "integration failure marker"}\n',
                encoding="utf-8",
            )

            def _run(scope: str | None):
                env = dict(os.environ)
                env.pop("SE_SMOKE_REQ_IDS", None)
                if scope is not None:
                    env["SE_SMOKE_REQ_IDS"] = scope
                proc = subprocess.run(
                    [
                        godot,
                        "--headless",
                        "--no-header",
                        "--path",
                        str(game),
                        "--script",
                        "res://tools/run_unit_tests.gd",
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=90,
                    env=env,
                )
                payload: dict = {}
                for line in reversed((proc.stdout or "").splitlines()):
                    text = line.strip()
                    if not (text.startswith("{") and text.endswith("}")):
                        continue
                    try:
                        parsed = json.loads(text)
                    except Exception:
                        continue
                    if isinstance(parsed, dict):
                        payload = parsed
                        break
                return proc.returncode, payload, (proc.stdout or "") + "\n" + (proc.stderr or "")

            # Empty env -> full run (all 3 tests, including the failing integration one).
            code, payload, out = _run(None)
            self.assertNotEqual(code, 0, out[-2000:])
            self.assertEqual(payload.get("discovered"), 3, payload)
            self.assertEqual(payload.get("executed"), 3, payload)
            self.assertEqual(payload.get("failed_count"), 1, payload)
            self.assertEqual(payload.get("skipped_out_of_scope"), 0, payload)
            self.assertNotIn("scoped_req_ids", payload)

            # SYS-001 -> only sys-001 test; downstream integration failure skipped.
            code, payload, out = _run("SYS-001")
            self.assertEqual(code, 0, out[-2000:])
            self.assertTrue(payload.get("passed"), payload)
            self.assertEqual(payload.get("discovered"), 3, payload)
            self.assertEqual(payload.get("executed"), 1, payload)
            self.assertEqual(payload.get("skipped_out_of_scope"), 2, payload)
            self.assertEqual(payload.get("scoped_req_ids"), ["SYS-001"], payload)
            self.assertEqual(
                [item.get("path") for item in payload.get("results") or []],
                ["res://tests/systems/sys-001/test_ok.gd"],
                payload,
            )

            # INTEG-RUNTIME -> integration tests run (and fail as configured).
            code, payload, out = _run("INTEG-RUNTIME")
            self.assertNotEqual(code, 0, out[-2000:])
            self.assertEqual(payload.get("discovered"), 3, payload)
            self.assertEqual(payload.get("executed"), 1, payload)
            self.assertEqual(payload.get("failed_count"), 1, payload)
            self.assertEqual(payload.get("skipped_out_of_scope"), 2, payload)
            self.assertEqual(
                [item.get("path") for item in payload.get("results") or []],
                ["res://tests/integration/runtime_integration.gd"],
                payload,
            )

            # TECH-001 (bootstrap isolation token) -> runs none of the downstream
            # systems/integration tests and still exits 0.
            code, payload, out = _run("TECH-001")
            self.assertEqual(code, 0, out[-2000:])
            self.assertTrue(payload.get("passed"), payload)
            self.assertEqual(payload.get("discovered"), 3, payload)
            self.assertEqual(payload.get("executed"), 0, payload)
            self.assertEqual(payload.get("skipped_out_of_scope"), 3, payload)
            self.assertEqual(payload.get("scoped_req_ids"), ["TECH-001"], payload)
            self.assertEqual(payload.get("results"), [], payload)


def _valid_receipt(gid: str, tasks, *, auth: str, package_sha: str):
    evidence = {
        "checks": [{"name": "smoke", "status": "PASS", "evidence_ref": "ev.txt"}],
        "group_id": gid,
    }
    receipt = {
        "candidate_id": "cand-item45",
        "group_id": gid,
        "authorization_id": auth,
        "revision_seq": 2,
        "integration_base": "b" * 40,
        "git_commit_sha": "1" * 40,
        "git_tree_sha": "2" * 40,
        "package_sha256": package_sha,
        "target_branch": "main",
        "merged_by": "execution",
        "merged_at": "2027-01-01T00:00:00Z",
        "task_ids": sorted(tasks),
        "verification_summary": {
            "total": 1,
            "passed": 1,
            "failed": 0,
            "skipped": 0,
            "checks": evidence["checks"],
        },
        "evidence_sha256": evidence_sha256(evidence),
        "artifact_manifest_sha256": "c" * 64,
    }
    return receipt, evidence


def _snap_group(gid, tasks, *, auth: str, delivery: dict):
    return {
        "group_id": gid,
        "manifest": {"authorization_id": auth, "groups": [{"depends_on": []}]},
        "items": {
            tid: {"versions": [{"sha256": ("a" * 63 + str(i % 10))}]}
            for i, tid in enumerate(sorted(tasks))
        },
        "delivery": delivery,
    }


class CompletionProjectionSettlementTests(unittest.TestCase):
    def _setup_pending_delivery(self):
        from tests.test_ccr_boundary_flows import PROJECT, _CcrEngineHarness
        from se_contracts.release_plan import published_acceptance_evidence

        h = _CcrEngineHarness(self)
        engine = h.engine
        session = h.engine.get_session(PROJECT)
        session.project_state = ProjectState.RUNNING
        engine.store.save_session(session)
        state = copy.deepcopy(h.state)
        gid = h.gid
        group_entry = state["plan"]["groups"][gid]
        tasks = list(group_entry["task_ids"])
        grant = state["dispatched"][gid]
        grant["status"] = "DELIVERED"
        grant["task_ids"] = list(tasks)
        grant["group_kind"] = group_entry.get("group_kind", "production")
        package_sha = "d" * 64
        receipt, evidence = _valid_receipt(
            gid, tasks, auth=grant["authorization_id"], package_sha=package_sha
        )
        payload = {
            "group_id": gid,
            "authorization_id": grant["authorization_id"],
            "revision_seq": receipt["revision_seq"],
            "candidate_id": receipt["candidate_id"],
            "package_sha256": package_sha,
            "manifest_sha256": receipt["artifact_manifest_sha256"],
            "integration_base": receipt["integration_base"],
            "merge_audit_receipt": receipt,
            "verification_evidence": evidence,
        }
        state["pending_deliveries"] = {
            gid: {
                "delivery_payload": payload,
                "artifacts": {},
                "received_at": "2027-01-01T00:00:00Z",
            }
        }
        snap_group = _snap_group(
            gid,
            tasks,
            auth=grant["authorization_id"],
            delivery={
                "status": "MILESTONE_ACTIVE",
                "package_sha256": package_sha,
                "milestone_id": "M1",
                "merge_audit_receipt": receipt,
            },
        )
        plan_sha = h.published["plan_sha256"]
        local_ev = published_acceptance_evidence(h.published)
        return {
            "h": h,
            "engine": engine,
            "session": session,
            "state": state,
            "gid": gid,
            "tasks": tasks,
            "snap_group": snap_group,
            "plan_sha": plan_sha,
            "local": local_ev,
            "PROJECT": PROJECT,
        }

    def _released_snapshot(self, ctx):
        head_commit = "e" * 40
        head_tree = "f" * 40
        qa = {
            "passed": True,
            "verification_mode": "real",
            "release_eligible": True,
            "plan_sha256": ctx["plan_sha"],
            "plan_version": ctx["local"].get("plan_version"),
            "acceptance_basis_sha256": ctx["local"].get("acceptance_basis_sha256"),
            "check_config_sha256": ctx["local"].get("check_config_sha256"),
            "head_commit": head_commit,
            "head_tree": head_tree,
            "rework_generation": 0,
            "current_rework_generation": 0,
            "verified_at": "2027-01-01T00:00:00Z",
            "blocking_reasons": [],
            "release_blockers": [],
        }
        full_report = {
            **qa,
            "schema_version": "qa_final_report/v2",
            "acceptance_evidence": {
                "plan_sha256": ctx["plan_sha"],
                "acceptance_basis_sha256": ctx["local"].get("acceptance_basis_sha256"),
                "check_config_sha256": ctx["local"].get("check_config_sha256"),
            },
        }
        release_receipt = {
            "release_tag": "release/v1.0.0",
            "qa_final_sha256": stable_json_sha256(full_report),
            "plan_sha256": ctx["plan_sha"],
            "acceptance_basis_sha256": ctx["local"].get("acceptance_basis_sha256"),
            "head_commit": head_commit,
            "head_tree": head_tree,
            "rework_generation": 0,
        }
        return {
            "project_id": ctx["PROJECT"],
            "spec_version": ctx["session"].spec_version,
            "plan": {"graph_sha256": ctx["plan_sha"]},
            "groups": {ctx["gid"]: ctx["snap_group"]},
            "integration": {
                "owner": "execution",
                "state": "RELEASED",
                "rework_generation": 0,
                "head_commit": head_commit,
                "head_tree": head_tree,
                "qa_final": qa,
                "final_delivery": {
                    "release_tag": "release/v1.0.0",
                    "qa_final_report": full_report,
                    "release_receipt": release_receipt,
                },
            },
        }

    def test_released_sync_settles_pending_and_never_reports_it_again(self) -> None:
        ctx = self._setup_pending_delivery()
        engine = ctx["engine"]
        session = ctx["session"]
        state = ctx["state"]
        gid = ctx["gid"]
        project = ctx["PROJECT"]

        # Non-completion snapshot (REWORK, no QA-FINAL): the real pending E8
        # delivery must still be reported as activation_pending_e8_settlement.
        rework_snap = {
            "project_id": project,
            "spec_version": session.spec_version,
            "plan": {"graph_sha256": ctx["plan_sha"]},
            "groups": {gid: ctx["snap_group"]},
            "integration": {
                "owner": "execution",
                "state": "REWORK",
                "rework_generation": 0,
                "head_commit": None,
                "head_tree": None,
                "qa_final": None,
            },
        }
        state["last_l3_integration_receipt"] = rework_snap
        engine._save_e1_e8_state(project, state)
        pending_result = engine.sync_execution(project)
        self.assertEqual(
            pending_result.get("l3_projection_issues", {}).get(gid, {}).get("reason"),
            "activation_pending_e8_settlement",
            pending_result,
        )
        reloaded = engine._load_e1_e8_state(engine.get_session(project))
        self.assertEqual(reloaded["dispatched"][gid]["status"], "DELIVERED")
        self.assertIn(gid, reloaded.get("pending_deliveries") or {})
        self.assertIn(
            f"{gid}:activation_pending_e8_settlement",
            reloaded.get("projection_pending_settlement") or {},
        )

        # Authoritative RELEASED completion: valid qa_final_report + release_receipt
        # settle the group and clear stale projection issues/pending markers.
        state = engine._load_e1_e8_state(engine.get_session(project))
        state["last_l3_integration_receipt"] = self._released_snapshot(ctx)
        engine._save_e1_e8_state(project, state)
        with patch(
            "orchestrator.engine.l2_independent_rerun_hard_replay_seams",
            return_value=(True, "", {"checked_checkpoints": []}),
        ):
            released_result = engine.sync_execution(project)
        self.assertEqual(released_result.get("project_state"), "RELEASED", released_result)
        self.assertEqual(
            released_result.get("l3_projection_issues") or {}, {}, released_result
        )
        self.assertNotIn(
            "activation_pending_e8_settlement",
            json.dumps(released_result, ensure_ascii=False),
        )
        state_after = engine._load_e1_e8_state(engine.get_session(project))
        self.assertEqual(
            state_after["dispatched"][gid]["status"],
            "MILESTONE_ACTIVE",
            state_after["dispatched"][gid],
        )
        self.assertNotIn(gid, state_after.get("pending_deliveries") or {})
        self.assertFalse(state_after.get("projection_pending_settlement"))
        self.assertFalse(state_after.get("l3_projection_issues"))
        session_after = engine.get_session(project)
        self.assertEqual(session_after.project_state, ProjectState.RELEASED)
        for tid in ctx["tasks"]:
            self.assertEqual(session_after.tasks[tid].state.value, "SUCCEEDED")

        # Subsequent syncs must never re-mark the released group as pending.
        again = engine.sync_execution(project)
        self.assertEqual(again.get("project_state"), "RELEASED", again)
        self.assertNotIn(
            "activation_pending_e8_settlement",
            json.dumps(again, ensure_ascii=False),
        )
        self.assertFalse(again.get("l3_projection_issues"))


class FailedCandidateLocalizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.candidates = [
            "game/tests/replay.test.mjs",
            "game/tests/systems/sys-001/a.test.mjs",
            "game/tests/systems/sys-001/a_test.gd",
            "game/tests/integration/runtime_integration.test.mjs",
            "game/tests/integration/runtime_integration.gd",
            "game/src/main.js",
        ]

    def test_node_and_web_canvas_ts_json_ignore_passed_true_files(self) -> None:
        node_payload = json.dumps(
            {
                "passed": False,
                "test_results": [
                    {"file": "tests/replay.test.mjs", "passed": True},
                    {"file": "tests/systems/sys-001/a.test.mjs", "passed": True},
                    {
                        "file": "tests/integration/runtime_integration.test.mjs",
                        "passed": False,
                    },
                ],
                "errors": [
                    "tests/integration/runtime_integration.test.mjs: "
                    "测试执行失败 AssertionError: boom"
                ],
            },
            ensure_ascii=False,
        )
        self.assertEqual(
            extract_failed_candidate_files(node_payload, self.candidates),
            ["game/tests/integration/runtime_integration.test.mjs"],
        )
        web_payload = json.dumps(
            {
                "engine": "web-canvas-ts",
                "test_results": [
                    {"file": "tests/replay.test.mjs", "passed": True},
                    {
                        "file": "tests/integration/runtime_integration.test.mjs",
                        "passed": False,
                    },
                ],
                "errors": [],
            }
        )
        self.assertEqual(
            extract_failed_candidate_files(
                "smoke exit=1: " + web_payload, self.candidates
            ),
            ["game/tests/integration/runtime_integration.test.mjs"],
        )

    def test_godot_structured_results_only_take_non_passed_status(self) -> None:
        godot_payload = json.dumps(
            {
                "passed": False,
                "results": [
                    {"path": "res://tests/systems/sys-001/a_test.gd", "status": "passed"},
                    {
                        "path": "res://tests/integration/runtime_integration.gd",
                        "status": "failed",
                        "reason": "Parse Error: boom",
                    },
                ],
                "errors": [
                    "res://tests/integration/runtime_integration.gd: Parse Error: boom"
                ],
            }
        )
        self.assertEqual(
            extract_failed_candidate_files(godot_payload, self.candidates),
            ["game/tests/integration/runtime_integration.gd"],
        )

    def test_fallback_text_strips_pass_lines_and_test_results_block(self) -> None:
        output = "\n".join(
            [
                "ok 1 - tests/systems/sys-001/a.test.mjs",
                "[passed] res://tests/systems/sys-001/a_test.gd",
                "✓ tests/replay.test.mjs",
                '{"test_results": [',
                '  {"file": "tests/replay.test.mjs", "passed": true},',
                '  {"file": "tests/systems/sys-001/a.test.mjs", "passed": true}',
                "]}",
                "not ok 2 - tests/integration/runtime_integration.test.mjs",
                "  AssertionError: boom at tests/integration/runtime_integration.test.mjs:10:3",
                "  \"passed\": true ignored noise",
            ]
        )
        self.assertEqual(
            extract_failed_candidate_files(output, self.candidates),
            ["game/tests/integration/runtime_integration.test.mjs"],
        )
        # No failure candidates -> fail-safe empty (never leak passed files).
        passed_only = "\n".join(
            [
                "ok 1 - tests/systems/sys-001/a.test.mjs",
                "[passed] res://tests/integration/runtime_integration.gd",
                '{"test_results": [{"file": "tests/replay.test.mjs", "passed": true}]}',
            ]
        )
        self.assertEqual(extract_failed_candidate_files(passed_only, self.candidates), [])


if __name__ == "__main__":
    unittest.main()

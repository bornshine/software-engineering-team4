"""Wave 4 W4-3 regression tests (L3 V6.SYMBOL_GUARD / carried hash / gates / chain / plan).

Covers:
1. V6.SYMBOL_GUARD mixed-case contract extraction, ASCII word boundaries,
   fail-closed plan-defect evidence (never prefix-guessing pass).
2. QA-FINAL compact projection l2_error.
3. Managed-output historical pre-merge E8 hash compatibility in carried
   baseline materialization (strict for business files, audited fallback only
   when parent Git blob equals parent authoritative tree_files hash).
4. Live total_qa mock gate boundary: setup/deliver allowed, merge/QA/final gated.
5. autorun_chain includes already-dispatched runnable groups.
6. plan.py semantic non-runtime narrative style-guide landing skip.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane._merger_helpers import early_cutoff_decision, interface_surface
from execution_plane.plan import _is_non_runtime_nar_style_guide
from execution_plane.server import StandaloneExecutionRuntime
from execution_plane.total_adapter import (
    _SYMBOL_RE,
    build_v6_context,
    check_symbol_guard,
    evaluate_xintegr_check,
    parse_e1_directives,
    scan_tree_for_symbols,
)
from execution_plane.total_merger import TotalMerger
from execution_plane.total_verify import main_head, tree_files_of_commit
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import OrchestratorError, TaskStatus
from tests.test_total_merger import (
    BOOT,
    DirectMergerFixture,
    PROJECT,
    SPEC,
    _as_dict,
    _get,
    _status,
)
from tests.test_v6_delegation_adapter import DelegatedChainFixture, make_directives

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"

TWO_GROUPS = """schema_version: execution-template/v1
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-R01-UP
    checkpoint: TG-R01-UP-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-R01-DOWN
    checkpoint: TG-R01-DOWN-M1
    depends_on: [TG-R01-UP]
    items:
      - {task_id: SYS-002, rigidity: AUTO}
"""


class V6SymbolGuardHardeningTest(unittest.TestCase):
    def test_mixed_case_contract_ids_extracted_and_ascii_boundaries(self):
        text = "ST_Mode 与 EVT_WaveStarted、IN_PrimaryFire 均在切换时生效；中文状态ST_Mode切换"
        found = _SYMBOL_RE.findall(text)
        self.assertIn("ST_Mode", found)
        self.assertIn("EVT_WaveStarted", found)
        self.assertIn("IN_PrimaryFire", found)
        # ASCII boundary: underscore/letter adjacent must not truncate-match.
        bounded = _SYMBOL_RE.findall("XST_Mode EVT_WaveStartedFoo")
        self.assertNotIn("ST_Mode", bounded)
        self.assertEqual(bounded, ["EVT_WaveStartedFoo"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "game" / "src").mkdir(parents=True)
            (root / "game" / "src" / "a.js").write_text(
                "if (state === ST_Mode) emit(EVT_WaveStarted);", encoding="utf-8"
            )
            (root / "game" / "src" / "b.js").write_text(
                "中文ST_Mode紧贴中文也命中; EVT_WaveStartedFoo 不应命中", encoding="utf-8"
            )
            hits = scan_tree_for_symbols(root, ["ST_Mode", "EVT_WaveStarted"])
            self.assertEqual(hits["ST_Mode"], ["game/src/a.js", "game/src/b.js"])
            self.assertEqual(hits["EVT_WaveStarted"], ["game/src/a.js"])

        # XINTEG check extraction now sees mixed-case IDs and still filters
        # truncated strict-prefix fragments (existing semantics preserved).
        with tempfile.TemporaryDirectory() as tmp:
            res = evaluate_xintegr_check(
                "联调验证 ST_Mode、EVT_WaveStarted 与截断残片 ST_DOOR_PR",
                root=Path(tmp),
                candidate_paths={"ST_Mode": ["game/src/a.js"],
                                 "EVT_WaveStarted": ["game/src/a.js"]},
                known_symbols={"ST_Mode", "EVT_WaveStarted", "ST_DOOR_PROGRESS"},
            )
            self.assertEqual(res["status"], "PASS")
            self.assertIn("ST_Mode", res["detail"])
            self.assertIn("EVT_WaveStarted", res["detail"])
            self.assertNotIn("ST_DOOR_PR", res["detail"])

    def test_interface_surface_early_cutoff_detects_mixed_case_symbol_change(self):
        old_payload = {"artifacts": {"SYS-001": {"files": [{
            "path": "game/src/main.js",
            "sha256": "a" * 64,
            "text": "if (state === ST_Mode) emit(EVT_WaveStarted);",
        }]}}}
        new_payload = {"artifacts": {"SYS-001": {"files": [{
            "path": "game/src/main.js",
            "sha256": "a" * 64,
            "text": "if (state === ST_Mode) emit(IN_PrimaryFire);",
        }]}}}
        old_surface = interface_surface(old_payload)
        new_surface = interface_surface(new_payload)
        self.assertIn("EVT_WaveStarted", old_surface["symbols"])
        self.assertIn("IN_PrimaryFire", new_surface["symbols"])
        decision = early_cutoff_decision(old_payload, new_payload)
        self.assertFalse(decision["cutoff"])
        self.assertEqual(decision["reason"], "interface_surface_changed")
        self.assertIn("EVT_WaveStarted", decision["changed_symbols"])
        self.assertIn("IN_PrimaryFire", decision["changed_symbols"])

    def test_symbol_guard_fails_closed_and_marks_plan_prefix_defect(self):
        v6 = parse_e1_directives(make_directives(symbol="EVT_DRINK"))
        guard = check_symbol_guard(
            v6,
            candidate_paths={"EVT_DRINK": []},
            base_symbols=set(),
            group_task_ids=["TECH-001"],
            known_contract_symbols={"EVT_DRINK_RIVER_WATER"},
        )
        self.assertFalse(guard["passed"], "prefix must NEVER be guessed/passed")
        self.assertEqual(guard["failures"][0]["symbol"], "EVT_DRINK")
        self.assertTrue(guard["plan_symbol_defect"])
        self.assertEqual(guard["undeclared_guarded_symbols"], ["EVT_DRINK"])
        self.assertEqual(
            guard["suspected_prefix_matches"],
            {"EVT_DRINK": ["EVT_DRINK_RIVER_WATER"]},
        )


class V6PlanDefectMergeEvidenceTest(DirectMergerFixture):
    def test_plan_prefix_symbol_rejected_with_failure_evidence_fields(self):
        pkg = self.factory.build(BOOT)
        v6 = parse_e1_directives(make_directives(symbol="EVT_DRINK"))
        group = {"group_id": BOOT, "manifest": {
            "authorization_id": str(uuid4()), "revision_seq": 1,
            "groups": [{"group_id": BOOT}]}}
        pkg["group_entry"] = {
            **pkg["group_entry"],
            "v6": build_v6_context(
                v6, group=group, task_ids=["TECH-001"],
                configured_target_branch="bornshinenew"),
        }
        pkg["candidate_id"] = str(uuid4())
        receipt = self.driver.merge(pkg)
        self.assertEqual(_status(receipt), "REJECTED", _as_dict(receipt))
        failure = _get(receipt, "failure") or {}
        evidence = failure.get("evidence") or {}
        self.assertTrue(evidence.get("plan_symbol_defect"), evidence)
        self.assertIn("EVT_DRINK", evidence.get("undeclared_guarded_symbols") or [])
        self.assertEqual(
            evidence.get("suspected_prefix_matches"),
            {"EVT_DRINK": ["EVT_DRINK_RIVER_WATER"]},
        )
        failed = evidence.get("failed_checks") or []
        self.assertTrue(any("V6.SYMBOL_GUARD" in str(f.get("name")) for f in failed), failed)
        text = json.dumps(evidence, ensure_ascii=False)
        self.assertIn("L2 升版", text)
        self.assertIn("假别名", text)


class DelegatedReceiptTreeFilesTest(DelegatedChainFixture):
    def test_merge_audit_receipt_uses_merged_commit_tree_and_managed_outputs(self):
        self.cmd("dispatch", BOOT, **make_directives())
        self.produce_all(BOOT)
        self.cmd("candidate", BOOT)
        self.cmd("deliver", BOOT)
        self.cmd("receive", BOOT)
        delivery = self.group(BOOT)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE", delivery)
        receipt = delivery["merge_audit_receipt"]
        self.assertIn("tree_files", receipt)
        self.assertIn("managed_outputs", receipt)
        self.assertIsInstance(receipt["managed_outputs"], list)
        self.assertIn("game/package.json", receipt["managed_outputs"])
        merger = self.rt.service._get_total_merger()
        actual_tree = tree_files_of_commit(
            merger._git(PROJECT, SPEC), delivery["candidate_commit"]
        )
        self.assertEqual(receipt["tree_files"], actual_tree)
        self.assertEqual(
            receipt["tree_files"]["game/package.json"],
            actual_tree["game/package.json"],
        )
        self.assertEqual(delivery["tree_files"], actual_tree)


class QaFinalProjectionL2ErrorTest(unittest.TestCase):
    def test_project_qa_summary_exposes_l2_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            merger = TotalMerger(Path(tmp))
            row = {
                "rework_generation": 0,
                "qa_final_report": {
                    "project_id": "p",
                    "spec_version": "v1.0.0",
                    "passed": False,
                    "verdict": "NO_VERDICT",
                    "l2_error": {"error_code": "ERR_L2_QA_MODEL_FAILED",
                                 "message": "L2 QA timeout", "retryable": True},
                    "verification_mode": "real",
                },
            }
            summary = merger._project_qa_summary(row)
        self.assertIsNotNone(summary)
        self.assertEqual(summary["l2_error"], {
            "error_code": "ERR_L2_QA_MODEL_FAILED",
            "message": "L2 QA timeout",
            "retryable": True,
        })


class CarriedManagedOutputCompatTest(unittest.TestCase):
    def _make_parent(self, root: Path):
        merger = TotalMerger(root / "l3_state")
        merger._ensure_integration("proj", "v1.0.0")
        repo = merger.repo_path("proj", "v1.0.0")
        git = merger._git("proj", "v1.0.0")
        (repo / "game").mkdir(parents=True, exist_ok=True)
        pkg_bytes = json.dumps({
            "name": "proj", "private": True,
            "scripts": {"build": "node build.js", "test": "node test.js",
                        "replay": "node tools/scenario_replay.mjs"},
        }, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        (repo / "game" / "package.json").write_bytes(pkg_bytes)
        (repo / "game" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
        git._run_git(["add", "-A"])
        git._run_git(["commit", "--allow-empty", "-m", "v1 merged"])
        head = main_head(git)
        pkg_sha = hashlib.sha256(pkg_bytes).hexdigest()
        index_sha = hashlib.sha256(b"<h1>ok</h1>").hexdigest()
        merger.store.insert_package({
            "project_id": "proj",
            "spec_version": "v1.0.0",
            "group_id": "TG-G1",
            "package_sha256": "1" * 64,
            "candidate_id": str(uuid4()),
            "merge_revision": 1,
            "status": "MERGED",
            "integration_base": head,
            "candidate_commit": head,
            "candidate_tree": head,
            "receipt": {
                "verification_mode": "real",
                "tree_files": {
                    "game/package.json": pkg_sha,
                    "game/index.html": index_sha,
                },
                "managed_outputs": ["game/package.json"],
            },
            "payload": {},
        })
        return merger, head, pkg_sha, index_sha

    def test_managed_output_premerge_hash_allowed_with_audit_non_managed_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            merger, head, pkg_sha, index_sha = self._make_parent(Path(tmp))
            premerge_sha = "4" * 64
            audit = {}
            managed_out = set()
            blobs, commit_ref, _vmode = merger.read_parent_verified_blobs(
                "proj", "v1.0.0",
                source_group_id="TG-G1",
                candidate_commit=head,
                file_hashes={"game/package.json": premerge_sha,
                             "game/index.html": index_sha},
                allowed_scope=["game/"],
                managed_audit_out=audit,
                managed_outputs_out=managed_out,
            )
            self.assertEqual(commit_ref, head)
            self.assertIn("game/package.json", blobs)
            self.assertEqual(hashlib.sha256(blobs["game/package.json"]).hexdigest(), pkg_sha)
            self.assertEqual(managed_out, {"game/package.json"})
            self.assertEqual(audit["game/package.json"]["parent_merged_sha256"], pkg_sha)
            self.assertEqual(audit["game/package.json"]["declared_expected_sha256"], premerge_sha)

            # Non-managed business file mismatch stays a hard failure.
            with self.assertRaises(Exception) as ctx:
                merger.read_parent_verified_blobs(
                    "proj", "v1.0.0",
                    source_group_id="TG-G1",
                    candidate_commit=head,
                    file_hashes={"game/index.html": "f" * 64},
                    allowed_scope=["game/"],
                )
            self.assertEqual(getattr(ctx.exception, "code", ""), "ERR_CARRIED_HASH_MISMATCH")

            # Managed path also fails when actual parent blob was tampered /
            # no longer equals the parent package authoritative tree_files hash.
            merger.store.update_package(
                "proj", "v1.0.0", "TG-G1", "1" * 64,
                receipt={
                    "verification_mode": "real",
                    "tree_files": {"game/package.json": "0" * 64,
                                   "game/index.html": index_sha},
                    "managed_outputs": ["game/package.json"],
                },
            )
            with self.assertRaises(Exception) as tampered:
                merger.read_parent_verified_blobs(
                    "proj", "v1.0.0",
                    source_group_id="TG-G1",
                    candidate_commit=head,
                    file_hashes={"game/package.json": premerge_sha},
                    allowed_scope=["game/"],
                )
            self.assertEqual(getattr(tampered.exception, "code", ""), "ERR_CARRIED_HASH_MISMATCH")


class LiveTotalQaGateBoundaryTest(unittest.TestCase):
    def test_dispatch_allowed_but_receive_blocked_when_live_total_qa_is_mock(self):
        from execution_plane.ai import Model, Roster

        with tempfile.TemporaryDirectory() as tmp:
            rt = StandaloneExecutionRuntime(
                {
                    "state_root": str(Path(tmp) / "state"),
                    "execution_templates": [
                        str(ROOT / "examples" / "execution" / "xiyou.yaml")
                    ],
                },
                base_dir=ROOT,
                force_mock=False,
            )
            self.addCleanup(rt.close)
            rt.load_handoff(FIXTURE, engine_plugin_id="web-canvas-ts")
            sess = rt._sessions[PROJECT]
            sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
            sess.tasks["TECH-001"].last_commit = "a" * 40
            roster = Roster.defaults().model_copy(deep=True)
            roster.mode = "live"
            for prod in roster.producers:
                prod.adapter = "api"
                prod.provider = "compatible"
                prod.model = f"producer-{prod.discipline}"
                prod.api_base = "http://127.0.0.1:1/v1"
                prod.api_key_env = "SE_EXEC_TEST_API_KEY"
            for disc, rev in roster.reviewers.items():
                rev.adapter = "api"
                rev.provider = "compatible"
                rev.model = f"review-{disc}"
                rev.api_base = "http://127.0.0.1:1/v1"
                rev.api_key_env = "SE_EXEC_TEST_API_KEY"
            roster.dispatch.adapter = "api"
            roster.dispatch.provider = "compatible"
            roster.dispatch.model = "dispatch"
            roster.dispatch.api_base = "http://127.0.0.1:1/v1"
            roster.dispatch.api_key_env = "SE_EXEC_TEST_API_KEY"
            roster.merge.adapter = "api"
            roster.merge.provider = "compatible"
            roster.merge.model = "merge"
            roster.merge.api_base = "http://127.0.0.1:1/v1"
            roster.merge.api_key_env = "SE_EXEC_TEST_API_KEY"
            # total_qa intentionally remains the default mock placeholder.
            cur = rt.ai_settings(PROJECT)
            rt.ai_settings(PROJECT, {
                "revision": cur["revision"],
                "roster": roster.model_dump(mode="json"),
            })

            with patch.dict(os.environ, {"SE_EXEC_LEAN_VERIFY": "1"}, clear=False):
                group = rt.apply_command(PROJECT, "dispatch", {
                    "command_id": uuid4().hex,
                    "spec_version": SPEC,
                })
            self.assertIn("group_id", group["group"])

            with self.assertRaises(OrchestratorError) as raised:
                rt.apply_command(PROJECT, "receive", {
                    "command_id": uuid4().hex,
                    "spec_version": SPEC,
                })
            self.assertEqual(raised.exception.code, "ERR_EXEC_AI_CONFIG")
            self.assertEqual(raised.exception.details.get("reason"), "total_qa_mock_in_live")


class AutorunChainPreDispatchedGroupTest(unittest.TestCase):
    def _new_runtime(self, template_text: str):
        tmp = tempfile.TemporaryDirectory(prefix="w4-chain-")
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

    def test_chain_drives_already_dispatched_runnable_group(self):
        rt = self._new_runtime(TWO_GROUPS)
        rt.apply_command(PROJECT, "dispatch", {
            "group_id": "TG-R01-UP",
            "spec_version": SPEC,
            "command_id": "pre-dispatch-up",
        })
        res = rt.autorun_chain(PROJECT, command_id="chain-pre-dispatch", allow_live=True)
        self.assertEqual(res["status"], "completed", res)
        self.assertEqual(res["stopped_reason"], "completed", res)
        self.assertEqual([rec["group_id"] for rec in res["groups"]],
                         ["TG-R01-UP", "TG-R01-DOWN"], res["groups"])
        self.assertEqual(res["groups"][0]["mode"], "resume", res["groups"])
        self.assertEqual([rec["outcome"] for rec in res["groups"]],
                         ["completed", "completed"], res["groups"])
        self.assertEqual(res["budget"]["groups_driven"], 2)


class PlanSemanticStyleGuideSkipTest(unittest.TestCase):
    def _task_and_bundle(self, *, title: str, spec: str, tree_path):
        deliverable = SimpleNamespace(
            req_id="NAR-CUSTOM-001",
            title=title,
            deliverable_spec=spec,
            tree_path=tree_path,
        )
        bundle = SimpleNamespace(
            narrative_requirements=SimpleNamespace(stage_deliverables=[deliverable])
        )
        task = SimpleNamespace(task_id="NAR-CUSTOM-001", req_id="NAR-CUSTOM-001")
        return task, bundle

    def test_style_guide_detected_semantically_not_by_task_id_prefix(self):
        task, bundle = self._task_and_bundle(
            title="全局文案总则",
            spec="【整体文案基调】短促克制。\n【角色名册】\n- 主角",
            tree_path="SHARED/UI/COPY-GUIDE",
        )
        self.assertTrue(_is_non_runtime_nar_style_guide(task, bundle))

        task2, bundle2 = self._task_and_bundle(
            title="主场景对白与界面文案",
            spec="【场景标题】大门\n【口吻提示】短句\n【角色对白】\n- 主角：走。",
            tree_path="WORLD/R1/S01",
        )
        self.assertFalse(_is_non_runtime_nar_style_guide(task2, bundle2))

        task3, bundle3 = self._task_and_bundle(
            title="极简 HUD 文案总则（标题/按钮/状态提示）",
            spec="【整体文案基调】短句。\n【极简 HUD 文案约定】仅标题/按钮。",
            tree_path="SHARED/UI/COPY-GUIDE",
        )
        self.assertTrue(_is_non_runtime_nar_style_guide(task3, bundle3))


if __name__ == "__main__":
    unittest.main()

"""Tests for 0-Token deterministic Web TECH-001 scaffold (html5-web & web-canvas-ts)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

from execution_plane import Model, Producer, StandaloneExecutionRuntime
from execution_plane._service_prompts import BOOTSTRAP_TECH_PRODUCE_RULES
from execution_plane.ai import Roster
from execution_plane.integ_runtime import (
    acceptance_criteria_for,
    enrich_context,
    integ_params,
    produce_rules_for,
    review_note_for,
    static_violations,
    system_declarations_for,
    runtime_write_scope,
)
from execution_plane.total_verify import _lean_verify_enabled
from se_contracts.deliverable_specs import (
    ENGINE_DELIVERABLE_SPECS,
    validate_tech_substantive_outputs,
)
from se_contracts.entry_contract import check_html_entry_contract
from se_contracts.contract_validator import compute_canonical_sha256
from se_contracts.hashing import canonical_content_bytes, stable_json_sha256
from se_contracts.schemas import ManifestFileEntry
from se_contracts.tech_scaffold import (
    build_deterministic_web_tech_scaffold,
    supports_deterministic_web_tech,
)

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""
NPM = shutil.which("npm.cmd") or shutil.which("npm") or ""

FORBIDDEN_LITERALS = (
    "Date.now",
    "new Date",
    "Math.random",
    "performance.now",
    "crypto.randomUUID",
    "localeCompare",
    "占位",
    "未实现",
    "scenario_result/v1",
)
FORBIDDEN_CASE_INSENSITIVE = ("placeholder", "todo", "skeleton")
XIYOU_MARKERS = (
    "西游",
    "女儿国",
    "xiyou",
    "DRINK_RIVER",
    "CONCEAL_DISGUISE",
    "SPRING_SAMPLE",
    "COURT_SUSPICION",
    "WATER_CURSE",
    "DEBATE_EXPOSED",
    "BREAK_CURSE",
)

METEOR_PROJECT = "meteor-dodge-60s"
METEOR_SPEC = "v1.0.0"

METEOR_TEMPLATE = f"""schema_version: execution-template/v2
project_id: {METEOR_PROJECT}
spec_versions: [{METEOR_SPEC}]
groups:
  - group_id: TG-BOOTSTRAP-TECH
    group_kind: bootstrap
    checkpoint: TG-BOOTSTRAP-TECH-M1
    depends_on: []
    items:
      - {{task_id: TECH-001, rigidity: AUTO, write_scope: ["game/"]}}
"""


@contextmanager
def _env(overrides: dict[str, str | None]):
    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _create_meteor_handoff(base_dir: Path) -> Path:
    """Create a complete, valid non-xiyou 60s meteor survival handoff bundle."""
    hdir = base_dir / METEOR_PROJECT / METEOR_SPEC
    (hdir / "requirements").mkdir(parents=True, exist_ok=True)
    (hdir / "memory").mkdir(parents=True, exist_ok=True)

    gdd_md = "# 陨石生存 60 秒\n\n操控飞船躲避陨石并撑满 60 秒。\n"
    gdd_index = {
        "schema_version": "gdd_index/v1.0",
        "source_document": "MASTER_GDD.md",
        "modules": [
            {
                "gdd_id": "GDD-METEOR",
                "title": "陨石躲避核心",
                "pillar_origin": "gameplay",
                "priority": "P0",
                "anchor_heading": "陨石生存 60 秒",
                "summary": "60 秒生存循环与撞击扣血。",
                "core_rules": "撞击扣减船体血量，倒计时归零获胜。",
            }
        ],
    }
    sys_req = {
        "schema_version": "system_requirements/v1.0",
        "discipline": "system",
        "milestone_scope": "mvp",
        "global_constraints": {
            "non_functional_targets": {
                "target_frame_rate_hz": 60,
                "min_supported_resolution": "1280x720",
            }
        },
        "stage_deliverables": [
            {
                "req_id": "SYS-METEOR-001",
                "title": "飞船移动与陨石撞击",
                "linked_gdd_ref": "GDD-METEOR",
                "priority": "P0",
                "inputs": ["IN_MOVE_LEFT"],
                "business_rules": ["收到 IN_MOVE_LEFT 时飞船左移；陨石命中触发 EVT_METEOR_HIT 并降低 ST_HULL_HP。"],
                "edge_cases": ["ST_HULL_HP 钳位到 [0, 3]，ST_TIME_LEFT 钳位到 [0, 60]。"],
                "exposed_state_ids": [
                    {"id": "ST_HULL_HP", "value_type": "int", "meaning": "船体剩余耐久"},
                    {"id": "ST_TIME_LEFT", "value_type": "int", "meaning": "剩余生存秒数"},
                ],
                "emitted_event_ids": [
                    {"id": "EVT_METEOR_HIT", "meaning": "陨石撞击飞船"},
                ],
                "acceptance_criteria": ["[HARD] 左移响应且撞击事件与血量变化一致。"],
            }
        ],
    }
    nar_req = {
        "schema_version": "narrative_requirements/v1.0",
        "discipline": "narrative",
        "milestone_scope": "mvp",
        "global_constraints": {},
        "stage_deliverables": [],
    }
    art_req = {
        "schema_version": "art_requirements/v1.0",
        "discipline": "art",
        "milestone_scope": "mvp",
        "global_constraints": {},
        "stage_deliverables": [],
    }
    aud_req = {
        "schema_version": "audio_requirements/v1.0",
        "discipline": "audio",
        "milestone_scope": "mvp",
        "global_constraints": {},
        "stage_deliverables": [],
    }
    canon = {
        "schema_version": "canon_registry/v1.0",
        "project_id": METEOR_PROJECT,
        "entries": [],
    }

    written_entries = []
    specs = [
        ("MASTER_GDD.md", "master_gdd", gdd_md, 1),
        ("gdd_index.yaml", "gdd_index", yaml.safe_dump(gdd_index, allow_unicode=True, sort_keys=False), 1),
        ("requirements/narrative_requirements.yaml", "narrative_requirements", yaml.safe_dump(nar_req, allow_unicode=True, sort_keys=False), 0),
        ("requirements/art_requirements.yaml", "art_requirements", yaml.safe_dump(art_req, allow_unicode=True, sort_keys=False), 0),
        ("requirements/audio_requirements.yaml", "audio_requirements", yaml.safe_dump(aud_req, allow_unicode=True, sort_keys=False), 0),
        ("requirements/system_requirements.yaml", "system_requirements", yaml.safe_dump(sys_req, allow_unicode=True, sort_keys=False), 1),
        ("memory/canon_registry.yaml", "canon_registry", yaml.safe_dump(canon, allow_unicode=True, sort_keys=False), 0),
    ]
    for rel, role, content, count in specs:
        fp = hdir / rel
        fp.write_text(content, encoding="utf-8", newline="\n")
        written_entries.append({
            "path": rel,
            "role": role,
            "sha256": hashlib.sha256(canonical_content_bytes(fp, fp.read_bytes())).hexdigest(),
            "item_count": count,
        })

    manifest = {
        "contract_version": "layer1-handoff/v1.0",
        "project_id": METEOR_PROJECT,
        "project_name": "陨石生存 60 秒",
        "spec_version": METEOR_SPEC,
        "parent_version": None,
        "canonical_sha256": compute_canonical_sha256([ManifestFileEntry.model_validate(e) for e in written_entries]),
        "scope_tier": "micro_2d",
        "lead_pillars": ["gameplay"],
        "derived_pillars": [],
        "approval_signature": {
            "status": "APPROVED",
            "approved_by": "qa-test",
            "approved_at": "2026-12-28T00:00:00Z",
            "note": "test bundle",
        },
        "interceptors_passed": {
            "linked_gdd_ref_integrity": True,
            "system_no_how_blacklist_clean": True,
            "cross_table_state_event_closed": True,
            "feasibility_cold_reader_audit": True,
        },
        "files": written_entries,
        "diff_summary_ref": None,
    }
    (hdir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return hdir


def _make_live_roster(default_model: str = "spy-model") -> Roster:
    roster = Roster.defaults().model_copy(deep=True)
    roster.mode = "api"
    for agent in roster.producers:
        agent.adapter = "api"
        agent.provider = "compatible"
        agent.model = default_model
        agent.api_base = "http://127.0.0.1:1/v1"
        agent.api_key_env = "SE_EXEC_TEST_API_KEY"
    for disc, agent in roster.reviewers.items():
        agent.adapter = "api"
        agent.provider = "compatible"
        agent.model = f"rev-{disc}"
        agent.api_base = "http://127.0.0.1:1/v1"
        agent.api_key_env = "SE_EXEC_TEST_API_KEY"
    roster.dispatch.adapter = "api"
    roster.dispatch.provider = "compatible"
    roster.dispatch.model = "live-dispatch"
    roster.dispatch.api_base = "http://127.0.0.1:1/v1"
    roster.dispatch.api_key_env = "SE_EXEC_TEST_API_KEY"
    roster.merge.adapter = "api"
    roster.merge.provider = "compatible"
    roster.merge.model = "live-merge"
    roster.merge.api_base = "http://127.0.0.1:1/v1"
    roster.merge.api_key_env = "SE_EXEC_TEST_API_KEY"
    roster.total_qa.adapter = "api"
    roster.total_qa.provider = "compatible"
    roster.total_qa.model = "live-total-qa"
    roster.total_qa.api_base = "http://127.0.0.1:1/v1"
    roster.total_qa.api_key_env = "SE_EXEC_TEST_API_KEY"
    return roster


def _assert_clean_scaffold_files(testcase: unittest.TestCase, files: list[dict[str, str]]) -> None:
    paths = [f["path"] for f in files]
    testcase.assertEqual(len(paths), len({p.casefold() for p in paths}), "duplicate paths in scaffold")
    for entry in files:
        rel = entry["path"]
        content = entry["content"]
        testcase.assertFalse(rel.startswith("/"))
        testcase.assertNotIn("\\", rel)
        testcase.assertNotIn(":", rel)
        testcase.assertNotIn("..", rel.split("/"))
        testcase.assertNotIn(rel, ("game/tools/rule_runtime.mjs", "game/tools/rule_runtime.gd"))
        testcase.assertFalse(rel.startswith("game/src/platform/"))
        for bad in FORBIDDEN_LITERALS:
            testcase.assertNotIn(bad, content, f"forbidden literal {bad!r} in {rel}")
        lowered = content.lower()
        for bad in FORBIDDEN_CASE_INSENSITIVE:
            testcase.assertNotIn(bad, lowered, f"forbidden word {bad!r} in {rel}")
        for xiyou in XIYOU_MARKERS:
            testcase.assertNotIn(xiyou.lower(), lowered, f"xiyou marker {xiyou!r} leaked into {rel}")


class DeterministicTechScaffoldUnitTest(unittest.TestCase):
    def test_supports_deterministic_web_tech(self) -> None:
        self.assertTrue(supports_deterministic_web_tech("html5-web"))
        self.assertTrue(supports_deterministic_web_tech("HTML5-WEB"))
        self.assertTrue(supports_deterministic_web_tech("web-canvas-ts"))
        self.assertFalse(supports_deterministic_web_tech("godot4-2d"))
        self.assertFalse(supports_deterministic_web_tech("unity-2d"))
        self.assertFalse(supports_deterministic_web_tech(None))

    def _new_runtime(self, engine_plugin_id: str):
        tmp = tempfile.TemporaryDirectory(prefix=f"det-tech-{engine_plugin_id}-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        handoff_dir = _create_meteor_handoff(root / "handoff")
        tpl = root / "tpl.yaml"
        tpl.write_text(METEOR_TEMPLATE, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=False,
        )
        self.addCleanup(rt.close)
        sess = rt.load_handoff(handoff_dir, engine_plugin_id=engine_plugin_id, selection_source="test")
        return rt, sess, rt._bundles[sess.project_id], root

    def _verify_scaffold_for_engine(self, engine_plugin_id: str) -> None:
        rt, sess, bundle, root = self._new_runtime(engine_plugin_id)
        from se_contracts.context import pack_task_context

        task = sess.tasks["TECH-001"]
        ctx = pack_task_context(sess, bundle, task)
        scaffold = build_deterministic_web_tech_scaffold(sess, bundle, ctx)
        files = scaffold["files"]
        _assert_clean_scaffold_files(self, files)

        # Required files must all be present.
        by_path = {f["path"]: f["content"] for f in files}
        for req in ENGINE_DELIVERABLE_SPECS[engine_plugin_id].required_files:
            self.assertIn(req, by_path, f"missing required file {req}")

        # Exact non-xiyou contract IDs and title.
        self.assertIn("陨石生存 60 秒", by_path["game/index.html"])
        for contract_file in (
            "game/data/state_event_contract.yaml",
            "game/src/contracts/contract_registry.js",
        ):
            for sym in ("ST_HULL_HP", "ST_TIME_LEFT", "EVT_METEOR_HIT", "IN_MOVE_LEFT"):
                self.assertIn(sym, by_path[contract_file], f"{sym} missing in {contract_file}")
        for sym in ("ST_HULL_HP", "ST_TIME_LEFT"):
            self.assertIn(sym, by_path["game/data/save_schema.yaml"])

        sec_yaml = yaml.safe_load(by_path["game/data/state_event_contract.yaml"])
        self.assertEqual([s["id"] for s in sec_yaml["states"]], ["ST_HULL_HP", "ST_TIME_LEFT"])
        self.assertEqual([e["id"] for e in sec_yaml["events"]], ["EVT_METEOR_HIT"])
        self.assertEqual([i["id"] for i in sec_yaml["inputs"]], ["IN_MOVE_LEFT"])
        save_yaml = yaml.safe_load(by_path["game/data/save_schema.yaml"])
        self.assertIn("ST_HULL_HP", save_yaml["states"])
        self.assertIn("ST_TIME_LEFT", save_yaml["states"])

        # Materialize & run deterministic static checks.
        ws = root / "verify_ws"
        for f in files:
            fp = ws / f["path"]
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(f["content"], encoding="utf-8", newline="\n")

        entry_errs = check_html_entry_contract(ws, strict_exact_state=True, strict_anti_cheat=True)
        self.assertEqual(entry_errs, [], entry_errs)

        tech_errs, _info = validate_tech_substantive_outputs(engine_plugin_id, ws, strict_audit=True)
        self.assertEqual(tech_errs, [], tech_errs)

        if NODE:
            game_dir = ws / "game"
            if engine_plugin_id == "web-canvas-ts":
                before_main_js = (game_dir / "src" / "main.js").read_bytes()
                build_proc = subprocess.run(
                    [NODE, "tools/build.mjs"],
                    cwd=game_dir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    check=False,
                )
                self.assertEqual(build_proc.returncode, 0, build_proc.stdout + build_proc.stderr)
                self.assertNotIn("ExperimentalWarning", build_proc.stderr)
                after_main_js = (game_dir / "src" / "main.js").read_bytes()
                self.assertEqual(before_main_js, after_main_js, "build.mjs must produce byte-for-byte identical src/main.js")
            else:
                build_proc = subprocess.run(
                    [NODE, "tools/build_check.mjs"],
                    cwd=game_dir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    check=False,
                )
                self.assertEqual(build_proc.returncode, 0, build_proc.stdout + build_proc.stderr)

            verify_proc = subprocess.run(
                [NODE, "tools/verify.mjs"],
                cwd=game_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
            self.assertEqual(verify_proc.returncode, 0, verify_proc.stdout + verify_proc.stderr)

            test_proc = subprocess.run(
                [NODE, "--test", "tests/replay.test.mjs"],
                cwd=game_dir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
            )
            self.assertEqual(test_proc.returncode, 0, test_proc.stdout + test_proc.stderr)

    def test_html5_web_scaffold_standalone(self) -> None:
        self._verify_scaffold_for_engine("html5-web")

    def test_web_canvas_ts_scaffold_standalone(self) -> None:
        self._verify_scaffold_for_engine("web-canvas-ts")


@unittest.skipUnless(NODE and NPM, "需要 Node.js 与 npm 执行真实总合流 build+test")
class DeterministicTechEndToEndMergeTest(unittest.TestCase):
    def _run_bootstrap_e2e(self, engine_plugin_id: str) -> None:
        tmp = tempfile.TemporaryDirectory(prefix=f"det-e2e-{engine_plugin_id}-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        handoff_dir = _create_meteor_handoff(root / "handoff")
        tpl = root / "tpl.yaml"
        tpl.write_text(METEOR_TEMPLATE, encoding="utf-8")

        roster = _make_live_roster()
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=False,
        )
        self.addCleanup(rt.close)
        sess = rt.load_handoff(handoff_dir, engine_plugin_id=engine_plugin_id, selection_source="test")
        bundle = rt._bundles[sess.project_id]

        # Ensure live roster is active and fail immediately if ANY LLM call is attempted.
        llm_attempts: list[str] = []

        def _forbid_llm(*args, **kwargs):
            llm_attempts.append(repr(args[:2]))
            raise AssertionError(f"Expected 0 LLM calls for deterministic {engine_plugin_id} TECH-001, got: {args[:2]}")

        with (
            _env({
                "SE_EXEC_LEAN_VERIFY": "1",
                "SE_TECH_FORCE_LLM": None,
                "SE_EXEC_REQUIRE_MERGE_AI": None,
                "SE_EXEC_TEST_API_KEY": "sk-test-never-used",
            }),
            patch("execution_plane.ai.Calls.call", side_effect=_forbid_llm),
            patch("execution_plane.total_verify.is_mock_qa_config", return_value=False),
            patch("execution_plane.total_merger.TotalMerger._frozen_scenarios", return_value={}),
        ):
            self.assertTrue(_lean_verify_enabled())
            rt.set_default_roster(roster.model_dump(mode="json"))
            rt.apply_command(
                METEOR_PROJECT,
                "dispatch",
                {"group_id": "TG-BOOTSTRAP-TECH", "spec_version": METEOR_SPEC, "command_id": "cmd-disp-1"},
            )
            res = rt.autorun_group(
                METEOR_PROJECT,
                group_id="TG-BOOTSTRAP-TECH",
                approve_pending=True,
                allow_live=True,
            )

        self.assertEqual(llm_attempts, [], f"LLM was called unexpectedly: {llm_attempts}")
        grp = res["snapshot"]["groups"]["TG-BOOTSTRAP-TECH"]
        delivery_status = (grp.get("delivery") or {}).get("status")
        self.assertEqual(delivery_status, "MILESTONE_ACTIVE", res)
        self.assertIsNone(grp.get("pending_review"), res)
        # Verify total merger row status is MERGED.
        with closing(rt.service._connect()) as db:
            row = db.execute(
                "SELECT status FROM total_packages WHERE project_id=? AND spec_version=? AND group_id=?",
                (METEOR_PROJECT, METEOR_SPEC, "TG-BOOTSTRAP-TECH"),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "MERGED")

        with closing(rt.service._connect()) as db:
            plan_row = db.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                (METEOR_PROJECT, METEOR_SPEC),
            ).fetchone()
        plan_state = json.loads(plan_row[0])
        tech_item = plan_state["dispatched"]["TG-BOOTSTRAP-TECH"]["items"]["TECH-001"]
        latest = tech_item["versions"][-1]
        self.assertEqual(latest["worker_model"], "deterministic-web-scaffold")
        checks = {c["check_id"]: c for c in latest["checks"]}
        self.assertEqual(checks["TECH.L1.v1"]["result"], "PASS", checks["TECH.L1.v1"])
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "PASS", checks["AI.REVIEW.v1"])
        self.assertEqual(checks["AI.REVIEW.v1"]["evidence"]["run_mode"], "LEAN_DETERMINISTIC_SCAFFOLD")

        # Verify authoritative harness + release evidence receipt landed cleanly on total repo.
        merger = rt.service._get_total_merger()
        repo = merger.repo_path(METEOR_PROJECT, METEOR_SPEC)
        self.assertTrue((repo / "game" / "tools" / "scenario_replay.mjs").is_file())
        self.assertTrue((repo / "game" / "data" / "state_event_contract.yaml").is_file())
        for rel in ("game/index.html", "game/src/main.js", "game/src/contracts/contract_registry.js"):
            txt = (repo / rel).read_text(encoding="utf-8")
            for xiyou in XIYOU_MARKERS:
                self.assertNotIn(xiyou.lower(), txt.lower(), f"{xiyou} leaked into {rel}")
        # Re-run real npm test directly on the merged repo (with authoritative scenario_replay.mjs + rule_runtime.mjs).
        merged_test = subprocess.run(
            [NPM, "test"],
            cwd=repo / "game",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        self.assertEqual(merged_test.returncode, 0, merged_test.stdout + merged_test.stderr)

    def test_e2e_html5_web_bootstrap_merges_with_zero_llm_calls(self) -> None:
        self._run_bootstrap_e2e("html5-web")

    def test_e2e_web_canvas_ts_bootstrap_merges_with_zero_llm_calls(self) -> None:
        self._run_bootstrap_e2e("web-canvas-ts")


class TechScaffoldFallbackControlsTest(unittest.TestCase):
    def _produce_with_spy(self, engine_plugin_id: str, env_overrides: dict[str, str | None]):
        tmp = tempfile.TemporaryDirectory(prefix="det-tech-fb-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        handoff_dir = _create_meteor_handoff(root / "handoff")
        rt = StandaloneExecutionRuntime(
            {"state_root": str(root / "state"), "execution_reconcile_interval_seconds": 0},
            base_dir=ROOT,
            force_mock=False,
        )
        self.addCleanup(rt.close)
        sess = rt.load_handoff(handoff_dir, engine_plugin_id=engine_plugin_id, selection_source="test")
        bundle = rt._bundles[sess.project_id]

        called: list[str] = []

        class _Spy:
            last_model_used = "spy-producer"
            last_served_model = "spy-producer"
            last_used_fallback = False

            def call(self, spec, instructions, ctx):
                called.append(spec.model)
                if "独立核对" in instructions:
                    return {"passed": True, "reason": "ok"}
                return {
                    "files": [
                        {"path": "game/project.godot", "content": "config_version=5\n"},
                        {"path": "game/package.json", "content": '{"name":"x","scripts":{"build":"node b.mjs","test":"node t.mjs"}}\n'},
                    ]
                }

            @staticmethod
            def note(text):
                return str(text)

        agent = Producer(
            id="tech-p", discipline="tech", adapter="api", provider="compatible",
            model="llm-tech", api_base="http://127.0.0.1:1/v1",
        )
        reviewer = Model(
            adapter="api", provider="compatible", model="llm-rev", api_base="http://127.0.0.1:1/v1",
        )
        item = {
            "task_id": "TECH-001",
            "source_task_id": "TECH-001",
            "req_id": None,
            "title": sess.tasks["TECH-001"].title,
            "discipline": "tech",
            "rigidity": "AUTO",
            "versions": [],
            "feedback": "",
            "write_scope": ["game/"],
            "depends_on": [],
            "acceptance_criteria": [{"ac_id": "TECH-001-AC1", "text": "骨架"}],
            "god_reject_count": 0,
            "machine_gap_count": 0,
            "autorun_retry_count": 0,
        }
        with _env(env_overrides):
            rt.service._produce(
                sess, bundle, {"items": {}}, item, {"per_attempt_call_cap": 10},
                agent=agent, reviewer=reviewer, calls=_Spy(), review_lock=threading.Lock(),
            )
        return called

    def test_force_llm_env_falls_back_to_llm(self) -> None:
        called = self._produce_with_spy(
            "html5-web", {"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": "1"}
        )
        self.assertIn("llm-tech", called)

    def test_lean_off_falls_back_to_llm(self) -> None:
        called = self._produce_with_spy(
            "html5-web", {"SE_EXEC_LEAN_VERIFY": None, "SE_TECH_FORCE_LLM": None}
        )
        self.assertIn("llm-tech", called)

    def test_godot_does_not_use_deterministic_web_scaffold(self) -> None:
        called = self._produce_with_spy(
            "godot4-2d", {"SE_EXEC_LEAN_VERIFY": "1", "SE_TECH_FORCE_LLM": None}
        )
        self.assertIn("llm-tech", called)


class PromptAndIntegRuntimeCleanlinessTest(unittest.TestCase):
    def test_p1_5_html5_managed_file_and_replay_interface_documented(self) -> None:
        notes = ENGINE_DELIVERABLE_SPECS["html5-web"].contract_notes
        for text in (notes, BOOTSTRAP_TECH_PRODUCE_RULES):
            self.assertIn("scenario_replay.mjs", text)
            self.assertIn("rule_runtime", text)
            self.assertIn("game/src/platform/", text)
            self.assertIn("evaluateScenario", text)
            self.assertIn("runScenario", text)
            self.assertIn("replayScenario", text)
            self.assertIn("scenario_result/v1", text)
            self.assertIn("final_state", text)
            self.assertIn("emitted_events", text)

    def test_p1_4_integ_runtime_no_xiyou_leak_for_custom_project(self) -> None:
        with tempfile.TemporaryDirectory(prefix="p14-meteor-") as tmp:
            handoff_dir = _create_meteor_handoff(Path(tmp) / "handoff")
            rt = StandaloneExecutionRuntime(
                {"state_root": str(Path(tmp) / "state"), "execution_reconcile_interval_seconds": 0},
                base_dir=ROOT,
                force_mock=True,
            )
            self.addCleanup(rt.close)
            sess = rt.load_handoff(handoff_dir, engine_plugin_id="html5-web", selection_source="test")
            bundle = rt._bundles[sess.project_id]

            scope = runtime_write_scope("html5-web", bundle=bundle, session=sess)
            self.assertIn("game/src/modules/gdd-meteor/", scope)
            self.assertNotIn("game/src/modules/gdd-m01/", scope)

            decls = system_declarations_for(sess, bundle)
            self.assertEqual(decls, ["game/src/systems/sys-meteor-001/sys-meteor-001_system.json"])

            params = integ_params(sess, bundle)
            ac_text = json.dumps(acceptance_criteria_for(params), ensure_ascii=False)
            prod_text = produce_rules_for(params)
            rev_text = review_note_for(params)
            ctx = enrich_context({"output_contract": {}, "guidance_notes": []}, sess, bundle)
            ctx_text = json.dumps(ctx, ensure_ascii=False)

            for blob in (ac_text, prod_text, rev_text, ctx_text):
                for marker in (*XIYOU_MARKERS, "SYS-001", "SYS-002", "sys-001", "sys-002"):
                    self.assertNotIn(marker, blob, f"{marker!r} leaked into integ_runtime output")

            # static_violations with session/bundle derives custom declaration (no sys-001/002 leak).
            viols = static_violations(
                [
                    {"path": "game/src/main.js", "text": "export const ok = 1;\n"},
                    {"path": "game/index.html", "text": '<script type="module" src="./src/main.js"></script>'},
                    {"path": "game/tests/integration/runtime_integration.test.mjs", "text": "export {};\n"},
                    {"path": "game/tests/integration/main_dom_smoke.test.mjs", "text": "export {};\n"},
                ],
                engine="html5-web",
                session=sess,
                bundle=bundle,
            )
            joined = "\n".join(viols)
            self.assertIn("sys-meteor-001_system.json", joined)
            self.assertNotIn("sys-001_system.json", joined)
            self.assertNotIn("sys-002_system.json", joined)


if __name__ == "__main__":
    unittest.main()

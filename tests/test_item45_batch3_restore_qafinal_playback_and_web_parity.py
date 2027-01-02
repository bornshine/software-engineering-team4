"""Item 45 Batch 3 regressions and contract tests.

Covers:
1. E-01: backend ``restore_version`` allows ``WAITING_DISPOSITION`` (unclaimed),
   resolves blocking with ``disposition=RESTORE_VERSION``, emits audit events,
   clears ``group["blockers"]``, and exposes lightweight ``version_history``.
   Active claims are still rejected with ``restore_item_not_queued``.
2. 2f-1: QA-FINAL excerpt refactor:
   - Unmodified platform-managed files summarize to ``managed_platform_file``
     (0 text budget); modified files hash-mismatch and fall back to full text.
   - SVG art assets summarize to ``svg_summary`` with attrs, element counts,
     and text labels (0 core text budget).
   - Tier 1 reserve pool protects narrative/generated indices from Tier 0 starvation.
   - Oversized key code files (>64K) still trigger ``truncated_key_files`` gate.
3. 2f-2: ``entry_playback`` closed loop:
   - ``EntryPlaybackSpec`` validates bounds/aliases and rejects invalid/unknown fields.
   - ``_author_scenarios_via_llm`` prompt/parser -> ``generate_scenarios_for_system``
     -> ``index.yaml`` -> ``total_merger._scenario_entry_playbacks`` ->
     ``entry_contract.derive_entry_playback``.
   - Invalid LLM ``entry_playback`` fails closed (never silently dropped).
4. D-02: Dual Web smoke runner parity + managed legacy template refresh:
   - ``web-canvas-ts`` ``run_tests.mjs`` executes ``tools/verify.mjs`` and
     ``tests/scenarios/**/index.yaml`` respecting ``SE_SMOKE_REQ_IDS``.
   - ``html5-web`` ``run_smoke_tests.mjs`` executes ``tests/replay.test.mjs``.
   - ``refresh_managed_scaffold_files`` refreshes pre-Batch-3 legacy templates
     while preserving AI/user-modified files.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from se_contracts import entry_contract, level2_qa, scenario_runner, tech_scaffold
from se_contracts.schemas import (
    EntryPlaybackSpec,
    OrchestratorError,
    StateContractItem,
    StateEventsContract,
    SystemDeliverable,
    TaskKind,
    TaskRecord,
    EventContractItem,
    InputActionDef,
)
from tests.test_restore_version import BOOT, RestoreFixture, TID

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node.exe") or shutil.which("node") or ""


class RestoreWaitingDispositionTests(RestoreFixture):
    """E-01: WAITING_DISPOSITION restore_version unblocks cleanly; claimed still fails."""

    def test_restore_from_waiting_disposition_resolves_block_and_exposes_version_history(self):
        plan = self.load_plan()
        group = plan["dispatched"][BOOT]
        item = self.plan_item(plan)
        block = {
            "block_id": "blk-wait-1",
            "kind": "total_rework_exhausted",
            "reason": "总合流多次打回，挂起待人工裁决。",
            "round": 7,
            "blocked_since": "2027-01-02T00:00:00Z",
        }
        item.update(
            state="WAITING_DISPOSITION",
            claim=None,
            blocking=block,
            autorun_retry_count=3,
            machine_failure_streak=2,
            failure_fingerprints=["fp-a", "fp-a"],
        )
        group["blockers"] = [TID]
        self.save_plan(plan)

        # Snapshot must expose lightweight version_history without leaking full file text.
        pre_snap_item = self.item()
        vh = pre_snap_item.get("version_history")
        self.assertIsInstance(vh, list)
        self.assertEqual(len(vh), 2)
        self.assertTrue(vh[0]["restorable"])
        self.assertEqual(vh[0]["version"], 1)
        self.assertEqual(vh[0]["verification_mode"], "real")
        self.assertEqual(vh[0]["ai_review_result"], "PASS")
        self.assertGreater(vh[0]["file_count"], 0)
        self.assertNotIn("text", vh[0])

        rev_before = self.group()["state_revision"]
        out = self.restore(source_version=1, reason="从 WAITING_DISPOSITION 直接回退 v1 真过版")
        self.assertFalse(out["replayed"])

        post_group = self.group()
        post_item = self.item()
        self.assertEqual(post_group["state_revision"], rev_before + 1)
        self.assertEqual(post_item["state"], "APPROVED")
        self.assertEqual(post_item["artifact"]["version"], 3)
        self.assertEqual(post_item["artifact"]["sha256"], self.good_sha)
        self.assertEqual(post_item["autorun_retry_count"], 0)
        self.assertEqual(post_item["machine_failure_streak"], 0)
        self.assertNotIn(TID, post_group.get("blockers") or [])

        persisted = self.plan_item()
        resolved_blk = persisted.get("blocking") or {}
        self.assertEqual(resolved_blk.get("disposition"), "RESTORE_VERSION")
        self.assertTrue(resolved_blk.get("resolved_at"))
        self.assertEqual(resolved_blk.get("restored_from_version"), 1)
        self.assertEqual(resolved_blk.get("restored_to_version"), 3)
        self.assertTrue(any(
            h.get("disposition") == "RESTORE_VERSION"
            for h in (persisted.get("blocking_history") or [])
        ))

        timeline = post_group["timeline"]
        disp_events = [e for e in timeline if e["event_type"] == "god_disposition"]
        restored_events = [e for e in timeline if e["event_type"] == "artifact_restored"]
        self.assertEqual(len(disp_events), 1)
        self.assertEqual(disp_events[0]["payload"]["disposition"], "RESTORE_VERSION")
        self.assertEqual(len(restored_events), 1)
        self.assertTrue(restored_events[0]["payload"].get("resolved_waiting_disposition"))

        # Candidate can immediately proceed through standard pipeline.
        self.cmd("candidate", BOOT)
        self.assertIsNotNone(self.group()["candidate"])

    def test_restore_from_waiting_disposition_with_active_claim_still_rejected(self):
        plan = self.load_plan()
        item = self.plan_item(plan)
        item.update(
            state="WAITING_DISPOSITION",
            claim={"generation": 42, "token": "held-token", "expires_at": 9999999999},
            blocking={"block_id": "blk-wait-2", "kind": "convergence_gate", "reason": "卡死"},
        )
        self.save_plan(plan)

        with self.assertRaises(OrchestratorError) as ctx:
            self.restore(source_version=1)
        self.assertEqual(ctx.exception.details["reason"], "restore_item_not_queued")
        self.assertEqual(ctx.exception.details["item_state"], "WAITING_DISPOSITION")
        self.assertTrue(ctx.exception.details["has_claim"])


class QaFinalExcerptRefactorTests(unittest.TestCase):
    """2f-1: QA-FINAL managed-file summary, SVG summary, Tier 1 reserve & strict key gate."""

    def test_managed_unmodified_vs_modified_and_svg_and_tier1_reserve(self):
        tpl_dir = ROOT / "se_contracts" / "templates"
        rule_rt_text = (tpl_dir / "rule_runtime.mjs").read_text(encoding="utf-8")
        replay_text = (tpl_dir / "scenario_replay.mjs").read_text(encoding="utf-8")
        media_text = (tpl_dir / "html5_media_runtime.mjs").read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory(prefix="se-qafinal-ex-") as tmp:
            root = Path(tmp)
            files_map = {
                "game/index.html": '<!doctype html><script type="module" src="./src/main.js"></script>',
                "game/src/main.js": "export function startGame() { return 'ready'; }\n",
                "game/tools/rule_runtime.mjs": rule_rt_text,
                "game/tools/scenario_replay.mjs": replay_text,
                # Modified managed file (tampered) MUST fall back to normal text!
                "game/src/platform/html5_media_runtime.mjs": media_text + "\n// CUSTOM_TAMPER_MARKER\n",
                "game/assets/art/hero.svg": (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128">'
                    '<g><rect x="0" y="0" width="128" height="128"/><path d="'
                    + ("M0 0 L10 10 " * 2500)
                    + '"/><text x="10" y="20">Hero Badge</text></g></svg>'
                ),
                # Oversized Tier 0 modules exceeding total QA-FINAL budget to test Tier 1 reserve.
                "game/src/modules/mod_a.js": "// mod_a\n" + ("const a = 1;\n" * 6000),
                "game/src/modules/mod_b.js": "// mod_b\n" + ("const b = 2;\n" * 6000),
                "game/src/modules/mod_c.js": "// mod_c\n" + ("const c = 3;\n" * 6000),
                "game/src/modules/mod_d.js": "// mod_d\n" + ("const d = 4;\n" * 6000),
                # Tier 1 files that MUST NOT starve to 0 chars.
                "game/data/narrative/chapter1.json": json.dumps({"lines": [{"id": "L1", "text": "开局提示"}]}, ensure_ascii=False),
                "game/src/generated/narrative_index.json": json.dumps({"items": [{"id": "L1", "binds": {}}]}, ensure_ascii=False),
                "game/package.json": json.dumps({"name": "demo", "scripts": {"test": "node tools/run_tests.mjs"}}),
            }
            for rel, content in files_map.items():
                fp = root / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(content, encoding="utf-8", newline="\n")

            ctx = {
                "task_id": "QA-FINAL",
                "kind": "QA_FINAL",
                "output_contract": {"required_files": [], "notes": "full review"},
            }
            changed = sorted(files_map.keys())
            budget = level2_qa._l2_excerpt_budget(ctx, root, changed)
            self.assertTrue(budget.get("qa_final_mode"))
            self.assertGreater(budget.get("tier1_reserve_chars", 0), 0)

            excerpts, _ = level2_qa.collect_artifact_excerpts(root, changed, **budget)
            by_path = {e["path"]: e for e in excerpts}

            # 1) Unmodified managed files -> managed_platform_file summary (0 text budget, not truncated)
            rr = by_path["game/tools/rule_runtime.mjs"]
            self.assertEqual(rr["kind"], "managed_platform_file")
            self.assertTrue(rr["managed_platform_file"])
            self.assertFalse(rr["truncated"])
            self.assertEqual(len(rr["verified_sha256"]), 64)

            sr = by_path["game/tools/scenario_replay.mjs"]
            self.assertEqual(sr["kind"], "managed_platform_file")

            # 2) Tampered managed file -> falls back to normal text with marker visible
            mr = by_path["game/src/platform/html5_media_runtime.mjs"]
            self.assertEqual(mr["kind"], "text")
            self.assertIn("CUSTOM_TAMPER_MARKER", mr["content"])

            # 3) SVG asset -> structured svg_summary
            svg = by_path["game/assets/art/hero.svg"]
            self.assertEqual(svg["kind"], "svg_summary")
            self.assertTrue(svg["svg_summary"])
            self.assertFalse(svg["truncated"])
            self.assertEqual(svg["viewBox"], "0 0 128 128")
            self.assertEqual(svg["element_counts"]["path"], 1)
            self.assertEqual(svg["element_counts"]["shape"], 1)
            self.assertEqual(svg["element_counts"]["text"], 1)
            self.assertIn("Hero Badge", svg["text_labels"])

            # 4) Tier 1 narrative & generated index are NOT starved to 0 chars!
            nar = by_path["game/data/narrative/chapter1.json"]
            gen = by_path["game/src/generated/narrative_index.json"]
            pkg = by_path["game/package.json"]
            self.assertEqual(nar["kind"], "text")
            self.assertFalse(nar["truncated"])
            self.assertGreater(nar["excerpt_chars"], 0)
            self.assertIn("开局提示", nar["content"])
            self.assertFalse(gen["truncated"])
            self.assertGreater(gen["excerpt_chars"], 0)
            self.assertFalse(pkg["truncated"])

    def test_oversized_key_code_file_still_triggers_truncated_key_files_gate(self):
        with tempfile.TemporaryDirectory(prefix="se-qafinal-key-") as tmp:
            root = Path(tmp)
            huge_main = "// huge main\n" + ("export const x = 1;\n" * 4000)  # > 64K chars
            (root / "game" / "index.html").parent.mkdir(parents=True, exist_ok=True)
            (root / "game" / "index.html").write_text(
                '<!doctype html><script type="module" src="./src/main.js"></script>', encoding="utf-8"
            )
            (root / "game" / "src").mkdir(parents=True, exist_ok=True)
            (root / "game" / "src" / "main.js").write_text(huge_main, encoding="utf-8")

            task = TaskRecord(
                task_id="QA-FINAL",
                title="Final QA",
                kind=TaskKind.QA_FINAL,
                dev_stage="INTEGRATION",
                role="ROLE_QA_INTEG",
                writable_paths=["game/"],
            )
            ctx = {
                "task_id": "QA-FINAL",
                "kind": "QA_FINAL",
                "output_contract": {"required_files": ["game/index.html", "game/src/main.js"]},
            }
            paths = ["game/index.html", "game/src/main.js"]
            gate = level2_qa.evaluate_l2_contract_grounding(task, ctx, root, paths)
            truncated_keys = gate["precheck"].get("truncated_key_files") or []
            self.assertIn("game/src/main.js", truncated_keys)


class EntryPlaybackClosedLoopTests(unittest.TestCase):
    """2f-2: EntryPlaybackSpec + L2 scenario author -> index.yaml -> total_merger -> entry_contract."""

    def _fixture_objects(self):
        contract = StateEventsContract(
            source_sha256="a" * 64,
            states=[
                StateContractItem(id="ST_CHARGE", value_type="int(0..3)", owner_req="SYS-001", meaning="蓄力层数"),
            ],
            events=[
                EventContractItem(id="EVT_RELEASED", owner_req="SYS-001", meaning="满充释放事件"),
            ],
            inputs=[
                InputActionDef(id="IN_HOLD", req_id="SYS-001", source_text="蓄力输入"),
            ],
        )
        sys_item = SystemDeliverable(
            req_id="SYS-001",
            title="蓄力充能机制",
            business_rules=["每次点击需等待 350ms 冷却后才生效，连续 3 次满充触发释放。"],
            acceptance_criteria=[
                "[SYS-001-AC1][HARD] 连续充能至 3 层时触发 EVT_RELEASED。",
            ],
            linked_gdd_ref="GDD-M01",
            exposed_state_ids=[{"id": "ST_CHARGE", "value_type": "int(0..3)", "meaning": "蓄力层数"}],
            emitted_event_ids=[{"id": "EVT_RELEASED", "meaning": "满充释放事件"}],
            inputs=["IN_HOLD"],
        )
        bundle = SimpleNamespace(
            adr_records=[],
            canon_registry=SimpleNamespace(entries=[]),
            system_requirements=SimpleNamespace(global_constraints={}),
        )
        return bundle, sys_item, contract

    def test_entry_playback_spec_validation_and_fail_closed(self):
        spec = EntryPlaybackSpec.model_validate({
            "initial_wait_before_ms": 150,
            "wait_before_ms": 100,
            "wait_ms": 350,
            "max_repeat": 12,
        })
        self.assertEqual(
            spec.to_compact_dict(),
            {"initial_wait_before_ms": 150, "wait_before_ms": 100, "wait_ms": 350, "max_repeat": 12},
        )
        for bad in (
            {"wait_ms": -10},
            {"wait_ms": 999999},
            {"wait_ms": True},
            {"max_repeat": 0},
            {"unknown_timing_field": 100},
        ):
            with self.assertRaises(Exception):
                EntryPlaybackSpec.model_validate(bad)

    def test_author_to_index_yaml_to_total_merger_and_entry_contract(self):
        from execution_plane.total_merger import _scenario_entry_playbacks

        bundle, sys_item, contract = self._fixture_objects()
        authored_json = {
            "entry_playback": {
                "initial_wait_before_ms": 100,
                "wait_before_ms": 50,
                "wait_ms": 350,
                "max_repeat": 10,
            },
            "scenarios": [
                {
                    "schema_version": "scenario/v1",
                    "scenario_id": "SYS-001-S01",
                    "req_id": "SYS-001",
                    "covers": ["SYS-001-AC1"],
                    "initial_state": {"ST_CHARGE": 0},
                    "steps": [
                        {"frame": 1, "actions": [{"input": "IN_HOLD"}]},
                        {"frame": 2, "actions": [{"input": "IN_HOLD"}]},
                        {"frame": 3, "actions": [{"input": "IN_HOLD"}]},
                    ],
                    "expect": {
                        "final_state": {"ST_CHARGE": 3},
                        "events_include": ["EVT_RELEASED"],
                        "events_exclude": [],
                    },
                },
                {
                    "schema_version": "scenario/v1",
                    "scenario_id": "SYS-001-S02",
                    "req_id": "SYS-001",
                    "covers": ["SYS-001-AC1"],
                    "initial_state": {"ST_CHARGE": 0},
                    "steps": [{"frame": 1, "actions": [{"input": "IN_HOLD"}]}],
                    "expect": {
                        "final_state": {"ST_CHARGE": 0},
                        "events_include": [],
                        "events_exclude": ["EVT_RELEASED"],
                    },
                },
            ],
        }
        captured_prompts = []

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_open_http(req, timeout=None):
            body = json.loads((req.data or b"{}").decode("utf-8"))
            msgs = body.get("messages") or []
            if msgs:
                captured_prompts.append(str(msgs[0].get("content") or ""))
            return _FakeResp()

        fake_raw = {
            "choices": [
                {"message": {"content": json.dumps(authored_json, ensure_ascii=False)}, "finish_reason": "stop"}
            ]
        }
        qa_cfg = {
            "provider": "openai",
            "api_base": "http://127.0.0.1:9999/v1",
            "model": "mock-author",
            "api_key": "test-key",
            "max_attempts": 1,
            "semantic_audit": False,
        }
        with tempfile.TemporaryDirectory(prefix="se-playback-") as tmp:
            root = Path(tmp)
            with patch.object(scenario_runner, "open_http_request", side_effect=_fake_open_http), \
                 patch.object(scenario_runner, "_read_sse_or_json_dict", return_value=fake_raw):
                scenarios, rels = scenario_runner.author_scenarios_for_sys(
                    bundle,
                    sys_item,
                    contract,
                    root,
                    spec_version="v1.0.0",
                    is_mock_mode=False,
                    qa_config=qa_cfg,
                )
            self.assertEqual(len(scenarios), 2)
            self.assertTrue(captured_prompts and "entry_playback" in captured_prompts[0])
            idx_path = root / rels[0]
            doc = yaml.safe_load(idx_path.read_text(encoding="utf-8"))
            self.assertEqual(doc.get("entry_playback"), authored_json["entry_playback"])

            # End-to-end into total_merger._scenario_entry_playbacks -> entry_contract.derive_entry_playback
            frozen_files = {rels[0]: {"content": idx_path.read_text(encoding="utf-8")}}
            extracted = _scenario_entry_playbacks(frozen_files)
            self.assertEqual(len(extracted), 1)
            derived = entry_contract.derive_entry_playback(scenario_playbacks=extracted)
            self.assertEqual(derived, authored_json["entry_playback"])

    def test_invalid_entry_playback_in_llm_output_fails_closed(self):
        bundle, sys_item, contract = self._fixture_objects()
        bad_json = {
            "entry_playback": {"wait_ms": 999999, "bogus": 1},
            "scenarios": [
                {
                    "schema_version": "scenario/v1",
                    "scenario_id": "SYS-001-S01",
                    "req_id": "SYS-001",
                    "covers": ["SYS-001-AC1"],
                    "initial_state": {"ST_CHARGE": 0},
                    "steps": [{"frame": 1, "actions": [{"input": "IN_HOLD"}]}],
                    "expect": {"final_state": {"ST_CHARGE": 1}, "events_include": [], "events_exclude": []},
                }
            ],
        }

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        fake_raw = {
            "choices": [
                {"message": {"content": json.dumps(bad_json, ensure_ascii=False)}, "finish_reason": "stop"}
            ]
        }
        qa_cfg = {
            "provider": "openai",
            "api_base": "http://127.0.0.1:9999/v1",
            "model": "mock-author",
            "api_key": "test-key",
            "max_attempts": 1,
        }
        with patch.object(scenario_runner, "open_http_request", return_value=_FakeResp()), \
             patch.object(scenario_runner, "_read_sse_or_json_dict", return_value=fake_raw):
            with self.assertRaises(OrchestratorError) as ctx:
                scenario_runner._author_scenarios_via_llm(
                    bundle, sys_item, contract, qa_cfg, meta_out={}
                )
        self.assertIn("entry_playback", str(ctx.exception.details.get("last_error") or ctx.exception))


class DualWebSmokeRunnersParityTests(unittest.TestCase):
    """D-02: web-canvas-ts scenarios+verify parity, html5-web replay.test parity & legacy refresh."""

    def _scaffold_workspace(self, root: Path, engine_id: str) -> None:
        session = SimpleNamespace(
            project_id="parity-dual",
            spec_version="v1.0.0",
            state_events=None,
            project_name="Dual Parity Game",
        )
        bundle = SimpleNamespace(
            manifest=SimpleNamespace(project_name="Dual Parity Game"),
            master_gdd_markdown="# Dual Parity Game\n",
        )
        ctx = {
            "writable_paths": ["game/"],
            "output_contract": {"engine_plugin_id": engine_id, "required_files": []},
            "state_event_contract": {
                "states": [{"id": "ST_SCORE", "value_type": "int(0..10)", "default": 0}],
                "events": [{"id": "EVT_SCORE"}],
                "inputs": [{"id": "IN_ACT", "req_id": "SYS-001"}],
            },
            "spec_version": "v1.0.0",
        }
        out = tech_scaffold.build_deterministic_web_tech_scaffold(session, bundle, ctx)
        for entry in out["files"]:
            fp = root / entry["path"]
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(entry["content"], encoding="utf-8", newline="\n")
        # Inject authoritative rule_runtime.mjs needed by scenario_replay.mjs
        rr_src = ROOT / "se_contracts" / "templates" / "rule_runtime.mjs"
        for rel in ("game/tools/rule_runtime.mjs", "game/src/platform/rule_runtime.mjs"):
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(rr_src.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")

    def test_web_canvas_ts_runs_verify_and_yaml_scenarios_with_smoke_scope(self):
        self.assertTrue(NODE, "node is required")
        with tempfile.TemporaryDirectory(prefix="se-wcts-parity-") as tmp:
            root = Path(tmp)
            self._scaffold_workspace(root, "web-canvas-ts")
            # Add SYS-001 system + passing YAML scenario, and SYS-002 failing YAML scenario.
            sys1_dir = root / "game" / "src" / "systems" / "sys-001"
            sys1_dir.mkdir(parents=True, exist_ok=True)
            (sys1_dir / "sys-001_system.json").write_text(
                json.dumps({
                    "req_id": "SYS-001",
                    "states": ["ST_SCORE"],
                    "inputs": ["IN_ACT"],
                    "initial_state": {"ST_SCORE": 0},
                    "transitions": [
                        {"on_input": "IN_ACT", "set_state": {"ST_SCORE": "+1"}, "emit_events": ["EVT_SCORE"]}
                    ],
                }),
                encoding="utf-8",
            )
            sc1_dir = root / "game" / "tests" / "scenarios" / "sys-001"
            sc1_dir.mkdir(parents=True, exist_ok=True)
            (sc1_dir / "index.yaml").write_text(
                yaml.safe_dump({
                    "schema_version": "scenario-bundle/v1",
                    "req_id": "SYS-001",
                    "scenarios": [{
                        "schema_version": "scenario/v1",
                        "scenario_id": "SYS-001-S01",
                        "req_id": "SYS-001",
                        "covers": ["SYS-001-AC1"],
                        "initial_state": {"ST_SCORE": 0},
                        "steps": [{"frame": 1, "actions": [{"input": "IN_ACT"}]}],
                        "expect": {"final_state": {"ST_SCORE": 1}, "events_include": ["EVT_SCORE"], "events_exclude": []},
                    }],
                }, sort_keys=False),
                encoding="utf-8",
            )
            sc2_dir = root / "game" / "tests" / "scenarios" / "sys-002"
            sc2_dir.mkdir(parents=True, exist_ok=True)
            (sc2_dir / "index.yaml").write_text(
                yaml.safe_dump({
                    "schema_version": "scenario-bundle/v1",
                    "req_id": "SYS-002",
                    "scenarios": [{
                        "schema_version": "scenario/v1",
                        "scenario_id": "SYS-002-S01",
                        "req_id": "SYS-002",
                        "covers": ["SYS-002-AC1"],
                        "initial_state": {"ST_SCORE": 0},
                        "steps": [{"frame": 1, "actions": [{"input": "IN_ACT"}]}],
                        "expect": {"final_state": {"ST_SCORE": 99}, "events_include": [], "events_exclude": []},
                    }],
                }, sort_keys=False),
                encoding="utf-8",
            )

            # Scoped to SYS-001: runs verify.mjs + SYS-001 scenario + replay.test.mjs, skips SYS-002!
            env = {**os.environ, "SE_SMOKE_REQ_IDS": "SYS-001"}
            proc = subprocess.run(
                [NODE, "tools/run_tests.mjs"],
                cwd=str(root / "game"),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(payload["passed"])
            self.assertTrue(payload["verify_ran"])
            self.assertTrue(payload["verify_passed"])
            self.assertEqual(payload["scenarios_found"], 2)
            self.assertEqual(payload["scenarios_run"], 1)
            self.assertEqual(payload["skipped_out_of_scope"], 1)

            # Unscoped: runs SYS-002 too and fails!
            env_full = {k: v for k, v in os.environ.items() if k != "SE_SMOKE_REQ_IDS"}
            proc_fail = subprocess.run(
                [NODE, "tools/run_tests.mjs"],
                cwd=str(root / "game"),
                env=env_full,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(proc_fail.returncode, 0)
            payload_fail = json.loads(proc_fail.stdout.strip().splitlines()[-1])
            self.assertFalse(payload_fail["passed"])
            self.assertEqual(payload_fail["scenarios_run"], 2)

    def test_html5_web_run_smoke_tests_executes_replay_test_mjs(self):
        self.assertTrue(NODE, "node is required")
        with tempfile.TemporaryDirectory(prefix="se-html5-parity-") as tmp:
            root = Path(tmp)
            self._scaffold_workspace(root, "html5-web")
            env = {**os.environ, "SE_SMOKE_REQ_IDS": "TECH-001"}
            proc = subprocess.run(
                [NODE, "tools/run_smoke_tests.mjs"],
                cwd=str(root / "game"),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(payload["passed"])
            self.assertTrue(any(
                r.get("file") == "tests/replay.test.mjs" and r.get("passed") is True
                for r in (payload.get("test_results") or [])
            ))

            # Breaking tests/replay.test.mjs MUST fail run_smoke_tests.mjs.
            (root / "game" / "tests" / "replay.test.mjs").write_text(
                'import assert from "node:assert/strict"; assert.fail("forced replay failure");\n',
                encoding="utf-8",
            )
            proc2 = subprocess.run(
                [NODE, "tools/run_smoke_tests.mjs"],
                cwd=str(root / "game"),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertNotEqual(proc2.returncode, 0)
            payload2 = json.loads(proc2.stdout.strip().splitlines()[-1])
            self.assertFalse(payload2["passed"])
            self.assertTrue(any(
                r.get("file") == "tests/replay.test.mjs" and r.get("passed") is False
                for r in (payload2.get("test_results") or [])
            ))

    def test_managed_scaffold_refresh_whitelists_pre_batch3_templates_and_preserves_custom(self):
        # Verify pre-Batch-3 hashes are registered in LEGACY sets.
        self.assertIn(
            "acdbbc4bc4dd7f53713e6e2c78e5ec4c520a6d9cfbcf1f934c2e13b00bff0a6d",
            tech_scaffold.LEGACY_RUN_TESTS_TEMPLATE_SHA256,
        )
        self.assertIn(
            "2e206bac768eaee129c5969aaf322ee245f520351c279dd76125c8d0688de240",
            tech_scaffold.LEGACY_RUN_SMOKE_TESTS_TEMPLATE_SHA256,
        )
        # AI-modified files must never be overwritten even with template marker.
        with tempfile.TemporaryDirectory(prefix="se-refresh-guard-") as tmp:
            root = Path(tmp)
            custom_run = tech_scaffold.RUN_TESTS_TEMPLATE_MARKER + "\n// custom AI edit\n"
            custom_smoke = "// custom AI smoke edit\n"
            for rel, body in (
                ("game/tools/run_tests.mjs", custom_run),
                ("game/tools/run_smoke_tests.mjs", custom_smoke),
            ):
                fp = root / rel
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(body, encoding="utf-8", newline="\n")
            refreshed = tech_scaffold.refresh_managed_scaffold_files(root)
            self.assertEqual(refreshed, [])
            self.assertEqual((root / "game/tools/run_tests.mjs").read_text(encoding="utf-8"), custom_run)
            self.assertEqual((root / "game/tools/run_smoke_tests.mjs").read_text(encoding="utf-8"), custom_smoke)


if __name__ == "__main__":
    unittest.main()

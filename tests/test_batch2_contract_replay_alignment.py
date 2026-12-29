"""Batch 2 regression tests: G2 expression/mode validation, frozen mode exemption,
three-end mode matching, offline generic negative scenarios + MockWorker alignment,
and dead-code cleanup verification.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from execution_plane.mock_producer import MockWorker
from se_contracts import scenario_policy, scenario_runner
from se_contracts.context import pack_task_context
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.scenario_runner import (
    _collect_scenario_validation_issues,
    author_scenarios_for_sys,
    load_frozen_scenario_modes,
    run_scenarios_replay_with_evidence,
    validate_expected_state_expression,
    validate_scenarios,
)
from se_contracts.schemas import (
    ApprovalSignature,
    ArtRequirements,
    ArtifactFile,
    ArtifactManifest,
    AudioRequirements,
    CanonRegistry,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InterceptorsPassed,
    Manifest,
    NarrativeRequirements,
    OrchestratorError,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    SessionState,
    StateDef,
    SystemDeliverable,
    SystemRequirements,
    TaskKind,
    TaskRecord,
    TechProfile,
)
from se_contracts.seam_runner import run_seam_symbol_closure

ROOT = Path(__file__).resolve().parents[1]
MJS_TEMPLATE = ROOT / "se_contracts" / "templates" / "scenario_replay.mjs"


def _find_godot() -> str | None:
    for candidate in (
        os.environ.get("GODOT_BIN"),
        "godot",
        "godot4",
        "godot.exe",
        "Godot_v4.7.2-stable_win64_console.exe",
    ):
        if not candidate:
            continue
        found = shutil.which(candidate)
        if found:
            return found
        if Path(candidate).is_file():
            return candidate
    return None


def _make_click_color_bundle(
    *,
    single_event: bool = False,
    timer_value_type: str = "float (0.0..5.0)",
) -> tuple[HandoffBundle, SystemDeliverable, SessionState]:
    events = [
        EventDef(id="EVT_CUBE_CLICKED", meaning="点击方块"),
    ]
    if not single_event:
        events.extend([
            EventDef(id="EVT_COLOR_SWITCHED", meaning="方块变色"),
            EventDef(id="EVT_COMBO_UP", meaning="连击增加"),
            EventDef(id="EVT_COMBO_RESET", meaning="连击重置"),
        ])
    sys_item = SystemDeliverable(
        req_id="SYS-001",
        title="点击变色核心循环",
        linked_gdd_ref="GDD-M01",
        priority="P0",
        inputs=["IN_CLICK_CUBE"],
        exposed_state_ids=[
            StateDef(id="ST_CUBE_COLOR", value_type="enum", meaning="BLUE/GREEN"),
            StateDef(id="ST_COMBO_COUNT", value_type="int", meaning="连击数 >=0"),
            StateDef(id="ST_SCORE_TOTAL", value_type="int", meaning="总分 >=0"),
            StateDef(id="ST_TIMER_REMAIN", value_type=timer_value_type, meaning="剩余倒计时"),
            StateDef(id="ST_ROUND_PHASE", value_type="enum", meaning="IDLE/PLAYING"),
        ],
        emitted_event_ids=events,
        business_rules=[
            "每次点击方块切换颜色并增加连击；正常连续点击不得触发重置。",
        ],
        edge_cases=["超时后点击重置连击，严禁在暂停/抑制态误触发事件。"],
        acceptance_criteria=[
            "[HARD] 点击方块后切换颜色并累计连击，正常连续点击不得触发 EVT_COMBO_RESET。",
            "[HARD] 倒计时归零后点击重置并禁止误触发加分事件。",
        ],
    )
    bundle = HandoffBundle(
        source_dir=".",
        manifest=Manifest(
            contract_version="1.0",
            project_id="click-color-test",
            spec_version="v1.0.0",
            canonical_sha256="a" * 64,
            scope_tier="micro_2d",
            lead_pillars=["gameplay"],
            derived_pillars=["art"],
            approval_signature=ApprovalSignature(
                status="APPROVED",
                approved_by="test",
                approved_at="2026-12-29T00:00:00Z",
            ),
            interceptors_passed=InterceptorsPassed(
                linked_gdd_ref_integrity=True,
                system_no_how_blacklist_clean=True,
                cross_table_state_event_closed=True,
                feasibility_cold_reader_audit=True,
            ),
            files=[],
        ),
        gdd_index=GddIndex(
            schema_version="gdd_index/v1",
            source_document="master_gdd.md",
            modules=[
                GddModule(
                    gdd_id="GDD-M01",
                    title="点击变色核心循环",
                    pillar_origin="gameplay",
                    anchor_heading="# Click Color",
                )
            ],
        ),
        system_requirements=SystemRequirements(
            schema_version="system_requirements/v1",
            discipline="system",
            milestone_scope="mvp",
            global_constraints={},
            stage_deliverables=[sys_item],
        ),
        narrative_requirements=NarrativeRequirements(
            schema_version="narrative_requirements/v1",
            discipline="narrative",
            milestone_scope="mvp",
            global_constraints={},
            stage_deliverables=[],
        ),
        art_requirements=ArtRequirements(
            schema_version="art_requirements/v1",
            discipline="art",
            milestone_scope="mvp",
            global_constraints={},
            stage_deliverables=[],
        ),
        audio_requirements=AudioRequirements(
            schema_version="audio_requirements/v1",
            discipline="audio",
            milestone_scope="mvp",
            global_constraints={},
            stage_deliverables=[],
        ),
        canon_registry=CanonRegistry(
            schema_version="canon/v1",
            project_id="click-color-test",
            entries=[],
        ),
        master_gdd_markdown="# Click Color",
        adr_records=[],
    )
    contract, _ = build_state_events_contract(bundle)
    task = TaskRecord(
        task_id="SYS-001",
        req_id="SYS-001",
        gdd_ref="GDD-M01",
        title=sys_item.title,
        kind=TaskKind.SYS,
        role="gameplay_engineer",
        dev_stage="core",
        writable_paths=["game/src/systems/sys-001/", "game/tests/systems/sys-001/"],
        acceptance_criteria=list(sys_item.acceptance_criteria),
    )
    session = SessionState(
        project_id="click-color-test",
        spec_version="v1.0.0",
        handoff_dir="",
        canonical_sha256="a" * 64,
        scope_tier="micro_2d",
        tech_profile=TechProfile(engine_plugin_id="html5-web"),
        state_events=contract,
        tasks={"SYS-001": task},
    )
    return bundle, sys_item, session


def _run_mjs_replay(impl: dict, scenario: ScenarioSpec) -> dict:
    with tempfile.TemporaryDirectory(prefix="b2_mjs_") as tmp:
        root = Path(tmp)
        impl_path = root / "impl.json"
        scen_path = root / "scenario.json"
        runner = root / "runner.mjs"
        impl_path.write_text(json.dumps(impl, ensure_ascii=False), encoding="utf-8")
        scen_path.write_text(json.dumps(scenario.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8")
        runner.write_text(
            "import fs from 'node:fs';\n"
            f"const mod = await import({json.dumps(MJS_TEMPLATE.as_uri())});\n"
            "const impl = JSON.parse(fs.readFileSync(process.argv[2], 'utf-8'));\n"
            "const sc = JSON.parse(fs.readFileSync(process.argv[3], 'utf-8'));\n"
            "process.stdout.write(JSON.stringify(mod.evaluateScenario(sc, impl)));\n",
            encoding="utf-8",
        )
        proc = subprocess.run(
            ["node", str(runner), str(impl_path), str(scen_path)],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(proc.stderr or proc.stdout)
        return json.loads(proc.stdout.strip().splitlines()[-1])


def _run_godot_replay(impl: dict, scenario: ScenarioSpec, executable: str) -> dict:
    import importlib

    plugin = importlib.import_module("plugins.engines.godot4-2d.plugin")
    with tempfile.TemporaryDirectory(prefix="b2_gd_") as tmp:
        root = Path(tmp)
        impl_path = root / "src" / "systems" / "sys-001" / "sys-001_system.json"
        impl_path.parent.mkdir(parents=True, exist_ok=True)
        impl_path.write_text(json.dumps(impl, ensure_ascii=False), encoding="utf-8")
        scen_path = root / "scenario.json"
        scen_path.write_text(json.dumps(scenario.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8")
        (root / "replay.gd").write_text(plugin.REPLAY_TEMPLATE, encoding="utf-8")
        rt_path = root / "tools" / "rule_runtime.gd"
        rt_path.parent.mkdir(parents=True, exist_ok=True)
        rt_path.write_text(plugin.RULE_RUNTIME_TEMPLATE, encoding="utf-8")
        env = dict(os.environ)
        env["XDG_DATA_HOME"] = str(root / "xdg-data")
        env["XDG_CONFIG_HOME"] = str(root / "xdg-config")
        proc = subprocess.run(
            [executable, "--headless", "--no-header", "--path", str(root),
             "--script", "res://replay.gd", "--", str(scen_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=90, env=env,
        )
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except ValueError:
                    continue
        raise AssertionError(f"Godot returned no JSON: {(proc.stderr or proc.stdout)[-400:]}")


class TestBatch2ExpressionAndTypeValidation(unittest.TestCase):
    def test_validate_expected_state_expression_rejects_symbolic_comparators_and_ranges(self) -> None:
        for bad in ("<FULL", ">INIT", "<=MAX", ">=TARGET", "==ZERO", "!=EMPTY", "0~FULL", "0..MAX", "MIN~MAX", "10~2"):
            with self.subTest(bad=bad):
                err = validate_expected_state_expression("ST_TIMER_REMAIN", bad)
                self.assertIsNotNone(err, f"Expected error for {bad!r}")
        for ok in (">0", "<5.0", ">=3", "<=10", "==0", "!=1", "0~10", "0.1~0.5", "0..5", "GREEN", "PLAYING", 5, 0.0, True):
            with self.subTest(ok=ok):
                self.assertIsNone(validate_expected_state_expression("ST_TIMER_REMAIN", ok))

    def test_g2_validate_scenarios_rejects_lt_full_and_mixed_numeric_string_types(self) -> None:
        _bundle, sys_item, session = _make_click_color_bundle()
        contract = session.state_events
        assert contract is not None

        # 1) <FULL in expect.final_state
        sc_lt_full = ScenarioSpec(
            scenario_id="SCN-SYS001-01",
            req_id="SYS-001",
            covers=["SYS-001-AC1", "SYS-001-AC2"],
            initial_state={"ST_TIMER_REMAIN": 5.0, "ST_COMBO_COUNT": 0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_CLICK_CUBE"}])],
            expect=ScenarioExpect(final_state={"ST_TIMER_REMAIN": "<FULL", "ST_COMBO_COUNT": 1}, events_include=["EVT_CUBE_CLICKED"]),
        )
        with self.assertRaises(OrchestratorError) as ctx:
            validate_scenarios([sc_lt_full], sys_item, contract)
        self.assertEqual(ctx.exception.code, "ERR_SCENARIO_INVALID")
        self.assertIn("<FULL", ctx.exception.message)
        issues = _collect_scenario_validation_issues([sc_lt_full], sys_item, contract)
        self.assertTrue(any("<FULL" in m for m in issues), issues)

        # 2) 0~FULL range expression
        sc_bad_range = ScenarioSpec(
            scenario_id="SCN-SYS001-01B",
            req_id="SYS-001",
            covers=["SYS-001-AC1", "SYS-001-AC2"],
            initial_state={"ST_TIMER_REMAIN": 5.0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_CLICK_CUBE"}])],
            expect=ScenarioExpect(final_state={"ST_TIMER_REMAIN": "0~FULL"}, events_include=["EVT_CUBE_CLICKED"]),
        )
        with self.assertRaises(OrchestratorError):
            validate_scenarios([sc_bad_range], sys_item, contract)

        # 3) Mixed "FULL" and 0.0 for same state across scenarios (even without numeric value_type!)
        _b2, sys_untyped, sess_untyped = _make_click_color_bundle(timer_value_type="string")
        sc_a = ScenarioSpec(
            scenario_id="SCN-SYS001-A",
            req_id="SYS-001",
            covers=["SYS-001-AC1"],
            initial_state={"ST_TIMER_REMAIN": "FULL"},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_CLICK_CUBE"}])],
            expect=ScenarioExpect(final_state={"ST_TIMER_REMAIN": 4.0}, events_include=["EVT_CUBE_CLICKED"]),
        )
        sc_b = ScenarioSpec(
            scenario_id="SCN-SYS001-B",
            req_id="SYS-001",
            covers=["SYS-001-AC2"],
            initial_state={"ST_TIMER_REMAIN": 0.0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_CLICK_CUBE"}])],
            expect=ScenarioExpect(final_state={"ST_TIMER_REMAIN": "FULL"}, events_include=["EVT_CUBE_CLICKED"]),
        )
        with self.assertRaises(OrchestratorError) as ctx_mix:
            validate_scenarios([sc_a, sc_b], sys_untyped, sess_untyped.state_events)
        self.assertEqual(ctx_mix.exception.code, "ERR_SCENARIO_INVALID")
        self.assertIn("FULL", ctx_mix.exception.message)
        issues_mix = _collect_scenario_validation_issues([sc_a, sc_b], sys_untyped, sess_untyped.state_events)
        self.assertTrue(any("FULL" in m for m in issues_mix), issues_mix)


class TestBatch2ActionModeAndContractClosure(unittest.TestCase):
    def test_g2_rejects_uppercase_contract_prefix_action_mode(self) -> None:
        _bundle, sys_item, session = _make_click_color_bundle()
        contract = session.state_events
        assert contract is not None

        sc_bad_mode = ScenarioSpec(
            scenario_id="SCN-SYS001-02",
            req_id="SYS-001",
            covers=["SYS-001-AC1", "SYS-001-AC2"],
            initial_state={"ST_COMBO_COUNT": 0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_CLICK_CUBE", "mode": "IN_WINDOW"}])],
            expect=ScenarioExpect(final_state={"ST_COMBO_COUNT": 1}, events_include=["EVT_CUBE_CLICKED"]),
        )
        with self.assertRaises(OrchestratorError) as ctx:
            validate_scenarios([sc_bad_mode], sys_item, contract)
        self.assertEqual(ctx.exception.code, "ERR_SCENARIO_INVALID")
        self.assertIn("IN_WINDOW", ctx.exception.message)
        self.assertIn("in_window", ctx.exception.message)
        issues = _collect_scenario_validation_issues([sc_bad_mode], sys_item, contract)
        self.assertTrue(any("IN_WINDOW" in m and "in_window" in m for m in issues), issues)

        # Lowercase snake_case mode passes cleanly
        sc_ok_mode = ScenarioSpec(
            scenario_id="SCN-SYS001-02",
            req_id="SYS-001",
            covers=["SYS-001-AC1", "SYS-001-AC2"],
            initial_state={"ST_COMBO_COUNT": 0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_CLICK_CUBE", "mode": "in_window"}])],
            expect=ScenarioExpect(final_state={"ST_COMBO_COUNT": 1}, events_include=["EVT_CUBE_CLICKED"]),
        )
        validate_scenarios([sc_ok_mode], sys_item, contract)

    def test_level1_and_seam_exempt_frozen_scenario_mode_but_reject_in_fake(self) -> None:
        bundle, _sys_item, session = _make_click_color_bundle()
        task = session.tasks["SYS-001"]
        with tempfile.TemporaryDirectory(prefix="b2_exempt_") as tmp:
            workdir = Path(tmp)
            # Legacy frozen scenario on disk containing mode: IN_WINDOW
            scen_file = workdir / "game" / "tests" / "scenarios" / "sys-001" / "index.yaml"
            scen_file.parent.mkdir(parents=True, exist_ok=True)
            scen_file.write_text(
                yaml.safe_dump(
                    {
                        "schema_version": "scenario_bundle/v2",
                        "req_id": "SYS-001",
                        "scenarios": [
                            {
                                "schema_version": "scenario/v1",
                                "scenario_id": "SCN-SYS001-LEGACY",
                                "req_id": "SYS-001",
                                "covers": ["SYS-001-AC1", "SYS-001-AC2"],
                                "initial_state": {"ST_COMBO_COUNT": 0},
                                "steps": [
                                    {"frame": 1, "actions": [{"input": "IN_CLICK_CUBE", "mode": "IN_WINDOW"}]}
                                ],
                                "expect": {
                                    "final_state": {"ST_COMBO_COUNT": 1},
                                    "events_include": ["EVT_CUBE_CLICKED"],
                                    "events_exclude": [],
                                },
                            }
                        ],
                    },
                    allow_unicode=True,
                ),
                encoding="utf-8",
            )
            self.assertEqual(load_frozen_scenario_modes(workdir, ["SYS-001"]), {"IN_WINDOW"})

            impl_rel = "game/src/systems/sys-001/sys-001_system.json"
            test_rel = "game/tests/systems/sys-001/sys-001.test.ts"
            impl_path = workdir / impl_rel
            test_path = workdir / test_rel
            impl_path.parent.mkdir(parents=True, exist_ok=True)
            test_path.parent.mkdir(parents=True, exist_ok=True)
            impl_path.write_text(
                json.dumps(
                    {
                        "req_id": "SYS-001",
                        "inputs": ["IN_CLICK_CUBE"],
                        "states": ["ST_COMBO_COUNT"],
                        "events": ["EVT_CUBE_CLICKED"],
                        "initial_state": {"ST_COMBO_COUNT": 0},
                        "transitions": [
                            {
                                "on_input": "IN_CLICK_CUBE",
                                "mode": "IN_WINDOW",
                                "set_state": {"ST_COMBO_COUNT": "+1"},
                                "emit_events": ["EVT_CUBE_CLICKED"],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            test_path.write_text('export const mode = "IN_WINDOW";\n', encoding="utf-8")

            manifest = ArtifactManifest(
                task_id="SYS-001",
                attempt=1,
                files=[
                    ArtifactFile(path=impl_rel, sha256=compute_file_sha256(impl_path)),
                    ArtifactFile(path=test_rel, sha256=compute_file_sha256(test_path)),
                ],
            )
            report = run_level1_checks(
                session, bundle, task, manifest, workdir, [impl_rel, test_rel], is_mock_mode=True
            )
            closure = next(r for r in report.check_records if r.check_id == "CONTRACT.ID.CLOSED")
            self.assertEqual(closure.result, "PASS", closure.evidence)
            self.assertEqual(closure.evidence["unknown_ids"], [])
            self.assertEqual(closure.evidence["exempt_scenario_modes"], ["IN_WINDOW"])

            seam_rec = run_seam_symbol_closure(workdir, session, bundle, seam_id="SEAM-SYM-1")
            self.assertEqual(seam_rec.result, "PASS", seam_rec.evidence)
            self.assertEqual(seam_rec.evidence["exempt_scenario_modes"], ["IN_WINDOW"])

            # Now inject an undeclared IN_FAKE alongside IN_WINDOW -> MUST FAIL both L1 and Seam!
            test_path.write_text('export const mode = "IN_WINDOW"; const bad = "IN_FAKE";\n', encoding="utf-8")
            impl_path.write_text(
                impl_path.read_text(encoding="utf-8").replace("IN_WINDOW", "IN_WINDOW", 1),
                encoding="utf-8",
            )
            manifest_bad = ArtifactManifest(
                task_id="SYS-001",
                attempt=2,
                files=[
                    ArtifactFile(path=impl_rel, sha256=compute_file_sha256(impl_path)),
                    ArtifactFile(path=test_rel, sha256=compute_file_sha256(test_path)),
                ],
            )
            report_bad = run_level1_checks(
                session, bundle, task, manifest_bad, workdir, [impl_rel, test_rel], is_mock_mode=True
            )
            closure_bad = next(r for r in report_bad.check_records if r.check_id == "CONTRACT.ID.CLOSED")
            self.assertEqual(closure_bad.result, "FAIL")
            self.assertEqual(
                [u["identifier"] for u in closure_bad.evidence["unknown_ids"]],
                ["IN_FAKE"],
            )
            self.assertEqual(closure_bad.evidence["exempt_scenario_modes"], ["IN_WINDOW"])

            # Seam check scans non-test code files, so add IN_FAKE in game/src/
            bad_src = workdir / "game" / "src" / "systems" / "sys-001" / "bad.ts"
            bad_src.write_text('export const fake = "IN_FAKE"; const ok = "IN_WINDOW";\n', encoding="utf-8")
            seam_bad = run_seam_symbol_closure(workdir, session, bundle, seam_id="SEAM-SYM-2")
            self.assertEqual(seam_bad.result, "FAIL")
            self.assertEqual([u["identifier"] for u in seam_bad.evidence["unknown_ids"]], ["IN_FAKE"])
            self.assertEqual(seam_bad.evidence["exempt_scenario_modes"], ["IN_WINDOW"])


class TestBatch2OfflineNegativeAndMockWorkerAllEngines(unittest.TestCase):
    def test_offline_generic_negative_required_passes_python_mjs_godot_and_blocks_empty_transitions(self) -> None:
        godot = _find_godot()
        for single_event in (False, True):
            with self.subTest(single_event=single_event):
                bundle, sys_item, session = _make_click_color_bundle(
                    single_event=single_event, timer_value_type="float"
                )
                contract = session.state_events
                assert contract is not None
                with tempfile.TemporaryDirectory(prefix="b2_offline_neg_") as tmp:
                    workdir = Path(tmp)
                    scenarios, _rels = author_scenarios_for_sys(
                        bundle, sys_item, contract, workdir, spec_version="v1.0.0", is_mock_mode=True
                    )
                    neg_scenarios = [sc for sc in scenarios if sc.expect.events_exclude]
                    self.assertTrue(neg_scenarios, "Expected deterministic negative scenario to be generated")
                    if single_event:
                        self.assertEqual(
                            neg_scenarios[0].steps[0].actions[0].get("mode"),
                            "inhibited",
                        )

                    task = session.tasks["SYS-001"]
                    ctx = pack_task_context(session, bundle, task)
                    res = MockWorker(task.role).run(ctx, workdir, 30)
                    self.assertTrue(res.ok, res.error_message)
                    impl_path = workdir / "game" / "src" / "systems" / "sys-001" / "sys-001_system.json"
                    impl = json.loads(impl_path.read_text(encoding="utf-8"))

                    # 1) Python replay passes all scenarios (positive + negative)
                    ok_py, errs_py, _ev = run_scenarios_replay_with_evidence(
                        scenarios, workdir, "SYS-001", is_mock_mode=True
                    )
                    self.assertTrue(ok_py, errs_py)

                    # 2) HTML5 MJS + Godot 4 replay pass all scenarios
                    for sc in scenarios:
                        mjs_res = _run_mjs_replay(impl, sc)
                        self.assertTrue(mjs_res["passed"], f"MJS failed {sc.scenario_id}: {mjs_res}")
                        if godot:
                            gd_res = _run_godot_replay(impl, sc, godot)
                            self.assertTrue(gd_res["passed"], f"Godot failed {sc.scenario_id}: {gd_res}")

                    # 3) Empty transitions MUST still fail on all 3 engines (anti-false-green!)
                    empty_impl = {**impl, "transitions": []}
                    impl_path.write_text(json.dumps(empty_impl, ensure_ascii=False), encoding="utf-8")
                    ok_empty, _errs_empty, _ = run_scenarios_replay_with_evidence(
                        [neg_scenarios[0]], workdir, "SYS-001", is_mock_mode=True
                    )
                    self.assertFalse(ok_empty)
                    self.assertFalse(_run_mjs_replay(empty_impl, neg_scenarios[0])["passed"])
                    if godot:
                        self.assertFalse(_run_godot_replay(empty_impl, neg_scenarios[0], godot)["passed"])


class TestBatch2DeadCodeCleanup(unittest.TestCase):
    def test_dead_helpers_and_constants_removed(self) -> None:
        self.assertFalse(hasattr(scenario_runner, "_generic_nontrivial_scenario"))
        self.assertFalse(hasattr(scenario_runner, "_LEGACY_PROFILE_STATES"))
        self.assertFalse(hasattr(scenario_runner, "_LEGACY_PROFILE_INPUTS"))
        self.assertIs(scenario_runner._literal_state_equal, scenario_policy._literal_state_equal)
        src = Path(scenario_runner.__file__).read_text(encoding="utf-8")
        self.assertNotIn("get_seam_scenario_dir, get_seam_scenario_dir", src)


if __name__ == "__main__":
    unittest.main()

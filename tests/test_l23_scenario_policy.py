"""L2-3: versioned scenario bundles, coverage policy and stale-bundle refresh.

Covers:
- scenario-policy/v1 coverage requirements derived from the frozen xiyou contract;
- SYS-002 boundary, 7-day phase, settlement and save/load scenarios replay green;
- v1 / changed spec-version / tampered-coverage bundles are rejected as stale;
- total merger ``_ensure_scenarios`` refreshes stale bundles and reuses fresh ones;
- the injected JS replay harness implements save/load snapshots (L2-3 contract).
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import Any, Dict, List

import yaml

from execution_plane.total_verify import _ensure_scenarios
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.handoff import load_handoff_bundle
from se_contracts.scenario_policy import (
    SCENARIO_BUNDLE_SCHEMA,
    build_coverage,
    derive_coverage_requirements,
    inspect_scenario_bundle,
    state_bounds,
)
from se_contracts.scenario_runner import (
    author_scenarios_for_sys,
    load_scenarios_from_dir,
    run_scenarios_replay_with_evidence,
)
from se_contracts.schemas import SessionState, TaskKind, TaskRecord

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _write_min_impl(workdir: Path, req_id: str, contract=None) -> None:
    target = workdir / "game" / "src" / "systems" / req_id.lower() / f"{req_id.lower()}_system.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {"id": req_id}
    if contract is not None:
        states = [s.id for s in contract.states if s.owner_req == req_id]
        events = [e.id for e in contract.events if e.owner_req == req_id]
        inputs = [i.id for i in contract.inputs if i.req_id == req_id]
        if events and inputs:
            data.update({
                "req_id": req_id,
                "states": states,
                "events": events,
                "inputs": inputs,
                "transitions": [
                    {"on_input": inp, "mode": "normal", "emit_events": [events[0]]}
                    for inp in inputs
                ],
            })
    target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class TestL23ScenarioPolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bundle = load_handoff_bundle(FIXTURE)
        cls.contract, _ = build_state_events_contract(cls.bundle)
        cls.sys001 = next(
            d for d in cls.bundle.system_requirements.stage_deliverables if d.req_id == "SYS-001"
        )
        cls.sys002 = next(
            d for d in cls.bundle.system_requirements.stage_deliverables if d.req_id == "SYS-002"
        )

    def _author_sys002(self, root: Path, spec_version: str = "v1.0.0"):
        return author_scenarios_for_sys(
            self.bundle,
            self.sys002,
            self.contract,
            root,
            spec_version=spec_version,
            is_mock_mode=True,
        )

    def test_sys001_not_false_positive_on_missing_phase_contract(self) -> None:
        specs, _ = author_scenarios_for_sys(
            self.bundle, self.sys001, self.contract, Path(tempfile.mkdtemp()), spec_version="v1.0.0",
            is_mock_mode=True,
        )
        report = build_coverage(specs, self.sys001, self.contract)
        self.assertEqual(report["status"], "complete", report)
        self.assertFalse(report["requirements"]["phase_required"])
        self.assertFalse(report["requirements"]["settlement_required"])
        self.assertEqual([], [g for g in report["gaps"] if g.get("applicable", True)])

    def test_sys002_policy_boundaries_phase_settlement_save_load(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_min_impl(root, "SYS-002", self.contract)
            specs, rels = self._author_sys002(root)
            self.assertEqual(
                [f"SYS-002-S{i:02d}" for i in range(1, 8)],
                [s.scenario_id for s in specs],
            )
            self.assertTrue(rels and rels[0].endswith("game/tests/scenarios/sys-002/index.yaml"))
            save_load = next(
                s for s in specs
                if any("op" in a for step in s.steps for a in step.actions)
            )
            ops = [a for step in save_load.steps for a in step.actions if "op" in a]
            self.assertEqual(
                [{"op": "save", "slot": "slot_a"}, {"op": "load", "slot": "slot_a"}], ops
            )
            phase_ids = set(
                derive_coverage_requirements(self.sys002, self.contract)["phase_input_ids"]
            )
            self.assertTrue(phase_ids)
            phase_scenario = next(
                s for s in specs
                if sum(
                    1
                    for step in s.steps
                    for act in step.actions
                    if act.get("input") in phase_ids
                ) >= 7
            )
            phase_actions = [
                a for step in phase_scenario.steps for a in step.actions
                if a.get("input") in phase_ids
            ]
            self.assertEqual(7, len(phase_actions))
            insp = inspect_scenario_bundle(root, self.sys002, self.contract, spec_version="v1.0.0")
            self.assertTrue(insp["fresh"], insp)
            cov = insp["coverage"]
            self.assertEqual("complete", cov["status"])
            self.assertEqual(["ST_COURT_SUSPICION"], cov["covered"]["boundary_low"])
            self.assertEqual(["ST_COURT_SUSPICION"], cov["covered"]["boundary_high"])
            self.assertEqual(7, cov["covered"]["max_phase_actions"])
            self.assertTrue(cov["covered"]["settlement"])
            self.assertTrue(cov["covered"]["save_load"])
            self.assertEqual([], cov["tautology_risks"])
            ok, errors, ev = run_scenarios_replay_with_evidence(
                specs, root, "SYS-002", is_mock_mode=True
            )
            self.assertTrue(ok, errors)
            self.assertEqual(len(specs), len(ev["per_scenario_results"]))

    def test_boundary_feedback_rewrites_once_then_falls_back_if_needed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            full, _ = self._author_sys002(root)
            weak = [s for s in full if s.scenario_id != "SYS-002-S03"]
            for second in (full, weak):
                errors = []
                with patch("se_contracts.scenario_runner._author_scenarios_via_llm",
                           side_effect=[weak, second]) as model:
                    specs, _ = author_scenarios_for_sys(
                        self.bundle, self.sys002, self.contract, root,
                        is_mock_mode=False, qa_config={"api_key": "fake"},
                        force_revision_note="original", error_out=errors,
                    )
                self.assertEqual(model.call_count, 2)
                note = model.call_args.kwargs["force_revision_note"]
                self.assertIn("original", note)
                self.assertIn("ST_COURT_SUSPICION", note)
                self.assertIn("下界 0", note)
                self.assertEqual(bool(errors), second is weak)
                self.assertEqual(build_coverage(specs, self.sys002, self.contract)["status"], "complete")

    def test_coverage_gaps_for_weak_scenario_subset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            specs, _ = self._author_sys002(Path(td))
        weak = [s for s in specs if s.scenario_id == "SYS-002-S01"]
        report = build_coverage(weak, self.sys002, self.contract)
        self.assertEqual("gaps", report["status"])
        cats = {g["category"] for g in report["gaps"] if g.get("applicable", True)}
        self.assertIn("ac_coverage", cats)
        self.assertIn("boundary_low", cats)
        self.assertIn("phase_day", cats)
        self.assertIn("settlement", cats)
        self.assertIn("save_load", cats)

    def test_tautology_risk_is_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            specs, _ = self._author_sys002(Path(td))
            weak = [s for s in specs if s.scenario_id in ("SYS-002-S01", "SYS-002-S04")]
            from se_contracts.schemas import ScenarioExpect, ScenarioSpec, ScenarioStep
            taut = ScenarioSpec(
                scenario_id="SYS-002-TAUT",
                req_id="SYS-002",
                covers=["SYS-002-AC1"],
                initial_state={"ST_COURT_SUSPICION": 20},
                steps=[ScenarioStep(frame=1, actions=[{"inject_event": "EVT_DEBATE_EXPOSED"}])],
                expect=ScenarioExpect(events_include=["EVT_DEBATE_EXPOSED"]),
            )
            report = build_coverage([*weak, taut], self.sys002, self.contract)
        self.assertIn("SYS-002-TAUT", report["tautology_risks"])
        insp = inspect_scenario_bundle(
            Path(tempfile.mkdtemp()), self.sys002, self.contract, spec_version="v1.0.0"
        )
        self.assertFalse(insp["fresh"])

    def test_stale_bundle_reasons(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_min_impl(root, "SYS-002")
            self._author_sys002(root)
            idx = root / "game" / "scenarios" / "sys-002" / "index.yaml"
            if not idx.exists():
                rels = load_scenarios_from_dir(root, "SYS-002")
                self.assertTrue(rels)
                idx = next(p for p in root.rglob("index.yaml"))
            original = idx.read_text(encoding="utf-8")
            # spec_version is part of the fingerprint.
            insp = inspect_scenario_bundle(root, self.sys002, self.contract, spec_version="v9.9.9")
            self.assertFalse(insp["fresh"])
            self.assertEqual("fingerprint_mismatch", insp["reason"])
            # Legacy v1 bundle must not be reused.
            data = yaml.safe_load(original)
            data["schema_version"] = "scenario_bundle/v1"
            idx.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
            insp = inspect_scenario_bundle(root, self.sys002, self.contract, spec_version="v1.0.0")
            self.assertFalse(insp["fresh"])
            self.assertEqual("outdated_schema_version", insp["reason"])
            # Tampered coverage: drop scenarios but keep the original fingerprint.
            data = yaml.safe_load(original)
            self.assertEqual(SCENARIO_BUNDLE_SCHEMA, data["schema_version"])
            data["scenarios"] = data["scenarios"][:1]
            idx.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
            insp = inspect_scenario_bundle(root, self.sys002, self.contract, spec_version="v1.0.0")
            self.assertFalse(insp["fresh"])
            self.assertEqual("coverage_gap", insp["reason"])
            # Malformed bundle -> regenerate rather than crash.
            idx.write_text("scenarios: [::bad", encoding="utf-8")
            insp = inspect_scenario_bundle(root, self.sys002, self.contract, spec_version="v1.0.0")
            self.assertFalse(insp["fresh"])
            self.assertTrue(insp["reason"].startswith("malformed:"))

    def test_total_verify_refreshes_stale_and_reuses_fresh(self) -> None:
        task = TaskRecord(
            task_id="SYS-002",
            title="七日朝议质询与疑心值结算系统",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_1",
            role="TECH",
            req_id="SYS-002",
        )
        session = SessionState(
            project_id="xiyou-nverguo",
            spec_version="v1.0.0",
            canonical_sha256="test",
            scope_tier="full",
            handoff_dir=str(FIXTURE),
            tasks={"SYS-002": task},
        )
        with tempfile.TemporaryDirectory() as td:
            workdir = Path(td)
            group = {"task_ids": ["SYS-002"]}
            first = _ensure_scenarios(workdir, session, self.bundle, group, is_mock=True, qa_config=None)
            self.assertEqual(1, len(first))
            insp = inspect_scenario_bundle(workdir, self.sys002, self.contract, spec_version="v1.0.0")
            self.assertTrue(insp["fresh"], insp)
            self.assertEqual(7, len(insp["scenarios"]))
            # A fresh bundle is reused without rewriting (returned authored list empty).
            second = _ensure_scenarios(workdir, session, self.bundle, group, is_mock=True, qa_config=None)
            self.assertEqual([], second)
            # Simulate a stale v1/weak bundle left in the total head.
            idx = next(p for p in workdir.rglob("index.yaml") if "sys-002" in p.as_posix().lower())
            data = yaml.safe_load(idx.read_text(encoding="utf-8"))
            data["schema_version"] = "scenario_bundle/v1"
            data["scenarios"] = data["scenarios"][:1]
            idx.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
            third = _ensure_scenarios(workdir, session, self.bundle, group, is_mock=True, qa_config=None)
            self.assertEqual(1, len(third))
            insp = inspect_scenario_bundle(workdir, self.sys002, self.contract, spec_version="v1.0.0")
            self.assertTrue(insp["fresh"], insp)
            self.assertEqual(7, len(insp["scenarios"]))

    def test_js_replay_save_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write_min_impl(root, "SYS-002", self.contract)
            specs, _ = self._author_sys002(root)
        self.assertTrue(specs)
        owned = [i.id for i in self.contract.inputs if i.req_id == "SYS-002"]
        self.assertTrue(owned)
        bounds = state_bounds(self.sys002)
        state_id, (lo, hi) = next(iter(bounds.items()))
        delta = max(1, (hi - lo) // 4)
        scenario = {
            "schema_version": "scenario/v1",
            "scenario_id": "SYS-002-GENERIC-SL",
            "req_id": "SYS-002",
            "covers": ["SYS-002-AC1"],
            "initial_state": {state_id: lo},
            "steps": [
                {"frame": 1, "actions": [{"input": owned[0]}]},
                {"frame": 2, "actions": [{"op": "save", "slot": "slot_a"}]},
                {"frame": 3, "actions": [{"input": owned[0]}]},
                {"frame": 4, "actions": [{"op": "load", "slot": "slot_a"}]},
            ],
            "expect": {"final_state": {state_id: lo + delta}},
        }
        template = (ROOT / "se_contracts" / "templates" / "scenario_replay.mjs").resolve().as_uri()
        # evaluateScenario reads the system JSON relative to the template's gameRoot; pass
        # an inline spec via applyTransitions instead (same transition evaluator).
        script = (
            f"import {{ applyTransitions }} from {json.dumps(template)};\n"
            f"const scenario = {json.dumps(scenario, ensure_ascii=False)};\n"
            f"const transitions = [{{on_input: {json.dumps(owned[0])}, "
            f"set_state: {{{json.dumps(state_id)}: '+{delta}'}}, "
            f"clamp: {{{json.dumps(state_id)}: [{lo}, {hi}]}}}}];\n"
            "const { state, emitted } = applyTransitions(scenario, transitions);\n"
            "console.log(JSON.stringify({state, emitted}));\n"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(lo + delta, out["state"][state_id])
        self.assertEqual([], out["emitted"])

    def test_negated_save_load_and_monotonic_lower_bound(self) -> None:
        from se_contracts.scenario_policy import derive_coverage_requirements
        from se_contracts.schemas import (
            EventContractItem,
            EventDef,
            InputActionDef,
            ScenarioExpect,
            ScenarioSpec,
            ScenarioStep,
            StateContractItem,
            StateDef,
            StateEventsContract,
            SystemDeliverable,
        )

        sys_item = SystemDeliverable(
            req_id="SYS-MONO",
            title="单向石门核心",
            linked_gdd_ref="GDD-01",
            priority="P0",
            business_rules=[
                "系统不新增任何菜单、设置、存档/读档提示，严禁出现存档控件。",
                "ST_DOOR_PROGRESS 严格单调递增，从 0.0 推进至 1.0，绝不回退。",
            ],
            acceptance_criteria=[
                "[SYS-MONO-AC1][HARD] 点击推门后 ST_DOOR_PROGRESS 由 0.0 推进至 1.0；反例为存在菜单/设置/存档/重试控件。",
            ],
            exposed_state_ids=[
                StateDef(
                    id="ST_DOOR_PROGRESS",
                    value_type="float(0..1)",
                    meaning="石门开启单向进度（0.0 全闭至 1.0 全开），绝不回退。",
                )
            ],
            emitted_event_ids=[
                EventDef(id="EVT_DOOR_OPENED", meaning="石门打开")
            ],
            inputs=["IN_PUSH_DOOR"],
        )
        contract = StateEventsContract(
            source_sha256="test",
            states=[
                StateContractItem(
                    id="ST_DOOR_PROGRESS",
                    value_type="float(0..1)",
                    owner_req="SYS-MONO",
                    meaning="石门开启单向进度（0.0 全闭至 1.0 全开），绝不回退。",
                )
            ],
            events=[EventContractItem(id="EVT_DOOR_OPENED", owner_req="SYS-MONO", meaning="石门打开")],
            inputs=[InputActionDef(id="IN_PUSH_DOOR", req_id="SYS-MONO", source_text="IN_PUSH_DOOR")],
        )
        reqs = derive_coverage_requirements(sys_item, contract)
        self.assertFalse(reqs["save_load_required"])

        sc = ScenarioSpec(
            scenario_id="SYS-MONO-S01",
            req_id="SYS-MONO",
            covers=["SYS-MONO-AC1"],
            initial_state={"ST_DOOR_PROGRESS": 0.0},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_PUSH_DOOR"}])],
            expect=ScenarioExpect(final_state={"ST_DOOR_PROGRESS": 1.0}, events_include=["EVT_DOOR_OPENED"]),
        )
        cov = build_coverage([sc], sys_item, contract)
        cats = {g["category"] for g in cov["gaps"] if g.get("applicable", True)}
        self.assertNotIn("save_load", cats)
        self.assertNotIn("boundary_low", cats)
        self.assertNotIn("boundary_high", cats)


if __name__ == "__main__":
    unittest.main()

"""R-02: vertical-slice (pilot profile) plan, expansion gate and projection.

Deterministic, offline tests for the "minimum playable slice first, expand only after
it passes" contract:

* planner: deterministic baseline derives an explicit pilot profile (cross-module
  interaction path + task dependency closure + deliverables + budget + exit criteria);
  the LLM path validates the profile (closure / budget / exit-criteria / policy) and
  repairs or falls back to the deterministic plan;
* E1/engine: pilot boundary is derived into ``plan["pilot"]``; the expansion gate is
  enforced in the normal dispatch entry (``dispatch_ready_groups``, including an
  explicit ``group_id`` request) with explicit ``pilot_*`` stop statuses;
* acceptance: a pilot group rejected or waiting for human activation keeps all
  expansion groups unauthorized; a rejected / over-budget / incomplete pilot blocks;
  after the pilot passes, expansion groups are released by dependency;
* projection: topology exposes ``architecture.pilot`` plus ``pilot_role`` markers on
  groups/modules, and legacy plans/projects (no profile) stay unchanged.
"""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from orchestrator import architecture_planner as ap
from orchestrator.dag_builder import build_task_graph
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.pilot_profile import (
    PILOT_GATE_DISABLED,
    PILOT_PASSED,
    PILOT_PENDING_APPROVAL,
    PILOT_WAITING,
    build_e1_pilot_state,
    evaluate_pilot_gate,
)
from orchestrator.topology import build_project_topology
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import TaskStatus
from se_contracts.state_owner import force_rmtree

FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"
PILOT_GROUPS = ["TG-M01", "TG-M02"]
# Production modules that expand after the pilot passes. They become dispatch-ready
# as soon as the gate opens (M03/M04 have no expansion dependencies).
EXPANSION_GROUPS = ["TG-M03", "TG-M04"]
# Pilot metadata must also fence the runtime integration group (L2-1 added
# TG-INTEG-RUNTIME, which depends on every production task). It is blocked/fenced
# by the gate while the pilot is pending, but is *not* dispatched together with
# M03/M04 because its task dependencies are not satisfied yet.
ALL_EXPANSION_GROUPS = ["TG-INTEG-RUNTIME"] + EXPANSION_GROUPS
PILOT_TASKS = {"NAR-001", "SYS-001", "ART-001", "AUD-001"}
ARCH_DAG = {
    "mode": "api",
    "enabled": True,
    "provider": "magpie",
    "model": "auto/glm-5.4",
}


class FakeClient:
    """Scripted LLM client: each call returns the next scripted payload."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def call_json(self, sys_prompt, user_prompt, **kwargs):
        self.calls.append((sys_prompt, user_prompt, kwargs))
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        response = self.responses[idx]
        if isinstance(response, Exception):
            raise response
        return response, 120, 240, 0.002


def _base_cfg(tmp: Path, *, dag_architect: dict | None = None) -> dict:
    cfg = {
        "state_root": str(tmp / "state"),
        "workspace_root": str(tmp / "workspace"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "qa_verifier": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        "dag_architect": copy.deepcopy(dag_architect if dag_architect is not None else ARCH_DAG),
        "descoping": {"enabled": True, "max_steps_per_task": 3},
    }
    return cfg


def _new_engine(tmp: Path, *, dag_architect: dict | None = None):
    tmp.mkdir(parents=True, exist_ok=True)
    channel = InMemoryExecutionChannel(blob_root=tmp / "blobs")
    engine = OrchestratorEngine(
        _base_cfg(tmp, dag_architect=dag_architect),
        base_dir=ROOT,
        force_mock=True,
        channel=channel,
        integration_owner="orchestrator",
    )
    session, _mode = engine.load_project(
        FIXTURE_V2, auxiliary_mode="compat", force_new_project=True
    )
    return engine, session.project_id, channel, session.spec_version


def _produce_group_artifacts_with_l3_mock(engine, project_id, group_id, blob_store):
    """Reuse the established L3 mock harness from the decoupled architecture tests."""
    try:
        from tests.test_decoupled_architecture import _produce_group_artifacts_with_l3_mock as fn
    except ImportError:  # unittest discover -s tests runs modules without the package prefix
        from test_decoupled_architecture import _produce_group_artifacts_with_l3_mock as fn
    return fn(engine, project_id, group_id, blob_store=blob_store)


def _deliver_with_l3_mock(engine, channel, project_id, spec_version, group_id):
    """Produce real mock-L3 artifacts, push them through the channel and receive (L2)."""
    payload, artifacts = _produce_group_artifacts_with_l3_mock(
        engine, project_id, group_id, channel.blob_store
    )
    channel.push_from_execution(
        project_id,
        spec_version,
        "task_package_delivered",
        payload,
        attachment={"artifacts": artifacts},
    )
    engine.sync_execution(project_id)
    return engine.receive_e8_package(project_id, group_id)


def _e1_state(engine, project_id):
    session = engine.get_session(project_id)
    bundle = engine._get_bundle(session)
    return engine._load_e1_e8_state(session, bundle), session, bundle


def _fake_complete_group(
    engine,
    project_id,
    group_id,
    *,
    status: str = "MILESTONE_ACTIVE",
    task_states: dict | None = None,
    attempts: dict | None = None,
):
    """Simulate the E1/E8 end state for one group without running L2/L3.

    Only for deterministic gate/state-machine tests. Budget reservations are released
    so the observable blocker is the pilot gate rather than the cost guard.
    """
    state, session, _bundle = _e1_state(engine, project_id)
    rec = state["dispatched"].get(group_id)
    if rec is None:
        raise AssertionError(f"group {group_id} was not dispatched; cannot simulate completion")
    rec["status"] = status
    engine._release_group_budget_reservation(session, state, group_id)
    for tid, task_state in (task_states or {}).items():
        session.tasks[tid].state = task_state
    for tid, count in (attempts or {}).items():
        session.tasks[tid].attempts_failed = int(count)
    engine.store.save_session(session)
    engine._save_e1_e8_state(project_id, state)


def _prepare_pilot_dispatched(tmp: Path, *, dag_architect: dict | None = None):
    """Load → G1 → bootstrap → pilot groups dispatched (TG-M01/TG-M02)."""
    engine, project_id, channel, spec = _new_engine(tmp, dag_architect=dag_architect)
    engine.apply_gate_decision(project_id, "G1", {"option": "confirm"})
    first = engine.dispatch_ready_groups(project_id)
    if first.get("dispatched_groups") != ["TG-BOOTSTRAP-TECH"]:
        raise AssertionError(f"expected only bootstrap first, got {first!r}")
    _fake_complete_group(
        engine, project_id, "TG-BOOTSTRAP-TECH", task_states={"TECH-001": TaskStatus.SUCCEEDED}
    )
    second = engine.dispatch_ready_groups(project_id)
    if second.get("dispatched_groups") != PILOT_GROUPS:
        raise AssertionError(f"expected pilot groups {PILOT_GROUPS}, got {second!r}")
    return engine, project_id, channel, spec


def _pilot_state(engine, project_id):
    state, session, _bundle = _e1_state(engine, project_id)
    return state, session


def _topology(engine, project_id):
    session = engine.get_session(project_id)
    bundle = engine._get_bundle(session)
    overview = engine.get_execution_overview(project_id)
    arch = engine.get_architecture(project_id)
    desc = engine.get_descoping(project_id)
    return build_project_topology(
        session,
        bundle,
        overview,
        architecture=arch["plan"],
        descoping=desc["state"],
    )


def _groups_from_plan(plan: dict) -> dict:
    """Synthetic E1 group entries matching the architecture plan's module split."""
    groups = {
        "TG-BOOTSTRAP-TECH": {
            "group_id": "TG-BOOTSTRAP-TECH",
            "group_kind": "bootstrap",
            "task_ids": ["TECH-001"],
            "architecture_module_id": None,
            "depends_on": [],
        }
    }
    for module in plan["modules"]:
        mid = module["module_id"]
        groups[f"TG-{mid}"] = {
            "group_id": f"TG-{mid}",
            "group_kind": "production",
            "task_ids": list(module["task_ids"]),
            "architecture_module_id": mid,
            "depends_on": ["TG-BOOTSTRAP-TECH"],
        }
    return groups


# ---------------------------------------------------------------------------
# 1. Plan / profile: deterministic baseline, LLM schema validation, fallback
# ---------------------------------------------------------------------------


class PilotProfilePlanTests(unittest.TestCase):
    """Plan-level contract: explicit slice, closure, budget, exit criteria."""

    @classmethod
    def setUpClass(cls):
        cls.bundle = load_handoff_bundle(FIXTURE_V2)
        graph = build_task_graph(cls.bundle)
        cls.baseline = {t.task_id: t for t in graph.tasks}
        cls.plan = ap.plan_architecture(
            cls.bundle,
            cls.baseline,
            config={"dag_architect": {"enabled": False, "mode": "off"}},
        ).plan
        cls.llm_cfg = {
            "dag_architect": {
                "enabled": True,
                "mode": "api",
                "provider": "fake",
                "model": "fake-arch",
                "max_repair_rounds": 1,
                "max_attempts": 1,
                "timeout_sec": 5,
            }
        }

    def _validate(self, raw):
        return ap.validate_and_normalize(raw, self.bundle, self.baseline, source="llm")

    def test_01_deterministic_plan_defines_executable_vertical_slice(self):
        profile = self.plan["pilot_profile"]
        self.assertEqual(profile["schema_version"], "pilot-profile/v1")
        self.assertTrue(profile["enabled"])
        self.assertEqual(profile["pilot_id"], "PILOT-M01-M02")
        self.assertEqual(profile["modules"], ["M01", "M02"])
        self.assertEqual(set(profile["task_ids"]), PILOT_TASKS)
        self.assertEqual(len(profile["task_ids"]), len(set(profile["task_ids"])))
        self.assertEqual(profile["external_task_ids"], ["TECH-001"])
        self.assertEqual(profile["derived_from"]["xintegr"], "XINTEG-M01-M02")
        self.assertEqual(profile["derived_from"]["module_count"], 2)

        # Cross-module interaction path: M01 -> M02 integration checkpoint with its
        # trigger-task closure (not just a documentation string).
        path = profile["interaction_path"]
        self.assertEqual(path["xintegr_ids"], ["XINTEG-M01-M02"])
        self.assertEqual(path["modules"], ["M01", "M02"])
        # The path itself is the XINTEG trigger set; prerequisite steps extend it
        # to the full closed slice.
        self.assertEqual(
            set(path["task_ids"]), {"SYS-001", "ART-001", "AUD-001"}
        )
        self.assertEqual({s["task_id"] for s in path["steps"]}, PILOT_TASKS)
        self.assertEqual({s["module_id"] for s in path["steps"]}, {"M01", "M02"})
        self.assertEqual(sorted(s["step"] for s in path["steps"]), [1, 2, 3, 4])
        xintegr = next(x for x in self.plan["xintegr"] if x["node_id"] == "XINTEG-M01-M02")
        self.assertTrue(set(xintegr["trigger_task_ids"]) <= PILOT_TASKS)

        # Deliverables are per pilot module and cover all pilot tasks.
        deliverables = profile["deliverables"]
        self.assertEqual([d["id"] for d in deliverables], ["D-M01", "D-M02"])
        self.assertEqual({d["module_id"] for d in deliverables}, {"M01", "M02"})
        self.assertEqual(
            {t for d in deliverables for t in d["task_ids"]}, PILOT_TASKS
        )
        for d in deliverables:
            self.assertIn("XINTEG-M01-M02", d["xintegr_ids"])
            self.assertTrue(d["acceptance"])

        # Task dependency closure: every pilot task's hard production deps stay inside
        # the slice; TECH-001 is the only external prerequisite and is declared.
        for tid in PILOT_TASKS:
            deps = set(self.baseline[tid].depends_on)
            outside = {d for d in deps if d not in PILOT_TASKS}
            self.assertTrue(outside <= {"TECH-001"}, (tid, outside))
        for tid in PILOT_TASKS:
            deps = set(self.baseline[tid].depends_on) & PILOT_TASKS
            # deps of slice tasks are part of the slice closure
            self.assertTrue(deps <= PILOT_TASKS)

        # Budget and exit criteria are explicit, machine-checked data.
        budget = profile["budget"]
        self.assertEqual(budget["max_tasks"], 4)
        self.assertEqual(budget["max_groups"], 2)
        self.assertGreaterEqual(budget["max_hours"], 4.0)
        self.assertGreaterEqual(budget["max_failed_attempts"], 0)
        exit_criteria = profile["exit_criteria"]
        for key in (
            "require_groups_active",
            "require_tasks_succeeded",
            "require_xintegr_succeeded",
            "require_deliverables_complete",
        ):
            self.assertTrue(exit_criteria[key], key)
        checks = {c["id"]: c for c in exit_criteria["checks"]}
        self.assertIn("EC-SLICE-PREREQ", checks)
        self.assertEqual(checks["EC-SLICE-PREREQ"]["kind"], "tasks_succeeded")
        self.assertIn("TECH-001", checks["EC-SLICE-PREREQ"]["targets"])
        self.assertEqual(profile["policy"]["enforcement"], "gate")
        self.assertEqual(profile["policy"]["release"], "after_pilot_passed")

    def test_deliverable_module_inference_and_validation(self):
        for value in (None, "", "M99"):
            raw = copy.deepcopy(self.plan)
            items = raw["pilot_profile"]["deliverables"]
            items[0].pop("module_id")
            if value is not None:
                items[0]["module_id"] = value
            items[1] = {"task_ids": ["UNKNOWN"]}
            normalized, errors, warnings = self._validate(raw)
            if value == "M99":
                self.assertIn("E_PILOT_DELIVERABLE_MODULE", str(errors))
                self.assertIn('"task_ids"', str(errors))
            else:
                self.assertFalse(errors, errors)
                self.assertIn("W_PILOT_DELIVERABLES_DERIVED", str(warnings))
                restored = normalized["pilot_profile"]["deliverables"]
                self.assertEqual([d["module_id"] for d in restored], ["M01", "M02"])
                self.assertEqual(restored[0]["id"], items[0]["id"])

    def test_all_deliverables_without_ownership_use_defaults(self):
        raw = copy.deepcopy(self.plan)
        raw["pilot_profile"]["deliverables"] = [{}]
        normalized, errors, _ = self._validate(raw)
        self.assertFalse(errors, errors)
        self.assertEqual(normalized["pilot_profile"]["deliverables"], self.plan["pilot_profile"]["deliverables"])

    def test_02_llm_profile_is_validated_for_closure_budget_exit_policy(self):
        base = copy.deepcopy(self.plan)
        base["source"] = "llm"

        # 1) explicit alternative slice (M03/M04) that is a valid closure is accepted as-is
        alt = copy.deepcopy(base)
        alt_modules = ["M03", "M04"]
        alt_tasks = sorted(
            t
            for m in alt["modules"]
            if m["module_id"] in alt_modules
            for t in m["task_ids"]
        )
        alt_x = sorted(
            x["node_id"]
            for x in alt["xintegr"]
            if set(x["trigger_task_ids"]) & set(alt_tasks)
        )
        self.assertEqual(alt_x, ["XINTEG-M03-M04"])
        alt_profile = copy.deepcopy(alt["pilot_profile"])
        alt_profile.update(
            {
                "pilot_id": "PILOT-M03-M04",
                "modules": alt_modules,
                "task_ids": alt_tasks,
                "interaction_path": {
                    "path_id": "PATH-M03-M04",
                    "xintegr_ids": alt_x,
                    "modules": alt_modules,
                    "task_ids": alt_tasks,
                },
                "deliverables": [{"module_id": "M03"}, {"module_id": "M04"}],
                "budget": {
                    "max_tasks": len(alt_tasks),
                    "max_groups": 2,
                    "max_hours": 40.0,
                    "max_failed_attempts": 2,
                },
                "derived_from": {"strategy": "explicit_llm"},
            }
        )
        alt["pilot_profile"] = alt_profile
        normalized, errs, _warns = self._validate(alt)
        self.assertFalse(errs, errs)
        prof = normalized["pilot_profile"]
        self.assertEqual(prof["pilot_id"], "PILOT-M03-M04")
        self.assertEqual(prof["modules"], ["M03", "M04"])
        self.assertEqual(set(prof["task_ids"]), set(alt_tasks))
        self.assertEqual(prof["interaction_path"]["xintegr_ids"], ["XINTEG-M03-M04"])
        self.assertEqual(
            {d["module_id"] for d in prof["deliverables"]}, {"M03", "M04"}
        )

        # 2) missing profile → deterministic derivation (warning, never silent failure)
        missing = copy.deepcopy(base)
        missing.pop("pilot_profile")
        normalized, errs, warns = self._validate(missing)
        self.assertFalse(errs, errs)
        self.assertIn("W_PILOT_PROFILE_DERIVED", "\n".join(warns))
        self.assertEqual(normalized["pilot_profile"]["modules"], ["M01", "M02"])

        # 3) dependency closure: a task whose prerequisite lies outside the slice is
        #    rejected (injected edge SYS-001 → NAR-002, which also drags in module M03)
        baseline2 = dict(self.baseline)
        baseline2["SYS-001"] = self.baseline["SYS-001"].model_copy(
            update={"depends_on": ["TECH-001", "NAR-002"]}
        )
        normalized2, errs2, _w = ap.validate_and_normalize(
            copy.deepcopy(base), self.bundle, baseline_graph=baseline2, source="llm"
        )
        joined = "\n".join(errs2)
        self.assertIn("E_PILOT_CLOSURE", joined)
        self.assertIn("NAR-002", joined)
        self.assertIn("E_PILOT_MODULE_COVERAGE", joined)
        self.assertIsNone(normalized2["pilot_profile"])

        # 3c) slice module whose tasks are not covered by task_ids is rejected
        bad = copy.deepcopy(base)
        bad["pilot_profile"]["modules"] = ["M01", "M02", "M03"]
        bad["pilot_profile"]["budget"]["max_groups"] = 3
        _n, errs, _w = self._validate(bad)
        self.assertIn("E_PILOT_TASK_COVERAGE", "\n".join(errs))

        # 3b) tasks from a module outside the declared slice are rejected
        bad = copy.deepcopy(base)
        bad["pilot_profile"]["modules"] = ["M01"]
        _n, errs, _w = self._validate(bad)
        joined = "\n".join(errs)
        self.assertIn("E_PILOT_TASK_SCOPE", joined)
        self.assertIn("E_PILOT_XINTEG_SCOPE", joined)

        # 4) slice tasks missing their peer task are rejected (not a closed slice)
        bad = copy.deepcopy(base)
        bad["pilot_profile"]["task_ids"] = ["NAR-001", "SYS-001", "ART-001"]
        _n, errs, _w = self._validate(bad)
        joined = "\n".join(errs)
        self.assertTrue(
            "E_PILOT_TASK_COVERAGE" in joined or "E_PILOT_CLOSURE" in joined, joined
        )

        # 5) unknown task reference is rejected
        bad = copy.deepcopy(base)
        bad["pilot_profile"]["task_ids"] = sorted(PILOT_TASKS | {"NOPE-999"})
        _n, errs, _w = self._validate(bad)
        self.assertIn("E_PILOT_TASK_UNKNOWN", "\n".join(errs))

        # 6) budget below the slice size is rejected
        bad = copy.deepcopy(base)
        bad["pilot_profile"]["budget"]["max_tasks"] = 2
        _n, errs, _w = self._validate(bad)
        self.assertIn("E_PILOT_BUDGET_TASKS", "\n".join(errs))

        # 7) exit criteria cannot be weakened (XINTEG checkpoint is mandatory here)
        bad = copy.deepcopy(base)
        bad["pilot_profile"]["exit_criteria"]["require_xintegr_succeeded"] = False
        _n, errs, _w = self._validate(bad)
        self.assertIn("E_PILOT_EXIT_CRITERIA", "\n".join(errs))

        # 8) LLM/profile output can never disable the gate itself
        bad = copy.deepcopy(base)
        bad["pilot_profile"]["policy"]["enforcement"] = "off"
        _n, errs, _w = self._validate(bad)
        self.assertIn("E_PILOT_POLICY", "\n".join(errs))

        bad = copy.deepcopy(base)
        bad["pilot_profile"]["enabled"] = False
        _n, errs, _w = self._validate(bad)
        self.assertIn("E_PILOT_DISABLED", "\n".join(errs))

    def test_03_llm_path_accepts_and_repairs_pilot_profile_and_fallback_keeps_it(self):
        # valid first try: explicit M03/M04 slice accepted, still one LLM attempt
        raw = copy.deepcopy(self.plan)
        raw["source"] = "llm"
        raw["pilot_profile"]["pilot_id"] = "PILOT-M01-M02"
        client = FakeClient([raw])
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=self.llm_cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "llm")
        self.assertEqual(result.meta["attempts"], 1)
        self.assertFalse(result.meta["errors"], result.meta["errors"])
        self.assertEqual(result.plan["pilot_profile"]["pilot_id"], "PILOT-M01-M02")
        self.assertEqual(result.plan["pilot_profile"]["modules"], ["M01", "M02"])

        # invalid pilot profile (budget too small) triggers repair, then succeeds
        bad = copy.deepcopy(raw)
        bad["pilot_profile"]["budget"]["max_tasks"] = 2
        good = copy.deepcopy(raw)
        client = FakeClient([bad, good])
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=self.llm_cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "llm_repaired")
        self.assertTrue(result.meta["repaired"])
        self.assertIn("E_PILOT_BUDGET_TASKS", "\n".join(result.meta["errors"]))
        self.assertIn("E_PILOT_BUDGET_TASKS", client.calls[1][1])
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(result.plan["pilot_profile"]["modules"], ["M01", "M02"])

        # transport failure falls back to the deterministic plan *with* a profile when explicit fallback requested
        client = FakeClient([RuntimeError("network down")])
        fb_cfg = copy.deepcopy(self.llm_cfg)
        fb_cfg["dag_architect"]["fallback"] = "deterministic"
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=fb_cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "deterministic_fallback")
        self.assertEqual(result.plan["pilot_profile"]["modules"], ["M01", "M02"])
        self.assertEqual(set(result.plan["pilot_profile"]["task_ids"]), PILOT_TASKS)

    def test_04_evaluate_gate_pure_state_machine(self):
        profile = self.plan["pilot_profile"]
        groups = _groups_from_plan(self.plan)
        pilot = build_e1_pilot_state(profile, groups)
        self.assertIsNotNone(pilot)
        self.assertEqual(pilot["pilot_group_ids"], PILOT_GROUPS)
        # This pure state-machine fixture is the compact 4-module plan (no
        # TG-INTEG-RUNTIME group), so its only expansion groups are M03/M04.
        self.assertEqual(pilot["expansion_group_ids"], EXPANSION_GROUPS)
        self.assertEqual(pilot["external_task_ids"], ["TECH-001"])
        self.assertEqual(pilot["enforcement"], "gate")
        # group entries stay untouched (manifest hash compatibility)
        self.assertNotIn("pilot", groups["TG-M01"])

        all_gids = list(groups)
        all_tids = ["TECH-001", "XINTEG-M01-M02"] + sorted(profile["task_ids"])
        kinds = {
            g: ("bootstrap" if g == "TG-BOOTSTRAP-TECH" else ("integration" if g == "TG-INTEG-RUNTIME" else "production"))
            for g in all_gids
        }
        hours = {tid: 4.0 for tid in all_tids}

        def _run(dispatch_status, task_states, attempts=None, prof=None, state=None):
            return evaluate_pilot_gate(
                prof if prof is not None else profile,
                state if state is not None else pilot,
                all_group_ids=all_gids,
                group_kinds=kinds,
                dispatched={g: {"status": s} for g, s in dispatch_status.items()},
                task_states=task_states,
                task_hours=hours,
                task_attempts=attempts or {},
            )

        pending_dispatch = {g: "PENDING" for g in all_gids}
        pending_states = {t: "PENDING" for t in all_tids}
        res = _run(pending_dispatch, pending_states)
        self.assertEqual(res["status"], PILOT_WAITING)
        self.assertFalse(res["allowed"])
        self.assertEqual(res["blocked_groups"], EXPANSION_GROUPS)
        self.assertEqual(res["expansion_groups"], EXPANSION_GROUPS)

        passed_dispatch = {g: "MILESTONE_ACTIVE" for g in all_gids}
        passed_states = {t: "SUCCEEDED" for t in all_tids}
        res = _run(passed_dispatch, passed_states)
        self.assertEqual(res["status"], PILOT_PASSED)
        self.assertTrue(res["allowed"])
        self.assertEqual(res["blocked_groups"], [])
        self.assertTrue(all(c["status"] == "passed" for c in res["checks"]))

        # a pending group (TECH_ACCEPTED, awaiting human activation) blocks expansion
        pending_dispatch = dict(passed_dispatch, **{"TG-M02": "TECH_ACCEPTED"})
        res = _run(pending_dispatch, passed_states)
        self.assertEqual(res["status"], PILOT_PENDING_APPROVAL)
        self.assertFalse(res["allowed"])

        # failed pilot group hard-blocks
        failed_dispatch = dict(passed_dispatch, **{"TG-M01": "TECH_REJECTED"})
        res = _run(failed_dispatch, passed_states)
        self.assertEqual(res["status"], "pilot_failed")
        self.assertFalse(res["allowed"])
        self.assertIn("pilot_group_failed", {r["code"] for r in res["reasons"]})

        # XINTEG not yet verified → exit criteria unmet
        res = _run(passed_dispatch, dict(passed_states, **{"XINTEG-M01-M02": "PENDING"}))
        self.assertEqual(res["status"], "pilot_exit_criteria_unmet")
        self.assertIn("EC-PILOT-XINTEG", {r.get("check_id") for r in res["reasons"]})

        # external prerequisite not done → exit criteria unmet
        res = _run(passed_dispatch, dict(passed_states, **{"TECH-001": "PENDING"}))
        self.assertEqual(res["status"], "pilot_exit_criteria_unmet")
        self.assertIn("EC-SLICE-PREREQ", {r.get("check_id") for r in res["reasons"]})

        # budget: max_tasks / max_groups enforced by the same evaluator
        too_few_tasks = copy.deepcopy(profile)
        too_few_tasks["budget"]["max_tasks"] = 3
        res = _run(passed_dispatch, passed_states, prof=too_few_tasks)
        self.assertEqual(res["status"], "pilot_budget_exceeded")
        self.assertIn("budget.max_tasks", {r.get("budget") for r in res["reasons"]})
        self.assertFalse(res["allowed"])

        too_few_groups = copy.deepcopy(profile)
        too_few_groups["budget"]["max_groups"] = 1
        res = _run(passed_dispatch, passed_states, prof=too_few_groups)
        self.assertEqual(res["status"], "pilot_budget_exceeded")
        self.assertIn("budget.max_groups", {r.get("budget") for r in res["reasons"]})

        # retries consume budget: exceeded hours / failed attempts block release
        res = _run(passed_dispatch, passed_states, attempts={"SYS-001": 5})
        self.assertEqual(res["status"], "pilot_budget_exceeded")
        self.assertIn("budget.max_hours", {r.get("budget") for r in res["reasons"]})

        # policy=off in plan state (operator switch) → gate disabled, allowed
        off_pilot = build_e1_pilot_state(profile, groups, gate_mode="off")
        self.assertEqual(off_pilot["enforcement"], "off")
        res = _run(pending_dispatch, pending_states, state=off_pilot)
        self.assertEqual(res["status"], PILOT_GATE_DISABLED)
        self.assertTrue(res["allowed"])

        # no profile / legacy plan → disabled and allowed
        res = evaluate_pilot_gate(
            None,
            None,
            all_group_ids=all_gids,
            group_kinds=kinds,
            dispatched={g: {"status": s} for g, s in pending_dispatch.items()},
            task_states=pending_states,
            task_hours=hours,
        )
        self.assertEqual(res["status"], PILOT_GATE_DISABLED)
        self.assertTrue(res["allowed"])


# ---------------------------------------------------------------------------
# 2. Real acceptance path: L3 mock → L2 receive → human activation → release
# ---------------------------------------------------------------------------


class PilotGateEndToEndTests(unittest.TestCase):
    """Plan → dispatch → real mock acceptance → gate release, with 2 production modules."""

    def test_01_pilot_artifacts_are_accepted_then_expansion_is_released(self):
        tmp = Path(tempfile.mkdtemp(prefix="rjgc_r02_e2e_"))
        self.addCleanup(force_rmtree, tmp)
        try:
            engine, project_id, channel, spec = _new_engine(tmp)
            engine.apply_gate_decision(project_id, "G1", {"option": "confirm"})

            gate0 = engine.get_pilot_gate(project_id)
            self.assertEqual(gate0["status"], "waiting_pilot")
            self.assertFalse(gate0["allowed"])
            self.assertEqual(gate0["pilot_groups"], PILOT_GROUPS)
            self.assertEqual(gate0["expansion_groups"], ALL_EXPANSION_GROUPS)
            self.assertEqual(gate0["blocked_groups"], ALL_EXPANSION_GROUPS)

            first = engine.dispatch_ready_groups(project_id)
            self.assertEqual(first["dispatched_groups"], ["TG-BOOTSTRAP-TECH"])

            boot = _deliver_with_l3_mock(
                engine, channel, project_id, spec, "TG-BOOTSTRAP-TECH"
            )
            self.assertEqual(boot["verdict"], "TECH_ACCEPTED", boot)
            activated = engine.activate_milestone(project_id, "TG-BOOTSTRAP-TECH")
            self.assertEqual(activated["status"], "MILESTONE_ACTIVE")

            # Expansion cannot be granted through the normal dispatch entry, even when
            # explicitly requested by group_id, while the pilot is not passed.
            denied = engine.dispatch_ready_groups(project_id, group_id="TG-M03")
            self.assertEqual(denied["dispatched_groups"], [])
            self.assertEqual(denied.get("status"), "waiting_pilot")
            self.assertIn("TG-M03", denied.get("blocked_groups") or [])
            self.assertNotIn("TG-M03", (engine.get_execution_overview(project_id).get("dispatched") or {}))

            second = engine.dispatch_ready_groups(project_id)
            self.assertEqual(second["dispatched_groups"], PILOT_GROUPS)
            self.assertEqual(second.get("status"), "waiting_pilot")

            # --- pilot group 1: real artifacts, L2 accept, human milestone activation ---
            rec1 = _deliver_with_l3_mock(engine, channel, project_id, spec, "TG-M01")
            self.assertEqual(rec1["verdict"], "TECH_ACCEPTED", rec1)
            ms1 = engine.activate_milestone(project_id, "TG-M01")
            self.assertEqual(ms1["status"], "MILESTONE_ACTIVE")
            gate1 = engine.get_pilot_gate(project_id)
            self.assertEqual(gate1["status"], PILOT_WAITING)
            self.assertFalse(gate1["allowed"])
            denied1 = engine.dispatch_ready_groups(project_id, group_id="TG-M04")
            self.assertEqual(denied1["dispatched_groups"], [])
            self.assertEqual(denied1.get("status"), "waiting_pilot")

            # --- pilot group 2: artifacts accepted, but human activation still pending ---
            rec2 = _deliver_with_l3_mock(engine, channel, project_id, spec, "TG-M02")
            self.assertEqual(rec2["verdict"], "TECH_ACCEPTED", rec2)
            gate2 = engine.get_pilot_gate(project_id)
            self.assertEqual(gate2["status"], PILOT_PENDING_APPROVAL)
            self.assertFalse(gate2["allowed"])
            self.assertEqual(gate2["pilot_groups"], PILOT_GROUPS)
            denied2 = engine.dispatch_ready_groups(project_id, group_id="TG-M03")
            self.assertEqual(denied2["dispatched_groups"], [])
            self.assertEqual(denied2.get("status"), PILOT_PENDING_APPROVAL)

            ms2 = engine.activate_milestone(project_id, "TG-M02")
            self.assertEqual(ms2["status"], "MILESTONE_ACTIVE")
            gate3 = engine.get_pilot_gate(project_id)
            self.assertEqual(gate3["status"], PILOT_PASSED)
            self.assertTrue(gate3["allowed"])
            self.assertEqual(gate3["blocked_groups"], [])
            self.assertTrue(all(c["status"] == "passed" for c in gate3["checks"]))

            # load-bearing tasks really succeeded; XINTEG checkpoint satisfied; QA-FINAL not yet
            session = engine.get_session(project_id)
            for tid in sorted(PILOT_TASKS):
                self.assertEqual(session.tasks[tid].state, TaskStatus.SUCCEEDED, tid)
            self.assertEqual(session.tasks["XINTEG-M01-M02"].state, TaskStatus.SUCCEEDED)
            self.assertEqual(session.tasks["QA-FINAL"].state, TaskStatus.PENDING)

            # pilot passed → expansion groups are released by dependency through the gate
            third = engine.dispatch_ready_groups(project_id)
            self.assertEqual(third["dispatched_groups"], EXPANSION_GROUPS)
            self.assertIsNone(third.get("status"))
            self.assertFalse(third.get("blocked_groups"))

            # --- topology projection carries the slice boundary and gate state ---
            topo = _topology(engine, project_id)
            arch_view = topo["architecture"]
            self.assertEqual(arch_view["schema_version"], "arch-view/v1")
            stats = arch_view["stats"]
            self.assertEqual(stats["modules_total"], 4)
            self.assertEqual(stats["tasks_total"], 8)
            self.assertEqual(stats["xintegr_total"], 2)
            self.assertEqual(stats["cross_link_count"], 6)
            pilot = arch_view["pilot"]
            self.assertEqual(pilot["schema_version"], "pilot-view/v1")
            self.assertEqual(pilot["status"], PILOT_PASSED)
            self.assertEqual(pilot["phase"], PILOT_PASSED)
            self.assertTrue(pilot["allowed"])
            self.assertEqual(pilot["pilot_group_ids"], PILOT_GROUPS)
            self.assertEqual(pilot["expansion_group_ids"], ALL_EXPANSION_GROUPS)
            self.assertEqual(pilot["pilot_module_ids"], ["M01", "M02"])
            self.assertTrue(pilot["interaction_path"])
            self.assertTrue(pilot["deliverables"])
            self.assertTrue(pilot["exit_criteria"])
            self.assertEqual(pilot["budget"]["max_tasks"], 4)
            self.assertEqual(pilot["budget"]["used_tasks"], 4)

            roles = {g["group_id"]: g.get("pilot_role") for g in topo["groups"]}
            self.assertEqual(
                roles,
                {
                    "TG-BOOTSTRAP-TECH": "bootstrap",
                    "TG-M01": "pilot",
                    "TG-M02": "pilot",
                    "TG-M03": "expansion",
                    "TG-M04": "expansion",
                    "TG-INTEG-RUNTIME": "expansion",
                },
            )
            bootstrap_group = next(g for g in topo["groups"] if g["group_id"] == "TG-BOOTSTRAP-TECH")
            self.assertEqual(bootstrap_group["pilot_role"], "bootstrap")
            self.assertFalse(bootstrap_group["pilot"])
            module_roles = {
                m["module_id"]: m.get("pilot_role") for m in arch_view["modules"]
            }
            self.assertEqual(
                module_roles, {"M01": "pilot", "M02": "pilot", "M03": "expansion", "M04": "expansion"}
            )
        finally:
            force_rmtree(tmp)


# ---------------------------------------------------------------------------
# 3. Gate stop states through the real engine dispatch entry (deterministic state)
# ---------------------------------------------------------------------------


class PilotGateDispatchTests(unittest.TestCase):
    """Failure / pending / exit-criteria / budget states stop expansion at dispatch."""

    def _tmp(self, name: str) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix=f"rjgc_r02_{name}_"))
        self.addCleanup(force_rmtree, tmp)
        return tmp

    def _assert_stopped(self, engine, project_id, status: str, group_id: str | None = None):
        res = engine.dispatch_ready_groups(project_id, group_id=group_id) if group_id else engine.dispatch_ready_groups(project_id)
        dispatched = res.get("dispatched_groups") or []
        # Expansion groups must never be authorized while the pilot is not passed.
        # (The gate may still re-dispatch a rejected *pilot* group for rework.)
        self.assertFalse([g for g in dispatched if g in ALL_EXPANSION_GROUPS], res)
        if group_id in ALL_EXPANSION_GROUPS:
            self.assertEqual(dispatched, [], res)
        if group_id is None:
            self.assertTrue(set(dispatched) <= set(PILOT_GROUPS), res)
        self.assertEqual(res.get("status"), status, res)
        self.assertIn("TG-M03", res.get("blocked_groups") or [], res)
        self.assertFalse(res.get("pilot_gate", {}).get("allowed", True))
        state, _session = _pilot_state(engine, project_id)
        for gid in ALL_EXPANSION_GROUPS:
            self.assertNotIn(gid, state.get("dispatched") or {}, gid)
        return res

    def test_01_rejected_pilot_blocks_expansion(self):
        engine, project_id, _ch, _spec = _prepare_pilot_dispatched(self._tmp("rejected"))

        # TG-M01 rejected (failed) while TG-M02 is already active: still blocked.
        _fake_complete_group(
            engine,
            project_id,
            "TG-M01",
            status="TECH_REJECTED",
            task_states={"NAR-001": TaskStatus.FAILED, "SYS-001": TaskStatus.FAILED},
        )
        _fake_complete_group(
            engine,
            project_id,
            "TG-M02",
            task_states={"ART-001": TaskStatus.SUCCEEDED, "AUD-001": TaskStatus.SUCCEEDED},
        )
        gate = engine.get_pilot_gate(project_id)
        self.assertEqual(gate["status"], "pilot_failed")
        self.assertFalse(gate["allowed"])
        self.assertEqual(gate["blocked_groups"], ALL_EXPANSION_GROUPS)
        self.assertIn("pilot_group_failed", {r["code"] for r in gate["reasons"]})
        self.assertIn("TG-M01", gate["reasons"][0].get("group_id", ""))

        self._assert_stopped(engine, project_id, "pilot_failed", group_id="TG-M03")
        self._assert_stopped(engine, project_id, "pilot_failed", group_id="TG-M04")

        topo = _topology(engine, project_id)
        pilot = topo["architecture"]["pilot"]
        self.assertEqual(pilot["status"], "pilot_failed")
        self.assertFalse(pilot["allowed"])
        roles = {g["group_id"]: g.get("pilot_role") for g in topo["groups"]}
        self.assertEqual(roles["TG-M01"], "pilot")
        self.assertEqual(roles["TG-M03"], "expansion")

        # A rejected pilot group may be re-dispatched for rework through the normal
        # entry, but expansion groups stay locked alongside it.
        retry = self._assert_stopped(engine, project_id, "pilot_failed")
        self.assertEqual(retry["dispatched_groups"], ["TG-M01"])

    def test_02_pending_approval_and_exit_criteria_block_until_fully_passed(self):
        engine, project_id, _ch, _spec = _prepare_pilot_dispatched(self._tmp("pending"))

        all_ok_tasks = {
            "NAR-001": TaskStatus.SUCCEEDED,
            "SYS-001": TaskStatus.SUCCEEDED,
            "ART-001": TaskStatus.SUCCEEDED,
            "AUD-001": TaskStatus.SUCCEEDED,
            "XINTEG-M01-M02": TaskStatus.SUCCEEDED,
        }

        # Both groups technically accepted (TECH_ACCEPTED) and XINTEG done, but the
        # human milestone activation is still pending → expansion stays blocked.
        for gid in PILOT_GROUPS:
            _fake_complete_group(
                engine, project_id, gid, status="TECH_ACCEPTED", task_states=all_ok_tasks
            )
        gate = engine.get_pilot_gate(project_id)
        self.assertEqual(gate["status"], PILOT_PENDING_APPROVAL)
        self.assertFalse(gate["allowed"])
        self._assert_stopped(engine, project_id, PILOT_PENDING_APPROVAL)
        self._assert_stopped(engine, project_id, PILOT_PENDING_APPROVAL, group_id="TG-M03")

        # Activated, but the XINTEG cross-module checkpoint is not verified yet →
        # exit criteria unmet ⇒ still blocked even though every group is active.
        for gid in PILOT_GROUPS:
            _fake_complete_group(
                engine,
                project_id,
                gid,
                status="MILESTONE_ACTIVE",
                task_states=dict(all_ok_tasks, **{"XINTEG-M01-M02": TaskStatus.PENDING}),
            )
        gate = engine.get_pilot_gate(project_id)
        self.assertEqual(gate["status"], "pilot_exit_criteria_unmet")
        self.assertFalse(gate["allowed"])
        self.assertIn("EC-PILOT-XINTEG", {r.get("check_id") for r in gate["reasons"]})
        self._assert_stopped(engine, project_id, "pilot_exit_criteria_unmet")
        self._assert_stopped(engine, project_id, "pilot_exit_criteria_unmet", group_id="TG-M04")

        # XINTEG verified → pilot passed → expansion released by dependency.
        state, session = _pilot_state(engine, project_id)
        session.tasks["XINTEG-M01-M02"].state = TaskStatus.SUCCEEDED
        engine.store.save_session(session)

        gate = engine.get_pilot_gate(project_id)
        self.assertEqual(gate["status"], PILOT_PASSED)
        self.assertTrue(gate["allowed"])
        released = engine.dispatch_ready_groups(project_id)
        self.assertEqual(released["dispatched_groups"], EXPANSION_GROUPS)
        self.assertIsNone(released.get("status"))

        # Once expansion groups are dispatched, the gate reports them as authorized
        # (they are no longer in blocked_groups), still passed.
        state, _session = _pilot_state(engine, project_id)
        for gid in EXPANSION_GROUPS:
            self.assertIn(gid, state["dispatched"])

    def test_03_over_budget_pilot_blocks_expansion(self):
        engine, project_id, _ch, _spec = _prepare_pilot_dispatched(self._tmp("budget"))

        all_ok_tasks = {
            "NAR-001": TaskStatus.SUCCEEDED,
            "SYS-001": TaskStatus.SUCCEEDED,
            "ART-001": TaskStatus.SUCCEEDED,
            "AUD-001": TaskStatus.SUCCEEDED,
            "XINTEG-M01-M02": TaskStatus.SUCCEEDED,
        }
        # Everything is active/verified, but retries blew the slice budget.
        for gid in PILOT_GROUPS:
            _fake_complete_group(
                engine,
                project_id,
                gid,
                status="MILESTONE_ACTIVE",
                task_states=all_ok_tasks,
                attempts={"SYS-001": 2},
            )
        gate = engine.get_pilot_gate(project_id)
        self.assertEqual(gate["status"], "pilot_budget_exceeded")
        self.assertFalse(gate["allowed"])
        check_ids = {r.get("budget") for r in gate["reasons"]}
        self.assertIn("budget.max_hours", check_ids)
        self.assertIn("budget.max_failed_attempts", check_ids)
        self.assertTrue(gate["budget"]["used_hours"] > gate["budget"]["max_hours"])
        self._assert_stopped(engine, project_id, "pilot_budget_exceeded", group_id="TG-M03")
        self._assert_stopped(engine, project_id, "pilot_budget_exceeded")

        # attempts back within budget → gate passes, expansion released
        session = engine.get_session(project_id)
        session.tasks["SYS-001"].attempts_failed = 0
        engine.store.save_session(session)
        gate = engine.get_pilot_gate(project_id)
        self.assertEqual(gate["status"], PILOT_PASSED)
        self.assertTrue(gate["allowed"])
        released = engine.dispatch_ready_groups(project_id)
        self.assertEqual(released["dispatched_groups"], EXPANSION_GROUPS)

    def test_04_failed_task_blocks_even_when_groups_active(self):
        engine, project_id, _ch, _spec = _prepare_pilot_dispatched(self._tmp("failedtask"))
        for gid in PILOT_GROUPS:
            _fake_complete_group(
                engine,
                project_id,
                gid,
                status="MILESTONE_ACTIVE",
                task_states={
                    "NAR-001": TaskStatus.SUCCEEDED,
                    "SYS-001": TaskStatus.SUCCEEDED,
                    "ART-001": TaskStatus.SUCCEEDED,
                    "AUD-001": TaskStatus.FAILED,
                    "XINTEG-M01-M02": TaskStatus.SUCCEEDED,
                },
            )
        gate = engine.get_pilot_gate(project_id)
        self.assertEqual(gate["status"], "pilot_failed")
        self.assertFalse(gate["allowed"])
        self._assert_stopped(engine, project_id, "pilot_failed")
        self._assert_stopped(engine, project_id, "pilot_failed", group_id="TG-M03")


# ---------------------------------------------------------------------------
# 4. Opt-out + legacy compatibility
# ---------------------------------------------------------------------------


class PilotGateCompatibilityTests(unittest.TestCase):
    def test_01_operator_opt_out_disables_gate_but_keeps_profile(self):
        tmp = Path(tempfile.mkdtemp(prefix="rjgc_r02_off_"))
        self.addCleanup(force_rmtree, tmp)
        try:
            dag = dict(ARCH_DAG, pilot_gate="off")
            engine, project_id, _channel, _spec = _new_engine(tmp, dag_architect=dag)
            engine.apply_gate_decision(project_id, "G1", {"option": "confirm"})
            gate = engine.get_pilot_gate(project_id)
            self.assertEqual(gate["status"], PILOT_GATE_DISABLED)
            self.assertTrue(gate["allowed"])

            state, _session, _bundle = _e1_state(engine, project_id)
            self.assertEqual(state["plan"]["pilot"]["enforcement"], "off")
            self.assertIsNotNone(engine.get_architecture(project_id)["plan"]["pilot_profile"])

            first = engine.dispatch_ready_groups(project_id)
            self.assertEqual(first["dispatched_groups"], ["TG-BOOTSTRAP-TECH"])
            _fake_complete_group(
                engine,
                project_id,
                "TG-BOOTSTRAP-TECH",
                task_states={"TECH-001": TaskStatus.SUCCEEDED},
            )
            # gate off: all production groups are released after bootstrap without
            # waiting for any pilot acceptance.
            res = engine.dispatch_ready_groups(project_id)
            self.assertEqual(
                sorted(res["dispatched_groups"]),
                ["TG-M01", "TG-M02", "TG-M03", "TG-M04"],
            )
            self.assertEqual(len(res["dispatched_groups"]), 4)
            self.assertIsNone(res.get("status"))
        finally:
            force_rmtree(tmp)

    def test_02_legacy_project_without_architecture_profile_unchanged(self):
        tmp = Path(tempfile.mkdtemp(prefix="rjgc_r02_legacy_"))
        self.addCleanup(force_rmtree, tmp)
        try:
            engine, project_id, _channel, _spec = _new_engine(
                tmp, dag_architect={"enabled": False, "mode": "off"}
            )
            engine.apply_gate_decision(project_id, "G1", {"option": "confirm"})
            gate = engine.get_pilot_gate(project_id)
            self.assertEqual(gate["status"], PILOT_GATE_DISABLED)
            self.assertTrue(gate["allowed"])

            state, _session, _bundle = _e1_state(engine, project_id)
            self.assertNotIn("pilot", state["plan"])
            self.assertNotEqual(state["plan"].get("schema_version"), "e1-plan/v3")

            first = engine.dispatch_ready_groups(project_id)
            self.assertEqual(first["dispatched_groups"], ["TG-BOOTSTRAP-TECH"])
            _fake_complete_group(
                engine,
                project_id,
                "TG-BOOTSTRAP-TECH",
                task_states={"TECH-001": TaskStatus.SUCCEEDED},
            )
            second = engine.dispatch_ready_groups(project_id)
            self.assertTrue(second["dispatched_groups"])
            self.assertNotIn("TG-M01", second["dispatched_groups"])
            self.assertIsNone(second.get("status"))
            self.assertFalse(second.get("blocked_groups"))

            # topology keeps the pre-R-02 shape: no pilot projection and no role markers
            topo = _topology(engine, project_id)
            self.assertIsNone(topo["architecture"].get("pilot"))
            for group in topo["groups"]:
                self.assertNotIn("pilot_role", group)
                self.assertNotIn("pilot", group)
            for module in topo["architecture"].get("modules") or []:
                self.assertNotIn("pilot_role", module)
        finally:
            force_rmtree(tmp)


if __name__ == "__main__":
    unittest.main()

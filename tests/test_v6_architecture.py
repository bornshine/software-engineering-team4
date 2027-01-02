"""v6 tests: LLM-guided module architecture planning, compilation, E1 grouping,
topology projection, descoping wiring and the delegated delivery directive.

All offline: the LLM path is exercised through an injected fake client so the
repair/fallback protocol is deterministic; the engine path runs in mock mode.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

from orchestrator import architecture_planner as ap
from orchestrator.architecture_compiler import (
    architecture_fingerprint,
    compile_architecture,
    xintegr_node_ids,
)
from orchestrator.delegation_contract import (
    DELEGATION_CAPABILITIES,
    DELIVERY_DIRECTIVE_SCHEMA,
    MERGE_AUDIT_RECEIPT_SCHEMA,
)
from orchestrator.dag_builder import build_task_graph
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.topology import build_project_topology
from se_contracts.handoff import load_handoff_bundle
from se_contracts.integ_runtime_contract import TASK_ID as RUNTIME_INTEG_TASK_ID
from se_contracts.schemas import OrchestratorError, TaskKind, TaskStatus
from se_contracts.state_owner import force_rmtree

FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"
TECH = "TECH-001"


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


def _coarse_plan(plan: dict) -> dict:
    """Merge each GDD's two modules back into one coarse module (the anti-pattern)."""
    by_id = {m["module_id"]: m for m in plan["modules"]}
    old_to_new = {"M01": "M01", "M02": "M01", "M03": "M02", "M04": "M02"}
    modules = []
    for new_id, old_ids, gdd, title in (
        ("M01", ("M01", "M02"), "GDD-M01", "整个叙事与美术模块"),
        ("M02", ("M03", "M04"), "GDD-M02", "整个玩法模块"),
    ):
        base = copy.deepcopy(by_id[old_ids[0]])
        base["module_id"] = new_id
        base["title"] = title
        base["gdd_ref"] = gdd
        base["task_ids"] = sorted(t for oid in old_ids for t in by_id[oid]["task_ids"])
        base["depends_on"] = []
        modules.append(base)
    tasks = []
    for t in plan["tasks"]:
        nt = copy.deepcopy(t)
        nt["module_id"] = old_to_new[t["module_id"]]
        tasks.append(nt)
    return {
        "strategy_summary": "按 GDD 粗分为两个大模块。",
        "modules": modules,
        "tasks": tasks,
        "cross_links": [],
        "xintegr": [],
        "arbitration": [],
        "risks": [],
    }


class ArchitecturePlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = load_handoff_bundle(FIXTURE_V2)
        graph = build_task_graph(cls.bundle)
        cls.baseline = {t.task_id: t for t in graph.tasks}
        cls.plan0 = ap.deterministic_plan(cls.bundle, cls.baseline)
        cls.context = ap.build_arch_context(cls.bundle, cls.baseline)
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

    def test_deterministic_plan_has_modules_subtasks_and_relations(self):
        plan = self.plan0
        self.assertEqual(plan["source"], "deterministic")
        self.assertEqual([m["module_id"] for m in plan["modules"]], ["M01", "M02", "M03", "M04"])
        # Every production task is covered exactly once, with micro-steps and acceptance focus.
        covered = [tid for m in plan["modules"] for tid in m["task_ids"]]
        production = {t.task_id for t in self.baseline.values() if t.kind in (
            TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)} - {RUNTIME_INTEG_TASK_ID}
        self.assertEqual(set(covered), production)
        self.assertEqual(len(covered), len(set(covered)))
        self.assertGreaterEqual(len(plan["modules"]), ap.min_modules_for(self.context))
        for m in plan["modules"]:
            self.assertGreaterEqual(len(m["task_ids"]), 2, m["module_id"])
        for t in plan["tasks"]:
            self.assertGreaterEqual(len(t["substeps"]), 2, t["task_id"])
            self.assertTrue(t["acceptance_focus"], t["task_id"])
            self.assertTrue(t["module_id"])
        # Relations: soft cross-links and cross-module integration checkpoints exist, and the
        # checkpoint trigger set is derived from the concrete cross-module links.
        self.assertGreaterEqual(len(plan["cross_links"]), 2)
        for link in plan["cross_links"]:
            self.assertIn(link["from_task"], production)
            self.assertIn(link["to_task"], production)
            self.assertNotEqual(link["from_task"], link["to_task"])
        self.assertEqual({x["node_id"] for x in plan["xintegr"]}, {"XINTEG-M01-M02", "XINTEG-M03-M04"})
        for x in plan["xintegr"]:
            self.assertGreaterEqual(len(x["module_ids"]), 2)
            self.assertTrue(x["trigger_task_ids"])
            self.assertTrue(x["checks"])

    def test_valid_llm_plan_first_try(self):
        raw = copy.deepcopy(self.plan0)
        raw["source"] = "llm"
        client = FakeClient([raw])
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=self.llm_cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "llm")
        self.assertEqual(result.meta["attempts"], 1)
        self.assertFalse(result.meta["repaired"])
        self.assertFalse(result.meta["errors"])
        self.assertEqual(result.plan["source"], "llm")
        self.assertIsNone(result.plan.get("fallback_reason"))
        self.assertEqual(len(client.calls), 1)
        # Prompt carries the GDD/task context the planner needs.
        sys_prompt, user_prompt, _ = client.calls[0]
        self.assertIn("模块", sys_prompt + user_prompt)
        self.assertIn("GDD-M01", user_prompt + json.dumps(result.plan, ensure_ascii=False))

    def test_coarse_plan_is_rejected_by_granularity_gates(self):
        coarse = _coarse_plan(self.plan0)
        normalized, errs, _warns = ap.validate_and_normalize(
            coarse, self.bundle, self.baseline, source="llm"
        )
        self.assertFalse(errs, errs)  # structurally acceptable, but...
        quality = ap.llm_quality_errors(normalized, self.context)
        joined = "\n".join(quality)
        self.assertIn("E_TOO_COARSE", joined)
        self.assertIn("E_GDD_NOT_SPLIT", joined)

    def test_llm_plan_repaired_after_coarse_rejection(self):
        coarse = _coarse_plan(self.plan0)
        good = copy.deepcopy(self.plan0)
        good["source"] = "llm"
        client = FakeClient([coarse, good])
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=self.llm_cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "llm_repaired")
        self.assertTrue(result.meta["repaired"])
        self.assertEqual(result.meta["attempts"], 2)
        self.assertEqual(len(client.calls), 2)
        # Round 1 errors were fed back into the repair prompt.
        self.assertIn("E_TOO_COARSE", client.calls[1][1])
        self.assertTrue(result.meta["errors"])
        self.assertEqual(result.plan["source"], "llm_repaired")
        self.assertEqual(len(result.plan["modules"]), 4)
        self.assertIsNone(result.plan.get("fallback_reason"))

    def test_llm_always_coarse_falls_back_to_deterministic(self):
        coarse = _coarse_plan(self.plan0)
        client = FakeClient([coarse, copy.deepcopy(coarse)])
        cfg = copy.deepcopy(self.llm_cfg)
        cfg["dag_architect"]["fallback"] = "deterministic"
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "deterministic_fallback")
        self.assertEqual(result.meta["source"], "deterministic_fallback")
        self.assertEqual(result.meta["attempts"], 2)
        self.assertIn("llm_validation_failed", result.meta["fallback_reason"])
        self.assertIn("E_TOO_COARSE", result.meta["fallback_reason"])
        self.assertEqual(result.plan["source"], "deterministic_fallback")
        self.assertEqual([m["module_id"] for m in result.plan["modules"]], ["M01", "M02", "M03", "M04"])

    def test_wrong_module_and_omitted_task_are_deterministically_repaired(self):
        raw = copy.deepcopy(self.plan0)
        raw.pop("pilot_profile", None)
        mod_gdd = {m["module_id"]: m["gdd_ref"] for m in raw["modules"]}
        wrong = next(t for t in raw["tasks"] if t["kind"] != "TECH")
        wrong_gdd = mod_gdd[wrong["module_id"]]
        wrong["module_id"] = next(mid for mid, gdd in mod_gdd.items() if gdd != wrong_gdd)
        omitted = next(
            t for t in raw["tasks"]
            if t["task_id"] != wrong["task_id"] and t["kind"] != "TECH"
        )
        raw["tasks"].remove(omitted)
        normalized, errs, warns = ap.validate_and_normalize(
            raw, self.bundle, self.baseline, source="llm"
        )
        self.assertFalse(errs, errs)
        joined_warns = "\n".join(warns)
        self.assertIn("W_TASK_MODULE_RELOCATED", joined_warns)
        self.assertIn("W_COVERAGE_AUTOFILL", joined_warns)
        final_tasks = {t["task_id"]: t for t in normalized["tasks"]}
        self.assertEqual(final_tasks[wrong["task_id"]]["module_id"],
                         next(m["module_id"] for m in normalized["modules"]
                              if m["gdd_ref"] == wrong_gdd))
        self.assertIn(omitted["task_id"], final_tasks)
        self.assertGreaterEqual(len(final_tasks[omitted["task_id"]]["substeps"]), 2)
        self.assertTrue(final_tasks[omitted["task_id"]]["acceptance_focus"])

    def test_oversized_module_is_split_without_losing_tasks(self):
        modules = [{
            "module_id": "M01-A",
            "title": "跨工种实现",
            "gdd_ref": "GDD-M01",
            "task_ids": [f"T{i:02d}" for i in range(8)],
        }]
        tasks = [
            {"task_id": f"T{i:02d}", "kind": "SYS" if i < 5 else "NAR", "module_id": "M01-A"}
            for i in range(8)
        ]
        result, warnings = ap._split_oversized_modules(modules, tasks)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["module_id"], "M01-A")
        self.assertTrue(all(len(m["task_ids"]) <= 6 for m in result))
        flattened = [t for m in result for t in m["task_ids"]]
        self.assertEqual(sorted(flattened), [f"T{i:02d}" for i in range(8)])
        self.assertEqual(len(set(flattened)), 8)
        self.assertEqual(len({m["module_id"] for m in result}), 2)
        for task in tasks:
            owner = next(m for m in result if task["task_id"] in m["task_ids"])
            self.assertEqual(task["module_id"], owner["module_id"])
        self.assertTrue(any("W_MODULE_SPLIT" in w for w in warnings))
        self.assertEqual({next(m["module_id"] for m in result if f"T{i:02d}" in m["task_ids"]) for i in range(6)}, {"M01-A"})
        self.assertEqual({next(m["module_id"] for m in result if f"T{i:02d}" in m["task_ids"]) for i in range(6, 8)}, {"M01-A-2"})

    def test_invalid_pilot_profile_is_derived_on_repair_round(self):
        raw = copy.deepcopy(self.plan0)
        raw["source"] = "llm"
        raw["pilot_profile"]["modules"] = ["M01"]
        client = FakeClient([copy.deepcopy(raw), copy.deepcopy(raw)])
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=self.llm_cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "llm_repaired")
        self.assertTrue(result.meta["repaired"])
        self.assertEqual(result.meta["attempts"], 2)
        self.assertIn("W_PILOT_REPAIR_DERIVED", "\n".join(result.meta["warnings"]))
        self.assertIsInstance(result.plan["pilot_profile"], dict)
        self.assertTrue(result.plan["pilot_profile"].get("modules"))

    def test_llm_exception_falls_back(self):
        client = FakeClient([RuntimeError("network down")])
        cfg = copy.deepcopy(self.llm_cfg)
        cfg["dag_architect"]["fallback"] = "deterministic"
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "deterministic_fallback")
        self.assertIn("E_LLM_CALL", "\n".join(result.meta["errors"]))
        self.assertEqual(len(result.plan["modules"]), 4)

    def test_llm_transport_error_does_not_burn_repair_rounds(self):
        # A dead gateway / timeout is not fixable by a repair prompt: fail over after the
        # first call instead of retrying 1 + max_repair_rounds times.
        cfg = copy.deepcopy(self.llm_cfg)
        cfg["dag_architect"]["max_repair_rounds"] = 3
        cfg["dag_architect"]["fallback"] = "deterministic"
        client = FakeClient([TimeoutError("timed out")])
        result = ap.plan_architecture(
            self.bundle, self.baseline, config=cfg, client=client, is_mock=False
        )
        self.assertEqual(result.source, "deterministic_fallback")
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(result.meta["attempts"], 1)
        self.assertTrue(result.meta["fallback_reason"].startswith("llm_call_failed"))
        self.assertIn("timed out", "\n".join(result.meta["errors"]))

    def test_missing_api_key_falls_back_without_calling_llm(self):
        cfg = {"dag_architect": {
            "enabled": True, "mode": "api", "provider": "fake", "model": "fake-arch",
            "api_key_env": "RJGC_TEST_MISSING_ARCH_KEY_DOES_NOT_EXIST", "max_repair_rounds": 0,
            "fallback": "deterministic",
        }}
        old = os.environ.pop("RJGC_TEST_MISSING_ARCH_KEY_DOES_NOT_EXIST", None)
        try:
            result = ap.plan_architecture(self.bundle, self.baseline, config=cfg, client=None, is_mock=False)
        finally:
            if old is not None:
                os.environ["RJGC_TEST_MISSING_ARCH_KEY_DOES_NOT_EXIST"] = old
        self.assertEqual(result.source, "deterministic_fallback")
        self.assertIn("llm_unavailable", result.meta["fallback_reason"])
        self.assertEqual(result.meta["attempts"], 0)

    def test_magpie_provider_without_env_key_builds_client(self):
        cfg = {"dag_architect": {
            "enabled": True, "mode": "api", "provider": "magpie", "model": "auto/deepseek-v4.1-flash",
            "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "max_repair_rounds": 0,
            "fallback": "deterministic",
        }}
        old = os.environ.pop("MAGPIE_API_KEY", None)
        built = {}

        class _BoomClient:
            def call_json(self, *args, **kwargs):
                raise RuntimeError("stop after client build")

        def _fake_build(c):
            built["cfg"] = dict(c)
            return _BoomClient()

        try:
            with patch.object(ap, "_build_client", side_effect=_fake_build):
                result = ap.plan_architecture(self.bundle, self.baseline, config=cfg, client=None, is_mock=False)
        finally:
            if old is not None:
                os.environ["MAGPIE_API_KEY"] = old
        self.assertIn("cfg", built)
        self.assertNotIn("llm_unavailable", result.meta.get("fallback_reason") or "")
        self.assertEqual(result.meta["attempts"], 1)

    def test_mock_mode_and_disabled_mode_use_deterministic(self):
        off_cfg = {"dag_architect": {"enabled": False, "mode": "off"}}
        res_off = ap.plan_architecture(self.bundle, self.baseline, config=off_cfg, is_mock=True)
        self.assertEqual(res_off.source, "deterministic")
        res_mock = ap.plan_architecture(self.bundle, self.baseline, config=self.llm_cfg, is_mock=True)
        self.assertEqual(res_mock.source, "deterministic")
        self.assertEqual(res_mock.meta["fallback_reason"], "mock_mode")

    def test_architecture_directive_is_sliced_per_group(self):
        full = ap.plan_architecture(self.bundle, self.baseline, config={"dag_architect": {"enabled": False, "mode": "off"}}).plan
        directive = ap.build_architecture_directive(full, ["NAR-001", "SYS-001"])
        self.assertEqual({t["task_id"] for t in directive["tasks"]}, {"NAR-001", "SYS-001"})
        self.assertEqual([m["module_id"] for m in directive["modules"]], ["M01"])
        self.assertEqual(directive["module_ids"], ["M01"])
        # only links touching this group's tasks are included
        for link in directive["cross_module_links"]:
            self.assertTrue(link["from_task"] in ("NAR-001", "SYS-001") or link["to_task"] in ("NAR-001", "SYS-001"))
        self.assertTrue(any(l["to_task"] in ("ART-001", "AUD-001") for l in directive["cross_module_links"]))
        # XINTEG entries that involve this group's tasks are listed, with the in-group slice
        xids = {x["node_id"] for x in directive["xintegr_targets"]}
        self.assertIn("XINTEG-M01-M02", xids)
        self.assertNotIn("XINTEG-M03-M04", xids)
        # no other group's tasks leak in
        self.assertNotIn("ART-001", {t["task_id"] for t in directive["tasks"]})


class ArchitectureCompilerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bundle = load_handoff_bundle(FIXTURE_V2)
        graph = build_task_graph(cls.bundle)
        cls.baseline = {t.task_id: t for t in graph.tasks}
        cls.plan = ap.deterministic_plan(cls.bundle, cls.baseline)

    def test_compile_adds_xintegr_and_guidance(self):
        compiled = compile_architecture(self.bundle, self.baseline, self.plan)
        xids = xintegr_node_ids(self.plan)
        self.assertEqual(set(xids), {"XINTEG-M01-M02", "XINTEG-M03-M04"})
        for xid in xids:
            task = compiled[xid]
            self.assertEqual(task.kind, TaskKind.INTEG)
            self.assertEqual(task.priority, "P1")
            self.assertEqual(task.dev_stage, "DEV_STAGE_3")
            self.assertEqual(task.writable_paths, [])
            self.assertEqual(task.estimate_hours, 2.0)
            node = next(x for x in self.plan["xintegr"] if x["node_id"] == xid)
            self.assertEqual(task.depends_on, sorted(set(node["trigger_task_ids"])))
            notes = "\n".join(task.guidance_notes)
            self.assertIn("联调目标：", notes)
            self.assertIn("联调检查项1：", notes)
        # QA-FINAL waits for the new checkpoints.
        self.assertTrue(set(xids).issubset(set(compiled["QA-FINAL"].depends_on)))
        # Production tasks carry micro-steps / acceptance focus and all depend on TECH-001.
        production = {t.task_id for t in self.baseline.values() if t.kind in (
            TaskKind.SYS, TaskKind.NAR, TaskKind.ART, TaskKind.AUD)} - {RUNTIME_INTEG_TASK_ID}
        for tid in production:
            self.assertIn(TECH, compiled[tid].depends_on, tid)
            notes = "\n".join(compiled[tid].guidance_notes)
            self.assertIn("微步骤1：", notes)
            self.assertIn("验收重点：", notes)
            self.assertIn("模块：", notes)
        # Original baseline is not mutated.
        self.assertNotIn("XINTEG-M01-M02", self.baseline)

    def test_compile_rejects_missing_production_task(self):
        broken = copy.deepcopy(self.plan)
        broken["tasks"] = [t for t in broken["tasks"] if t["task_id"] != "SYS-001"]
        with self.assertRaises(OrchestratorError) as ctx:
            compile_architecture(self.bundle, self.baseline, broken)
        self.assertEqual(ctx.exception.code, "ERR_ARCH_COMPILE")
        self.assertIn("SYS-001", ctx.exception.message)

    def test_compile_rejects_unknown_xintegr_trigger(self):
        broken = copy.deepcopy(self.plan)
        broken["xintegr"][0]["trigger_task_ids"] = ["NO-SUCH-TASK"]
        with self.assertRaises(OrchestratorError) as ctx:
            compile_architecture(self.bundle, self.baseline, broken)
        self.assertEqual(ctx.exception.code, "ERR_ARCH_COMPILE")

    def test_fingerprint_is_stable(self):
        a = architecture_fingerprint(self.plan)
        b = architecture_fingerprint(copy.deepcopy(self.plan))
        self.assertEqual(a, b)
        self.assertEqual(len(a), 64)


class EngineArchitectureV6Tests(unittest.TestCase):
    """End-to-end mock-mode pipeline: load → architecture → E1 → topology → descoping."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="rjgc_v6_test_"))
        cls.ch = InMemoryExecutionChannel(blob_root=cls.tmp / "blobs")
        cfg = {
            "state_root": str(cls.tmp / "state"),
            "workspace_root": str(cls.tmp / "workspace"),
            "ingest": {"auxiliary_files": "compat"},
            "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
            "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
            "estimation": {"mode": "baseline", "rework_ratio": 0.5},
            "test_mode": {"all_workers_mock": True},
            "dag_architect": {"mode": "api", "enabled": True, "provider": "magpie", "model": "auto/glm-5.4"},
            "descoping": {"enabled": True, "max_steps_per_task": 3},
        }
        cls.eng = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=cls.ch)
        cls.session, _mode = cls.eng.load_project(
            FIXTURE_V2, auxiliary_mode="compat", force_new_project=True
        )
        cls.pid = cls.session.project_id

    @classmethod
    def tearDownClass(cls):
        force_rmtree(cls.tmp)

    def test_01_architecture_compiled_into_session(self):
        arch = self.eng.get_architecture(self.pid)
        self.assertTrue(arch["enabled"])
        plan = arch["plan"]
        self.assertEqual(len(plan["modules"]), 4)
        self.assertEqual([m["module_id"] for m in plan["modules"]], ["M01", "M02", "M03", "M04"])
        self.assertEqual(len(plan["xintegr"]), 2)
        self.assertEqual(len(plan["cross_links"]), 6)
        source = str(plan.get("source") or "")
        self.assertTrue(source.startswith("deterministic"), source)
        session = self.eng.get_session(self.pid)
        # v6.5/L2-1: graph also carries the runtime integration task, which is
        # outside the 8 production tasks and is never assigned to an art module.
        self.assertEqual(len(session.tasks), 15)
        self.assertIn(RUNTIME_INTEG_TASK_ID, session.tasks)
        self.assertEqual(session.tasks[RUNTIME_INTEG_TASK_ID].state, TaskStatus.PENDING)
        self.assertEqual(session.tasks[RUNTIME_INTEG_TASK_ID].kind, TaskKind.SYS)
        self.assertEqual(session.tasks[RUNTIME_INTEG_TASK_ID].priority, "P0")
        for xid in ("XINTEG-M01-M02", "XINTEG-M03-M04"):
            self.assertIn(xid, session.tasks)
            self.assertEqual(session.tasks[xid].kind, TaskKind.INTEG)
            self.assertEqual(session.tasks[xid].state, TaskStatus.PENDING)
            self.assertEqual(
                set(session.tasks[xid].depends_on),
                set(next(x for x in plan["xintegr"] if x["node_id"] == xid)["trigger_task_ids"]),
            )
        qa_deps = set(session.tasks["QA-FINAL"].depends_on)
        self.assertTrue({"XINTEG-M01-M02", "XINTEG-M03-M04", "INTEG-GDD-M01", "INTEG-GDD-M02"}.issubset(qa_deps))
        # no production task lost its hard deps: SYS-001 still waits for TECH-001
        self.assertIn(TECH, session.tasks["SYS-001"].depends_on)
        self.assertIn("微步骤1：", "\n".join(session.tasks["SYS-001"].guidance_notes))

    def test_02_topology_exposes_architecture_and_keeps_legacy_fields(self):
        session = self.eng.get_session(self.pid)
        bundle = self.eng._get_bundle(session)
        overview = self.eng.get_execution_overview(self.pid)
        arch = self.eng.get_architecture(self.pid)
        desc = self.eng.get_descoping(self.pid)
        topo = build_project_topology(session, bundle, overview, architecture=arch["plan"], descoping=desc["state"])
        # legacy fields are still there
        for key in ("groups", "modules", "integrations", "qa_nodes", "edges", "summary", "lineage"):
            self.assertIn(key, topo)
        self.assertEqual(len(topo["groups"]), 6)  # + TG-INTEG-RUNTIME
        av = topo["architecture"]
        self.assertEqual(av["schema_version"], "arch-view/v1")
        self.assertEqual(len(av["modules"]), 4)
        stats = av["stats"]
        self.assertEqual(stats["modules_total"], 4)
        self.assertEqual(stats["tasks_total"], 8)
        self.assertEqual(stats["xintegr_total"], 2)
        self.assertEqual(stats["cross_link_count"], 6)
        self.assertEqual(stats["unassigned_total"], 7)
        for m in av["modules"]:
            self.assertIn(m["state"], ("PENDING", "pending"))
            self.assertEqual(m["total"], 2)
            self.assertEqual(len(m["tasks"]), 2)
            self.assertEqual(m["task_ids"], sorted(m["task_ids"]))
            self.assertIn("group_ids", m)
            self.assertIn("integration_id", m)
        self.assertEqual({x["node_id"] for x in av["xintegr"]}, {"XINTEG-M01-M02", "XINTEG-M03-M04"})
        self.assertEqual(
            {u["task_id"] for u in av["unassigned"]},
            {"TECH-001", "INTEG-GDD-M01", "INTEG-GDD-M02", "XINTEG-M01-M02", "XINTEG-M03-M04", "QA-FINAL", RUNTIME_INTEG_TASK_ID},
        )
        self.assertEqual(set(av["tiers"].keys()), {"Q3", "Q2", "Q1", "Q0"})
        self.assertEqual(av["descoping"]["schema_version"], "descoping/v1")
        self.assertFalse(av["descoping"]["active"])
        # every cross-link carries the module pair and a legible status
        for link in av["cross_links"]:
            self.assertIn("from_module", link)
            self.assertIn("to_module", link)
            self.assertIn("status_zh", link)
            self.assertTrue(link["symbols"])

    def test_03_e1_payload_carries_v6_contracts(self):
        self.eng.apply_gate_decision(self.pid, "G1", {"option": "confirm"})
        result = self.eng.dispatch_ready_groups(self.pid)
        dispatched = result.get("dispatched_groups") or []
        self.assertEqual(dispatched, ["TG-BOOTSTRAP-TECH"])
        payload = None
        for rec in self.ch.sent_events:
            ev = rec.get("event") or {}
            if ev.get("event_type") == "group_dispatched":
                pl = ev.get("payload") or {}
                if pl.get("group_id") == "TG-BOOTSTRAP-TECH":
                    payload = pl
                    break
        self.assertIsNotNone(payload, "bootstrap group_dispatched payload not found")
        for key in ("architecture_directive", "quality_directives", "delivery_directive", "manifest"):
            self.assertIn(key, payload)
        self.assertIn("arch-directive/v1", payload.get("capabilities") or [])
        self.assertIn("quality-directives/v1", payload.get("capabilities") or [])
        self.assertIn("delivery-directive/v1", payload.get("capabilities") or [])
        self.assertEqual(payload["architecture_directive"]["schema_version"], "arch-directive/v1")
        self.assertEqual(payload["quality_directives"]["schema_version"], "quality-directives/v1")
        # bootstrap carries no production module; its directive is an empty slice
        self.assertEqual(payload["architecture_directive"]["tasks"], [])
        dd = payload["delivery_directive"]
        self.assertEqual(dd["schema_version"], DELIVERY_DIRECTIVE_SCHEMA)
        self.assertEqual(dd["mode"], "delegated")
        self.assertEqual(dd["group_id"], "TG-BOOTSTRAP-TECH")
        self.assertEqual(dd["delegation"]["owner"], "execution_layer")
        self.assertEqual(set(dd["delegation"]["capabilities_required"]), set(DELEGATION_CAPABILITIES))
        for part in ("self_check", "merge", "commit", "receipt"):
            self.assertIn(part, dd["responsibilities"])
        self.assertEqual(dd["responsibilities"]["merge"]["target_branch"], "main")
        self.assertEqual(dd["responsibilities"]["receipt"]["schema_version"], MERGE_AUDIT_RECEIPT_SCHEMA)
        self.assertIn("merge_audit_receipt", dd["responsibilities"]["receipt"]["transport"])
        # E1 state: 5 groups, 4 production module groups keyed to architecture modules, no XINTEG group
        e1_state = json.loads((self.tmp / "state" / self.pid / "e1_e8_state.json").read_text(encoding="utf-8"))
        plan = e1_state["plan"]
        self.assertEqual(plan["schema_version"], "e1-plan/v3")
        groups = plan["groups"]
        self.assertEqual(set(groups.keys()), {"TG-BOOTSTRAP-TECH", "TG-M01", "TG-M02", "TG-M03", "TG-M04", "TG-INTEG-RUNTIME"})
        self.assertEqual(e1_state["dispatched"].keys(), {"TG-BOOTSTRAP-TECH"})
        for mid in ("M01", "M02", "M03", "M04"):
            g = groups[f"TG-{mid}"]
            self.assertEqual(g["architecture_module_id"], mid)
            self.assertEqual(g["group_kind"], "production")
            self.assertIn("TG-BOOTSTRAP-TECH", g["depends_on"])
            for tid in g["task_ids"]:
                self.assertFalse(tid.startswith("XINTEG-"))
                self.assertFalse(tid.startswith("INTEG-"))
                self.assertNotIn(tid, ("TECH-001", "QA-FINAL"))
        self.assertEqual(set(groups["TG-M01"]["task_ids"]), {"NAR-001", "SYS-001"})
        self.assertTrue(any(k in plan for k in ("task_edges", "graph_sha256")))

    def test_04_descoping_request_roundtrip(self):
        # The fixture's production tasks are all P0, so a tight budget must not silently
        # downgrade anything: the plan is "cannot_meet" with zero applied/pending changes.
        report = {
            "available_hours": 2.0,
            "estimated_remaining_hours": 60.0,
            "capacity": {"available_hours": 2.0, "estimated_remaining_hours": 60.0},
            "item_states": {},
        }
        res = self.eng.request_descoping(self.pid, report)
        oc = res["outcome"]
        self.assertEqual(oc["status"], "cannot_meet")
        self.assertEqual(res["pending_proposals"], [])
        self.assertEqual(oc.get("applied") or [], [])
        state_path = self.tmp / "state" / self.pid / "descoping_state.json"
        self.assertTrue(state_path.exists())
        stored = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["schema_version"], "descoping/v1")
        self.assertEqual(stored["tiers"], {})
        got = self.eng.get_descoping(self.pid)
        self.assertTrue(got["architecture_enabled"])
        self.assertEqual(got["pending_proposals"], [])
        self.assertEqual(got["summary"]["pending_count"], 0)
        # invalid report is reported, never raises, and leaves tiers untouched
        bad = self.eng.request_descoping(self.pid, {"available_hours": 0, "estimated_remaining_hours": 10})
        self.assertEqual(bad["outcome"]["status"], "invalid_report")
        self.assertEqual(self.eng.get_descoping(self.pid)["state"]["tiers"], {})
        ov = self.eng.get_execution_overview(self.pid)
        self.assertIn("descoping", ov)
        self.assertEqual(ov["descoping"]["summary"]["pending_count"], 0)
        self.assertEqual(ov["architecture"]["module_count"], 4)


class LegacyWithoutArchitectureTests(unittest.TestCase):
    """Architecture disabled: old graph/E1/descoping path stays intact.

    v6.1: the *display* surface now derives a read-only legacy backfill so old
    projects still get the modular DAG view; execution paths must keep using
    ``_get_architecture`` (real plans only), so no XINTEG/E1/descoping change.
    """

    def test_legacy_execution_unchanged_and_display_backfill_is_readonly(self):
        tmp = Path(tempfile.mkdtemp(prefix="rjgc_v6_legacy_"))
        try:
            ch = InMemoryExecutionChannel(blob_root=tmp / "blobs")
            cfg = {
                "state_root": str(tmp / "state"),
                "workspace_root": str(tmp / "workspace"),
                "ingest": {"auxiliary_files": "compat"},
                "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
                "policy": {"max_attempts": 3, "human_spot_check": [], "oversized_task_hours": 16},
                "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
                "estimation": {"mode": "baseline", "rework_ratio": 0.5},
                "test_mode": {"all_workers_mock": True},
                "dag_architect": {"enabled": False, "mode": "off"},
            }
            eng = OrchestratorEngine(cfg, base_dir=ROOT, force_mock=True, channel=ch)
            sess, _mode = eng.load_project(FIXTURE_V2, auxiliary_mode="compat", force_new_project=True)
            pid = sess.project_id
            # v6.1 display surface: legacy project gets a read-only backfill plan ...
            arch = eng.get_architecture(pid)
            self.assertTrue(arch["enabled"])
            self.assertFalse(arch["executable"])  # not an executable architecture
            self.assertTrue(arch["backfill"])
            self.assertEqual(arch["backfill_mode"], "visual_only")
            # The backfill reuses the arch-plan/v1 envelope and is tagged read-only.
            self.assertEqual(arch["plan"]["schema_version"], "arch-plan/v1")
            self.assertTrue(arch["plan"]["backfill"])
            self.assertEqual(arch["plan"]["source"], "legacy_backfill")
            self.assertEqual(arch["meta"]["schema_version"], "arch-meta/v1")
            self.assertEqual(arch["meta"]["source"], "legacy_backfill")
            # ... while the execution path still has NO architecture plan at all.
            self.assertIsNone(eng._get_architecture(pid))
            session = eng.get_session(pid)
            self.assertEqual(len(session.tasks), 13)  # 8 production + TECH + 2 INTEG + runtime + QA-FINAL
            self.assertFalse(any(t.startswith("XINTEG-") for t in session.tasks))
            self.assertEqual(
                session.tasks["QA-FINAL"].depends_on,
                ["INTEG-GDD-M01", "INTEG-GDD-M02", "INTEG-RUNTIME"],
            )
            bundle = eng._get_bundle(session)
            overview = eng.get_execution_overview(pid)
            # Direct legacy topology build (no architecture passed) is unchanged ...
            topo = build_project_topology(
                session, bundle, overview,
                architecture=None, descoping=eng.get_descoping(pid)["state"],
            )
            self.assertNotIn("architecture", topo)
            self.assertEqual(len(topo["groups"]), 4)  # + TG-INTEG-RUNTIME (L2-1)
            # ... and the display projection built from the backfill is flagged read-only.
            display = eng._get_architecture_display(pid)
            self.assertTrue(display["backfill"])
            topo_view = build_project_topology(
                session, bundle, overview,
                architecture=display["plan"],
                descoping=eng.get_descoping(pid)["state"],
            )
            self.assertTrue(topo_view["architecture"]["backfill"])
            self.assertFalse(topo_view["architecture"]["executable"])
            self.assertEqual(topo_view["architecture"]["backfill_mode"], "visual_only")
            self.assertEqual(len(topo_view["groups"]), 4)  # groups stay execution-derived (+runtime)
            with self.assertRaises(OrchestratorError) as ctx:
                eng.request_descoping(pid, {"available_hours": 1, "estimated_remaining_hours": 9})
            self.assertEqual(ctx.exception.code, "ERR_ARCH_DISABLED")
        finally:
            force_rmtree(tmp)


if __name__ == "__main__":
    unittest.main(verbosity=2)

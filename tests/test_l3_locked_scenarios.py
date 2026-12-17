"""Regression tests for L3 using L2-locked QA scenarios instead of re-authoring them.

Covers:
1. E1 dispatch attachment ``task_contexts[tid].scenarios_readonly`` is persisted on
   SYS items as ``scenarios_locked`` (non-SYS items are untouched).
2. Redispatch carryover keeps the latest attachment's ``scenarios_locked``.
3. ``_prepare_sys_scenarios`` writes the locked scenarios into the sandbox bundle,
   ``load_scenarios_from_dir`` reads the exact locked set, and
   ``author_scenarios_for_sys`` is not called.
4. Missing/empty ``scenarios_locked`` falls back to ``author_scenarios_for_sys``.
5. ``_produce`` passes the locked scenarios to ``pack_task_context`` as
   ``scenario_payloads`` (populating ``scenarios_readonly``).
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane import StandaloneExecutionRuntime
from execution_plane.service import ExecutionService, _prepare_sys_scenarios
from se_contracts.context import pack_task_context
from se_contracts.hashing import stable_json_sha256
from se_contracts.scenario_runner import load_scenarios_from_dir
from se_contracts.schemas import ScenarioSpec, TaskKind

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
GROUP = "TG-LOCKED-M01"
TIDS = ("SYS-001", "ART-001", "AUD-001")

TEMPLATE_INDEPENDENT = """\
schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-LOCKED-M01
    group_kind: production
    checkpoint: TG-LOCKED-M01-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
      - {task_id: ART-001, rigidity: AUTO}
      - {task_id: AUD-001, rigidity: AUTO}
"""

LOCKED_SCENARIO_1 = {
    "schema_version": "scenario/v1",
    "scenario_id": "SYS-001-SCN-01",
    "req_id": "SYS-001",
    "covers": ["SYS-001-AC1"],
    "initial_state": {"ST_PROCESS_STAGE": "POST"},
    "steps": [{"frame": 1, "actions": [{"input": "IN_INSPECT_FRAGMENT"}]}],
    "expect": {
        "final_state": {"ST_PROCESS_STAGE": "OFFER"},
        "events_include": [],
        "events_exclude": [],
    },
}

LOCKED_SCENARIO_2 = {
    **LOCKED_SCENARIO_1,
    "scenario_id": "SYS-001-SCN-02",
    "initial_state": {"ST_PROCESS_STAGE": "WRITTEN"},
}


class TestPrepareSysScenarios(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_locked_scenarios_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.task = SimpleNamespace(task_id="SYS-001", kind=TaskKind.SYS, req_id="SYS-001", role="system")
        self.session = SimpleNamespace(state_events=None)
        self.bundle = SimpleNamespace(
            system_requirements=SimpleNamespace(
                stage_deliverables=[SimpleNamespace(req_id="SYS-001")]
            )
        )

    def test_locked_scenarios_are_written_and_loaded_without_authoring(self) -> None:
        item = {"scenarios_locked": [LOCKED_SCENARIO_1]}
        with patch("execution_plane.service.author_scenarios_for_sys") as spy:
            scenarios = _prepare_sys_scenarios(item, self.task, self.bundle, self.session, self.root)
            spy.assert_not_called()

        self.assertEqual(scenarios, [LOCKED_SCENARIO_1])
        bundle_path = self.root / "game" / "tests" / "scenarios" / "sys-001" / "index.yaml"
        self.assertTrue(bundle_path.exists(), bundle_path)
        loaded = load_scenarios_from_dir(self.root, "SYS-001")
        self.assertEqual([scenario.scenario_id for scenario in loaded], ["SYS-001-SCN-01"])
        self.assertEqual(loaded[0].initial_state["ST_PROCESS_STAGE"], "POST")
        self.assertEqual(loaded[0].expect.final_state["ST_PROCESS_STAGE"], "OFFER")

    def test_missing_or_empty_locked_scenarios_fall_back_to_authoring(self) -> None:
        authored = ScenarioSpec(**LOCKED_SCENARIO_1)
        for item in ({"task_id": "SYS-001"}, {"task_id": "SYS-001", "scenarios_locked": []}):
            with self.subTest(item=item):
                with patch(
                    "execution_plane.service.author_scenarios_for_sys",
                    return_value=([authored], ["game/tests/scenarios/sys-001/index.yaml"]),
                ) as spy:
                    scenarios = _prepare_sys_scenarios(
                        item, self.task, self.bundle, self.session, self.root
                    )
                    spy.assert_called_once()
                self.assertEqual(scenarios, [authored.model_dump(mode="json")])

    def test_produce_passes_locked_scenarios_to_pack_task_context(self) -> None:
        item = {
            "task_id": "SYS-001",
            "source_task_id": "SYS-001",
            "derived": False,
            "write_scope": ["game/src/systems/sys-001/"],
            "versions": [],
            "feedback": [],
            "guidance_notes": [],
            "acceptance_criteria": [],
            "depends_on": [],
            "scenarios_locked": [LOCKED_SCENARIO_1],
        }
        captured: dict = {}

        class _StopProduce(Exception):
            pass

        def fake_pack(session, bundle, task, *, scenario_payloads=None):
            captured["scenario_payloads"] = scenario_payloads
            return {"runtime_limits": {}}

        class _StopWorker:
            def __init__(self, role):
                self.role = role

            def run(self, ctx, workdir, timeout_sec):
                captured["ctx"] = ctx
                raise _StopProduce()

        service = ExecutionService.__new__(ExecutionService)
        session = SimpleNamespace(tasks={"SYS-001": self.task}, state_events=None)
        with patch("execution_plane.service.author_scenarios_for_sys") as spy, \
                patch("execution_plane.service.pack_task_context", side_effect=fake_pack), \
                patch("execution_plane.service.MockWorker", _StopWorker):
            with self.assertRaises(_StopProduce):
                service._produce(
                    session,
                    self.bundle,
                    {"items": {}},
                    item,
                    {"per_attempt_call_cap": 10},
                )
            spy.assert_not_called()
        self.assertEqual(captured["scenario_payloads"], [LOCKED_SCENARIO_1])

    def test_merge_locked_scenarios_sets_only_non_empty_sys_items(self) -> None:
        session = SimpleNamespace(
            tasks={
                "SYS-001": SimpleNamespace(kind=TaskKind.SYS),
                "ART-001": SimpleNamespace(kind=TaskKind.ART),
            }
        )
        group = {
            "items": {
                "SYS-001": {"task_id": "SYS-001", "source_task_id": "SYS-001", "scenarios_locked": [LOCKED_SCENARIO_2]},
                "ART-001": {"task_id": "ART-001", "source_task_id": "ART-001"},
                "SYS-001-LND": {"task_id": "SYS-001-LND", "source_task_id": "SYS-001", "derived": True},
            }
        }
        attachment = {
            "task_contexts": {
                "SYS-001": {"task_id": "SYS-001", "scenarios_readonly": [LOCKED_SCENARIO_1]},
                "ART-001": {"task_id": "ART-001", "scenarios_readonly": [LOCKED_SCENARIO_1]},
            }
        }
        ExecutionService._merge_locked_scenarios(session, group, attachment)
        self.assertEqual(group["items"]["SYS-001"]["scenarios_locked"], [LOCKED_SCENARIO_1])
        self.assertNotIn("scenarios_locked", group["items"]["ART-001"])
        self.assertNotIn("scenarios_locked", group["items"]["SYS-001-LND"])

        # Empty scenarios_readonly does not persist stale locked scenarios.
        ExecutionService._merge_locked_scenarios(
            session,
            group,
            {"task_contexts": {"SYS-001": {"task_id": "SYS-001", "scenarios_readonly": []}}},
        )
        self.assertNotIn("scenarios_locked", group["items"]["SYS-001"])


class TestDispatchPersistsLockedScenarios(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_locked_dispatch_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _setup(self):
        tpl_path = self.root / "template.yaml"
        tpl_path.write_text(TEMPLATE_INDEPENDENT, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.root / "l3_state"),
                "execution_templates": [str(tpl_path)],
                "execution_http_bridge": True,
            },
            base_dir=ROOT,
            force_mock=False,
        )
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        for tid in TIDS:
            session.tasks[tid] = session.tasks[tid].model_copy(update={"depends_on": []})
        bundle = rt._bundles[PROJECT]
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            draft = rt.service._draft(session, bundle)
            plan = {**draft, "dispatched": {}}
            rt.service._save(db, key, plan)
        return rt, session, bundle, plan["revision_seq"], key

    def _send(self, rt, session, bundle, event_type, payload, attachment, seq):
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": "exec-v2",
            "source": "orchestrator",
            "project_id": PROJECT,
            "spec_version": SPEC,
            "emitted_at": "2026-12-17T00:00:00Z",
            "emitted_by": "orchestrator",
            "payload": payload,
        }
        key = (session.project_id, session.spec_version)
        digest = stable_json_sha256({"seq": seq, "event": event, "attachment": attachment})
        with closing(rt.service._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rt.service._receive_remote(db, key, session, bundle, seq, event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise
        return event

    def _grant(self, scenarios_by_tid):
        contexts = {}
        for tid in TIDS:
            ctx = {"task_id": tid}
            if tid in scenarios_by_tid:
                ctx["scenarios_readonly"] = list(scenarios_by_tid[tid])
            contexts[tid] = ctx
        return {
            "handoff_dir": str(FIXTURE),
            "engine_plugin_id": "html5-web",
            "engine_selection_source": "test",
            "baseline": "test-baseline",
            "head_commit": "0" * 40,
            "tech_commit": "0" * 40,
            "external_tasks": {},
            "write_scopes": {tid: list(self.session.tasks[tid].writable_paths) for tid in TIDS},
            "task_contexts": contexts,
        }

    def _dispatch(self, rt, session, bundle, revision_seq, seq, scenarios_by_tid):
        self.session = session
        self._send(
            rt,
            session,
            bundle,
            "group_dispatched",
            {
                "group_id": GROUP,
                "group_kind": "production",
                "authorization_id": str(uuid4()),
                "revision_seq": revision_seq,
            },
            self._grant(scenarios_by_tid),
            seq,
        )

    def _stored_group(self, rt, key):
        with closing(rt.service._connect()) as db:
            return rt.service._load(db, key)["dispatched"][GROUP]

    def test_dispatch_saves_locked_scenarios_on_sys_only(self) -> None:
        rt, session, bundle, revision_seq, key = self._setup()
        self._dispatch(
            rt, session, bundle, revision_seq, 1,
            {"SYS-001": [LOCKED_SCENARIO_1], "ART-001": [LOCKED_SCENARIO_1]},
        )
        stored = self._stored_group(rt, key)
        self.assertEqual(stored["items"]["SYS-001"]["scenarios_locked"], [LOCKED_SCENARIO_1])
        self.assertNotIn("scenarios_locked", stored["items"]["ART-001"])
        self.assertNotIn("scenarios_locked", stored["items"]["AUD-001"])

    def test_redispatch_carryover_uses_current_attachment_scenarios(self) -> None:
        rt, session, bundle, revision_seq, key = self._setup()
        self._dispatch(rt, session, bundle, revision_seq, 1, {"SYS-001": [LOCKED_SCENARIO_1]})
        self.assertEqual(
            self._stored_group(rt, key)["items"]["SYS-001"]["scenarios_locked"],
            [LOCKED_SCENARIO_1],
        )
        self._send(
            rt,
            session,
            bundle,
            "execution_control",
            {
                "action": "REWORK_TASK",
                "reason": "SYS 场景返工",
                "target_task_ids": ["SYS-001"],
            },
            {},
            2,
        )
        self._dispatch(rt, session, bundle, revision_seq, 3, {"SYS-001": [LOCKED_SCENARIO_2]})
        stored = self._stored_group(rt, key)
        self.assertEqual(stored["items"]["SYS-001"]["scenarios_locked"], [LOCKED_SCENARIO_2])
        self.assertNotIn(LOCKED_SCENARIO_1, stored["items"]["SYS-001"]["scenarios_locked"])

    def test_locked_scenarios_populate_producer_context_scenarios_readonly(self) -> None:
        rt, session, bundle, _revision_seq, _key = self._setup()
        task = session.tasks["SYS-001"]
        item = {"task_id": "SYS-001", "scenarios_locked": [LOCKED_SCENARIO_1]}
        with tempfile.TemporaryDirectory(prefix="l3_locked_ctx_") as directory:
            scenarios = _prepare_sys_scenarios(item, task, bundle, session, Path(directory))
            self.assertEqual(scenarios, [LOCKED_SCENARIO_1])
            ctx = pack_task_context(session, bundle, task, scenario_payloads=scenarios)
        self.assertEqual(ctx["scenarios_readonly"], [LOCKED_SCENARIO_1])
        self.assertIn(
            "IN_INSPECT_FRAGMENT",
            ctx["output_contract"].get("required_scenario_inputs", []),
        )


if __name__ == "__main__":
    unittest.main()

import json
import tempfile
import unittest
from pathlib import Path

from execution_plane.service import _normalize_sys_inputs, _sys_input_ids
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.context import contract_id_whitelist, pack_task_context
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import evaluate_l2_contract_grounding
from se_contracts.schemas import ArtifactManifest, EventDef, StateDef
from tests.test_scenario_prompt_injection import FIXTURE, PROJECT, _runtime


class RequirementRegistryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        runtime = _runtime(tmp.name)
        self.session = runtime.load_handoff(FIXTURE, engine_plugin_id="godot4-2d", selection_source="test")
        self.bundle = runtime._bundles[PROJECT]
        first, self.req = self.bundle.system_requirements.stage_deliverables[:2]
        first.inputs = ["press!", "IN_PRESS"]
        self.req.inputs = ["IN_PRESS", "IN_RELEASE", "se_drive"]
        self.req.exposed_state_ids.append(StateDef(id="ST_HELD", value_type="bool", meaning="按住"))
        self.req.emitted_event_ids.append(EventDef(id="EVT_UP", meaning="松开"))

    def test_shared_ids_and_legacy_collision(self):
        contract, _ = build_state_events_contract(self.bundle)
        ids = contract_id_whitelist(contract)
        self.assertIn("ST_HELD", ids["states"])
        self.assertIn("EVT_UP", ids["events"])
        self.assertEqual(ids["inputs"].count("IN_PRESS"), 1)
        self.assertEqual([i.id for i in contract.inputs if i.req_id == "SYS-002"], self.req.inputs)
        self.assertEqual(contract.inputs[1].id, "IN_PRESS")
        self.assertEqual(contract.inputs[0].id, "IN_PRESS_2")
        contract.inputs[2].id = "IN_IN_PRESS_2"
        repaired, changed = build_state_events_contract(self.bundle, contract)
        self.assertEqual(changed, ["IN_PRESS"])
        self.assertEqual(build_state_events_contract(self.bundle, repaired), (repaired, []))

    def test_l1_normalized_json_with_stale_session(self):
        stale = self.session.state_events.inputs[-1]
        stale.req_id, stale.source_text, stale.id = "SYS-002", "IN_PRESS", "IN_IN_PRESS_2"
        path = "game/src/systems/sys-002/sys-002_system.json"
        doc = dict(inputs=["IN_IN_PRESS_2"], states=["ST_HELD"], events=["EVT_UP"])
        entries = [dict(path=path, content=json.dumps(doc))]
        inputs = _sys_input_ids({"requirement": self.req.model_dump()})
        self.assertTrue(_normalize_sys_inputs(entries, "SYS-002", inputs, 1))
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)

        def check(content):
            target.write_text(content, encoding="utf-8")
            report = run_level1_checks(
                self.session, self.bundle, self.session.tasks["SYS-002"],
                ArtifactManifest(task_id="SYS-002", attempt=1), self.root, [path], is_mock_mode=True,
            )
            return next(r for r in report.check_records if r.check_id == "CONTRACT.ID.CLOSED")

        self.assertEqual(check(entries[0]["content"]).result, "PASS")
        self.assertEqual(check(json.dumps(doc)).result, "FAIL")

    def test_sys_context_and_l2_use_rebuilt_registry(self):
        task = self.session.tasks["SYS-002"]
        before = self.session.state_events.model_dump()
        ctx = pack_task_context(self.session, self.bundle, task)
        self.assertEqual(self.session.state_events.model_dump(), before)
        self.assertEqual([i["id"] for i in ctx["state_event_contract"]["inputs"]], self.req.inputs)
        ctx["allowed_contract_ids"] = {"inputs": ["IN_IN_PRESS_2"]}
        path = ctx["output_contract"]["required_files"][0]
        rules = [{"on_input": key} for key in self.req.inputs + ["IN_IN_PRESS_2", "IN_UNKNOWN"]]
        gate = evaluate_l2_contract_grounding(task, ctx, self.root, [path], excerpts=[{
            "path": path, "kind": "text", "content": json.dumps({"transitions": rules}),
        }])
        issues = gate["precheck"]["sys_contract"]["issues"]
        self.assertEqual([i for i in issues if "契约外输入" in i], [
            "规则 on_input 引用契约外输入 IN_IN_PRESS_2", "规则 on_input 引用契约外输入 IN_UNKNOWN"])

    def test_repacked_declarations_with_legacy_transition_references(self):
        template = self.session.state_events.inputs[0]
        self.session.state_events.inputs = [
            template.model_copy(update=dict(req_id=req, id=old, source_text="IN_PRESS"))
            for req, old in [("SYS-001", "IN_IN_PRESS"), ("SYS-002", "IN_IN_PRESS_2")]]
        actions = ["IN_IN_PRESS_2", "IN_IN_PRESS", "IN_UNKNOWN", "IN_RELEASE"]
        doc = dict(inputs=self.req.inputs, transitions=[dict(on_input=a) for a in actions])
        entries = [dict(path="game/src/systems/sys-002/sys-002_system.json", content=doc)]
        args = (entries, "SYS-002", self.req.inputs, 0, self.session)
        self.assertTrue(_normalize_sys_inputs(*args))
        rules = json.loads(entries[0]["content"])["transitions"]
        self.assertEqual([r["on_input"] for r in rules], ["IN_PRESS", *actions[1:]])
        self.assertEqual(doc["transitions"][0]["on_input"], actions[0])
        self.assertEqual(_normalize_sys_inputs(*args), [])

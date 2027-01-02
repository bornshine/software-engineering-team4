import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from se_contracts import scenario_runner as runner


class DoorScenarios(unittest.TestCase):
    def test_invalid_author_retries_then_uses_contract_inputs(self):
        req = "SYS-001"
        states = [
            dict(id="door_progress", value_type="float", meaning="开启进度0.0~1.0"),
            dict(id="se_state", value_type="enum", meaning="playing/won"),
        ]
        event = dict(id="EVT_DOOR_OPENED", meaning="开门")
        item = runner.SystemDeliverable(
            req_id=req, title="石门", linked_gdd_ref="GDD-M01",
            exposed_state_ids=states, emitted_event_ids=[event],
            acceptance_criteria=["se_state初始值为playing", "按住后door_progress逐渐增长",
                                 "松开后door_progress开始减少", "达到1触发EVT_DOOR_OPENED",
                                 "se_drive(action=finish)强制完成"],
        )
        contract = runner.StateEventsContract(
            source_sha256="test", states=[dict(s, owner_req=req) for s in states],
            events=[dict(event, owner_req=req)],
            inputs=[dict(id=i, source_text=t, req_id=req) for i, t in
                    zip(["PRESS", "RELEASE", "DRIVE"], ["IN_PRESS", "IN_RELEASE", "se_drive"])],
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            runner, "_author_scenarios_via_llm", return_value=[]
        ) as author:
            specs, _ = runner.author_scenarios_for_sys(
                None, item, contract, Path(tmp), is_mock_mode=False, qa_config={"api_key": "fake"})
            self.assertEqual(author.call_count, 2)
            self.assertTrue(author.call_args.kwargs["force_revision_note"])
            self.assertTrue(specs)
            # 契约驱动兜底：每个 AC 都被覆盖，所有动作输入均来自本系统契约，且通过
            # 通用 schema/归属/覆盖策略校验（不再依赖任何遗留项目专属场景模板）。
            self.assertEqual(
                {f"{req}-AC{i}" for i in range(1, len(item.acceptance_criteria) + 1)},
                {ac for spec in specs for ac in spec.covers},
            )
            allowed_inputs = {i.id for i in contract.inputs if i.req_id == req}
            for spec in specs:
                for step in spec.steps:
                    for action in step.actions:
                        if "input" in action:
                            self.assertIn(action["input"], allowed_inputs)
            runner.validate_scenarios(specs, item, contract)
            self.assertEqual(
                runner.assert_scenario_coverage(specs, item, contract)["status"],
                "complete",
            )

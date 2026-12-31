from __future__ import annotations

import unittest

from pydantic import ValidationError

from deliberation.schemas import (
    DeliverableDraft,
    Step3State,
    SystemInteractionRuleDraft,
    SystemNodeFill,
    UnderstandingEchoDraft,
    WorldSceneFill,
)


def _deliverable(**overrides):
    data = {
        "req_id": "SYS-001",
        "discipline": "system",
        "tree_path": "systems/SYS-001",
        "title": "阀门规则",
        "linked_gdd_ref": "GDD-M01",
    }
    data.update(overrides)
    return data


class TestDeliberationNullListCoercion(unittest.TestCase):
    def test_deliverable_draft_null_lists_become_empty_lists(self) -> None:
        draft = DeliverableDraft(
            **_deliverable(
                inputs=None,
                business_rules=None,
                edge_cases=None,
                exposed_state_ids=None,
                emitted_event_ids=None,
                linked_state_ids=None,
                trigger_event_ids=None,
                canon_refs=None,
                acceptance_criteria=None,
            )
        )
        self.assertEqual(draft.inputs, [])
        self.assertEqual(draft.business_rules, [])
        self.assertEqual(draft.edge_cases, [])
        self.assertEqual(draft.exposed_state_ids, [])
        self.assertEqual(draft.emitted_event_ids, [])
        self.assertEqual(draft.linked_state_ids, [])
        self.assertEqual(draft.trigger_event_ids, [])
        self.assertEqual(draft.canon_refs, [])
        self.assertEqual(draft.acceptance_criteria, [])

    def test_deliverable_draft_valid_lists_and_invalid_types_unchanged(self) -> None:
        draft = DeliverableDraft(
            **_deliverable(
                linked_state_ids=["ST_DOOR_OPEN"],
                inputs=["IN_PRESS"],
                acceptance_criteria=[{"strength": "HARD", "text": "门必须可开"}],
            )
        )
        self.assertEqual(draft.linked_state_ids, ["ST_DOOR_OPEN"])
        self.assertEqual(draft.inputs, ["IN_PRESS"])
        self.assertEqual(draft.acceptance_criteria, ["[HARD] 门必须可开"])
        with self.assertRaises(ValidationError):
            DeliverableDraft(**_deliverable(linked_state_ids="ST_DOOR_OPEN"))
        with self.assertRaises(ValidationError):
            DeliverableDraft(**_deliverable(inputs=123))
        with self.assertRaises(ValidationError):
            DeliverableDraft(**_deliverable(acceptance_criteria="not-a-list"))

    def test_step3_sibling_models_null_lists_become_empty_lists(self) -> None:
        system_fill = SystemNodeFill(
            sys_id="SYS-001",
            tree_path="systems/SYS-001",
            gdd_id="GDD-M01",
            anchor_heading="阀门规则",
            entry_trigger="玩家进入场景",
            core_rules="按下按钮后开门",
            win_exit="门打开后进入下一区域",
            fail_exit="无失败条件",
            experience_intent="清晰反馈",
            acceptance_oracle="按门可开",
            system_deliverable=_deliverable(),
            common_deliverables=None,
        )
        self.assertEqual(system_fill.common_deliverables, [])

        world_fill = WorldSceneFill(
            scene_id="SCENE-001",
            tree_path="world/SCENE-001",
            linked_gdd_refs=None,
            emotion_beats=None,
            deliverables=None,
        )
        self.assertEqual(world_fill.linked_gdd_refs, [])
        self.assertEqual(world_fill.emotion_beats, [])
        self.assertEqual(world_fill.deliverables, [])

        rule = SystemInteractionRuleDraft(
            pair=None,
            concurrent_trigger="同时触发",
            resolution_rule="按优先级裁决",
        )
        self.assertEqual(rule.pair, [])

        echo = UnderstandingEchoDraft(summary="理解回显", anti_examples=None)
        self.assertEqual(echo.anti_examples, [])

        state = Step3State(system_interaction_matrix=None)
        self.assertEqual(state.system_interaction_matrix, [])

        with self.assertRaises(ValidationError):
            WorldSceneFill(
                scene_id="SCENE-002",
                tree_path="world/SCENE-002",
                emotion_beats="not-a-list",
            )
        with self.assertRaises(ValidationError):
            SystemInteractionRuleDraft(
                pair="not-a-list",
                concurrent_trigger="t",
                resolution_rule="r",
            )


if __name__ == "__main__":
    unittest.main()

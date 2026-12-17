"""Deterministic Step 4 checks. Live acceptance is in tools.verify_step4_live."""
import unittest

from deliberation.schemas import DeliverableDraft, DeliberationError, WorldSceneFill, WorldSceneLeaf, WorldRegionNode
from deliberation.step3_tree_fill import tree_reduce
from deliberation.step4_auditor import check_progress, experience_severity
from deliberation.step4_repair import renumber_requirements
from tools.verify_step4_live import example


def duplicate_project():
    session = example("cross-table")
    tree = session.step2.frozen_skeleton
    step = session.step3
    region = WorldRegionNode(region_id="R", title="暗影", tree_path="WORLD/R")
    tree.world_regions.append(region)
    for key in ("A", "B"):
        path = "WORLD/R/" + key
        region.leaves.append(WorldSceneLeaf(scene_id=key, title=key, tree_path=path))
        art = DeliverableDraft(req_id="REQ-ART-001", title=key, discipline="art", tree_path=path,
                               linked_gdd_ref="GDD-M01", acceptance_criteria=["[REQ-ART-001-AC1] 蓝色"])
        audio = DeliverableDraft(req_id="AUD-" + key, title=key, discipline="audio", tree_path=path,
                                 linked_gdd_ref="GDD-M01", deliverable_spec="对应REQ-ART-001，保留REQ-ART-0010")
        step.world_fills[key] = WorldSceneFill(scene_id=key, tree_path=path, deliverables=[art, audio])
    return session


class RepairTests(unittest.TestCase):
    def test_cross_table_references_follow_owner_and_are_idempotent(self):
        session = duplicate_project()
        step = session.step3
        tree = session.step2.frozen_skeleton
        self.assertEqual(renumber_requirements(step, tree), 1)
        tree_reduce(session.boundary, tree, step)
        art = step.reduced_requirements["art"]["stage_deliverables"]
        audio = step.reduced_requirements["audio"]["stage_deliverables"]
        self.assertEqual([i["req_id"] for i in art], ["REQ-ART-001", "REQ-ART-002"])
        for item, peer in zip(art, audio):
            self.assertEqual(item["acceptance_criteria"], [f"[{item['req_id']}-AC1] 蓝色"])
            self.assertEqual(peer["deliverable_spec"], f"对应{item['req_id']}，保留REQ-ART-0010")
        before = session.model_dump()
        self.assertEqual(renumber_requirements(step, tree), 0)
        tree_reduce(session.boundary, tree, step)
        self.assertEqual(before, session.model_dump())

    def test_unowned_reference_rejects_entire_rename(self):
        session = duplicate_project()
        session.step3.understanding_echoes["art"].summary = "参见REQ-ART-001"
        before = session.model_dump()
        self.assertIsNone(renumber_requirements(session.step3, session.step2.frozen_skeleton))
        self.assertEqual(before, session.model_dump())

    def test_progress(self):
        self.assertTrue(check_progress(1, 1))
        self.assertTrue(check_progress(1, 2))
        self.assertFalse(check_progress(2, 1))
        self.assertFalse(check_progress(1, 0))

    def test_conflict_logs_no_prose(self):
        with self.assertLogs("deliberation.step4_auditor") as logs:
            self.assertEqual(experience_severity("BLOCKING", "仅建议", "保密正文"), "WARNING")
            self.assertEqual(experience_severity("WARNING", "必须阻塞", ""), "WARNING")
        self.assertNotIn("保密正文", str(logs.output))
        self.assertEqual(experience_severity("BLOCKING", "音频违背约束", ""), "BLOCKING")
        with self.assertRaises(DeliberationError):
            experience_severity("", "", "")

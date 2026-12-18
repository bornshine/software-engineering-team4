"""v6.4 L3 selective rework regression tests.

The orchestrator only re-dispatches failed tasks (v6.3), but before v6.4 the
execution plane reset every item of the group back to QUEUED on re-dispatch.
These tests pin the L3 carryover semantics: preserve APPROVED siblings (and
their artifact versions), reset the failed seed plus its in-group dependency
closure (including derived landing items), and keep legacy full-reset
behaviour when no trustworthy failure scope is available.
"""

from __future__ import annotations

import unittest

from execution_plane.service import ExecutionService


def _item(tid, *, depends_on=(), downstream=(), derived=False, source=None):
    return {
        "task_id": tid,
        "state": "APPROVED",
        "state_revision": 7,
        "generation": 3,
        "versions": [{"version": 3, "sha256": f"sha-{tid}", "files": [f"{tid}.txt"]}],
        "claim": None,
        "feedback": [f"old-feedback-{tid}"],
        "guidance_notes": [f"old-guidance-{tid}"],
        "god_reject_count": 1,
        "machine_gap_count": 2,
        "autorun_retry_count": 4,
        "last_approval": {"actor": "human", "artifact_version": 3},
        "derived": derived,
        "source_task_id": source or tid,
        "depends_on": list(depends_on),
        "downstream_intra": list(downstream),
    }


def _old_group():
    # A is an independent approved sibling; B fails; C consumes B; each has a
    # derived landing item; A and B are the two seeds of the dependency graph.
    items = {
        "A": _item("A", downstream=["SYS-LND-A"]),
        "SYS-LND-A": _item("SYS-LND-A", depends_on=["A"], derived=True, source="A"),
        "B": _item("B", downstream=["C", "SYS-LND-B"]),
        "SYS-LND-B": _item("SYS-LND-B", depends_on=["B"], derived=True, source="B"),
        "C": _item("C", depends_on=["B"]),
    }
    return {
        "group_id": "TG-TEST",
        "manifest": {"authorization_id": "auth-old"},
        "authorization_epoch": 1,
        "superseded_authorizations": [],
        "items": items,
        "delivery": {
            "status": "TECH_REJECTED",
            "failure": {
                "code": "E8_L2_QA_FAILED",
                "evidence": {
                    "failed_task_ids": ["B"],
                    "l2_feedback": {"B": ["fix B"]},
                    "failures": ["[B] fix B"],
                },
            },
        },
    }


def _new_group():
    old = _old_group()["items"]
    items = {}
    for tid, old_item in old.items():
        items[tid] = {
            **old_item,
            "state": "QUEUED",
            "state_revision": 0,
            "generation": 0,
            "versions": [],
            "claim": None,
            "feedback": [],
            "guidance_notes": [],
            "god_reject_count": 0,
            "machine_gap_count": 0,
            "autorun_retry_count": 0,
        }
        items[tid].pop("last_approval", None)
    return {
        "group_id": "TG-TEST",
        "manifest": {"authorization_id": "auth-new"},
        "authorization_epoch": 1,
        "superseded_authorizations": [],
        "items": items,
    }


class TestSelectiveReworkCarryover(unittest.TestCase):
    def test_preserves_approved_siblings_and_resets_downstream_closure(self) -> None:
        new = ExecutionService._apply_rework_carryover(
            _new_group(), _old_group(), {"failed_task_ids": ["B"], "task_ids": ["B"]}
        )
        items = new["items"]
        # A and its landing item are outside the failed closure -> preserved.
        for tid in ("A", "SYS-LND-A"):
            self.assertEqual(items[tid]["state"], "APPROVED", tid)
            self.assertEqual(items[tid]["versions"], [{"version": 3, "sha256": f"sha-{tid}", "files": [f"{tid}.txt"]}])
            self.assertEqual(items[tid]["state_revision"], 7)
            self.assertEqual(items[tid]["generation"], 3)
            self.assertIsNone(items[tid]["claim"])
            self.assertEqual(items[tid]["feedback"], [f"old-feedback-{tid}"])
            self.assertEqual(items[tid]["guidance_notes"], [f"old-guidance-{tid}"])
            self.assertEqual(items[tid]["god_reject_count"], 1)
            self.assertEqual(items[tid]["machine_gap_count"], 2)
            self.assertEqual(items[tid]["autorun_retry_count"], 4)
        # B fails, C consumes B, SYS-LND-B is derived from B -> all reset.
        for tid in ("B", "C", "SYS-LND-B"):
            self.assertEqual(items[tid]["state"], "QUEUED", tid)
            self.assertEqual(items[tid]["state_revision"], 0, tid)
            self.assertIsNone(items[tid]["claim"], tid)
            self.assertTrue(items[tid]["versions"], tid)  # history kept, production reruns
            self.assertEqual(items[tid]["autorun_retry_count"], 0, tid)
        self.assertEqual(new["rework_scope"]["mode"], "selective")
        self.assertEqual(new["rework_scope"]["task_ids"], ["B", "C", "SYS-LND-B"])
        self.assertEqual(new["rework_scope"]["preserved_task_ids"], ["A", "SYS-LND-A"])
        self.assertEqual(new["authorization_epoch"], 2)
        self.assertEqual(new["superseded_authorizations"], ["auth-old"])

    def test_scope_can_be_derived_from_stored_e8_failed_ids(self) -> None:
        # Coordinator-style local dispatch may omit rework_directive; the
        # persisted E8 failure still names the failed subset.
        new = ExecutionService._apply_rework_carryover(_new_group(), _old_group(), None)
        items = new["items"]
        self.assertEqual(items["A"]["state"], "APPROVED")
        self.assertEqual(items["B"]["state"], "QUEUED")
        self.assertEqual(items["C"]["state"], "QUEUED")
        self.assertEqual(new["rework_scope"]["mode"], "selective")

    def test_no_trustworthy_scope_keeps_legacy_full_reset(self) -> None:
        old = _old_group()
        old["delivery"]["failure"]["evidence"].pop("failed_task_ids", None)
        new = ExecutionService._apply_rework_carryover(_new_group(), old, None)
        self.assertEqual(new["rework_scope"]["mode"], "legacy_full_reset")
        for tid, item in new["items"].items():
            self.assertEqual(item["state"], "QUEUED", tid)
            self.assertIsNone(item["claim"], tid)
        self.assertEqual(new["rework_scope"]["preserved_task_ids"], [])

    def test_unknown_directive_ids_do_not_partially_preserve(self) -> None:
        new = ExecutionService._apply_rework_carryover(
            _new_group(), _old_group(), {"failed_task_ids": ["NOT-IN-GROUP"]}
        )
        self.assertEqual(new["rework_scope"]["mode"], "legacy_full_reset")
        for tid, item in new["items"].items():
            self.assertEqual(item["state"], "QUEUED", tid)

    def test_explicit_directive_wins_over_stored_evidence(self) -> None:
        # Only B is reset even though a stale stored receipt names both A and B.
        old = _old_group()
        old["delivery"]["failure"]["evidence"]["failed_task_ids"] = ["A", "B"]
        old["delivery"]["failure"]["evidence"]["failures"] = ["[A] bad", "[B] bad"]
        new = ExecutionService._apply_rework_carryover(
            _new_group(), old, {"failed_task_ids": ["B"]}
        )
        self.assertEqual(new["items"]["A"]["state"], "APPROVED")
        self.assertEqual(new["items"]["B"]["state"], "QUEUED")
        self.assertEqual(new["rework_scope"]["mode"], "selective")


if __name__ == "__main__":
    unittest.main()

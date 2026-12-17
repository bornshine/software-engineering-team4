"""Unit tests for the read-only dependency ordering projection (arch-order/v1).

The projection is display-only: it derives module waves, module-to-module links
and intra-module task rounds from task ``depends_on`` plus hard dependency
links. Soft contract/arbitration links must never influence ordering.
"""

from __future__ import annotations

import unittest

from orchestrator.topology import _apply_order_projection, _arch_order_waves


def _task(tid: str, deps: list[str] | None = None) -> dict:
    return {"task_id": tid, "depends_on": list(deps or [])}


def _module(mid: str, tasks: list[dict]) -> dict:
    return {"module_id": mid, "tasks": tasks}


def _cross(a: str, b: str, kind: str, hard: bool) -> dict:
    return {
        "from_module": a,
        "to_module": b,
        "kind": kind,
        "hard": hard,
    }


class TestArchOrdering(unittest.TestCase):
    def _chain(self):
        modules = [
            _module("BOOT", [_task("TECH-001")]),
            _module("M01", [_task("SYS-001", ["TECH-001"])]),
            _module("M02", [_task("SYS-002", ["SYS-001"])]),
            _module("M03", [_task("SYS-003", ["SYS-002"])]),
            _module("ACC", [_task("QA-FINAL", ["SYS-003"])]),
        ]
        mapping = {
            "TECH-001": "BOOT",
            "SYS-001": "M01",
            "SYS-002": "M02",
            "SYS-003": "M03",
            "QA-FINAL": "ACC",
        }
        return modules, mapping

    def test_waves_follow_cross_module_depends_on(self) -> None:
        modules, mapping = self._chain()
        ordering = _apply_order_projection(modules, [], mapping)
        self.assertEqual(ordering["schema_version"], "arch-order/v1")
        self.assertEqual(ordering["method"], "dependency_waves")
        self.assertEqual(ordering["wave_count"], 5)
        self.assertEqual([w["module_ids"] for w in ordering["waves"]], [["BOOT"], ["M01"], ["M02"], ["M03"], ["ACC"]])
        self.assertEqual(ordering["waves"][0]["label"], "第 1 波")
        self.assertEqual(ordering["waves"][4]["label"], "第 5 波")
        by_id = {m["module_id"]: m for m in modules}
        self.assertEqual([by_id[mid]["wave"] for mid in ["BOOT", "M01", "M02", "M03", "ACC"]], [0, 1, 2, 3, 4])
        self.assertEqual([by_id[mid]["order"] for mid in ["BOOT", "M01", "M02", "M03", "ACC"]], [1, 2, 3, 4, 5])
        self.assertEqual([by_id[mid]["wave_label"] for mid in ["BOOT", "M01", "M02", "M03", "ACC"]], ["第 1 波", "第 2 波", "第 3 波", "第 4 波", "第 5 波"])
        self.assertEqual(by_id["M02"]["module_depends_on"], ["M01"])
        self.assertEqual(by_id["M01"]["module_blocks"], ["M02"])
        self.assertFalse(any(m["cyclic"] for m in modules))

    def test_parallel_modules_share_wave_and_order_is_plan_stable(self) -> None:
        modules = [
            _module("BOOT", [_task("TECH-001")]),
            _module("B", [_task("B-1", ["TECH-001"])]),
            _module("A", [_task("A-1", ["TECH-001"])]),
            _module("C", [_task("C-1", ["A-1", "B-1"])]),
        ]
        mapping = {"TECH-001": "BOOT", "A-1": "A", "B-1": "B", "C-1": "C"}
        ordering = _apply_order_projection(modules, [], mapping)
        self.assertEqual(ordering["wave_count"], 3)
        self.assertEqual(ordering["waves"][1]["module_ids"], ["B", "A"])
        self.assertEqual(ordering["waves"][1]["count"], 2)
        by_id = {m["module_id"]: m for m in modules}
        # Plan order is preserved in the array; order is the display rank.
        self.assertEqual([m["module_id"] for m in modules], ["BOOT", "B", "A", "C"])
        self.assertEqual(by_id["B"]["order"], 2)
        self.assertEqual(by_id["A"]["order"], 3)
        self.assertEqual(by_id["B"]["wave"], 1)
        self.assertEqual(by_id["A"]["wave"], 1)
        self.assertEqual(by_id["C"]["module_depends_on"], ["B", "A"])

    def test_hard_dependency_cross_link_orders_modules(self) -> None:
        modules = [
            _module("BOOT", [_task("TECH-001")]),
            _module("M01", [_task("SYS-001", ["TECH-001"])]),
            _module("M02", [_task("SYS-002")]),
            _module("ACC", [_task("QA-FINAL")]),
        ]
        mapping = {"TECH-001": "BOOT", "SYS-001": "M01", "SYS-002": "M02", "QA-FINAL": "ACC"}
        links = [
            _cross("M01", "M02", "dependency", True),
            _cross("M02", "ACC", "dependency", True),
        ]
        ordering = _apply_order_projection(modules, links, mapping)
        by_id = {m["module_id"]: m for m in modules}
        self.assertEqual(ordering["wave_count"], 4)
        self.assertEqual(by_id["M02"]["wave"], 2)
        self.assertEqual(by_id["ACC"]["wave"], 3)
        self.assertEqual(ordering["soft_links_ignored"], 0)

    def test_soft_links_never_create_order_or_cycles(self) -> None:
        modules, mapping = self._chain()
        links = [
            _cross("ACC", "BOOT", "arbitration", True),
            _cross("M03", "M01", "contract", False),
            _cross("M01", "M03", "arbitration", False),
        ]
        ordering = _apply_order_projection(modules, links, mapping)
        by_id = {m["module_id"]: m for m in modules}
        self.assertEqual(ordering["soft_links_ignored"], 3)
        self.assertEqual(by_id["BOOT"]["wave"], 0)
        self.assertEqual(by_id["M01"]["wave"], 1)
        self.assertEqual(by_id["M03"]["wave"], 3)
        self.assertEqual(ordering["cyclic_modules"], [])
        self.assertEqual(ordering["wave_count"], 5)

    def test_intra_module_rounds_are_parallel_when_independent(self) -> None:
        modules = [
            _module(
                "M01",
                [
                    _task("A"),
                    _task("B"),
                    _task("C", ["A"]),
                    _task("D", ["B", "C"]),
                    _task("E", ["D"]),
                ],
            ),
            _module("M02", [_task("X"), _task("Y", ["A", "X"])]),
        ]
        mapping = {"A": "M01", "B": "M01", "C": "M01", "D": "M01", "E": "M01", "X": "M02", "Y": "M02"}
        ordering = _apply_order_projection(modules, [], mapping)
        m1 = modules[0]
        self.assertEqual({t["task_id"]: t["seq"] for t in m1["tasks"]}, {"A": 1, "B": 1, "C": 2, "D": 3, "E": 4})
        self.assertEqual({t["task_id"]: t["order"] for t in m1["tasks"]}, {"A": 1, "B": 2, "C": 3, "D": 4, "E": 5})
        self.assertEqual(m1["task_batches"][0]["task_ids"], ["A", "B"])
        self.assertTrue(m1["task_batches"][0]["parallel"])
        self.assertEqual(m1["task_batches"][1]["task_ids"], ["C"])
        self.assertFalse(m1["task_batches"][1]["parallel"])
        self.assertEqual(m1["task_order"], ["A", "B", "C", "D", "E"])
        # Session-task array order is preserved for backward compatibility.
        self.assertEqual([t["task_id"] for t in m1["tasks"]], ["A", "B", "C", "D", "E"])
        m2 = modules[1]
        self.assertEqual({t["task_id"]: t["seq"] for t in m2["tasks"]}, {"X": 1, "Y": 2})
        y = [t for t in m2["tasks"] if t["task_id"] == "Y"][0]
        self.assertEqual(y["intra_depends_on"], ["X"])
        self.assertEqual(y["cross_depends_on"], [{"task_id": "A", "module_id": "M01"}])
        self.assertEqual(ordering["waves"][0]["module_ids"], ["M01"])
        self.assertEqual(ordering["waves"][1]["module_ids"], ["M02"])

    def test_task_ordering_is_deterministic_for_same_seq(self) -> None:
        modules = [_module("M01", [_task("Z"), _task("A"), _task("M")])]
        mapping = {"Z": "M01", "A": "M01", "M": "M01"}
        _apply_order_projection(modules, [], mapping)
        self.assertEqual([t["task_id"] for t in sorted(modules[0]["tasks"], key=lambda t: t["task_id"])], ["A", "M", "Z"])
        self.assertEqual(modules[0]["task_order"], ["Z", "A", "M"])
        self.assertEqual(modules[0]["task_batches"][0]["parallel"], True)

    def test_cycle_is_flagged_and_does_not_hang(self) -> None:
        modules = [
            _module("START", [_task("S-1")]),
            _module("A", [_task("A-1", ["S-1"])]),
            _module("B", [_task("B-1")]),
            _module("C", [_task("C-1")]),
        ]
        mapping = {"S-1": "START", "A-1": "A", "B-1": "B", "C-1": "C"}
        links = [
            _cross("A", "B", "dependency", True),
            _cross("B", "A", "dependency", True),
            _cross("A", "C", "dependency", True),
        ]
        ordering = _apply_order_projection(modules, links, mapping)
        by_id = {m["module_id"]: m for m in modules}
        self.assertEqual(set(ordering["cyclic_modules"]), {"A", "B"})
        self.assertTrue(by_id["A"]["cyclic"])
        self.assertTrue(by_id["B"]["cyclic"])
        self.assertFalse(by_id["START"]["cyclic"])
        self.assertFalse(by_id["C"]["cyclic"])
        # Cyclic modules are kept visible after the acyclic waves.
        self.assertEqual(ordering["waves"][0]["module_ids"], ["START"])
        self.assertGreater(by_id["A"]["wave"], by_id["START"]["wave"])
        self.assertEqual(len(ordering["waves"]), 3)

    def test_duplicate_and_self_edges_are_ignored(self) -> None:
        waves, cyclic, order = _arch_order_waves(
            ["A", "B"],
            [("A", "B"), ("A", "B"), ("A", "A"), ("UNKNOWN", "B"), ("B", "MISSING")],
        )
        self.assertEqual(waves, {"A": 0, "B": 1})
        self.assertEqual(cyclic, set())
        self.assertEqual(order, ["A", "B"])

    def test_empty_modules(self) -> None:
        ordering = _apply_order_projection([], [], {})
        self.assertEqual(ordering["wave_count"], 0)
        self.assertEqual(ordering["waves"], [])
        self.assertEqual(ordering["cyclic_modules"], [])

    def test_unknown_task_dependencies_do_not_create_module_edges(self) -> None:
        modules = [_module("M01", [_task("A", ["GHOST"])]), _module("M02", [_task("B")])]
        mapping = {"A": "M01", "B": "M02"}
        ordering = _apply_order_projection(modules, [], mapping)
        self.assertEqual(ordering["wave_count"], 1)
        self.assertEqual(ordering["waves"][0]["module_ids"], ["M01", "M02"])
        node_a = modules[0]["tasks"][0]
        self.assertEqual(node_a["seq"], 1)

    def test_missing_dependency_task_still_orders_module(self) -> None:
        # B depends on a task in M01 that has no session record; module edge is
        # still visible from the plan-defined task id, while seq ignores the
        # absent intra-module dependency.
        modules = [
            _module("M01", [_task("A", ["MISSING-LOCAL"])]),
            _module("M02", [_task("B")]),
        ]
        mapping = {"A": "M01", "B": "M02"}
        links = [_cross("M01", "M02", "dependency", True)]
        _apply_order_projection(modules, links, mapping)
        self.assertEqual(modules[0]["tasks"][0]["seq"], 1)
        self.assertEqual(modules[0]["module_blocks"], ["M02"])
        self.assertEqual(modules[1]["wave"], 1)


if __name__ == "__main__":
    unittest.main()

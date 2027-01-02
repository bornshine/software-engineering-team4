"""Item 40 regression tests: L2 handoff loading with human-approved 4B subjective waivers.

当且仅当 approval_signature.status == "APPROVED" 且全部确定性机械拦截器均为
True 时，允许 Step 4B 主观体验体检项（pacing_and_cognitive_load_audit /
understanding_echo_aligned / feasibility_cold_reader_audit）为 False 的已冻结
handoff 包被 L2/L3 加载；任一机械拦截器为 False 或未获 APPROVED 签批仍严格拒收。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable

from orchestrator.contract_validator import validate_handoff_bundle
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.contract_validator import (
    SUBJECTIVE_4B_EXPERIENCE_KEYS,
    validate_handoff_for_execution,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import OrchestratorError
from se_contracts.state_owner import force_rmtree

ROOT = Path(__file__).resolve().parents[1]
REAL_HANDOFF = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"

MECHANICAL_KEYS = (
    "linked_gdd_ref_integrity",
    "gdd_bidirectional_na_closed",
    "system_no_how_blacklist_clean",
    "cross_table_state_event_closed",
    "no_placeholder_words_clean",
)


def _l2_config(root: Path) -> dict[str, Any]:
    return {
        "state_root": str(root / "l2_state"),
        "workspace_root": str(root / "l2_ws"),
        "ingest": {"auxiliary_files": "compat"},
        "qa_model": {"mode": "mock", "vision": True, "timeout_sec": 60},
        "policy": {
            "max_attempts": 3,
            "human_spot_check": [],
            "oversized_task_hours": 16,
        },
        "budget": {
            "project_cost_cap": 50.0,
            "project_call_cap": 2000,
            "per_attempt_call_cap": 40,
        },
        "estimation": {"mode": "baseline", "rework_ratio": 0.5},
        "test_mode": {"all_workers_mock": True},
    }


class Item40L2Handoff4BHumanWaiverTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="rjgc_item40_"))

    def tearDown(self) -> None:
        force_rmtree(self._tmp)

    def _copy_handoff(self, name: str) -> Path:
        dst = self._tmp / name
        shutil.copytree(REAL_HANDOFF, dst)
        return dst

    def _mutate_manifest(
        self, handoff_dir: Path, mutate: Callable[[dict[str, Any]], None]
    ) -> None:
        mpath = handoff_dir / "manifest.json"
        data = json.loads(mpath.read_text(encoding="utf-8"))
        mutate(data)
        mpath.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def _prepare_4b_waiver_manifest(self, handoff_dir: Path) -> None:
        """Self-contained 4B waiver fixture: mechanical all True, 3 subjective False."""
        def mutate(data: dict[str, Any]) -> None:
            ic = data.setdefault("interceptors_passed", {})
            for key in MECHANICAL_KEYS:
                ic[key] = True
            for key in SUBJECTIVE_4B_EXPERIENCE_KEYS:
                ic[key] = False
            data.setdefault("approval_signature", {})["status"] = "APPROVED"

        self._mutate_manifest(handoff_dir, mutate)

    def test_real_handoff_4b_false_with_human_approval_is_accepted(self) -> None:
        """Committed fixture with mechanical all True + APPROVED + 3 subjective 4B False."""
        handoff = self._copy_handoff("fixture_4b_waiver")
        self._prepare_4b_waiver_manifest(handoff)
        data = json.loads((handoff / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(data["approval_signature"]["status"], "APPROVED")
        for key in MECHANICAL_KEYS:
            self.assertTrue(data["interceptors_passed"][key], key)
        for key in SUBJECTIVE_4B_EXPERIENCE_KEYS:
            self.assertIs(data["interceptors_passed"][key], False, key)

        bundle = load_handoff_bundle(handoff)
        result = validate_handoff_bundle(bundle)
        self.assertTrue(result.passed)
        self.assertTrue(
            any("INFO_ITEM40_4B_HUMAN_WAIVER" in w for w in result.warnings),
            result.warnings,
        )

        validated = validate_handoff_for_execution(handoff)
        self.assertEqual(validated.manifest.project_id, "xiyou-nverguo")

        engine = OrchestratorEngine(
            _l2_config(self._tmp),
            base_dir=ROOT,
            force_mock=True,
            channel=InMemoryExecutionChannel(blob_root=self._tmp / "blobs"),
        )
        state, load_mode = engine.load_project(handoff)
        self.assertEqual(state.project_id, "xiyou-nverguo")
        self.assertEqual(load_mode, "NEW")

    def test_any_mechanical_interceptor_false_still_rejected_even_approved(self) -> None:
        for key in MECHANICAL_KEYS:
            with self.subTest(key=key):
                handoff = self._copy_handoff(f"bad_mech_{key}")
                self._prepare_4b_waiver_manifest(handoff)
                self._mutate_manifest(
                    handoff,
                    lambda d, k=key: d["interceptors_passed"].__setitem__(k, False),
                )
                bundle = load_handoff_bundle(handoff)
                with self.assertRaises(OrchestratorError) as ctx:
                    validate_handoff_bundle(bundle)
                self.assertEqual(ctx.exception.code, "ERR_UPSTREAM_INTERCEPTOR_FAILED")
                with self.assertRaises(OrchestratorError) as ctx2:
                    validate_handoff_for_execution(handoff)
                self.assertEqual(ctx2.exception.code, "ERR_UPSTREAM_INTERCEPTOR_FAILED")

    def test_unapproved_signature_still_rejected_even_all_true(self) -> None:
        handoff = self._copy_handoff("bad_unapproved")
        self._prepare_4b_waiver_manifest(handoff)

        def mutate(d: dict[str, Any]) -> None:
            d["approval_signature"]["status"] = "PENDING"
            for k in list(d["interceptors_passed"]):
                d["interceptors_passed"][k] = True

        self._mutate_manifest(handoff, mutate)
        bundle = load_handoff_bundle(handoff)
        with self.assertRaises(OrchestratorError) as ctx:
            validate_handoff_bundle(bundle)
        self.assertEqual(ctx.exception.code, "ERR_HANDOFF_NOT_APPROVED")
        with self.assertRaises(OrchestratorError) as ctx2:
            validate_handoff_for_execution(handoff)
        self.assertEqual(ctx2.exception.code, "ERR_HANDOFF_NOT_APPROVED")


if __name__ == "__main__":
    unittest.main()

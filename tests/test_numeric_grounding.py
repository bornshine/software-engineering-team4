"""P0-3 SYS 数值接地最小版：注册表提取 + 裸数值扫描 + L1 接入。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestrator.engine import OrchestratorEngine
from se_contracts.check_registry import NUMERIC_GROUNDING_CHECK_ID
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.numeric_grounding import (
    NumericGroundingConfig,
    build_numeric_registry,
    extract_numbers,
    scan_numeric_grounding,
)
from se_contracts.schemas import ArtifactFile, ArtifactManifest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"

HANDOFF = {
    "handoff.system": "按压满 2.5 秒触发回档，节奏惩罚 30 点，推进速度 0.5。",
    "handoff.gdd": "一局时长 180 秒，容错 3 次。",
}


class TestNumericRegistry(unittest.TestCase):
    def test_extract_with_provenance_and_skip_ids_and_colors(self):
        registry = build_numeric_registry({
            **HANDOFF,
            "handoff.art": "REQ-ART-001-7 使用色板 #E8C547，尺寸见规格。",
        })
        self.assertEqual(registry[2.5], ["handoff.system"])
        self.assertEqual(registry[30.0], ["handoff.system"])
        self.assertEqual(registry[180.0], ["handoff.gdd"])
        # 标识符内数字与色值不进注册表
        self.assertNotIn(7.0, registry)
        self.assertNotIn(8.0, registry)
        self.assertEqual(extract_numbers("版本 v1.2.3 发布"), [])


class TestNumericScan(unittest.TestCase):
    def setUp(self):
        self.registry = build_numeric_registry(HANDOFF)

    def test_grounded_numbers_pass(self):
        result = scan_numeric_grounding(
            {"scene.yaml": "hold_sec: 2.5\npenalty: 30\nlimit_sec: 180\n"},
            self.registry)
        self.assertTrue(result["passed"])
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["grounded_count"], 3)

    def test_invented_number_flagged_warn_by_default(self):
        result = scan_numeric_grounding(
            {"scene.yaml": "hold_sec: 2.5\npenalty: 45\n"}, self.registry)
        # 默认提示级：标记但不挡通过
        self.assertTrue(result["passed"])
        self.assertEqual(len(result["findings"]), 1)
        finding = result["findings"][0]
        self.assertEqual(finding["value"], 45.0)
        self.assertEqual(finding["severity"], "warning")
        self.assertIn("无出处", finding["feedback"])

    def test_invented_number_hard_rejected_in_fail_mode(self):
        result = scan_numeric_grounding(
            {"sys.py": "PENALTY = 45\n"}, self.registry,
            NumericGroundingConfig(mode="fail"))
        self.assertFalse(result["passed"])
        self.assertEqual(result["findings"][0]["severity"], "error")

    def test_structural_numbers_exempt(self):
        text = (
            "frame: 12\nwidth: 1280\nheight: 720\nindex: 5\n"
            "value = arr[7]\nstyle = '16px'\nflag = 1\nother = 0\npair = 2\n"
            "color = '#E8C547'\n"
        )
        result = scan_numeric_grounding({"scene.yaml": text}, self.registry,
                                        NumericGroundingConfig(mode="fail"))
        self.assertTrue(result["passed"], result["findings"])
        self.assertGreater(result["exempt_count"], 0)

    def test_derived_percent_and_millis_grounded(self):
        # 注册表 0.5 <-> 产物 50（百分比）；2.5 秒 <-> 2500 毫秒
        result = scan_numeric_grounding(
            {"sys.py": "rate_pct = 50\nhold_ms = 2500\n"}, self.registry,
            NumericGroundingConfig(mode="fail"))
        self.assertTrue(result["passed"], result["findings"])

    def test_configurable_whitelist_and_off_mode(self):
        cfg = NumericGroundingConfig(mode="fail", whitelist_values={0.0, 1.0, 45.0})
        result = scan_numeric_grounding({"sys.py": "PENALTY = 45\n"}, self.registry, cfg)
        self.assertTrue(result["passed"])
        off = scan_numeric_grounding({"sys.py": "PENALTY = 45\n"}, self.registry,
                                     NumericGroundingConfig(mode="off"))
        self.assertTrue(off["passed"])
        self.assertEqual(off["findings"], [])


class TestLevel1NumericGrounding(unittest.TestCase):
    def test_sys_record_warn_default_and_fail_configurable(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = OrchestratorEngine(
                {"state_root": str(Path(tmp) / "st"), "workspace_root": str(Path(tmp) / "ws")},
                base_dir=ROOT, force_mock=True)
            engine.load_project(FIXTURE)
            session = engine.get_session("xiyou-nverguo")
            bundle = engine._get_bundle(session)
            sys_task = next(t for t in session.tasks.values() if t.kind.value == "SYS")
            ws = Path(tmp) / "ws_sys"
            scope = list(sys_task.writable_paths)[0].rstrip("/") + "/"
            rel = f"{scope}grounding_probe.py"
            (ws / rel).parent.mkdir(parents=True, exist_ok=True)
            (ws / rel).write_text("INVENTED_PENALTY = 98765\n", encoding="utf-8")
            manifest = ArtifactManifest(task_id=sys_task.task_id, attempt=1, files=[
                ArtifactFile(path=rel, sha256=compute_file_sha256(ws / rel))])

            rep = run_level1_checks(session, bundle, sys_task, manifest, ws, [rel],
                                    is_mock_mode=True)
            rec = next(r for r in rep.check_records
                       if r.check_id == NUMERIC_GROUNDING_CHECK_ID)
            self.assertEqual(rec.result, "PASS")  # 默认提示级
            self.assertEqual(rec.evidence["mode"], "warn")
            self.assertTrue(any(f["value"] == 98765.0 for f in rec.evidence["findings"]),
                            rec.evidence)

            rep_fail = run_level1_checks(session, bundle, sys_task, manifest, ws, [rel],
                                         is_mock_mode=True, numeric_grounding_mode="fail")
            rec_fail = next(r for r in rep_fail.check_records
                            if r.check_id == NUMERIC_GROUNDING_CHECK_ID)
            self.assertEqual(rec_fail.result, "FAIL")
            self.assertFalse(rep_fail.passed)


if __name__ == "__main__":
    unittest.main()

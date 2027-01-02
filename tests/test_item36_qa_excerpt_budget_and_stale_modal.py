"""Item 36: L2 QA / QA-FINAL 关键入口文件摘录预算扩容与 L2-4 确定性门回归。

- 任意 2D 游戏常见的 ~28 KB 主入口脚本（如 game/src/main.gd）必须完整进入
  L2 QA / QA-FINAL 摘录，L2-4 确定性门零截断违规；
- 真正超过新单文件上限 64 KB 的关键文件仍须 truncated=True 并被确定性门阻断，
  绝不放宽防误放行门禁。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from se_contracts import level2_qa as qa
from se_contracts.schemas import Level1Report, TaskKind, TaskRecord


class Item36QaExcerptBudgetTests(unittest.TestCase):
    KEY = "game/src/main.gd"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="item36_l2_excerpt_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _ctx(self) -> dict:
        return {
            "acceptance_criteria": [],
            "output_contract": {
                "required_files": [self.KEY],
                "engine_plugin_id": "godot4-2d",
            },
        }

    def _write_package(self, key_size: int, small_count: int = 0, small_size: int = 2000):
        key_path = self.root / self.KEY
        key_path.parent.mkdir(parents=True, exist_ok=True)
        # 用合法 GDScript 注释填充，确保读取的是真实 UTF-8 字符数而非字节猜测。
        line = "# item36 main entry filler line\n"
        body = (line * ((key_size // len(line)) + 1))[:key_size]
        key_path.write_text(body, encoding="utf-8")
        names = [self.KEY]
        for i in range(small_count):
            rel = f"game/src/aux_{i:02d}.gd"
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x" * small_size, encoding="utf-8")
            names.append(rel)
        return names

    def _run_shared_path(self, names):
        ctx = self._ctx()
        budget = qa._l2_excerpt_budget(ctx, self.root, names)
        excerpts, _ = qa.collect_artifact_excerpts(self.root, names, **budget)
        task = SimpleNamespace(task_id="M01", kind="PROG", req_id=None)
        gate = qa.evaluate_l2_contract_grounding(
            task, ctx, self.root, names, excerpts=excerpts
        )
        return budget, excerpts, gate

    def test_28k_key_entry_fully_visible_zero_truncation_violations(self) -> None:
        names = self._write_package(28000)
        budget, excerpts, gate = self._run_shared_path(names)
        self.assertEqual(budget["max_chars_per_file"], 64000)
        self.assertGreaterEqual(budget["max_total_chars"], 160000)
        entry = {e["path"]: e for e in excerpts}[self.KEY]
        self.assertFalse(entry["truncated"])
        self.assertGreaterEqual(entry["excerpt_chars"], 28000)
        self.assertEqual(len(entry["content"]), 28000)
        status = {s["path"]: s for s in gate["key_file_excerpt_status"]}
        self.assertIn(self.KEY, status)
        self.assertFalse(status[self.KEY]["truncated"])
        self.assertGreaterEqual(status[self.KEY]["excerpt_chars"], 28000)
        self.assertEqual(gate["precheck"]["truncated_key_files"], [])
        self.assertFalse(
            any("截断" in str(v) for v in gate["violations"]),
            gate["violations"],
        )

        # L2 QA / QA-FINAL 实际构造的审阅消息（build_l2_review_messages）同样完整可见。
        task = TaskRecord(
            task_id="M01",
            title="主入口脚本",
            kind=TaskKind.INTEG,
            dev_stage="DEV_STAGE_2",
            role="ROLE_INTEG_DEV",
            req_id=None,
            priority="P0",
            depends_on=[],
            writable_paths=["game/src/"],
        )
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={})
        messages = qa.build_l2_review_messages(
            task, self._ctx(), l1, self.root, list(names), candidate_files=list(names)
        )
        payload = json.loads(messages[1]["content"])
        payload_entry = {e["path"]: e for e in payload["artifact_excerpts"]}[self.KEY]
        self.assertFalse(payload_entry["truncated"])
        self.assertGreaterEqual(payload_entry["excerpt_chars"], 28000)
        payload_status = {
            s["path"]: s for s in payload["contract_grounding"]["key_file_excerpt_status"]
        }
        self.assertFalse(payload_status[self.KEY]["truncated"])
        self.assertEqual(payload["contract_grounding"]["precheck"]["truncated_key_files"], [])

    def test_70k_key_entry_over_new_cap_still_truncated_and_gate_blocked(self) -> None:
        names = self._write_package(70000)
        budget, excerpts, gate = self._run_shared_path(names)
        self.assertEqual(budget["max_chars_per_file"], 64000)
        entry = {e["path"]: e for e in excerpts}[self.KEY]
        self.assertTrue(entry["truncated"])
        self.assertEqual(entry["excerpt_limit"], 64000)
        self.assertEqual(entry["excerpt_chars"], 64000)
        status = {s["path"]: s for s in gate["key_file_excerpt_status"]}
        self.assertTrue(status[self.KEY]["truncated"])
        self.assertEqual(status[self.KEY]["excerpt_chars"], 64000)
        self.assertEqual(status[self.KEY]["excerpt_limit"], 64000)
        self.assertEqual(gate["precheck"]["truncated_key_files"], [self.KEY])
        self.assertTrue(
            any(self.KEY in str(v) and "截断" in str(v) for v in gate["violations"]),
            gate["violations"],
        )

    def test_key_entry_prioritized_over_many_auxiliary_files(self) -> None:
        names = self._write_package(60000, small_count=10, small_size=20000)
        _, excerpts, gate = self._run_shared_path(names)
        by_path = {e["path"]: e for e in excerpts}
        self.assertFalse(by_path[self.KEY]["truncated"])
        self.assertEqual(by_path[self.KEY]["excerpt_chars"], 60000)
        self.assertEqual(gate["precheck"]["truncated_key_files"], [])


if __name__ == "__main__":
    unittest.main()

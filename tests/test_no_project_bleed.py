"""Regression tests: another project's rules/IDs must never bleed into L3 contexts/prompts.

The xiyou-nverguo rules (ST_WATER_CURSE_STAGE / EVT_DRINK_RIVER_WATER / curse_system /
court_system / 落胎泉 / 宵禁 ...) were previously hardcoded into TECH/SYS context and
producer prompt, contaminating every project (e.g. handoff/proj-cc59fe 求职现形记).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from execution_plane import Producer, StandaloneExecutionRuntime
from execution_plane.service import build_producer_replay_rules
from se_contracts.context import pack_task_context

ROOT = Path(__file__).resolve().parents[1]
PROJ_HANDOFF = ROOT / "handoff" / "proj-cc59fe" / "v1.0.0"
PROJECT = "proj-cc59fe"

BANNED_TOKENS = (
    "ST_WATER_CURSE_STAGE",
    "EVT_DRINK_RIVER_WATER",
    "落胎泉",
    "宵禁",
    "curse_system",
    "court_system",
    "replay_harness.ts",
    "IN_SPRING_SAMPLE_SAMPLE",
    "ST_COURT_SUSPICION",
)


class _Captured(Exception):
    pass


@unittest.skipUnless(PROJ_HANDOFF.is_dir(), "proj-cc59fe handoff not present")
class NoProjectBleedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="no_bleed_")
        root = Path(cls._tmp.name)
        rt = StandaloneExecutionRuntime(
            {"state_root": str(root / "l3_state"), "execution_http_bridge": True},
            base_dir=ROOT,
            force_mock=False,
        )
        cls.session = rt.load_handoff(PROJ_HANDOFF, engine_plugin_id="html5-web", selection_source="test")
        cls.bundle = rt._bundles[PROJECT]
        cls.rt = rt

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _assert_clean(self, text: str, label: str) -> None:
        for token in BANNED_TOKENS:
            self.assertNotIn(token, text, f"{label} leaked 其它项目标识符: {token}")

    def test_pack_task_context_is_clean_for_proj_tech_and_sys(self) -> None:
        for tid in ("TECH-001", "SYS-001"):
            with self.subTest(task_id=tid):
                task = self.session.tasks[tid]
                ctx = pack_task_context(self.session, self.bundle, task)
                blob = json.dumps(ctx, ensure_ascii=False)
                self._assert_clean(blob, f"{tid} context")
                if tid == "TECH-001":
                    self.assertIn("runtime_environment_note", ctx["requirement"])
                    self.assertNotIn("frame_priority_semantics", ctx["requirement"])
                    self.assertNotIn("contract_action_event_mapping", ctx["requirement"])
                    self.assertIn("allowed_contract_ids", ctx["output_contract"])
                    allowed = ctx["output_contract"]["allowed_contract_ids"]
                    self.assertIn("EVT_CASE_OPENED", allowed["events"])
                    self.assertIn("ST_CASE_OPEN", allowed["states"])
                    self.assertIn("IN_SYS_001_1_2A11C2", allowed["inputs"])
                else:
                    allowed = ctx["output_contract"]["allowed_contract_ids"]
                    self.assertIn("IN_SYS_001_1_2A11C2", allowed["inputs"])

    def test_producer_prompt_is_clean_and_uses_current_harness(self) -> None:
        # 1) Extracted prompt helper stays generic for both TECH and SYS.
        for tid in ("TECH-001", "SYS-001"):
            with self.subTest(task_id=tid):
                task = self.session.tasks[tid]
                ctx = pack_task_context(self.session, self.bundle, task)
                rules = build_producer_replay_rules(self.session, task, ctx)
                self._assert_clean(rules, f"{tid} replay rules")
                self.assertIn("output_contract.allowed_contract_ids", rules)
                self.assertIn("node tools/build_check.mjs", rules)
                self.assertIn("node tools/run_smoke_tests.mjs", rules)
                self.assertIn("node tools/scenario_replay.mjs {scenario_file}", rules)

        # 2) Full _produce path: capture the instructions actually sent to the producer.
        captured: dict = {}

        class FakeCalls:
            last_model_used = ""

            def call(self, agent, instructions, context):
                captured["instructions"] = instructions
                captured["context"] = context
                raise _Captured()

        producer = Producer(
            adapter="api",
            provider="compatible",
            model="producer-test",
            api_base="https://gateway.example/v1",
            api_key_env="SE_EXEC_TEST_API_KEY",
            id="bleed-1",
            discipline="tech",
        )
        for tid in ("TECH-001", "SYS-001"):
            with self.subTest(produce_task=tid):
                task = self.session.tasks[tid]
                item = {
                    "task_id": tid,
                    "source_task_id": tid,
                    "versions": [],
                    "feedback": "",
                    "write_scope": list(task.writable_paths),
                    "depends_on": [],
                }
                captured.clear()
                with self.assertRaises(_Captured):
                    self.rt.service._produce(
                        self.session,
                        self.bundle,
                        {"items": {}},
                        item,
                        {"per_attempt_call_cap": 2},
                        agent=producer,
                        reviewer=None,
                        calls=FakeCalls(),
                    )
                instructions = captured["instructions"]
                self._assert_clean(instructions, f"{tid} producer instructions")
                self._assert_clean(
                    json.dumps(captured["context"], ensure_ascii=False),
                    f"{tid} producer context",
                )
                self.assertIn("node tools/scenario_replay.mjs {scenario_file}", instructions)


if __name__ == "__main__":
    unittest.main()

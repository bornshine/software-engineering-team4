"""L3 Roster 11 角色默认模型表断言（速度优化配置，2026-12-17 拍板）。

覆盖：
- ``Roster.defaults()`` 11 角色默认 model 名逐一等于拍板表
  （程序/叙事/美术/音频 × 执行/验收 + 分派 + 合流 + 总合流 QA）
- 只换 model 名：adapter/provider 占位语义不变
  （生产/验收/分派/合流为未配置的 api 占位，total_qa 为 mock 占位）
- ``se_contracts.model_pool`` 的 L3_DEFAULT_* 常量与 Roster 默认一致，
  且 ``to_l3_roster`` 缺槽回退（dispatch/merge/total_qa）同表
- total_qa 与 merge 不同 provider+model 的独立性校验保留
- 存量 roster（无 total_qa）加载补默认仍为 qwen4-max mock 占位
"""

from __future__ import annotations

import unittest

from execution_plane.ai import Roster, default_total_qa, validated_roster
from se_contracts.model_pool import (
    L3_DEFAULT_DISPATCH_MODEL,
    L3_DEFAULT_MERGE_MODEL,
    L3_DEFAULT_PRODUCER_MODELS,
    L3_DEFAULT_REVIEWER_MODELS,
    L3_DEFAULT_TOTAL_QA_MODEL,
    ModelPool,
    to_l3_roster,
)

#: 拍板表（system=程序 / narrative=叙事 / art=美术 / audio=音频）
EXPECTED_PRODUCERS = {
    "system": "qwen3-coder-flash",
    "narrative": "qwen4-max",
    "art": "qwen3.7-plus",
    "audio": "qwen-flash",
}
EXPECTED_REVIEWERS = {
    "system": "glm-5.4",
    "narrative": "glm-5.3",
    "art": "deepseek-v4.1-flash-1214",
    "audio": "deepseek-v4.1-flash",
}
EXPECTED_DISPATCH = "qwen-flash"
EXPECTED_MERGE = "kimi-k2.7-code"
EXPECTED_TOTAL_QA = "qwen4-max"


class TestRosterDefaultModels(unittest.TestCase):
    def test_eleven_role_default_model_names(self) -> None:
        roster = Roster.defaults()
        self.assertEqual(len(roster.models()), 11)
        self.assertEqual(
            {agent.discipline: agent.model for agent in roster.producers},
            EXPECTED_PRODUCERS,
        )
        self.assertEqual(
            {kind: agent.model for kind, agent in roster.reviewers.items()},
            EXPECTED_REVIEWERS,
        )
        self.assertEqual(roster.dispatch.model, EXPECTED_DISPATCH)
        self.assertEqual(roster.merge.model, EXPECTED_MERGE)
        self.assertEqual(roster.total_qa.model, EXPECTED_TOTAL_QA)

    def test_adapter_provider_placeholder_semantics_unchanged(self) -> None:
        roster = Roster.defaults()
        # 只预填 model 名，不擅自启用付费调用：其余角色仍为未配置 api 占位
        for role, agent in roster.models().items():
            if role == "total_qa":
                continue
            self.assertEqual(agent.adapter, "api", role)
            self.assertEqual(agent.provider, "openai", role)
        # total_qa 仍为 mock 占位，live 池下被标记拒绝（不静默回落 mock 证据）
        self.assertEqual(roster.total_qa.adapter, "mock")
        self.assertEqual(roster.total_qa.provider, "mock")
        self.assertTrue(roster.total_qa_config().get("mock_blocked_in_live"))
        self.assertEqual(roster.mode, "live")
        self.assertEqual(roster.effective_mode(), "live")

    def test_model_pool_constants_match_roster_defaults(self) -> None:
        self.assertEqual(L3_DEFAULT_PRODUCER_MODELS, EXPECTED_PRODUCERS)
        self.assertEqual(L3_DEFAULT_REVIEWER_MODELS, EXPECTED_REVIEWERS)
        self.assertEqual(L3_DEFAULT_DISPATCH_MODEL, EXPECTED_DISPATCH)
        self.assertEqual(L3_DEFAULT_MERGE_MODEL, EXPECTED_MERGE)
        self.assertEqual(L3_DEFAULT_TOTAL_QA_MODEL, EXPECTED_TOTAL_QA)
        self.assertEqual(default_total_qa().model, EXPECTED_TOTAL_QA)

    def test_to_l3_roster_missing_slot_fallbacks_use_same_table(self) -> None:
        exported = to_l3_roster(ModelPool(mode="live", slots={}))
        self.assertEqual(exported["dispatch"]["model"], EXPECTED_DISPATCH)
        self.assertEqual(exported["merge"]["model"], EXPECTED_MERGE)
        self.assertEqual(exported["total_qa"]["model"], EXPECTED_TOTAL_QA)
        self.assertEqual(exported["total_qa"]["adapter"], "mock")
        self.assertEqual(exported["total_qa"]["provider"], "mock")

    def test_total_qa_merge_independence_validation_retained(self) -> None:
        roster = Roster.defaults()
        # 默认组合本身异构：total_qa 与 merge 模型名不同
        self.assertNotEqual(roster.total_qa.model, roster.merge.model)
        payload = roster.model_dump(mode="json")
        for role in ("merge", "total_qa"):
            payload[role].update(
                adapter="api",
                provider="compatible",
                model=EXPECTED_TOTAL_QA,
                api_base="https://example.invalid/v1",
            )
        with self.assertRaises(Exception) as ctx:
            validated_roster(payload)
        self.assertIn("total_qa", str(ctx.exception))

    def test_legacy_roster_without_total_qa_gets_new_default(self) -> None:
        legacy = Roster.defaults().model_dump(mode="json")
        legacy.pop("total_qa", None)
        restored = validated_roster(legacy)
        self.assertEqual(restored.total_qa.adapter, "mock")
        self.assertEqual(restored.total_qa.model, EXPECTED_TOTAL_QA)


if __name__ == "__main__":
    unittest.main()

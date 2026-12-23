"""Program (system/SYS) producer-model escalation after repeated rework.

Covers the generic mechanism in execution_plane/escalation.py plus its two
wiring points: ExecutionAiRunner.run_prepared (swap the producer model for
the attempt, attach the event to the artifact) and the service submit path
(persist the event into the item record + execution event stream).
No real API calls: producers/reviewers are plain specs and produce_fn is a
fake that captures the agent it was handed.
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from execution_plane.ai import ExecutionAiRunner, Model, Producer, Roster
from execution_plane.escalation import (
    EscalationPolicy,
    default_escalation_policies,
    resolve_escalation,
    rework_breakdown,
)
from se_contracts.budget import BudgetGuard


def producer(model="qwen3-coder-flash", provider="compatible", **kw):
    return Producer(id="system", discipline="system", adapter="api",
                    provider=provider, model=model,
                    api_base="https://example.invalid/v1", **kw)


def reviewer(model="glm-5.4", provider="compatible"):
    return Model(adapter="api", provider=provider, model=model,
                 api_base="https://example.invalid/v1")


def item(task_id="SYS-001", machine=0, god=0, versions=0, discipline="system"):
    return {
        "task_id": task_id,
        "discipline": discipline,
        "machine_gap_count": machine,
        "god_reject_count": god,
        "versions": [{"version": i + 1} for i in range(versions)],
    }


class TestResolveEscalation(unittest.TestCase):
    def test_below_threshold_no_escalation(self):
        agent = producer()
        for rework in (item(), item(machine=1, versions=1), item(god=1, versions=1)):
            effective, event = resolve_escalation(
                agent, reviewer(), discipline="system", item=rework)
            self.assertIs(effective, agent)
            self.assertIsNone(event)

    def test_full_two_reworks_escalates_to_qwen4_max(self):
        agent = producer()
        # 机检打回 1 + 人工打回 1 = 返工 2，第三次生产升级
        effective, event = resolve_escalation(
            agent, reviewer(), discipline="system",
            item=item(machine=1, god=1, versions=2))
        self.assertEqual(effective.model, "qwen4-max")
        # 只换 model 名：adapter/provider/endpoint/id 不变，roster 原件不被改写
        self.assertEqual((effective.adapter, effective.provider, effective.api_base, effective.id),
                         (agent.adapter, agent.provider, agent.api_base, agent.id))
        self.assertEqual(agent.model, "qwen3-coder-flash")
        self.assertTrue(event["escalated"])
        self.assertEqual(event["reason"], "rework_threshold_reached")
        self.assertEqual(event["task_id"], "SYS-001")
        self.assertEqual(event["original_model"], "qwen3-coder-flash")
        self.assertEqual(event["escalation_model"], "qwen4-max")
        self.assertEqual(event["rework_count"], 2)
        self.assertEqual(event["rework_threshold"], 2)
        self.assertEqual(event["reviewer_model"], "glm-5.4")

    def test_rework_count_covers_countless_bounce_paths(self):
        # 无计数打回路径（编排 REWORK_TASK / 封版退回）只留版本历史，仍计返工
        breakdown = rework_breakdown(item(machine=0, god=0, versions=2))
        self.assertEqual(breakdown["rework_count"], 2)
        # 机检打回同时涨计数与版本，不得双计
        breakdown = rework_breakdown(item(machine=2, versions=2))
        self.assertEqual(breakdown["rework_count"], 2)
        effective, event = resolve_escalation(
            producer(), reviewer(), discipline="system", item=item(versions=3))
        self.assertEqual(effective.model, "qwen4-max")
        self.assertEqual(event["rework_count"], 3)

    def test_reviewer_same_provider_model_refuses_escalation(self):
        agent = producer()
        # 升级模型与同工种验收同 provider+model：拒绝升级、记录原因、用原模型
        effective, event = resolve_escalation(
            agent, reviewer(model="qwen4-max"), discipline="system",
            item=item(machine=2, versions=2))
        self.assertIs(effective, agent)
        self.assertFalse(event["escalated"])
        self.assertEqual(event["reason"], "reviewer_model_conflict")
        self.assertEqual(event["escalation_model"], "qwen4-max")
        self.assertEqual(event["reviewer_model"], "qwen4-max")
        self.assertEqual(event["rework_count"], 2)
        self.assertEqual(event["task_id"], "SYS-001")

    def test_same_model_name_other_provider_is_not_a_conflict(self):
        # 硬规则是 provider+model：验收在另一 provider 上同名不构成冲突
        effective, event = resolve_escalation(
            producer(provider="compatible"),
            reviewer(model="qwen4-max", provider="openai"),
            discipline="system", item=item(god=2, versions=2))
        self.assertTrue(event["escalated"])
        self.assertEqual(effective.model, "qwen4-max")

    def test_other_disciplines_off_by_default_but_configurable(self):
        nar = Producer(id="narrative", discipline="narrative", adapter="api",
                       provider="compatible", model="cheap-nar",
                       api_base="https://example.invalid/v1")
        effective, event = resolve_escalation(
            nar, reviewer(model="glm-5.3"), discipline="narrative",
            item=item(task_id="NAR-001", machine=5, versions=5, discipline="narrative"))
        self.assertIs(effective, nar)
        self.assertIsNone(event)
        # 配置开启后同一机制对叙事同样生效（阈值/模型可调）
        policies = default_escalation_policies()
        policies["narrative"] = EscalationPolicy(
            enabled=True, rework_threshold=3, model="big-nar")
        effective, event = resolve_escalation(
            nar, reviewer(model="glm-5.3"), discipline="narrative",
            item=item(task_id="NAR-001", machine=2, versions=2, discipline="narrative"),
            policies=policies)
        self.assertIsNone(event)
        effective, event = resolve_escalation(
            nar, reviewer(model="glm-5.3"), discipline="narrative",
            item=item(task_id="NAR-001", machine=3, versions=3, discipline="narrative"),
            policies=policies)
        self.assertEqual(effective.model, "big-nar")
        self.assertTrue(event["escalated"])

    def test_tech_items_follow_system_policy(self):
        effective, event = resolve_escalation(
            producer(), reviewer(), discipline="tech",
            item=item(task_id="TECH-001", machine=2, versions=2, discipline="tech"))
        self.assertEqual(effective.model, "qwen4-max")
        self.assertEqual(event["discipline"], "system")

    def test_mock_producer_and_already_escalated_are_recorded_not_swapped(self):
        mock_agent = Producer(id="system", discipline="system",
                              adapter="mock", provider="mock", model="qwen3-coder-flash")
        effective, event = resolve_escalation(
            mock_agent, reviewer(), discipline="system", item=item(machine=2, versions=2))
        self.assertIs(effective, mock_agent)
        self.assertEqual(event["reason"], "mock_producer_not_escalated")

        strong = producer(model="qwen4-max")
        effective, event = resolve_escalation(
            strong, reviewer(), discipline="system", item=item(machine=2, versions=2))
        self.assertIs(effective, strong)
        self.assertEqual(event["reason"], "already_on_escalation_model")

    def test_fallback_onto_reviewer_model_is_cleared(self):
        agent = producer(fallback_model="glm-5.4")
        effective, event = resolve_escalation(
            agent, reviewer(), discipline="system", item=item(machine=2, versions=2))
        self.assertTrue(event["escalated"])
        self.assertEqual(effective.fallback_model, "")
        self.assertEqual(event["fallback_cleared"], "glm-5.4")

    def test_roster_escalation_config_defaults_and_roundtrip(self):
        roster = Roster.defaults()
        system = roster.escalation["system"]
        self.assertTrue(system.enabled)
        self.assertEqual(system.rework_threshold, 2)
        self.assertEqual(system.model, "qwen4-max")
        # 美术升级档默认开启（2026-12-21 修复轮 D，M05 收敛瓶颈）
        self.assertTrue(roster.escalation["art"].enabled)
        self.assertEqual(roster.escalation["art"].model, "qwen4-max")
        for kind in ("narrative", "audio"):
            self.assertFalse(roster.escalation[kind].enabled, kind)
        # public_settings 原样回传（前端口径）与存量 JSON（无 escalation）都可用
        again = Roster.model_validate(roster.public_settings())
        self.assertEqual(again.escalation["system"].model, "qwen4-max")
        legacy = roster.model_dump(mode="json")
        legacy.pop("escalation")
        self.assertTrue(Roster.model_validate(legacy).escalation["system"].enabled)
        # 部分配置自动补齐其余工种默认
        partial = roster.model_dump(mode="json")
        partial["escalation"] = {"system": {"enabled": False,
                                            "rework_threshold": 4, "model": "qwen4-max"}}
        merged = Roster.model_validate(partial)
        self.assertFalse(merged.escalation["system"].enabled)
        self.assertEqual(merged.escalation["system"].rework_threshold, 4)
        self.assertIn("narrative", merged.escalation)


def live_roster(reviewer_model="glm-5.4"):
    payload = Roster.defaults().model_dump(mode="json")
    payload["mode"] = "live"
    for agent in payload["producers"]:
        agent.update(adapter="api", provider="compatible",
                     api_base="https://example.invalid/v1")
        if agent["discipline"] == "system":
            agent["model"] = "qwen3-coder-flash"
    for kind, agent in payload["reviewers"].items():
        agent.update(adapter="api", provider="compatible",
                     api_base="https://example.invalid/v1")
    payload["reviewers"]["system"]["model"] = reviewer_model
    for role in ("dispatch", "merge", "total_qa"):
        payload[role].update(adapter="api", provider="compatible",
                             api_base="https://example.invalid/v1")
    payload["total_qa"]["model"] = "independent-total-qa-test"
    return Roster.model_validate(payload)


class TestRunnerWiring(unittest.TestCase):
    def _run_submit(self, roster, task_item):
        runner = ExecutionAiRunner(BudgetGuard())
        seen = {}

        def fake_produce(session, bundle, group, it, budget, *, agent, reviewer, calls, review_lock):
            seen["agent"] = agent
            seen["reviewer"] = reviewer
            return {"artifact_id": it["task_id"], "version": len(it["versions"]) + 1,
                    "producer": agent.id, "worker_model": agent.model,
                    "checks": [{"check_id": "X", "result": "PASS"}]}

        prepared = {
            "roster": roster,
            "group": {"group_id": "G1", "dispatch_ai": {"assignments": {}}},
            "item": task_item,
            "budget": {"per_attempt_call_cap": 2},
            "input_sha256": "sha",
        }
        result = runner.run_prepared(
            fake_produce, SimpleNamespace(project_id="p1"), None,
            "submit", prepared, calls=Mock())
        return seen, result

    def test_runner_escalates_producer_and_attaches_event(self):
        roster = live_roster()
        seen, result = self._run_submit(roster, item(machine=1, god=1, versions=2))
        self.assertEqual(seen["agent"].model, "qwen4-max")
        self.assertEqual(seen["reviewer"].model, "glm-5.4")
        event = result["artifact"]["model_escalation"]
        self.assertTrue(event["escalated"])
        self.assertEqual(event["original_model"], "qwen3-coder-flash")
        self.assertEqual(event["escalation_model"], "qwen4-max")
        self.assertEqual(event["rework_count"], 2)
        self.assertEqual(event["task_id"], "SYS-001")
        self.assertIs(result["model_escalation"], event)
        # roster 配置原件不被升级改写
        system = next(a for a in roster.producers if a.discipline == "system")
        self.assertEqual(system.model, "qwen3-coder-flash")

    def test_runner_below_threshold_keeps_original_model(self):
        seen, result = self._run_submit(live_roster(), item(machine=1, versions=1))
        self.assertEqual(seen["agent"].model, "qwen3-coder-flash")
        self.assertNotIn("model_escalation", result["artifact"])
        self.assertIsNone(result["model_escalation"])

    def test_runner_conflict_keeps_original_and_records_block(self):
        seen, result = self._run_submit(
            live_roster(reviewer_model="qwen4-max"), item(machine=2, versions=2))
        self.assertEqual(seen["agent"].model, "qwen3-coder-flash")
        event = result["artifact"]["model_escalation"]
        self.assertFalse(event["escalated"])
        self.assertEqual(event["reason"], "reviewer_model_conflict")


class TestServiceEventRecord(unittest.TestCase):
    def test_submit_persists_escalation_event_to_stream_and_item(self):
        from execution_plane.service import ExecutionService

        service = ExecutionService.__new__(ExecutionService)
        emitted = []
        service._emit = lambda db, key, group, event_type, payload, *a, **kw: emitted.append(
            (event_type, payload))
        service._capacity = lambda db, session, plan: {"budget": {"per_attempt_call_cap": 2}}

        task_item = {
            "task_id": "SYS-001", "discipline": "system", "rigidity": "AUTO",
            "state": "EXECUTING", "state_revision": 3, "generation": 1,
            "claim": {"generation": 1, "token": "tok", "expires_at": time.time() + 600},
            "depends_on": [], "versions": [{"version": 1}, {"version": 2}],
            "machine_gap_count": 2, "god_reject_count": 0, "autorun_retry_count": 0,
            "feedback": [], "input_fingerprint": "fp",
        }
        group = {"group_id": "G1", "items": {"SYS-001": task_item},
                 "delivery": None, "pending_review": None, "state_revision": 1,
                 "manifest": {"authorization_id": "auth", "revision_seq": 1}}
        from execution_plane.revision import artifact_input
        event = {"task_id": "SYS-001", "discipline": "system", "escalated": True,
                 "reason": "rework_threshold_reached", "rework_count": 2,
                 "original_model": "qwen3-coder-flash", "escalation_model": "qwen4-max"}
        artifact = {"artifact_id": "SYS-001", "version": 3, "producer": "system",
                    "worker_model": "qwen4-max", "worker_mode": "api",
                    "checks": [{"check_id": "X", "result": "PASS"}],
                    "model_escalation": event}
        checked = {"artifact": artifact,
                   "input_sha256": artifact_input(group, task_item)}
        body = {"task_id": "SYS-001", "expected_revision": 3,
                "generation": 1, "claim_token": "tok"}
        service._item_action(
            db=None, key=("p1", "v1"), plan={}, group=group,
            session=SimpleNamespace(), bundle=None, action="submit",
            body=body, checked_ai=checked)

        escalation_events = [(t, p) for t, p in emitted if t.startswith("model_escalation")
                             or t == "model_escalated"]
        self.assertEqual(len(escalation_events), 1, emitted)
        event_type, payload = escalation_events[0]
        self.assertEqual(event_type, "model_escalated")
        self.assertEqual(payload["task_id"], "SYS-001")
        self.assertEqual(payload["original_model"], "qwen3-coder-flash")
        self.assertEqual(payload["escalation_model"], "qwen4-max")
        self.assertEqual(payload["rework_count"], 2)
        self.assertEqual(payload["artifact_version"], 3)
        self.assertEqual(task_item["model_escalation_events"], [event])
        self.assertEqual(task_item["versions"][-1]["model_escalation"], event)


if __name__ == "__main__":
    unittest.main()

"""§8.6 最小集回归：任务级模型熔断、JSON 解析护栏、producer/total_qa 独立性硬拦截。

全部使用 mock 模型调用（替换 ``Calls._call_with_configured_fallback`` 或假 opener），
不调真实 API。熔断时钟为手动推进的假时钟，不真的等冷却。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from execution_plane.ai import (
    CIRCUIT_BANNED_MODELS,
    Calls,
    Model,
    ModelCircuitBreaker,
    Roster,
    normalize_model_identity,
    parse_model_json,
    validated_roster,
)
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import OrchestratorError

ROOT = Path(__file__).resolve().parents[1]
LIVE_ROSTER_FIXTURE = ROOT / "fixtures" / "config" / "l3_roster_live.json"


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _spec(model: str = "qwen3.8-max", *, fallback_model: str = "", provider: str = "compatible") -> Model:
    # 回环 api_base 让 check_ready 免于真实密钥（access_key 对回环地址返回占位）。
    return Model(
        provider=provider,
        model=model,
        api_base="http://127.0.0.1:9/v1",
        max_attempts=1,
        fallback_model=fallback_model,
    )


def _timeout_failure(*_args, **_kwargs):
    raise OrchestratorError(
        "ERR_EXEC_AI_PROVIDER",
        "模型在 300 秒内未响应。",
        {"reason": "timeout"},
    )


def _ok(payload: dict):
    def _impl(_spec, _instructions, _context):
        return dict(payload)
    return _impl


class CircuitBreakerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.breaker = ModelCircuitBreaker(threshold=2, cooldown_sec=600.0, clock=self.clock)
        self.calls = Calls(BudgetGuard({}), circuit_breaker=self.breaker)
        self.ctx = {"task_id": "SYS-001"}

    def test_consecutive_timeouts_trip_and_switch_to_fallback(self):
        spec = _spec(fallback_model="qwen4-max")
        with patch.object(self.calls, "_call_with_configured_fallback", side_effect=_timeout_failure):
            for _ in range(2):
                with self.assertRaises(OrchestratorError):
                    self.calls.call(spec, "Return JSON.", self.ctx)
        self.assertIn("circuit_opened", [e["event"] for e in self.calls.circuit_events])
        # 第三次调用：熔断中，切 fallback_model 同档替代。
        seen = []

        def capture(s, _i, _c):
            seen.append(s.model)
            return {"ok": True}

        with patch.object(self.calls, "_call_with_configured_fallback", side_effect=capture):
            self.assertEqual(self.calls.call(spec, "Return JSON.", self.ctx), {"ok": True})
        self.assertEqual(seen, ["qwen4-max"])
        self.assertEqual(self.calls.last_circuit_fallback, "qwen4-max")
        self.assertIn("circuit_open_fallback", [e["event"] for e in self.calls.circuit_events])

    def test_below_threshold_does_not_trip(self):
        spec = _spec(fallback_model="qwen4-max")
        seen = []

        def flaky(s, _i, _c):
            seen.append(s.model)
            if len(seen) == 1:
                raise OrchestratorError("ERR_EXEC_AI_PROVIDER", "超时", {"reason": "timeout"})
            return {"ok": True}

        with patch.object(self.calls, "_call_with_configured_fallback", side_effect=flaky):
            with self.assertRaises(OrchestratorError):
                self.calls.call(spec, "Return JSON.", self.ctx)
            self.assertEqual(self.calls.call(spec, "Return JSON.", self.ctx), {"ok": True})
            self.assertEqual(self.calls.call(spec, "Return JSON.", self.ctx), {"ok": True})
        self.assertEqual(seen, ["qwen3.8-max"] * 3)
        self.assertNotIn("circuit_open_fallback", [e["event"] for e in self.calls.circuit_events])

    def test_cooldown_half_open_recovers_on_success(self):
        spec = _spec(fallback_model="qwen4-max")
        with patch.object(self.calls, "_call_with_configured_fallback", side_effect=_timeout_failure):
            for _ in range(2):
                with self.assertRaises(OrchestratorError):
                    self.calls.call(spec, "Return JSON.", self.ctx)
        seen = []
        with patch.object(self.calls, "_call_with_configured_fallback",
                          side_effect=lambda s, _i, _c: seen.append(s.model) or {"ok": True}):
            # 冷却中：仍走替代。
            self.calls.call(spec, "Return JSON.", self.ctx)
            self.assertEqual(seen[-1], "qwen4-max")
            # 冷却结束：允许一次半开试探回主模型，成功后熔断关闭清零。
            self.clock.advance(601.0)
            self.calls.call(spec, "Return JSON.", self.ctx)
            self.assertEqual(seen[-1], "qwen3.8-max")
            self.assertIn("circuit_half_open_probe", [e["event"] for e in self.calls.circuit_events])
            self.assertIn("circuit_closed", [e["event"] for e in self.calls.circuit_events])
            self.assertEqual(self.breaker.snapshot(), {})
            # 关闭后不再切替代。
            self.calls.call(spec, "Return JSON.", self.ctx)
            self.assertEqual(seen[-1], "qwen3.8-max")

    def test_half_open_probe_failure_reopens(self):
        spec = _spec(fallback_model="qwen4-max")
        with patch.object(self.calls, "_call_with_configured_fallback", side_effect=_timeout_failure):
            for _ in range(2):
                with self.assertRaises(OrchestratorError):
                    self.calls.call(spec, "Return JSON.", self.ctx)
            self.clock.advance(601.0)
            # 半开试探失败：重新计时冷却。
            with self.assertRaises(OrchestratorError):
                self.calls.call(spec, "Return JSON.", self.ctx)
        self.assertIn("circuit_reopened", [e["event"] for e in self.calls.circuit_events])
        seen = []
        with patch.object(self.calls, "_call_with_configured_fallback",
                          side_effect=lambda s, _i, _c: seen.append(s.model) or {"ok": True}):
            self.calls.call(spec, "Return JSON.", self.ctx)
        self.assertEqual(seen, ["qwen4-max"])

    def test_alternate_never_banned_and_peer_mapping(self):
        # fallback_model 是禁令模型时跳过；magpie 多厂商网关落预置同档映射，非 magpie 不跨厂商硬塞。
        for banned in CIRCUIT_BANNED_MODELS:
            spec = _spec(fallback_model=banned, provider="magpie")
            alternate = self.calls._circuit_alternate(spec)
            self.assertIsNotNone(alternate)
            self.assertNotIn(normalize_model_identity(alternate.model), CIRCUIT_BANNED_MODELS)
            self.assertEqual(alternate.model, "qwen4-max")  # qwen3.8-max 的同档映射
            non_magpie = _spec(fallback_model=banned, provider="compatible")
            self.assertIsNone(self.calls._circuit_alternate(non_magpie))
        # 无 fallback：magpie 下 glm-5.4 按预置映射切 qwen3.8-max。
        alternate = self.calls._circuit_alternate(_spec("glm-5.4", provider="magpie"))
        self.assertEqual(alternate.model, "qwen3.8-max")

    def test_roster_reviewer_alternate_and_auto_prefix(self):
        roster = NS(
            producers=[NS(provider="compatible", model="glm-5.4", discipline="system")],
            reviewer_for=lambda _d: NS(provider="compatible", model="qwen4-max"),
        )
        self.calls.roster = roster
        alternate = self.calls._circuit_alternate(_spec("glm-5.4"))
        self.assertEqual(alternate.model, "qwen4-max")
        # reviewer 跨 provider 不可信（替代沿用 spec 的网关与密钥）：跳过；magpie 落同档映射，非 magpie 返回 None。
        self.calls.roster = NS(
            producers=[NS(provider="magpie", model="glm-5.4", discipline="system")],
            reviewer_for=lambda _d: NS(provider="openai", model="gpt-x"),
        )
        alternate = self.calls._circuit_alternate(_spec("glm-5.4", provider="magpie"))
        self.assertEqual(alternate.model, "qwen3.8-max")
        self.assertIsNone(self.calls._circuit_alternate(_spec("glm-5.4", provider="compatible")))
        # magpie auto/ 路由前缀保持。
        alternate = self.calls._circuit_alternate(
            _spec("auto/qwen3.8-max", fallback_model="qwen4-max", provider="magpie"))
        self.assertEqual(alternate.model, "auto/qwen4-max")


class ParseModelJsonTests(unittest.TestCase):
    def test_plain_text_raises(self):
        with self.assertRaises(ValueError):
            parse_model_json("当然可以，这个游戏可以这样设计……")

    def test_fenced_json(self):
        self.assertEqual(parse_model_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(parse_model_json('```\n{"a": 1}\n```'), {"a": 1})
        # 未闭合围栏（截断在围栏内但 JSON 本身完整）。
        self.assertEqual(parse_model_json('```json\n{"a": 1}'), {"a": 1})

    def test_truncated_json_raises(self):
        with self.assertRaises(ValueError):
            parse_model_json('{"files": [{"path": "a.gd", "content": "x')

    def test_json_with_surrounding_prose(self):
        self.assertEqual(parse_model_json('以下是结果：\n{"a": 1}\n以上。'), {"a": 1})
        # 首个完整 JSON 数组包装为 {"result": [...]}。
        self.assertEqual(parse_model_json('前缀 [1, 2, 3] 后缀'), {"result": [1, 2, 3]})

    def test_calls_invalid_json_returns_structured_error(self):
        from unittest.mock import Mock
        from io import BytesIO

        body = json.dumps({
            "choices": [{"finish_reason": "stop",
                         "message": {"content": "这不是 JSON，只是散文。"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }).encode()
        opener = Mock()
        opener.open.return_value = BytesIO(body)
        calls = Calls(BudgetGuard({}), opener=opener, circuit_breaker=self._fresh_breaker())
        with self.assertRaises(OrchestratorError) as raised:
            calls.call(_spec(), "Return JSON.", {"task_id": "SYS-002"})
        err = raised.exception
        self.assertEqual(err.code, "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(err.details["reason"], "invalid_model_json")
        self.assertIn("这不是 JSON", err.details["content_head"])

    @staticmethod
    def _fresh_breaker():
        return ModelCircuitBreaker(threshold=99, cooldown_sec=600.0, clock=FakeClock())


def _live_slot(model: str) -> dict:
    return {"adapter": "api", "provider": "magpie", "model": model,
            "api_base": "http://127.0.0.1:3425/v1"}


def _roster_payload(producer_model: str, total_qa_model: str) -> dict:
    return {
        "mode": "live",
        "producers": [
            {"id": kind, "discipline": kind,
             **_live_slot(producer_model if kind == "system" else "auto/qwen3.8-max")}
            for kind in ("system", "narrative", "art", "audio")
        ],
        "reviewers": {kind: _live_slot("auto/glm-5.4")
                      for kind in ("system", "narrative", "art", "audio")},
        "dispatch": _live_slot("auto/deepseek-v4.1-flash"),
        "merge": _live_slot("auto/kimi-k2.7-code"),
        "total_qa": _live_slot(total_qa_model),
    }


class RosterIndependenceTests(unittest.TestCase):
    def test_same_provider_same_model_blocked(self):
        # 保存口径经 validate_model_settings 统一包成结构化 OrchestratorError（ERR_EXEC_AI_CONFIG）。
        with self.assertRaises(OrchestratorError) as raised:
            validated_roster(_roster_payload("auto/qwen4-max", "auto/qwen4-max"))
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_CONFIG")
        message = str(raised.exception)
        self.assertIn("producer:system", message)
        self.assertIn("total_qa", message)

    def test_different_model_passes(self):
        roster = validated_roster(_roster_payload("auto/qwen3.8-max", "auto/qwen4-max"))
        self.assertEqual(roster.total_qa.model, "auto/qwen4-max")

    def test_auto_prefix_equivalence_blocked(self):
        # 规范化比较：auto/ 路由前缀与大小写差异不改变身份。
        for producer_model, qa_model in (("auto/qwen4-max", "qwen4-max"),
                                         ("QWEN4-MAX", "auto/qwen4-max")):
            with self.subTest(producer=producer_model, total_qa=qa_model):
                with self.assertRaises(OrchestratorError) as raised:
                    validated_roster(_roster_payload(producer_model, qa_model))
                self.assertEqual(raised.exception.code, "ERR_EXEC_AI_CONFIG")
                self.assertIn("producer:system", str(raised.exception))
        # 同 provider 不同模型、或同模型不同 provider 都不构成硬冲突。
        validated_roster(_roster_payload("auto/qwen3.8-max", "auto/qwen4-max"))
        cross_provider = _roster_payload("auto/qwen4-max", "auto/qwen4-max")
        cross_provider["total_qa"]["provider"] = "compatible"
        validated_roster(cross_provider)

    def test_mock_total_qa_placeholder_exempt(self):
        # mock 占位（未配置真实 QA）不产生真实证据，不触发硬冲突。
        payload = _roster_payload("auto/qwen4-max", "auto/qwen4-max")
        payload["total_qa"] = {"adapter": "mock", "provider": "mock", "model": "qwen4-max"}
        validated_roster(payload)

    def test_current_live_fixture_passes(self):
        payload = json.loads(LIVE_ROSTER_FIXTURE.read_text(encoding="utf-8"))
        validated_roster(payload)

    def test_defaults_pass(self):
        Roster.defaults()

    def test_producer_fallback_cannot_match_reviewer_or_total_qa(self):
        payload = _roster_payload("auto/qwen3.8-max", "auto/qwen4-max")
        payload["producers"][0]["fallback_model"] = "auto/glm-5.4"  # matches system reviewer
        with self.assertRaises(OrchestratorError) as raised:
            validated_roster(payload)
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_CONFIG")
        self.assertIn("reviewer:system", str(raised.exception))

        payload2 = _roster_payload("auto/qwen3.8-max", "auto/qwen4-max")
        payload2["producers"][0]["fallback_model"] = "qwen4-max"  # matches total_qa (ignoring auto/)
        with self.assertRaises(OrchestratorError) as raised2:
            validated_roster(payload2)
        self.assertEqual(raised2.exception.code, "ERR_EXEC_AI_CONFIG")
        self.assertIn("total_qa", str(raised2.exception))

        # Cross-family fallback distinct from reviewer and total_qa passes cleanly.
        payload3 = _roster_payload("auto/qwen3.8-max", "auto/qwen4-max")
        payload3["producers"][0]["fallback_model"] = "auto/kimi-k3.1-pro"
        roster = validated_roster(payload3)
        self.assertEqual(roster.producers[0].fallback_model, "auto/kimi-k3.1-pro")

    def test_producer_429_switches_to_cross_family_fallback_model(self):
        from io import BytesIO
        from unittest.mock import Mock
        from urllib.error import HTTPError
        from execution_plane.ai import Producer

        seen_models: list[str] = []

        def fake_open(request, timeout=None):
            body = json.loads(request.data.decode("utf-8"))
            seen_models.append(body["model"])
            if body["model"] == "qwen3.8-max":
                raise HTTPError(request.full_url, 429, "Too Many Requests", {}, BytesIO(b"rate limited"))
            return BytesIO(json.dumps({
                "model": "kimi-k3.1-pro",
                "choices": [{"finish_reason": "stop", "message": {"content": '{"files": [{"path": "a.json", "content": "{}"}]}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10},
            }).encode("utf-8"))

        opener = Mock()
        opener.open.side_effect = fake_open
        calls = Calls(
            BudgetGuard({}),
            opener=opener,
            circuit_breaker=ModelCircuitBreaker(threshold=99, cooldown_sec=600.0, clock=FakeClock()),
        )
        producer = Producer(
            id="system",
            discipline="system",
            provider="compatible",
            model="qwen3.8-max",
            fallback_model="kimi-k3.1-pro",
            api_base="http://127.0.0.1:9/v1",
            max_attempts=2,
            retry_backoff_sec=0.0,
        )
        result = calls.call(producer, "Return JSON.", {"task_id": "SYS-002"})
        self.assertEqual(seen_models, ["qwen3.8-max", "qwen3.8-max", "kimi-k3.1-pro"])
        self.assertEqual(result["files"][0]["path"], "a.json")
        self.assertTrue(calls.last_used_fallback)
        self.assertEqual(calls.last_model_used, "kimi-k3.1-pro")
        self.assertEqual(calls.failed_attempts_by_reason.get("http_429"), 2)
        self.assertIsNone(calls.last_error)


if __name__ == "__main__":
    unittest.main()

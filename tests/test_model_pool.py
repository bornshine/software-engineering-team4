"""统一模型池契约（se_contracts/model_pool.py）的真实断言测试。

覆盖：
- 模式解析优先级与冲突（CLI/配置硬约束 > 持久化 > 默认 live）
- live 模式拒绝 mock slot；mock 必须显式声明
- L1/L2/L3 三处 from_*/to_* 往返一致（用仓库里真实存在的配置文件）
- public_view/public_settings 脱敏不含 api_key
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from se_contracts.model_pool import (
    ERR_MOCK_NOT_EXPLICIT,
    ERR_MODE_CONFLICT,
    ERR_SLOT_INVALID,
    ModelPool,
    ModelSlot,
    PoolModeError,
    from_l1_specs,
    from_l2_qa_spec,
    from_l3_roster,
    inspect_pool_mode,
    normalize_mode,
    resolve_pool_mode,
    to_l1_specs,
    to_l2_qa_spec,
    to_l3_roster,
)

ROOT = Path(__file__).resolve().parents[1]
# L1/L2/L3 真实默认配置的受控快照（无凭据、随仓库跟踪）。运行期
# .deliberation/、.orchestrator/、.execution_plane/ 被 gitignore，干净
# worktree / 评审环境没有本机副本；改指受控快照保持单测环境自包含（AGENTS.md §4.1）。
L1_SETTINGS = ROOT / "fixtures" / "config" / "l1_runtime_settings_live.json"
L2_SETTINGS = ROOT / "fixtures" / "config" / "l2_qa_settings_live.json"
L3_ROSTER = ROOT / "fixtures" / "config" / "l3_roster_live.json"


def _live_slot(role: str = "lead_designer", **kwargs) -> ModelSlot:
    payload = {
        "role": role,
        "adapter": "api",
        "provider": "magpie",
        "model": "auto/deepseek-v4.1-flash",
        "api_base": "http://127.0.0.1:3425/v1",
        "api_key_env": "MAGPIE_API_KEY",
    }
    payload.update(kwargs)
    return ModelSlot(**payload)


class TestModeResolution(unittest.TestCase):
    """resolve_pool_mode / inspect_pool_mode 的优先级与冲突语义。"""

    def test_default_is_live(self) -> None:
        self.assertEqual(resolve_pool_mode(False, False, {}), "live")
        self.assertEqual(resolve_pool_mode(False, False, None), "live")
        self.assertEqual(resolve_pool_mode(False, False, {"force_mock": False}), "live")

    def test_cli_mock_is_hard_constraint(self) -> None:
        # 持久化写 live 也不能把 --mock 反转为 live
        self.assertEqual(resolve_pool_mode(True, False, {"mode": "live"}), "mock")
        self.assertEqual(resolve_pool_mode(True, False, {"force_mock": False}), "mock")
        self.assertEqual(resolve_pool_mode(True, False, {"pool_mode": "live"}), "mock")

    def test_config_test_mode_is_hard_constraint(self) -> None:
        self.assertEqual(resolve_pool_mode(False, True, {"mode": "live"}), "mock")
        resolution = inspect_pool_mode(False, True, {})
        self.assertEqual(resolution.mode, "mock")
        self.assertIn("config_test_mode", resolution.source)

    def test_persisted_mock_is_not_promoted_to_live(self) -> None:
        # 持久化 mock 且无显式 live：不得静默升级为 live
        self.assertEqual(resolve_pool_mode(False, False, {"force_mock": True}), "mock")
        self.assertEqual(resolve_pool_mode(False, False, {"mode": "mock"}), "mock")
        self.assertEqual(resolve_pool_mode(False, False, {"pool_mode": "mock"}), "mock")

    def test_persisted_legacy_aliases(self) -> None:
        self.assertEqual(resolve_pool_mode(False, False, {"mode": "api"}), "live")
        self.assertEqual(resolve_pool_mode(False, False, {"mode": "cli"}), "live")
        self.assertEqual(normalize_mode("REAL"), "live")
        self.assertEqual(normalize_mode("mock"), "mock")
        self.assertIsNone(normalize_mode(""))
        self.assertIsNone(normalize_mode(None))
        # 来源标识：持久化设置（无论来自 mode 还是 force_mock）统一报 persisted
        self.assertEqual(inspect_pool_mode(False, False, {"mode": "api"}).source, "persisted")
        self.assertEqual(inspect_pool_mode(False, False, {"force_mock": False}).source, "persisted")
        self.assertEqual(inspect_pool_mode(False, False, {}).source, "default")

    def test_conflicting_persisted_settings_raise_with_error_code(self) -> None:
        with self.assertRaises(PoolModeError) as ctx:
            resolve_pool_mode(False, False, {"mode": "live", "force_mock": True})
        self.assertEqual(ctx.exception.code, ERR_MODE_CONFLICT)
        # 非抛异常版本供状态输出使用：带明确错误码，不静默选边
        resolution = inspect_pool_mode(False, False, {"mode": "live", "force_mock": True})
        self.assertFalse(resolution.ok)
        self.assertEqual(resolution.error_code, ERR_MODE_CONFLICT)
        self.assertEqual(resolution.mode, "mock")  # 保守：冲突时按 mock 报告
        # 反向矛盾同样拒绝静默选边
        with self.assertRaises(PoolModeError) as reverse:
            resolve_pool_mode(False, False, {"mode": "mock", "force_mock": False})
        self.assertEqual(reverse.exception.code, ERR_MODE_CONFLICT)
        reverse_res = inspect_pool_mode(False, False, {"pool_mode": "mock", "force_mock": False})
        self.assertFalse(reverse_res.ok)
        self.assertEqual(reverse_res.error_code, ERR_MODE_CONFLICT)
        self.assertEqual(reverse_res.mode, "mock")

    def test_invalid_persisted_mode_raises_stable_error(self) -> None:
        with self.assertRaises(PoolModeError) as ctx:
            resolve_pool_mode(False, False, {"mode": "banana"})
        self.assertEqual(ctx.exception.code, ERR_SLOT_INVALID)
        resolution = inspect_pool_mode(False, False, {"mode": "banana"})
        self.assertFalse(resolution.ok)
        self.assertEqual(resolution.error_code, ERR_SLOT_INVALID)
        self.assertEqual(resolution.mode, "mock")

    def test_hard_mock_beats_persisted_conflict(self) -> None:
        # 硬约束优先，且硬约束下不因持久化矛盾而报错
        resolution = inspect_pool_mode(True, False, {"mode": "live", "force_mock": True})
        self.assertTrue(resolution.ok)
        self.assertEqual(resolution.mode, "mock")


class TestPoolValidation(unittest.TestCase):
    """live 禁止 mock slot；mock 必须显式声明。"""

    def test_live_pool_rejects_mock_slot(self) -> None:
        pool = ModelPool(mode="live", slots={"lead_designer": _live_slot()})
        self.assertEqual(pool.validate().effective_mode(), "live")

        pool.slots["reviewer:tech"] = _live_slot("reviewer:tech", adapter="mock", provider="mock")
        with self.assertRaises(PoolModeError) as ctx:
            pool.validate()
        self.assertEqual(ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)
        self.assertEqual(ctx.exception.details["role"], "reviewer:tech")
        # 即使 validate 抛错，effective_mode 也不会把带 mock 槽位的池谎报成 live
        self.assertEqual(pool.effective_mode(), "mock")
        self.assertEqual(pool.display_mode(), "mixed")

    def test_mock_pool_requires_explicit_declaration(self) -> None:
        implicit = ModelPool(mode="mock", slots={"lead_designer": _live_slot()})
        self.assertFalse(implicit.mock_declared)
        with self.assertRaises(PoolModeError) as ctx:
            implicit.validate()
        self.assertEqual(ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)

        explicit = ModelPool(mode="mock", slots={"lead_designer": _live_slot()}, mock_declared=True)
        self.assertEqual(explicit.validate().effective_mode(), "mock")

    def test_invalid_adapter_and_role_mismatch_rejected(self) -> None:
        bad = ModelPool(mode="live", slots={"lead_designer": _live_slot(adapter="bogus")})
        with self.assertRaises(PoolModeError):
            bad.validate()

        mismatched = ModelPool(mode="live", slots={"lead_designer": _live_slot("reviewer:art")})
        with self.assertRaises(PoolModeError):
            mismatched.validate()

    def test_invalid_pool_mode_rejected(self) -> None:
        with self.assertRaises(PoolModeError) as ctx:
            ModelPool(mode="bogus")  # type: ignore[arg-type]
        self.assertEqual(ctx.exception.code, ERR_SLOT_INVALID)

    def test_from_l1_force_mock_is_hard_constraint(self) -> None:
        # 显式 force_mock 不得被传入的 mode=live 反转为 live
        pool = from_l1_specs({"lead_designer": {"adapter": "mock", "provider": "mock"}}, mode="live", force_mock=True)
        self.assertEqual(pool.mode, "mock")
        self.assertTrue(pool.mock_declared)
        self.assertEqual(pool.validate().effective_mode(), "mock")

    def test_from_l1_live_rejects_mock_slot(self) -> None:
        pool = from_l1_specs({"lead_designer": {"adapter": "mock", "provider": "mock"}}, mode="live")
        with self.assertRaises(PoolModeError) as ctx:
            pool.validate()
        self.assertEqual(ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)

    def test_display_mode_is_derived_only(self) -> None:
        pool = ModelPool(
            mode="live",
            slots={"a": _live_slot("a"), "b": _live_slot("b", adapter="mock", provider="mock")},
        )
        self.assertEqual(pool.display_mode(), "mixed")
        # mixed 只是派生展示态，绝不落盘：public_view 的 mode 仍是 live
        self.assertEqual(pool.public_view()["mode"], "live")
        self.assertNotIn("mixed", json.dumps({"mode": pool.mode}))


class TestRedaction(unittest.TestCase):
    """脱敏：任何对外视图都不含明文 api_key。"""

    def test_public_view_has_no_api_key(self) -> None:
        pool = ModelPool(mode="live", slots={"lead_designer": _live_slot()})
        # ModelSlot 本身不持有 api_key 字段；这里额外确认序列化结果没有密钥字样
        payload = json.dumps(pool.public_view(), ensure_ascii=False)
        self.assertNotIn("api_key\"", payload)
        self.assertIn("MAGPIE_API_KEY", payload)  # 环境变量名是安全的，允许出现
        self.assertNotIn("sk-", payload)

    def test_public_view_scrubs_secret_shaped_extras(self) -> None:
        slot = _live_slot()
        slot.extras = {
            "api_key": "sk-should-not-leak",
            "api_key_env": "MAGPIE_API_KEY",
            "nested": {"token": "nested-secret", "safe": "ok"},
        }
        payload = json.dumps(ModelPool(mode="live", slots={"lead_designer": slot}).public_view(), ensure_ascii=False)
        self.assertNotIn("sk-should-not-leak", payload)
        self.assertNotIn("nested-secret", payload)
        self.assertIn("MAGPIE_API_KEY", payload)
        self.assertIn("ok", payload)

    def test_l1_and_l2_exports_never_carry_secret(self) -> None:
        specs = {
            "lead_designer": {
                "adapter": "api",
                "provider": "anthropic",
                "model": "claude-sonnet-4-20250514",
                "api_key_env": "ANTHROPIC_API_KEY",
                "api_key": "sk-should-not-leak",
            }
        }
        pool = from_l1_specs(specs, mode="live")
        exported = to_l1_specs(pool)
        self.assertEqual(exported["lead_designer"]["api_key"], "")
        self.assertNotIn("sk-should-not-leak", json.dumps(pool.public_view(), ensure_ascii=False))

        qa = from_l2_qa_spec(
            {
                "mode": "api",
                "provider": "magpie",
                "model": "auto/glm-5.4",
                "api_key_env": "MAGPIE_API_KEY",
                "api_key": "sk-qa-secret",
            }
        )
        self.assertEqual(to_l2_qa_spec(qa)["api_key"], "")
        self.assertNotIn("sk-qa-secret", json.dumps(qa.public_view(), ensure_ascii=False))

    def test_l3_public_settings_never_carry_secret(self) -> None:
        from execution_plane import Roster

        payload = Roster.defaults().model_dump()
        payload["producers"][0]["api_key"] = "sk-l3-should-not-leak"
        payload["dispatch"]["api_key"] = "sk-l3-dispatch-secret"
        roster = Roster.model_validate(payload)
        rendered = json.dumps(roster.public_settings(), ensure_ascii=False)
        self.assertNotIn("sk-l3-should-not-leak", rendered)
        self.assertNotIn("sk-l3-dispatch-secret", rendered)
        self.assertNotIn("api_key\"", rendered)


class TestL1Migration(unittest.TestCase):
    def test_real_l1_settings_roundtrip(self) -> None:
        self.assertTrue(L1_SETTINGS.is_file(), f"缺少真实配置 {L1_SETTINGS}")
        saved = json.loads(L1_SETTINGS.read_text(encoding="utf-8"))
        pool = from_l1_specs(saved["agents"], mode=saved.get("pool_mode"), force_mock=saved.get("force_mock", False))
        pool.validate()
        self.assertEqual(pool.mode, "live")
        self.assertEqual(pool.effective_mode(), "live")
        self.assertGreaterEqual(len(pool.slots), 15)

        exported = to_l1_specs(pool)
        self.assertEqual(set(exported), set(pool.slots))
        again = from_l1_specs(exported, mode=pool.mode)
        for role, slot in pool.slots.items():
            other = again.slots[role]
            self.assertEqual(
                (slot.adapter, slot.provider, slot.model, slot.api_base, slot.api_key_env, slot.fallback_model),
                (other.adapter, other.provider, other.model, other.api_base, other.api_key_env, other.fallback_model),
                role,
            )

    def test_l1_fallback_model_preserved(self) -> None:
        pool = from_l1_specs(
            {"reviewer:narrative": {"adapter": "api", "provider": "magpie", "model": "a", "fallback": {"model": "b"}}},
            mode="live",
        )
        self.assertEqual(pool.slots["reviewer:narrative"].fallback_model, "b")
        self.assertEqual(to_l1_specs(pool)["reviewer:narrative"]["fallback"], {"model": "b"})

    def test_l1_mock_pool_migrates(self) -> None:
        pool = from_l1_specs(
            {"lead_designer": {"adapter": "mock", "provider": "mock", "model": "mock-v2.1"}},
            force_mock=True,
        )
        self.assertEqual(pool.mode, "mock")
        self.assertTrue(pool.mock_declared)
        self.assertEqual(pool.validate().effective_mode(), "mock")
        exported = to_l1_specs(pool)
        again = from_l1_specs(exported, mode=pool.mode, force_mock=True)
        self.assertEqual(again.mode, "mock")
        self.assertEqual(
            (pool.slots["lead_designer"].adapter, pool.slots["lead_designer"].provider, pool.slots["lead_designer"].model),
            (again.slots["lead_designer"].adapter, again.slots["lead_designer"].provider, again.slots["lead_designer"].model),
        )


class TestL2Migration(unittest.TestCase):
    def test_real_l2_settings_roundtrip(self) -> None:
        self.assertTrue(L2_SETTINGS.is_file(), f"缺少真实配置 {L2_SETTINGS}")
        saved = json.loads(L2_SETTINGS.read_text(encoding="utf-8"))
        pool = from_l2_qa_spec(saved)
        pool.validate()
        self.assertEqual(pool.mode, "live")
        slot = pool.slots["ROLE_QA_INTEG"]
        # 2026-12-17 用户授权升级：L2 QA primary 切到上位替代 auto/qwen3.8-max，fallback auto/glm-5.4
        self.assertEqual(slot.model, "auto/qwen3.8-max")
        self.assertEqual(slot.fallback_model, "auto/glm-5.4")
        self.assertEqual(slot.provider, "magpie")
        self.assertEqual(slot.timeout_sec, 180)

        exported = to_l2_qa_spec(pool)
        # 保持现有配置文件格式：mode 仍是旧口径 api|mock
        self.assertEqual(exported["mode"], "api")
        self.assertEqual(exported["pool_mode"], "live")
        again = from_l2_qa_spec(exported)
        self.assertEqual(again.slots["ROLE_QA_INTEG"], slot)

    def test_l2_mock_pool_migrates(self) -> None:
        pool = from_l2_qa_spec({"mode": "mock", "provider": "mock", "model": "mock-qa"}, force_mock=True)
        self.assertEqual(pool.mode, "mock")
        self.assertTrue(pool.mock_declared)
        self.assertEqual(pool.validate().effective_mode(), "mock")
        self.assertTrue(pool.slots["ROLE_QA_INTEG"].is_mock)
        exported = to_l2_qa_spec(pool)
        self.assertEqual(exported["mode"], "mock")
        self.assertEqual(exported["pool_mode"], "mock")
        again = from_l2_qa_spec(exported)
        self.assertEqual(again.mode, "mock")
        self.assertTrue(again.mock_declared)
        self.assertEqual(again.slots["ROLE_QA_INTEG"], pool.slots["ROLE_QA_INTEG"])


class TestL3Migration(unittest.TestCase):
    def test_real_l3_roster_roundtrip(self) -> None:
        self.assertTrue(L3_ROSTER.is_file(), f"缺少真实配置 {L3_ROSTER}")
        saved = json.loads(L3_ROSTER.read_text(encoding="utf-8"))
        pool = from_l3_roster(saved)
        pool.validate()
        self.assertEqual(pool.mode, "live")
        self.assertIn("producer:system", pool.slots)
        self.assertIn("reviewer:audio", pool.slots)
        self.assertIn("dispatch", pool.slots)
        self.assertIn("merge", pool.slots)

        exported = to_l3_roster(pool)
        self.assertEqual(exported["mode"], "api")
        again = from_l3_roster(exported)
        self.assertEqual(again, pool)

    def test_l3_export_round_trips_through_real_roster_schema(self) -> None:
        from execution_plane import Roster

        saved = json.loads(L3_ROSTER.read_text(encoding="utf-8"))
        pool = from_l3_roster(saved)
        roster = Roster.model_validate(to_l3_roster(pool))
        self.assertEqual(roster.mode, "live")
        self.assertEqual(roster.effective_mode(), "live")
        self.assertEqual(from_l3_roster(roster.model_dump()), pool)

    def test_l3_mock_roster_rejected_when_live(self) -> None:
        payload = json.loads(L3_ROSTER.read_text(encoding="utf-8"))
        payload["producers"][0]["adapter"] = "mock"
        payload["producers"][0]["provider"] = "mock"
        pool = from_l3_roster(payload)
        with self.assertRaises(PoolModeError) as ctx:
            pool.validate()
        self.assertEqual(ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)

    def test_l3_legacy_api_mode_normalized(self) -> None:
        payload = json.loads(L3_ROSTER.read_text(encoding="utf-8"))
        # 当前真实 roster 已写 live；显式构造 legacy mode=api 验证归一化仍为 live
        legacy = dict(payload)
        legacy["mode"] = "api"
        self.assertEqual(from_l3_roster(legacy).mode, "live")
        self.assertEqual(from_l3_roster(payload).mode, "live")

    def test_l3_mock_roundtrip(self) -> None:
        payload = json.loads(L3_ROSTER.read_text(encoding="utf-8"))
        payload["mode"] = "mock"
        for producer in payload["producers"]:
            producer.update(adapter="mock", provider="mock", model="mock-exec")
        for reviewer in payload["reviewers"].values():
            reviewer.update(adapter="mock", provider="mock", model="mock-exec")
        for role in ("dispatch", "merge"):
            payload[role].update(adapter="mock", provider="mock", model="mock-exec")
        pool = from_l3_roster(payload)
        self.assertEqual(pool.mode, "mock")
        self.assertTrue(pool.mock_declared)
        pool.validate()
        exported = to_l3_roster(pool)
        self.assertEqual(exported["mode"], "mock")
        again = from_l3_roster(exported)
        self.assertEqual(again, pool)


class TestModelPoolAutoDiscoverDefaultPolicy(unittest.TestCase):
    """通用默认自动发现放行多厂商/本地网关/本地 CLI，全局硬拦截 BANNED_MODELS；支持显式 opt-in 成本过滤。"""

    def test_model_pool_default_filter_blocks_cli_and_expensive(self) -> None:
        from model_library import ModelPoolStore, is_expensive_model

        with tempfile.TemporaryDirectory() as tmp:
            pool = ModelPoolStore(Path(tmp) / "_model_pool.json", auto_discover=False)
            discovery = {
                "scanned_at": "2026-12-17T00:00:00Z",
                "sources": [],
                "discovered_models": [
                    {"id": "magpie::auto/deepseek-v4.1-flash", "adapter": "api", "provider": "magpie", "model": "auto/deepseek-v4.1-flash", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/glm-5-turbo", "adapter": "api", "provider": "magpie", "model": "auto/glm-5-turbo", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/step-5", "adapter": "api", "provider": "magpie", "model": "auto/step-5", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/kimi-k3.1-pro", "adapter": "api", "provider": "magpie", "model": "auto/kimi-k3.1-pro", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/glm-5.4", "adapter": "api", "provider": "magpie", "model": "auto/glm-5.4", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/qwen3.8-max", "adapter": "api", "provider": "magpie", "model": "auto/qwen3.8-max", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/mimo-v2.6-pro", "adapter": "api", "provider": "magpie", "model": "auto/mimo-v2.6-pro", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/minimax-m4", "adapter": "api", "provider": "magpie", "model": "auto/minimax-m4", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/qwen3.7-plus", "adapter": "api", "provider": "magpie", "model": "auto/qwen3.7-plus", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "magpie::auto/deepseek-v4-pro", "adapter": "api", "provider": "magpie", "model": "auto/deepseek-v4-pro", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "MAGPIE_API_KEY", "source_id": "magpie", "source_name": "Magpie"},
                    {"id": "cli::codex-cli", "adapter": "cli", "provider": "codex-cli", "runtime": "codex-cli", "model": "", "api_key_env": "OPENAI_API_KEY", "source_id": "cli:codex-cli", "source_name": "Codex CLI (本地)", "source_kind": "cli"},
                    {"id": "cli::agy-cli::gemini-4-neon-high", "adapter": "cli", "provider": "agy-cli", "runtime": "agy-cli", "model": "gemini-4-neon-high", "api_key_env": "GEMINI_API_KEY", "source_id": "cli:agy-cli", "source_name": "Antigravity (agy) CLI", "source_kind": "cli"},
                ],
                "clis": [],
                "magpie": {"running": True, "models": []},
                "env_keys": {},
            }
            # 1) 通用默认：保留全部非禁用模型（含本地 CLI 与旗舰模型），严格拦截 BANNED_MODELS
            universal = pool.refresh_local_models(discovery_override=discovery, save=False)
            universal_ids = {m["id"] for m in universal["models"]}
            self.assertIn("cli::codex-cli", universal_ids)
            self.assertIn("cli::agy-cli::gemini-4-neon-high", universal_ids)
            self.assertIn("magpie::auto/kimi-k3.1-pro", universal_ids)
            self.assertNotIn("magpie::auto/qwen3.7-plus", universal_ids)
            self.assertNotIn("magpie::auto/deepseek-v4-pro", universal_ids)
            self.assertEqual(universal["discovery_filter"]["banned"], 2)

            # 2) 显式开启成本与来源过滤（opt-in）：只保留 magpie 白名单档，丢弃 CLI / 贵模型 / 禁用模型
            restricted = pool.refresh_local_models(
                discovery_override=discovery,
                save=False,
                allow_cli=False,
                exclude_expensive=True,
                allow_non_magpie=False,
            )
            models = restricted["models"]
            self.assertEqual(
                sorted(m["id"] for m in models),
                [
                    "magpie::auto/deepseek-v4.1-flash",
                    "magpie::auto/glm-5-turbo",
                    "magpie::auto/glm-5.4",
                    "magpie::auto/mimo-v2.6-pro",
                    "magpie::auto/qwen3.8-max",
                    "magpie::auto/step-5",
                ],
            )
            self.assertTrue(all(m["adapter"] == "api" and m["provider"] == "magpie" for m in models))
            self.assertFalse(any(m["adapter"] == "cli" for m in models))
            self.assertFalse(any(is_expensive_model(m["model"]) for m in models))
            self.assertEqual(restricted["diagnostics"]["enabled_cli_models"], 0)
            self.assertGreaterEqual(restricted["discovery_filter"]["cli"], 1)
            self.assertGreaterEqual(restricted["discovery_filter"]["expensive"], 2)
            self.assertEqual(restricted["discovery_filter"]["banned"], 2)

    def test_model_library_presets_use_approved_magpie_models_only(self) -> None:
        from model_library import (
            MODEL_LIBRARY_PRESETS,
            SELECTED_MAGPIE_ALLOWLIST,
            UNAVAILABLE_MAGPIE_MODELS,
            is_banned_model,
            is_expensive_model,
        )

        for preset in MODEL_LIBRARY_PRESETS.values():
            for sid, spec in preset["slots"].items():
                self.assertEqual(spec["adapter"], "api", (preset["id"], sid))
                self.assertEqual(spec["provider"], "magpie", (preset["id"], sid))
                self.assertEqual(spec["runtime"], "api", (preset["id"], sid))
                self.assertFalse(is_expensive_model(spec["model"]), (preset["id"], sid, spec["model"]))
                self.assertFalse(is_banned_model(spec["model"]), (preset["id"], sid, spec["model"]))
                self.assertIn(spec["model"], SELECTED_MAGPIE_ALLOWLIST, (preset["id"], sid, spec["model"]))
                self.assertNotIn(spec["model"], UNAVAILABLE_MAGPIE_MODELS, (preset["id"], sid, spec["model"]))

    def test_unavailable_magpie_models_removed_from_allowlist_presets_and_roster(self) -> None:
        from model_library import CHEAP_MAGPIE_ALLOWLIST, MODEL_LIBRARY_PRESETS, is_cheap_magpie_candidate
        from se_contracts.model_pool import BANNED_MODELS, is_banned_model

        for banned in BANNED_MODELS:
            self.assertNotIn(f"auto/{banned}", CHEAP_MAGPIE_ALLOWLIST)
            self.assertFalse(
                is_cheap_magpie_candidate(
                    {"adapter": "api", "provider": "magpie", "model": f"auto/{banned}"}
                )
            )
            for preset in MODEL_LIBRARY_PRESETS.values():
                for spec in preset["slots"].values():
                    self.assertFalse(is_banned_model(spec["model"]))

        roster = json.loads(L3_ROSTER.read_text(encoding="utf-8"))
        models = [agent["model"] for agent in roster["producers"]]
        models += [agent["model"] for agent in roster["reviewers"].values()]
        models += [roster["dispatch"]["model"], roster["merge"]["model"]]
        for model in models:
            self.assertFalse(is_banned_model(model), model)
        for agent in roster["producers"] + list(roster["reviewers"].values()) + [roster["dispatch"], roster["merge"]]:
            self.assertEqual(agent.get("reasoning_effort"), "none")
            self.assertGreaterEqual(int(agent.get("max_tokens") or 0), 8192)


class TestIntegrationWithRegistries(unittest.TestCase):
    """三处接入点真实行为（不 mock 被测逻辑）。"""

    def test_adapter_registry_defaults_live_and_reports_pool_mode(self) -> None:
        from deliberation.adapters.base import AdapterRegistry

        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "_runtime_settings.json"
            settings.write_text(json.dumps({"force_mock": False, "agents": {}}), encoding="utf-8")
            registry = AdapterRegistry({}, force_mock=False, settings_path=settings)
            snapshot = registry.get_settings_snapshot()
            self.assertFalse(registry.force_mock)
            self.assertEqual(snapshot["pool_mode"], "live")
            self.assertEqual(snapshot["mode_source"], "persisted")

    def test_adapter_registry_rejects_mock_adapter_in_live(self) -> None:
        from deliberation.adapters.base import AdapterRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = AdapterRegistry({}, force_mock=False, settings_path=Path(tmp) / "_runtime_settings.json")
            with self.assertRaises(PoolModeError) as ctx:
                registry.apply_settings({"agents": [{"key": "lead_designer", "adapter": "mock", "provider": "mock"}]})
            self.assertEqual(ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)
            # 被拒绝后不得留下半成品：lead_designer 仍是 api
            self.assertEqual(registry._specs["lead_designer"]["adapter"], "api")
            # 即使前一个 Agent 合法，后续 Agent 非法也必须整体回滚
            with self.assertRaises(PoolModeError):
                registry.apply_settings(
                    {
                        "agents": [
                            {"key": "lead_designer", "adapter": "api", "model": "would-have-changed"},
                            {"key": "reviewer:tech", "adapter": "mock", "provider": "mock"},
                        ]
                    }
                )
            self.assertEqual(registry._specs["lead_designer"].get("model"), "")
            self.assertEqual(registry._specs["reviewer:tech"]["adapter"], "api")

    def test_adapter_registry_rejects_unknown_adapter(self) -> None:
        from deliberation.adapters.base import AdapterRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = AdapterRegistry({}, force_mock=False, settings_path=Path(tmp) / "_runtime_settings.json")
            with self.assertRaises(PoolModeError) as ctx:
                registry.apply_settings({"agents": [{"key": "lead_designer", "adapter": "bogus"}]})
            self.assertEqual(ctx.exception.code, ERR_SLOT_INVALID)
            self.assertEqual(registry._specs["lead_designer"]["adapter"], "api")

    def test_adapter_registry_mock_mode_allows_mock_and_persists_pool_mode(self) -> None:
        from deliberation.adapters.base import AdapterRegistry

        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "_runtime_settings.json"
            registry = AdapterRegistry({}, force_mock=False, settings_path=settings)
            snapshot = registry.apply_settings({"force_mock": True})
            self.assertEqual(snapshot["pool_mode"], "mock")
            disk = json.loads(settings.read_text(encoding="utf-8"))
            self.assertIs(disk["force_mock"], True)
            self.assertEqual(disk["pool_mode"], "mock")

    def test_adapter_registry_hard_mock_cannot_be_flipped_by_ui(self) -> None:
        from deliberation.adapters.base import AdapterRegistry

        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "_runtime_settings.json"
            settings.write_text(json.dumps({"force_mock": False}), encoding="utf-8")
            registry = AdapterRegistry({}, force_mock=True, settings_path=settings)
            self.assertTrue(registry.force_mock)
            snap = registry.apply_settings({"force_mock": False})
            self.assertTrue(registry.force_mock)
            self.assertTrue(snap["force_mock"])
            self.assertEqual(snap["mode"], "mock")
            self.assertEqual(snap["pool_mode"], "mock")
            self.assertEqual(snap["effective_mode"], "mock")
            self.assertEqual(snap["mode_error"]["error_code"], ERR_MODE_CONFLICT)
            self.assertEqual(snap["mode_notice"]["error_code"], ERR_MODE_CONFLICT)
            # 被拒绝的 live 请求不得污染持久化偏好：离线重启后仍回到 live
            disk = json.loads(settings.read_text(encoding="utf-8"))
            self.assertIs(disk["force_mock"], False)
            self.assertEqual(disk["pool_mode"], "live")
            reloaded = AdapterRegistry({}, force_mock=False, settings_path=settings)
            self.assertFalse(reloaded.force_mock)

    def test_adapter_registry_hard_mock_ignores_live_agent_updates_without_polluting_disk(self) -> None:
        from deliberation.adapters.base import AdapterRegistry

        with tempfile.TemporaryDirectory() as tmp:
            settings = Path(tmp) / "_runtime_settings.json"
            settings.write_text(json.dumps({"force_mock": False}), encoding="utf-8")
            registry = AdapterRegistry({}, force_mock=True, settings_path=settings)
            # 仅更新模型配置（未显式请求切 live）也必须保持 mock，磁盘偏好仍是 live
            snap = registry.apply_settings(
                {"agents": [{"key": "lead_designer", "adapter": "api", "model": "new-model"}]}
            )
            self.assertTrue(snap["force_mock"])
            self.assertEqual(snap["pool_mode"], "mock")
            self.assertEqual(snap["effective_mode"], "mock")
            self.assertIsNone(snap.get("mode_error"))
            self.assertEqual(registry.get("lead_designer").mode, "mock")
            disk = json.loads(settings.read_text(encoding="utf-8"))
            self.assertIs(disk["force_mock"], False)
            self.assertEqual(disk["pool_mode"], "live")

    def test_qa_registry_defaults_live_and_exposes_pool_mode(self) -> None:
        from orchestrator.verifier.qa_client import QaModelRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = QaModelRegistry({}, state_root=Path(tmp))
            spec = registry.get_qa_spec()
            self.assertFalse(registry.force_mock)
            self.assertEqual(spec["pool_mode"], "live")
            self.assertEqual(spec["effective_mode"], "live")
            self.assertEqual(spec["mode"], "api")
            snapshot = registry.get_settings_snapshot()
            self.assertEqual(snapshot["pool_mode"], "live")
            self.assertNotIn("api_key", snapshot["qa_verifier"])

    def test_qa_registry_rejects_mock_adapter_in_live(self) -> None:
        from orchestrator.verifier.qa_client import QaModelRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = QaModelRegistry({}, state_root=Path(tmp))
            with self.assertRaises(PoolModeError) as ctx:
                registry.apply_settings({"qa_verifier": {"mode": "mock"}})
            self.assertEqual(ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)
            self.assertEqual(registry.get_qa_spec()["pool_mode"], "live")

    def test_qa_registry_hard_mock_locked(self) -> None:
        from orchestrator.verifier.qa_client import QaModelRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = QaModelRegistry({"test_mode": {"all_workers_mock": True}}, state_root=Path(tmp))
            self.assertTrue(registry.force_mock)
            self.assertEqual(registry.get_qa_spec()["pool_mode"], "mock")
            snap = registry.apply_settings({"force_mock": False})
            self.assertTrue(registry.force_mock)
            self.assertTrue(snap["force_mock"])
            self.assertEqual(snap["pool_mode"], "mock")
            self.assertEqual(snap["effective_mode"], "mock")
            self.assertEqual(snap["qa_verifier"]["mode"], "mock")
            self.assertEqual(snap["mode_error"]["error_code"], ERR_MODE_CONFLICT)
            self.assertEqual(snap["mode_notice"]["error_code"], ERR_MODE_CONFLICT)
            # 持久化偏好保持 live，不带 --mock 重启后回到 live
            reloaded = QaModelRegistry({}, state_root=Path(tmp))
            self.assertFalse(reloaded.force_mock)
            self.assertEqual(reloaded.get_qa_spec()["pool_mode"], "live")

    def test_qa_registry_live_to_mock_and_back_roundtrip(self) -> None:
        from orchestrator.verifier.qa_client import QaModelRegistry

        with tempfile.TemporaryDirectory() as tmp:
            registry = QaModelRegistry({}, state_root=Path(tmp))
            snap = registry.apply_settings({"force_mock": True})
            self.assertTrue(snap["force_mock"])
            self.assertEqual(snap["pool_mode"], "mock")
            disk = json.loads((Path(tmp) / "_qa_settings.json").read_text(encoding="utf-8"))
            self.assertIs(disk["force_mock"], True)
            self.assertEqual(disk["pool_mode"], "mock")
            self.assertEqual(disk["mode"], "mock")
            reloaded = QaModelRegistry({}, state_root=Path(tmp))
            self.assertTrue(reloaded.force_mock)
            snap_back = reloaded.apply_settings({"force_mock": False})
            self.assertFalse(snap_back["force_mock"])
            self.assertEqual(snap_back["pool_mode"], "live")
            self.assertEqual(snap_back["qa_verifier"]["mode"], "api")

    def test_roster_defaults_live_and_rejects_mock_in_live(self) -> None:
        from execution_plane import Roster

        roster = Roster.defaults()
        self.assertEqual(roster.mode, "live")
        self.assertEqual(roster.effective_mode(), "live")
        self.assertEqual(roster.public_settings()["pool_mode"], "live")
        self.assertEqual(roster.public_settings()["mode"], "api")  # 旧键保持兼容

        payload = roster.model_dump()
        payload["producers"][0]["adapter"] = "mock"
        payload["producers"][0]["provider"] = "mock"
        with self.assertRaises(Exception) as ctx:
            Roster.model_validate(payload)
        self.assertIn("mock", str(ctx.exception))

    def test_roster_accepts_legacy_api_mode_and_public_roundtrip(self) -> None:
        from execution_plane import Roster

        payload = Roster.defaults().model_dump()
        payload["mode"] = "api"
        self.assertEqual(Roster.model_validate(payload).mode, "live")

        # 前端把 public_settings()（含 pool_mode/effective_mode 派生字段）原样回传必须可用
        public = Roster.defaults().public_settings()
        again = Roster.model_validate(public)
        self.assertEqual(again.mode, "live")
        self.assertEqual(again.effective_mode(), "live")
        # 统一 pool_mode 别名可单独传入；与 legacy mode 冲突时拒绝
        alias_payload = Roster.defaults().model_dump()
        alias_payload.pop("mode")
        alias_payload["pool_mode"] = "mock"
        self.assertEqual(Roster.model_validate(alias_payload).mode, "mock")
        conflict_payload = Roster.defaults().model_dump()
        conflict_payload["mode"] = "api"
        conflict_payload["pool_mode"] = "mock"
        with self.assertRaises(Exception):
            Roster.model_validate(conflict_payload)

    def test_roster_mock_mode_is_explicit_and_effective(self) -> None:
        from execution_plane import Roster

        payload = Roster.defaults().model_dump()
        payload["mode"] = "mock"
        for agent in payload["producers"]:
            agent.update(adapter="mock", provider="mock", model="mock-exec")
        for agent in payload["reviewers"].values():
            agent.update(adapter="mock", provider="mock", model="mock-exec")
        for role in ("dispatch", "merge"):
            payload[role].update(adapter="mock", provider="mock", model="mock-exec")
        roster = Roster.model_validate(payload)
        self.assertEqual(roster.effective_mode(), "mock")
        self.assertEqual(roster.public_settings()["pool_mode"], "mock")


if __name__ == "__main__":
    unittest.main()

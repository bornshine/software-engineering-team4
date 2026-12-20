"""定向回归：L3-8 启动器密钥生命周期、L3-9 骨架小写路径、L3-12 共享契约提示符号。"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import run_all
from engine_plugins.builtin.web_canvas_ts.plugin import WebCanvasTsPlugin
from engine_plugins.contracts import (
    SYSTEM_PATH_CASE_RULE,
    normalize_system_skeleton_paths,
)
from engine_plugins.registry import EnginePluginRegistry
from orchestrator.tech_bootstrap import get_task_writable_paths
from se_contracts.contracts_builder import build_state_events_contract
from se_contracts.context import pack_task_context
from se_contracts.handoff import load_handoff_bundle
from se_contracts.schemas import (
    SessionState,
    TaskKind,
    TaskRecord,
    TechProfile,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
SYMBOL_RE = re.compile(r"\b(?:ST|EVT|IN)_[A-Z0-9_]+\b")


class ChannelKeyLifecycleTest(unittest.TestCase):
    def test_same_channel_reuses_persisted_keys_without_explicit_env(self) -> None:
        with tempfile.TemporaryDirectory(prefix="run_all_keys_") as tmp:
            spool = Path(tmp) / "spool"
            spool.mkdir()
            k1 = run_all.resolve_spool_channel_keys(spool, "chan-a", {})
            k2 = run_all.resolve_spool_channel_keys(spool, "chan-a", {})
            self.assertEqual(k1, k2)
            self.assertTrue(run_all._valid_key(k1[0]))
            self.assertTrue(run_all._valid_key(k1[1]))
            self.assertNotEqual(k1[0].lower(), k1[1].lower())
            key_file = spool / run_all.CHANNEL_KEY_DIR / "chan-a.json"
            self.assertTrue(key_file.is_file())
            if os.name != "nt":
                self.assertEqual(key_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(key_file.parent.stat().st_mode & 0o777, 0o700)
            # 不同 channel 各自独立持久化
            other = run_all.resolve_spool_channel_keys(spool, "chan-b", {})
            self.assertNotEqual(other, k1)

    def test_explicit_env_overrides_persisted_keys_and_is_kept(self) -> None:
        with tempfile.TemporaryDirectory(prefix="run_all_keys_explicit_") as tmp:
            spool = Path(tmp) / "spool"
            spool.mkdir()
            generated = run_all.resolve_spool_channel_keys(spool, "chan-x", {})
            explicit_orch = "ab" * 32
            explicit_exec = "cd" * 32
            chosen = run_all.resolve_spool_channel_keys(
                spool,
                "chan-x",
                {
                    "ORCHESTRATOR_API_TOKEN": explicit_orch,
                    "SE_EXECUTION_KEY": explicit_exec,
                },
            )
            self.assertEqual(chosen, (explicit_orch, explicit_exec))
            self.assertNotEqual(chosen, generated)
            # 去掉显式环境后沿用最后一次有效配置
            again = run_all.resolve_spool_channel_keys(spool, "chan-x", {})
            self.assertEqual(again, (explicit_orch, explicit_exec))

    def test_main_spool_env_is_stable_across_restarts(self) -> None:
        # 通过替换子进程启动验证入口确实向两端传入同一组持久密钥。
        captured = []

        class _FakeProc:
            def __init__(self, cmd, cwd=None, env=None):
                captured.append(dict(env or {}))

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory(prefix="run_all_main_") as tmp:
            root = Path(tmp)
            base_argv = ["run_all.py", "--runtime-root", str(root), "--mock"]
            with mock.patch.object(sys, "argv", base_argv), mock.patch(
                "run_all.subprocess.Popen", side_effect=_FakeProc
            ), mock.patch.dict(os.environ, {}, clear=True):
                run_all.main()
            first_envs = list(captured)
            captured.clear()
            with mock.patch.object(sys, "argv", base_argv), mock.patch(
                "run_all.subprocess.Popen", side_effect=_FakeProc
            ), mock.patch.dict(os.environ, {}, clear=True):
                run_all.main()
            second_envs = list(captured)
            self.assertEqual(len(first_envs), 2)
            self.assertEqual(len(second_envs), 2)
            for env in first_envs + second_envs:
                self.assertEqual(env["SE_ORCHESTRATOR_KEY"], first_envs[0]["SE_ORCHESTRATOR_KEY"])
                self.assertEqual(env["SE_EXECUTION_KEY"], first_envs[0]["SE_EXECUTION_KEY"])
            self.assertNotEqual(
                first_envs[0]["SE_ORCHESTRATOR_KEY"], first_envs[0]["SE_EXECUTION_KEY"]
            )


class BootstrapLowercasePathTest(unittest.TestCase):
    def test_prompt_addon_declares_lowercase_system_paths(self) -> None:
        plugin = WebCanvasTsPlugin()
        tp = TechProfile(engine_plugin_id="web-canvas-ts")
        addon = plugin.get_execution_prompt_addon("TECH", tp)
        self.assertIn(SYSTEM_PATH_CASE_RULE, addon)
        self.assertIn("game/src/systems/sys-001/sys-001_system.json", addon)
        self.assertIn("game/tests/systems/", addon)

    def test_inject_harness_normalizes_uppercase_tech_skeleton(self) -> None:
        with tempfile.TemporaryDirectory(prefix="skeleton_case_") as tmp:
            ws = Path(tmp)
            upper_dir = ws / "game" / "src" / "systems" / "SYS-001"
            upper_dir.mkdir(parents=True)
            (upper_dir / "SYS-001_system.json").write_text("{}", encoding="utf-8")
            test_dir = ws / "game" / "tests" / "systems" / "SYS-002"
            test_dir.mkdir(parents=True)
            (test_dir / "SYS-002.test.mjs").write_text("// test\n", encoding="utf-8")

            renamed = normalize_system_skeleton_paths(ws)
            self.assertIn("game/src/systems/sys-001", renamed)
            self.assertIn("game/src/systems/sys-001/sys-001_system.json", renamed)
            names = sorted(p.name for p in (ws / "game" / "src" / "systems").iterdir())
            self.assertEqual(names, ["sys-001"])
            self.assertEqual(
                sorted(p.name for p in (ws / "game" / "src" / "systems" / "sys-001").iterdir()),
                ["sys-001_system.json"],
            )
            test_names = sorted(p.name for p in (ws / "game" / "tests" / "systems").iterdir())
            self.assertEqual(test_names, ["sys-002"])
            self.assertEqual(
                sorted(p.name for p in (ws / "game" / "tests" / "systems" / "sys-002").iterdir()),
                ["sys-002.test.mjs"],
            )

            # 通过插件入口同样生效
            ws2 = Path(tmp) / "second"
            d2 = ws2 / "game" / "src" / "systems" / "SYS-003"
            d2.mkdir(parents=True)
            (d2 / "SYS-003_system.json").write_text("{}", encoding="utf-8")
            plugin = WebCanvasTsPlugin()
            session = SimpleNamespace(project_id="p", tech_profile=None)
            modified = plugin.inject_harness(session, ws2)
            self.assertIn("game/src/systems/sys-003", modified)
            self.assertIn("game/src/systems/sys-003/sys-003_system.json", modified)
            self.assertEqual(
                sorted(p.name for p in (ws2 / "game" / "src" / "systems").iterdir()),
                ["sys-003"],
            )

    def test_external_plugin_entries_normalize_uppercase_tech_skeleton(self) -> None:
        with tempfile.TemporaryDirectory(prefix="skeleton_external_") as tmp:
            root = Path(tmp)
            registry = EnginePluginRegistry(
                base_dir=ROOT,
                settings_path=root / "engine_plugins.json",
            )
            for engine in ("html5-web", "godot4-2d"):
                with self.subTest(engine=engine):
                    ws = root / engine
                    upper_dir = ws / "game" / "src" / "systems" / "SYS-010"
                    upper_dir.mkdir(parents=True)
                    (upper_dir / "SYS-010_system.json").write_text("{}", encoding="utf-8")
                    test_dir = ws / "game" / "tests" / "systems" / "SYS-011"
                    test_dir.mkdir(parents=True)
                    (test_dir / "SYS-011.test.js").write_text("// test\n", encoding="utf-8")

                    plugin = registry.resolve(engine)
                    session = SimpleNamespace(project_id="p", tech_profile=None)
                    modified = plugin.inject_harness(session, ws)
                    self.assertIn("game/src/systems/sys-010", modified)
                    self.assertIn("game/src/systems/sys-010/sys-010_system.json", modified)
                    self.assertIn("game/tests/systems/sys-011", modified)
                    self.assertIn("game/tests/systems/sys-011/sys-011.test.js", modified)
                    self.assertEqual(
                        sorted(p.name for p in (ws / "game" / "src" / "systems").iterdir()),
                        ["sys-010"],
                    )
                    self.assertEqual(
                        sorted(
                            p.name
                            for p in (ws / "game" / "src" / "systems" / "sys-010").iterdir()
                        ),
                        ["sys-010_system.json"],
                    )
                    self.assertEqual(
                        sorted(p.name for p in (ws / "game" / "tests" / "systems").iterdir()),
                        ["sys-011"],
                    )

    def test_tech_bootstrap_writable_paths_are_lowercase(self) -> None:
        paths = get_task_writable_paths(TaskKind.SYS, req_id="SYS-001")
        self.assertEqual(paths, ["game/src/systems/sys-001/", "game/tests/systems/sys-001/"])


class SharedContractPromptSymbolTest(unittest.TestCase):
    def _context(self, bundle=None):
        if bundle is None:
            bundle = load_handoff_bundle(FIXTURE)
        contract, _ = build_state_events_contract(bundle)
        task = TaskRecord(
            task_id="TECH-001",
            title="技术定型与共享契约骨架",
            kind=TaskKind.TECH,
            dev_stage="DEV_STAGE_1",
            role="ROLE_TECH_LEAD",
            writable_paths=["game/"],
        )
        session = SessionState(
            project_id=bundle.manifest.project_id,
            spec_version=bundle.manifest.spec_version,
            canonical_sha256=bundle.manifest.canonical_sha256,
            scope_tier=bundle.manifest.scope_tier,
            handoff_dir=str(FIXTURE),
            tech_profile=TechProfile(engine_plugin_id="html5-web"),
            state_events=contract,
        )
        ctx = pack_task_context(session, bundle, task)
        return ctx, contract

    def test_tech_context_has_no_unauthorized_contract_symbols(self) -> None:
        ctx, contract = self._context()
        allowed = {
            *(s.id for s in contract.states),
            *(e.id for e in contract.events),
            *(i.id for i in contract.inputs),
        }
        blob = json.dumps(ctx, ensure_ascii=False)
        found = set(SYMBOL_RE.findall(blob))
        self.assertTrue(found)
        self.assertTrue(found <= allowed, f"未授权符号: {sorted(found - allowed)}")
        self.assertNotIn("ST_CURSE_LOCKED", blob)
        self.assertEqual(
            ctx["output_contract"]["allowed_contract_ids"]["states"],
            [s.id for s in contract.states],
        )
        semantics = ctx["requirement"]["frame_priority_semantics"]
        for phrase in (
            "锁定不可再升",
            "ST_WATER_CURSE_STAGE",
            "ST_COURT_SUSPICION",
            "仅在同一结算帧同时出现 EVT_BREAK_CURSE 与 EVT_DEBATE_EXPOSED",
            "强制优先结算 EVT_BREAK_CURSE",
            "丢弃该帧的 EVT_DEBATE_EXPOSED",
            "不得永久抑制之后帧的疑心结算与暴露事件",
        ):
            self.assertIn(phrase, semantics)

    def test_unauthorized_symbol_stripped_from_requirement_text(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        sys_items = list(bundle.system_requirements.stage_deliverables)
        first = sys_items[0]
        first = first.model_copy(
            update={"business_rules": [*first.business_rules, "严禁写入 ST_FAKE_UNDECLARED 状态。"]}
        )
        sys_items[0] = first
        mutated = bundle.model_copy(
            update={
                "system_requirements": bundle.system_requirements.model_copy(
                    update={"stage_deliverables": sys_items}
                )
            }
        )
        ctx, _contract = self._context(mutated)
        blob = json.dumps(ctx, ensure_ascii=False)
        self.assertNotIn("ST_FAKE_UNDECLARED", blob)
        self.assertIn("ST_WATER_CURSE_STAGE", blob)


if __name__ == "__main__":
    unittest.main()

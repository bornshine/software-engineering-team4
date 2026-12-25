"""Self-contained regression tests for unified model-pool role claiming and tech-debt hardening."""

from __future__ import annotations

import pathlib
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from model_library import (
    ModelPoolStore,
    filter_auto_discovered_entries,
    is_banned_model,
    normalize_pool_entry,
    resolve_all_layer_routing,
)
from orchestrator.engine import OrchestratorEngine
from se_contracts.level2_qa import _merge_sharded_reports, _plan_evidence_shards
from se_contracts.model_pool import BANNED_MODELS
from se_contracts.process_runner import run_configured_command
from se_contracts.schemas import Level2Report, VerifyFinding


class TestUnifiedModelPoolRoleClaiming(unittest.TestCase):
    def test_filter_always_drops_banned_models_even_when_expensive_allowed(self) -> None:
        entries = [
            {
                "id": "magpie::auto/qwen3.7-plus",
                "adapter": "api",
                "provider": "magpie",
                "model": "auto/qwen3.7-plus",
                "enabled": True,
                "available": True,
            },
            {
                "id": "magpie::auto/deepseek-v4-pro",
                "adapter": "api",
                "provider": "magpie",
                "model": "auto/deepseek-v4-pro",
                "enabled": True,
                "available": True,
            },
            {
                "id": "magpie::auto/glm-5.4",
                "adapter": "api",
                "provider": "magpie",
                "model": "auto/glm-5.4",
                "enabled": True,
                "available": True,
            },
        ]
        kept, dropped = filter_auto_discovered_entries(
            entries, allow_cli=False, exclude_expensive=False, allow_non_magpie=True
        )
        self.assertEqual([m["model"] for m in kept], ["auto/glm-5.4"])
        self.assertEqual(dropped["banned"], 2)

    def test_routing_ignores_banned_override_and_warns(self) -> None:
        pool = [
            normalize_pool_entry(
                {
                    "id": "magpie::auto/deepseek-v4-pro",
                    "adapter": "api",
                    "provider": "magpie",
                    "model": "auto/deepseek-v4-pro",
                    "vendor": "deepseek",
                    "modality": "chat",
                    "enabled": True,
                    "available": True,
                    "tags": ["code", "review"],
                }
            ),
            normalize_pool_entry(
                {
                    "id": "magpie::auto/qwen3.8-max",
                    "adapter": "api",
                    "provider": "magpie",
                    "model": "auto/qwen3.8-max",
                    "vendor": "qwen",
                    "modality": "chat",
                    "enabled": True,
                    "available": True,
                    "tags": ["code"],
                }
            ),
            normalize_pool_entry(
                {
                    "id": "magpie::auto/glm-5.4",
                    "adapter": "api",
                    "provider": "magpie",
                    "model": "auto/glm-5.4",
                    "vendor": "zhipu",
                    "modality": "chat",
                    "enabled": True,
                    "available": True,
                    "tags": ["review", "vision"],
                }
            ),
        ]
        rows, diag = resolve_all_layer_routing(
            pool,
            overrides={"lead_designer": "magpie::auto/deepseek-v4-pro"},
        )
        for row in rows:
            self.assertFalse(is_banned_model(row["model"]), f"{row['key']} claimed banned model {row['model']}")
        self.assertTrue(any("禁用模型" in w for w in diag["warnings"]))

    def test_store_export_role_claims_groups_all_three_layers(self) -> None:
        store = ModelPoolStore(settings_path=None, auto_discover=False)
        store.models = [
            normalize_pool_entry(
                {
                    "id": "magpie::auto/qwen3.8-max",
                    "adapter": "api",
                    "provider": "magpie",
                    "runtime": "api",
                    "model": "auto/qwen3.8-max",
                    "vendor": "qwen",
                    "modality": "chat",
                    "enabled": True,
                    "available": True,
                    "tags": ["code", "architect"],
                }
            ),
            normalize_pool_entry(
                {
                    "id": "magpie::auto/glm-5.4",
                    "adapter": "api",
                    "provider": "magpie",
                    "runtime": "api",
                    "model": "auto/glm-5.4",
                    "vendor": "zhipu",
                    "modality": "chat",
                    "enabled": True,
                    "available": True,
                    "tags": ["review", "vision"],
                }
            ),
        ]
        claims = store.export_role_claims()
        self.assertEqual(claims["banned_models"], sorted(BANNED_MODELS))
        self.assertTrue(claims["claims"]["deliberation"])
        self.assertTrue(claims["claims"]["orchestrator"])
        self.assertTrue(claims["claims"]["execution"])


class TestProcessRunnerHardening(unittest.TestCase):
    def test_simple_command_runs_without_shell(self) -> None:
        with TemporaryDirectory() as tmp:
            cmd = f'"{sys.executable}" -c "print(123)"'
            with patch("se_contracts.process_runner.subprocess.run", wraps=__import__("subprocess").run) as spy:
                proc = run_configured_command(cmd, cwd=pathlib.Path(tmp), timeout=10)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "123")
            self.assertFalse(spy.call_args.kwargs["shell"])

    def test_shell_operator_command_logs_warning_and_falls_back(self) -> None:
        with TemporaryDirectory() as tmp:
            cmd = f'"{sys.executable}" -c "print(1)" && "{sys.executable}" -c "print(2)"'
            with self.assertLogs("se_contracts.process_runner", level="WARNING") as logs:
                proc = run_configured_command(cmd, cwd=pathlib.Path(tmp), timeout=10)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("1", proc.stdout)
            self.assertIn("2", proc.stdout)
            self.assertTrue(any("shell=True fallback" in line for line in logs.output))


class TestEvidenceSharding(unittest.TestCase):
    def test_plan_shards_separates_truncated_key_files(self) -> None:
        files = ["game/src/a.gd", "game/src/b.gd", "game/src/helper.gd"]
        shards = _plan_evidence_shards(files, ["game/src/a.gd", "game/src/b.gd"])
        self.assertIsNotNone(shards)
        assert shards is not None
        self.assertEqual(shards, [["game/src/a.gd"], ["game/src/b.gd"], ["game/src/helper.gd"]])

    def test_plan_shards_single_file_returns_none(self) -> None:
        self.assertIsNone(_plan_evidence_shards(["game/src/huge.gd"], ["game/src/huge.gd"]))

    def test_merge_sharded_reports_fail_wins_conservatively(self) -> None:
        acs = [{"ac_id": "AC-1"}, {"ac_id": "AC-2"}]
        r1 = Level2Report(
            decision="PASS",
            reviewer_model="m1",
            findings=[
                VerifyFinding(ac_id="AC-1", result="PASS", evidence="ok"),
                VerifyFinding(ac_id="AC-2", result="PASS", evidence="ok"),
            ],
            notes="shard1",
        )
        r2 = Level2Report(
            decision="FAIL",
            reviewer_model="m1",
            findings=[
                VerifyFinding(ac_id="AC-1", result="PASS", evidence="ok longer"),
                VerifyFinding(ac_id="AC-2", result="FAIL", defect_type="IMPLEMENTATION", evidence="broken"),
            ],
            notes="shard2",
        )
        merged = _merge_sharded_reports([r1, r2], acs)
        self.assertEqual(merged.decision, "FAIL")
        by_ac = {f.ac_id: f for f in merged.findings}
        self.assertEqual(by_ac["AC-1"].result, "PASS")
        self.assertEqual(by_ac["AC-2"].result, "FAIL")
        self.assertIn("evidence_sharded: 2 shards", merged.notes)


class TestEngineSingleContractKey(unittest.TestCase):
    def test_reads_canonical_and_legacy_keys(self) -> None:
        self.assertEqual(
            OrchestratorEngine._get_acceptance_contract_raw(
                {"acceptance_contract": {"v": 2}, "seam_acceptance_contract": {"v": 1}}
            ),
            {"v": 2},
        )
        self.assertEqual(
            OrchestratorEngine._get_acceptance_contract_raw({"seam_acceptance_contract": {"v": 1}}),
            {"v": 1},
        )
        self.assertIsNone(OrchestratorEngine._get_acceptance_contract_raw({}))

    def test_engine_no_longer_writes_legacy_dual_key(self) -> None:
        src = pathlib.Path("orchestrator/engine.py").read_text(encoding="utf-8")
        self.assertNotIn('state["seam_acceptance_contract"] =', src)


class TestXintegrTruncationAndSymbolGuard(unittest.TestCase):
    def test_clean_text_never_splits_contract_identifier(self) -> None:
        from orchestrator.architecture_planner import _clean_text

        raw = "并发裁决：先锁定 ST_INPUT_CONSUMED=true，再启动 ST_DOOR_PROGRESS 推进至 1.0"
        # Cut right inside ST_DOOR_PROGRESS
        cut_pos = raw.index("ST_DOOR_PROGRESS") + len("ST_DOOR_PR")
        cleaned = _clean_text(raw, cut_pos)
        self.assertNotIn("ST_DOOR_PR", cleaned)
        self.assertIn("ST_INPUT_CONSUMED", cleaned)

    def test_evaluate_xintegr_check_ignores_truncated_non_contract_fragment(self) -> None:
        from execution_plane.total_adapter import evaluate_xintegr_check

        with TemporaryDirectory() as tmp:
            res = evaluate_xintegr_check(
                "联调验证 ST_GAME_STATE 与截断残片 ST_DOOR_PR",
                root=pathlib.Path(tmp),
                candidate_paths={"ST_GAME_STATE": ["game/src/main.gd"]},
                known_symbols={"ST_GAME_STATE", "ST_DOOR_PROGRESS"},
            )
            res_missing = evaluate_xintegr_check(
                "联调验证 EVT_MISSING_TEST",
                root=pathlib.Path(tmp),
                candidate_paths={"ST_GAME_STATE": ["game/src/main.gd"]},
                known_symbols={"ST_GAME_STATE", "ST_DOOR_PROGRESS"},
            )
        self.assertEqual(res["status"], "PASS")
        self.assertIn("ST_GAME_STATE", res["detail"])
        self.assertNotIn("ST_DOOR_PR", res["detail"])
        self.assertEqual(res_missing["status"], "FAIL")
        self.assertIn("EVT_MISSING_TEST", res_missing["detail"])


class TestGodotCacheAndEmptyDisciplineAcFallback(unittest.TestCase):
    def test_empty_discipline_ac_inherits_sibling_and_global_constraints(self) -> None:
        from types import SimpleNamespace
        from se_contracts.context import _fallback_discipline_acceptance_criteria

        stub = SimpleNamespace(
            req_id="NAR-SCN-001",
            tree_path="WORLD/REG-001/SCN-001",
            linked_gdd_ref="GDD-M01",
            acceptance_criteria=[],
        )
        sibling = SimpleNamespace(
            req_id="NAR-COPY-SCN-001",
            tree_path="WORLD/REG-001/SCN-001",
            linked_gdd_ref="GDD-M01",
            acceptance_criteria=["[HARD] 同屏叙事文本不超过16汉字。"],
        )
        acs = _fallback_discipline_acceptance_criteria(
            stub,
            {"readability_ac": "门全开后短语淡出。", "forbidden_text": ["占位词"]},
            [stub, sibling],
        )
        self.assertGreaterEqual(len(acs), 2)
        self.assertTrue(all(a["ac_id"].startswith("NAR-SCN-001-AC") for a in acs))
        self.assertTrue(any("不超过16汉字" in a["text"] for a in acs))
        self.assertTrue(any("淡出" in a["text"] for a in acs))

    def test_total_verify_cleans_godot_cache_and_enables_longpaths(self) -> None:
        repo_root = pathlib.Path(__file__).resolve().parents[1]
        src = (repo_root / "execution_plane" / "total_verify.py").read_text(encoding="utf-8")
        self.assertIn('workdir / "game" / ".godot"', src)
        self.assertIn('"core.longpaths", "true"', src)


if __name__ == "__main__":
    unittest.main()

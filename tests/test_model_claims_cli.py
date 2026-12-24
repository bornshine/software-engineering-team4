"""Self-contained tests for tools/export_model_claims.py and run_fullchain_godot claims loading."""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from execution_plane.ai import Roster
from se_contracts.model_pool import BANNED_MODELS
from tools import export_model_claims
from tools import run_fullchain_godot as runner

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FAKE_SECRET = "sk-test-super-secret-value-never-export-987654"


def _write_pool_json(path: pathlib.Path) -> pathlib.Path:
    payload = {
        "strategy": "free_diverse",
        "single_model_id": "",
        "overrides": {
            "lead_designer": "magpie::auto/qwen3.7-plus",
        },
        "custom_endpoints": [],
        "models": [
            {
                "id": "magpie::auto/qwen3.7-plus",
                "label": "Banned Qwen",
                "adapter": "api",
                "provider": "magpie",
                "runtime": "api",
                "model": "auto/qwen3.7-plus",
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key_env": "MAGPIE_API_KEY",
                "api_key": FAKE_SECRET,
                "vendor": "qwen",
                "modality": "chat",
                "tags": ["architect", "code"],
                "enabled": True,
                "available": True,
                "origin": "manual",
            },
            {
                "id": "magpie::auto/qwen3.8-max",
                "label": "Qwen 3.8 Max",
                "adapter": "api",
                "provider": "magpie",
                "runtime": "api",
                "model": "auto/qwen3.8-max",
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key_env": "MAGPIE_API_KEY",
                "api_key": FAKE_SECRET,
                "vendor": "qwen",
                "modality": "chat",
                "tags": ["code", "architect", "gameplay"],
                "enabled": True,
                "available": True,
                "origin": "manual",
            },
            {
                "id": "magpie::auto/glm-5.4",
                "label": "GLM 5.4",
                "adapter": "api",
                "provider": "magpie",
                "runtime": "api",
                "model": "auto/glm-5.4",
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key_env": "MAGPIE_API_KEY",
                "api_key": FAKE_SECRET,
                "vendor": "zhipu",
                "modality": "chat",
                "tags": ["review", "vision", "narrative"],
                "enabled": True,
                "available": True,
                "origin": "manual",
            },
            {
                "id": "magpie::auto/deepseek-v4.1-flash",
                "label": "DeepSeek V4.1 Flash",
                "adapter": "api",
                "provider": "magpie",
                "runtime": "api",
                "model": "auto/deepseek-v4.1-flash",
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key_env": "MAGPIE_API_KEY",
                "api_key": FAKE_SECRET,
                "vendor": "deepseek",
                "modality": "chat",
                "tags": ["fast", "triage", "audio", "code"],
                "enabled": True,
                "available": True,
                "origin": "manual",
            },
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


class TestExportModelClaimsCLI(unittest.TestCase):
    def test_export_cli_writes_v1_snapshot_without_secrets_or_banned_models(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            pool_path = _write_pool_json(tmp_dir / "_model_pool.json")
            out_path = tmp_dir / "claims.json"

            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "export_model_claims.py"),
                    "--settings",
                    str(pool_path),
                    "--no-discover",
                    "-o",
                    str(out_path),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            raw_text = out_path.read_text(encoding="utf-8")
            self.assertNotIn(FAKE_SECRET, raw_text)
            self.assertNotIn('"api_key"', raw_text)

            data = json.loads(raw_text)
            self.assertEqual(data["schema_version"], "model-claims/v1")
            self.assertEqual(data["banned_models"], sorted(BANNED_MODELS))
            for layer in ("deliberation", "orchestrator", "execution"):
                self.assertIn(layer, data["claims"])
                self.assertTrue(data["claims"][layer])
                for role_key, entry in data["claims"][layer].items():
                    self.assertNotIn("api_key", entry, f"{layer}.{role_key} leaked api_key")
                    model_bare = str(entry.get("model") or "").removeprefix("auto/").lower()
                    self.assertNotIn(model_bare, BANNED_MODELS, f"{layer}.{role_key} used banned model")

    def test_export_cli_stdout_and_missing_settings(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            pool_path = _write_pool_json(tmp_dir / "_model_pool.json")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "export_model_claims.py"),
                    "--settings",
                    str(pool_path),
                    "--no-discover",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertNotIn(FAKE_SECRET, proc.stdout)
            data = json.loads(proc.stdout)
            self.assertEqual(data["schema_version"], "model-claims/v1")

            with self.assertRaises(SystemExit):
                export_model_claims.build_model_claims_snapshot(
                    settings_path=tmp_dir / "nonexistent.json",
                    auto_discover=False,
                )

    def test_export_cli_mixed_flags_keep_routing_metadata_without_api_key(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            pool_path = tmp_dir / "_mixed_pool.json"
            out_path = tmp_dir / "mixed_claims.json"
            payload = {
                "strategy": "free_diverse",
                "single_model_id": "",
                "overrides": {},
                "custom_endpoints": [],
                "discovery_filter_prefs": {
                    "allow_cli": False,
                    "exclude_expensive": True,
                    "allow_non_magpie": False,
                },
                "models": [
                    {
                        "id": "cli::agy-cli::gemini-helium-high",
                        "label": "Gemini Helium High",
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "runtime": "agy-cli",
                        "model": "gemini-helium-high",
                        "api_base": "",
                        "api_key_env": "GEMINI_API_KEY",
                        "vendor": "google",
                        "modality": "chat",
                        "tags": ["architect", "code", "vision", "review"],
                        "enabled": False,
                        "available": True,
                        "origin": "manual",
                    },
                    {
                        "id": "magpie::doubao-work/glm-5.4",
                        "label": "Doubao GLM 5.4",
                        "adapter": "api",
                        "provider": "magpie",
                        "runtime": "api",
                        "model": "doubao-work/glm-5.4",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "api_key": FAKE_SECRET,
                        "vendor": "zhipu",
                        "modality": "chat",
                        "tags": ["review", "vision", "narrative"],
                        "enabled": False,
                        "available": True,
                        "origin": "manual",
                    },
                    {
                        "id": "magpie::opencode-go/qwen3.8-max",
                        "label": "OpenCode Qwen 3.8 Max",
                        "adapter": "api",
                        "provider": "magpie",
                        "runtime": "api",
                        "model": "opencode-go/qwen3.8-max",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "api_key": FAKE_SECRET,
                        "vendor": "qwen",
                        "modality": "chat",
                        "tags": ["code", "gameplay", "audio", "fast", "triage"],
                        "enabled": False,
                        "available": True,
                        "origin": "manual",
                    },
                    {
                        "id": "magpie::opencode-go/qwen3.7-plus",
                        "label": "Banned OpenCode Qwen",
                        "adapter": "api",
                        "provider": "magpie",
                        "runtime": "api",
                        "model": "opencode-go/qwen3.7-plus",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "api_key": FAKE_SECRET,
                        "vendor": "qwen",
                        "modality": "chat",
                        "tags": ["code", "architect"],
                        "enabled": False,
                        "available": True,
                        "origin": "manual",
                    },
                ],
            }
            pool_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "export_model_claims.py"),
                    "--settings",
                    str(pool_path),
                    "--no-discover",
                    "--allow-cli",
                    "--allow-expensive",
                    "--allow-non-magpie",
                    "--strategy",
                    "cli_first",
                    "--enable-models",
                    "gemini-helium-high,doubao-work/glm-5.4,opencode-go/qwen3.8-max,opencode-go/qwen3.7-plus",
                    "-o",
                    str(out_path),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            raw_text = out_path.read_text(encoding="utf-8")
            self.assertNotIn(FAKE_SECRET, raw_text)
            self.assertNotIn('"api_key"', raw_text)

            data = json.loads(raw_text)
            self.assertEqual(data["strategy"], "cli_first")
            self.assertNotIn("qwen3.7-plus", json.dumps(data["claims"]))
            live_entries = [
                entry
                for layer_map in data["claims"].values()
                for entry in layer_map.values()
                if entry.get("adapter") != "mock"
            ]
            self.assertTrue(live_entries)
            for entry in live_entries:
                self.assertIn("runtime", entry)
                self.assertIn("api_base", entry)
                self.assertIn("api_key_env", entry)
                self.assertNotIn("api_key", entry)
            models_used = {entry.get("model") for entry in live_entries}
            self.assertIn("gemini-helium-high", models_used)
            self.assertIn("doubao-work/glm-5.4", models_used)
            self.assertIn("opencode-go/qwen3.8-max", models_used)

            # Verify original settings file was not mutated on disk.
            persisted = json.loads(pool_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["strategy"], "free_diverse")
            self.assertTrue(all(not m["enabled"] for m in persisted["models"]))

    def test_export_discover_flags_override_persisted_filter_prefs(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            pool_path = tmp_dir / "_prefs_pool.json"
            pool_path.write_text(
                json.dumps(
                    {
                        "strategy": "free_diverse",
                        "models": [],
                        "discovery_filter_prefs": {
                            "allow_cli": False,
                            "exclude_expensive": True,
                            "allow_non_magpie": False,
                        },
                    }
                ),
                encoding="utf-8",
            )
            fake_discovery = {
                "discovered_models": [
                    {
                        "id": "cli::agy-cli::gemini-helium-high",
                        "source_id": "agy-cli",
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "runtime": "agy-cli",
                        "model": "gemini-helium-high",
                        "api_base": "",
                        "api_key_env": "GEMINI_API_KEY",
                        "vendor": "google",
                        "modality": "chat",
                        "tags": ["architect", "code"],
                        "enabled": True,
                    },
                    {
                        "id": "ollama::qwen3-local",
                        "source_id": "ollama",
                        "adapter": "api",
                        "provider": "compatible",
                        "runtime": "api",
                        "model": "qwen3-local",
                        "api_base": "http://127.0.0.1:11434/v1",
                        "api_key_env": "OPENAI_API_KEY",
                        "vendor": "qwen",
                        "modality": "chat",
                        "tags": ["code", "fast"],
                        "enabled": True,
                    },
                ],
                "clis": [],
                "sources": [],
            }
            with patch("se_llm.discovery.discover_local_ecosystem", return_value=fake_discovery) as disc:
                snap = export_model_claims.build_model_claims_snapshot(
                    settings_path=pool_path,
                    auto_discover=True,
                    allow_cli=True,
                    allow_expensive=True,
                    allow_non_magpie=True,
                    strategy="cli_first",
                )
            disc.assert_called_once()
            self.assertTrue(disc.call_args.kwargs.get("probe_clis"))
            self.assertEqual(snap["strategy"], "cli_first")
            lead = snap["claims"]["deliberation"]["lead_designer"]
            self.assertEqual(lead["adapter"], "cli")
            self.assertEqual(lead["model"], "gemini-helium-high")
            self.assertEqual(lead["runtime"], "agy-cli")


class TestRunFullchainGodotModelClaims(unittest.TestCase):
    def test_builders_override_models_and_strip_auto_prefix(self) -> None:
        with TemporaryDirectory() as tmp:
            claims_path = pathlib.Path(tmp) / "claims.json"
            claims_payload = {
                "schema_version": "model-claims/v1",
                "claims": {
                    "deliberation": {
                        "lead_designer": {"model": "auto/glm-5.4", "adapter": "api"},
                        "card_pool:0": {"model": "auto/deepseek-v4.1-flash", "adapter": "api"},
                        "reviewer:art": {"model": "auto/qwen3.8-max", "adapter": "api"},
                        "post_write_auditor": {"model": "auto/kimi-k3.1-pro", "adapter": "api"},
                    },
                    "orchestrator": {
                        "orch::ROLE_DAG_ARCHITECT": {"model": "auto/qwen4-max", "adapter": "api"},
                        "orch::ROLE_QA_INTEG": {"model": "auto/kimi-k3.1-pro", "adapter": "api"},
                    },
                    "execution": {
                        "exec::producer:system": {"model": "auto/deepseek-v4.1-flash", "adapter": "api"},
                        "exec::reviewer:narrative": {"model": "auto/qwen4-max", "adapter": "api"},
                        "exec::dispatch": {"model": "auto/glm-5.4", "adapter": "api"},
                        "exec::merge": {"model": "auto/qwen3.8-max", "adapter": "api"},
                        "exec::total_qa": {"model": "auto/kimi-k3.1-pro", "adapter": "api"},
                    },
                },
            }
            claims_path.write_text(json.dumps(claims_payload, ensure_ascii=False), encoding="utf-8")
            claims = runner.load_model_claims(claims_path)
            base = "https://example.invalid/v1"
            p = pathlib.Path(tmp)

            l1 = runner.build_l1_config(base, model_claims=claims)
            self.assertEqual(l1["runtime_adapters"]["lead_designer"]["model"], "glm-5.4")
            self.assertEqual(l1["runtime_adapters"]["card_draw_pool"][0]["model"], "deepseek-v4.1-flash")
            self.assertEqual(l1["runtime_adapters"]["roundtable_reviewers"]["art"]["model"], "qwen3.8-max")
            self.assertEqual(l1["runtime_adapters"]["post_write_auditor"]["model"], "kimi-k3.1-pro")
            # 未认领角色保留默认
            self.assertEqual(l1["runtime_adapters"]["card_draw_pool"][1]["model"], "qwen4-max")

            l2 = runner.build_l2_config(base, p, p, p, p, 1234, model_claims=claims)
            self.assertEqual(l2["dag_architect"]["model"], "qwen4-max")
            self.assertEqual(l2["qa_verifier"]["model"], "kimi-k3.1-pro")

            roster = runner.build_roster(base, model_claims=claims)
            self.assertEqual(roster["producers"][0]["model"], "deepseek-v4.1-flash")
            self.assertEqual(roster["reviewers"]["narrative"]["model"], "qwen4-max")
            self.assertEqual(roster["dispatch"]["model"], "glm-5.4")
            self.assertEqual(roster["merge"]["model"], "qwen3.8-max")
            self.assertEqual(roster["total_qa"]["model"], "kimi-k3.1-pro")
            runner.assert_no_forbidden({"l1": l1, "l2": l2, "roster": roster})

    def test_banned_models_in_claims_rejected_with_system_exit(self) -> None:
        base = "https://example.invalid/v1"
        p = pathlib.Path(".")
        for bad in (
            "qwen3.7-plus",
            "deepseek-v4-pro",
            "auto/qwen3.7-plus",
            "auto/deepseek-v4-pro",
            "opencode-go/qwen3.7-plus",
            "doubao-work/deepseek-v4-pro",
            "group/free-deepseek-v4-pro",
            "magpie::auto/qwen3.7-plus",
        ):
            claims = {
                "schema_version": "model-claims/v1",
                "claims": {
                    "deliberation": {"lead_designer": {"model": bad, "adapter": "api"}},
                    "orchestrator": {"orch::ROLE_QA_INTEG": {"model": bad, "adapter": "api"}},
                    "execution": {"exec::producer:system": {"model": bad, "adapter": "api"}},
                },
            }
            with self.assertRaises(SystemExit):
                runner._check_model(bad)
            with self.assertRaises(SystemExit):
                runner._check_model(bad, is_cli=True)
            with self.assertRaises(SystemExit):
                runner.build_l1_config(base, model_claims=claims)
            with self.assertRaises(SystemExit):
                runner.build_l2_config(base, p, p, p, p, 1234, model_claims=claims)
            with self.assertRaises(SystemExit):
                runner.build_roster(base, model_claims=claims)

    def test_mixed_http_and_cli_claims_passthrough_and_roster_validation(self) -> None:
        old_catalog = runner.MODEL_CATALOG
        self.addCleanup(setattr, runner, "MODEL_CATALOG", old_catalog)
        runner.MODEL_CATALOG = {
            "doubao-work/glm-5.4",
            "workbuddy-ai/glm-5.4",
            "opencode-go/qwen3.8-max",
            "glm-5.4",
            "qwen3.8-max",
            "qwen4-max",
            "kimi-k3.1-pro",
            "deepseek-v4.1-flash",
            "qwen3.8-flash",
        }
        claims = {
            "schema_version": "model-claims/v1",
            "claims": {
                "deliberation": {
                    "lead_designer": {
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "runtime": "agy-cli",
                        "model": "gemini-helium-high",
                        "api_base": "",
                        "api_key_env": "GEMINI_API_KEY",
                    },
                    "reviewer:narrative": {
                        "adapter": "api",
                        "provider": "magpie",
                        "runtime": "api",
                        "model": "doubao-work/glm-5.4",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                    },
                    "post_write_auditor": {
                        "adapter": "api",
                        "provider": "openai",
                        "model": "workbuddy-ai/glm-5.4",
                        "api_base": "https://custom.invalid/v1",
                    },
                },
                "orchestrator": {
                    "orch::ROLE_DAG_ARCHITECT": {
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "runtime": "agy-cli",
                        "model": "gemini-helium-high",
                        "api_base": "",
                        "api_key_env": "GEMINI_API_KEY",
                    },
                    "orch::ROLE_QA_INTEG": {
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "runtime": "agy-cli",
                        "model": "gemini-helium-medium",
                        "api_base": "",
                        "api_key_env": "GEMINI_API_KEY",
                    },
                },
                "execution": {
                    "exec::producer:system": {
                        "adapter": "cli",
                        "provider": "agy-cli",
                        "runtime": "agy-cli",
                        "model": "gemini-helium-high",
                        "api_base": "",
                        "api_key_env": "GEMINI_API_KEY",
                    },
                    "exec::producer:narrative": {
                        "adapter": "api",
                        "provider": "magpie",
                        "runtime": "api",
                        "model": "opencode-go/qwen3.8-max",
                        "api_base": "http://127.0.0.1:3425/v1",
                    },
                    "exec::producer:art": {
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "kimi-k3.1-pro",
                    },
                    "exec::reviewer:art": {
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "deepseek-v4.1-flash",
                    },
                    "exec::total_qa": {
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "doubao-work/glm-5.4",
                        "api_base": "http://127.0.0.1:3425/v1",
                    },
                },
            },
        }
        base = "https://example.invalid/v1"
        p = pathlib.Path(".")

        # CLI model is allowed when MODEL_CATALOG contains only HTTP gateway models.
        self.assertEqual(runner._check_model("gemini-helium-high", is_cli=True), "gemini-helium-high")

        l1 = runner.build_l1_config(base, model_claims=claims)
        self.assertEqual(
            l1["runtime_adapters"]["lead_designer"],
            {
                "adapter": "cli",
                "provider": "agy-cli",
                "runtime": "agy-cli",
                "model": "gemini-helium-high",
                "api_base": "",
                "api_key_env": "GEMINI_API_KEY",
            },
        )
        self.assertEqual(l1["runtime_adapters"]["roundtable_reviewers"]["narrative"]["model"], "doubao-work/glm-5.4")
        self.assertEqual(l1["runtime_adapters"]["roundtable_reviewers"]["narrative"]["provider"], "compatible")
        self.assertEqual(
            l1["runtime_adapters"]["roundtable_reviewers"]["narrative"]["api_base"],
            "http://127.0.0.1:3425/v1",
        )
        self.assertEqual(l1["runtime_adapters"]["post_write_auditor"]["provider"], "openai")
        self.assertEqual(l1["runtime_adapters"]["post_write_auditor"]["model"], "workbuddy-ai/glm-5.4")
        self.assertEqual(l1["runtime_adapters"]["post_write_auditor"]["api_base"], "https://custom.invalid/v1")

        l2 = runner.build_l2_config(base, p, p, p, p, 1234, model_claims=claims)
        self.assertEqual(l2["dag_architect"]["mode"], "cli")
        self.assertTrue(l2["dag_architect"]["enabled"])
        self.assertEqual(l2["dag_architect"]["provider"], "agy-cli")
        self.assertEqual(l2["dag_architect"]["runtime"], "agy-cli")
        self.assertEqual(l2["dag_architect"]["model"], "gemini-helium-high")
        self.assertEqual(l2["dag_architect"]["fallback_model"], "")
        self.assertEqual(l2["qa_verifier"]["mode"], "cli")
        self.assertEqual(l2["qa_verifier"]["adapter"], "cli")
        self.assertEqual(l2["qa_verifier"]["provider"], "agy-cli")
        self.assertEqual(l2["qa_verifier"]["runtime"], "agy-cli")
        self.assertEqual(l2["qa_verifier"]["model"], "gemini-helium-medium")
        self.assertEqual(l2["qa_verifier"]["fallback_model"], "")

        # Also verify API qa_verifier avoids fallback == primary while preserving timeout/stream/max_tokens.
        api_qa_claims = {
            "schema_version": "model-claims/v1",
            "claims": {
                "orchestrator": {
                    "orch::ROLE_QA_INTEG": {
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "qwen4-max",
                    }
                }
            },
        }
        l2_api_qa = runner.build_l2_config(base, p, p, p, p, 1234, model_claims=api_qa_claims)
        self.assertEqual(l2_api_qa["qa_verifier"]["model"], "qwen4-max")
        self.assertNotEqual(l2_api_qa["qa_verifier"]["fallback_model"], "qwen4-max")
        self.assertEqual(l2_api_qa["qa_verifier"]["timeout_sec"], 180)
        self.assertTrue(l2_api_qa["qa_verifier"]["stream"])
        self.assertEqual(l2_api_qa["qa_verifier"]["max_tokens"], 16384)

        roster_dict = runner.build_roster(base, model_claims=claims)
        runner.assert_no_forbidden({"l1": l1, "l2": l2, "l2_api_qa": l2_api_qa, "roster": roster_dict})
        validated = Roster.model_validate(roster_dict)
        by_disc = {prod["discipline"]: prod for prod in roster_dict["producers"]}

        self.assertEqual(by_disc["system"]["adapter"], "cli")
        self.assertEqual(by_disc["system"]["provider"], "agy-cli")
        self.assertEqual(by_disc["system"]["model"], "gemini-helium-high")
        self.assertEqual(by_disc["system"]["api_base"], "")
        self.assertEqual(by_disc["system"]["timeout_sec"], 300)
        self.assertEqual(by_disc["system"]["max_attempts"], 2)
        self.assertNotIn("fallback_model", by_disc["system"])
        self.assertFalse(roster_dict["escalation"]["system"]["enabled"])
        self.assertTrue(roster_dict["escalation"]["art"]["enabled"])

        # Explicit channel name preserved; art fallback avoids colliding with reviewer:art (deepseek-v4.1-flash).
        self.assertEqual(by_disc["narrative"]["model"], "opencode-go/qwen3.8-max")
        self.assertEqual(by_disc["narrative"]["api_base"], "http://127.0.0.1:3425/v1")
        self.assertEqual(roster_dict["total_qa"]["model"], "doubao-work/glm-5.4")
        self.assertNotEqual(by_disc["art"]["fallback_model"], "deepseek-v4.1-flash")
        self.assertNotEqual(by_disc["art"]["fallback_model"], "kimi-k3.1-pro")
        self.assertEqual(validated.mode, "live")

    def test_refresh_model_catalog_bypasses_proxy_for_loopback(self) -> None:
        old_catalog = runner.MODEL_CATALOG
        self.addCleanup(setattr, runner, "MODEL_CATALOG", old_catalog)
        body = json.dumps({"data": [{"id": "opencode-go/qwen3.8-max"}, {"id": "doubao-work/glm-5.4"}]}).encode("utf-8")
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = io.BytesIO(body)
        fake_resp.__exit__.return_value = False
        fake_opener = MagicMock()
        fake_opener.open.return_value = fake_resp

        with patch("urllib.request.ProxyHandler", return_value=object()) as proxy_cls, patch(
            "urllib.request.build_opener", return_value=fake_opener
        ) as build_opener, patch("urllib.request.urlopen") as urlopen:
            models = runner.refresh_model_catalog("http://127.0.0.1:3425/v1")

        proxy_cls.assert_called_once_with({})
        build_opener.assert_called_once()
        fake_opener.open.assert_called_once()
        urlopen.assert_not_called()
        self.assertIn("qwen3.8-max", models)
        self.assertIn("opencode-go/qwen3.8-max", runner.MODEL_CATALOG)
        self.assertIn("doubao-work/glm-5.4", runner.MODEL_CATALOG)

    def test_dry_config_subprocess_zero_product_imports_and_env_claims(self) -> None:
        with TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            pool_path = _write_pool_json(tmp_dir / "_model_pool.json")
            claims_path = tmp_dir / "claims.json"
            export_proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "export_model_claims.py"),
                    "--settings",
                    str(pool_path),
                    "--no-discover",
                    "-o",
                    str(claims_path),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(export_proc.returncode, 0, msg=export_proc.stderr)

            # Check default dry-config subprocess imports zero product packages.
            probe = (
                "import runpy, sys; "
                f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
                "sys.argv = ['tools/run_fullchain_godot.py', 'dry-config']; "
                "import tools.run_fullchain_godot as m; "
                "rc = m.main(['dry-config']); "
                "bad = sorted(k for k in sys.modules if k.split('.')[0] in "
                "{'deliberation','orchestrator','execution_plane','se_contracts','se_llm','model_library'}); "
                "assert rc == 0 and not bad, f'rc={rc} bad={bad}'"
            )
            proc_default = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_default.returncode, 0, msg=proc_default.stdout + proc_default.stderr)
            self.assertIn("DRY-CONFIG OK", proc_default.stdout)

            # Check dry-config reads SE_MODEL_CLAIMS_FILE env var without product imports.
            env = os.environ.copy()
            env["SE_MODEL_CLAIMS_FILE"] = str(claims_path)
            proc_env = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_env.returncode, 0, msg=proc_env.stdout + proc_env.stderr)
            self.assertIn("DRY-CONFIG OK", proc_env.stdout)
            env_json_text = proc_env.stdout.split("DRY-CONFIG OK", 1)[0]
            self.assertNotIn("auto/", env_json_text)
            self.assertNotIn("qwen3.7-plus", env_json_text)
            self.assertNotIn("deepseek-v4-pro", env_json_text)
            json.loads(env_json_text)

            # Check --model-claims CLI flag works in dry-config.
            proc_flag = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "tools" / "run_fullchain_godot.py"),
                    "dry-config",
                    "--model-claims",
                    str(claims_path),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_flag.returncode, 0, msg=proc_flag.stdout + proc_flag.stderr)
            self.assertIn("DRY-CONFIG OK", proc_flag.stdout)


if __name__ == "__main__":
    unittest.main()

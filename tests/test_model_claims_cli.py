"""Self-contained tests for tools/export_model_claims.py and run_fullchain_godot claims loading."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import unittest
from tempfile import TemporaryDirectory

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
        for bad in ("qwen3.7-plus", "deepseek-v4-pro", "auto/qwen3.7-plus", "auto/deepseek-v4-pro"):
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
                runner.build_l1_config(base, model_claims=claims)
            with self.assertRaises(SystemExit):
                runner.build_l2_config(base, p, p, p, p, 1234, model_claims=claims)
            with self.assertRaises(SystemExit):
                runner.build_roster(base, model_claims=claims)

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

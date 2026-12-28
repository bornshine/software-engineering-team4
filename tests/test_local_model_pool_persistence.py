"""Tests for machine-local model-pool persistence and no repeated auto-probing.

The model pool is operator-machine configuration: it must live outside the repo
and must not be re-discovered/re-probed on every startup or model-center open.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deliberation.engine import DeliberationEngine
from deliberation.runtime_config import load_runtime_config
from model_library import ModelPoolStore
from se_contracts.model_pool import (
    MODEL_POOL_PATH_ENV,
    find_model_pool_path,
    local_model_pool_path,
    resolve_model_pool_store_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pool_payload(model: str = "gpt-test") -> dict:
    return {
        "strategy": "free_diverse",
        "single_model_id": "",
        "overrides": {},
        "custom_endpoints": [],
        "models": [
            {
                "id": f"openai::{model}",
                "adapter": "api",
                "provider": "openai",
                "runtime": "api",
                "model": model,
                "api_base": "https://api.openai.com/v1",
                "api_key_env": "OPENAI_API_KEY",
                "api_key": "",
                "label": model,
                "vendor": "openai",
                "modality": "chat",
                "enabled": True,
                "origin": "manual",
            }
        ],
    }


def _fake_discovery(model: str = "auto/kimi-k3") -> dict:
    return {
        "scanned_at": "2026-12-29T00:00:00Z",
        "sources": [{"id": "magpie", "name": "Magpie", "kind": "gateway", "running": True, "model_count": 1}],
        "discovered_models": [
            {
                "id": f"magpie::{model}",
                "adapter": "api",
                "provider": "magpie",
                "runtime": "api",
                "model": model,
                "api_base": "http://127.0.0.1:3425/v1",
                "api_key_env": "MAGPIE_API_KEY",
                "api_key": "",
                "label": model,
                "vendor": "moonshot",
                "modality": "chat",
                "free_priority": True,
                "enabled": True,
                "origin": "discovered",
                "source_id": "magpie",
                "source_name": "Magpie",
                "source_kind": "gateway",
                "available": True,
            }
        ],
        "magpie": {"running": True, "api_base": "http://127.0.0.1:3425/v1", "models": [model]},
        "ollama": {"running": False, "api_base": "", "models": []},
        "lmstudio": {"running": False, "api_base": "", "models": []},
        "clis": [],
        "env_keys": {},
        "custom_endpoints": [],
    }


class TestLocalModelPoolPath(unittest.TestCase):
    def test_env_override_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "my_pool.json"
            with patch.dict(os.environ, {MODEL_POOL_PATH_ENV: str(target)}, clear=False):
                self.assertEqual(local_model_pool_path(), target)
                self.assertEqual(
                    resolve_model_pool_store_path(Path(tmp) / "repo" / ".deliberation", Path(tmp) / "repo"),
                    target,
                )

    def test_default_path_is_machine_local_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k != MODEL_POOL_PATH_ENV}
            if os.name == "nt":
                env["LOCALAPPDATA"] = tmp
            else:
                env["XDG_CONFIG_HOME"] = tmp
            with patch.dict(os.environ, env, clear=True):
                path = local_model_pool_path()
                self.assertIn(tmp, str(path))
                self.assertFalse(str(path).lower().startswith(str(REPO_ROOT).lower() + os.sep))
                self.assertEqual(
                    resolve_model_pool_store_path(Path(tmp) / "repo" / ".deliberation", Path(tmp) / "repo"),
                    path,
                )

    def test_custom_state_root_keeps_isolated_pool_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k != MODEL_POOL_PATH_ENV}
            with patch.dict(os.environ, env, clear=True):
                base = Path(tmp) / "repo"
                isolated = Path(tmp) / "isolated"
                self.assertEqual(
                    resolve_model_pool_store_path(isolated, base),
                    isolated.resolve() / "_model_pool.json",
                )

    def test_configured_path_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "repo"
            cfg = Path(tmp) / "custom.json"
            self.assertEqual(
                resolve_model_pool_store_path(base / ".deliberation", base, str(cfg)),
                cfg,
            )

    def test_find_prefers_local_over_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            legacy = base / ".deliberation" / "_model_pool.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("{}", encoding="utf-8")
            local = base / "local_pool.json"
            with patch.dict(os.environ, {MODEL_POOL_PATH_ENV: str(local)}, clear=False):
                self.assertEqual(find_model_pool_path(base), legacy)
                local.write_text("{}", encoding="utf-8")
                self.assertEqual(find_model_pool_path(base), local)


class TestNoRepeatedDiscovery(unittest.TestCase):
    def test_existing_local_pool_loads_without_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "_model_pool.json"
            path.write_text(json.dumps(_pool_payload()), encoding="utf-8")
            with patch(
                "se_llm.discovery.discover_local_ecosystem",
                side_effect=AssertionError("must not auto-discover existing local config"),
            ):
                store = ModelPoolStore(path, auto_discover=True)
                snap = store.get_snapshot(refresh=False)
            self.assertEqual([m["id"] for m in snap["models"]], ["openai::gpt-test"])

    def test_fresh_install_discovers_once_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model_pool.json"
            with patch(
                "se_llm.discovery.discover_local_ecosystem",
                return_value=_fake_discovery(),
            ) as disc:
                store = ModelPoolStore(path, auto_discover=True)
                disc.assert_called_once()
            self.assertTrue(path.is_file())
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("last_discovery", saved)
            self.assertEqual(len(saved["last_discovery"]["sources"]), 1)

            # Next startup: local config is authoritative, no probe/discovery.
            with patch(
                "se_llm.discovery.discover_local_ecosystem",
                side_effect=AssertionError("must not re-discover persisted pool"),
            ):
                store2 = ModelPoolStore(path, auto_discover=True)
                snap2 = store2.get_snapshot(refresh=False)
            self.assertIn("magpie::auto/kimi-k3", {m["id"] for m in snap2["models"]})
            self.assertIsNotNone(snap2["discovery"])

            # Explicit refresh still scans on demand.
            with patch(
                "se_llm.discovery.discover_local_ecosystem",
                return_value=_fake_discovery("auto/glm-5.4"),
            ) as disc2:
                snap3 = store2.get_snapshot(refresh=True)
                disc2.assert_called_once()
            self.assertIn("magpie::auto/glm-5.4", {m["id"] for m in snap3["models"]})

    def test_engine_migrates_legacy_pool_and_uses_local_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "repo"
            state_root = base / ".deliberation"
            state_root.mkdir(parents=True)
            legacy = state_root / "_model_pool.json"
            legacy.write_text(json.dumps(_pool_payload()), encoding="utf-8")
            local = Path(tmp) / "user_config" / "model_pool.json"
            with patch.dict(os.environ, {MODEL_POOL_PATH_ENV: str(local)}, clear=False):
                cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
                cfg["state_root"] = str(state_root)
                cfg["memory_root"] = str(state_root / "memory")
                cfg["handoff_root"] = str(base / "handoff")
                cfg["angle_deck_path"] = str(REPO_ROOT / "data" / "angle_cards.yaml")
                with patch(
                    "se_llm.discovery.discover_local_ecosystem",
                    side_effect=AssertionError("must not auto-discover migrated pool"),
                ):
                    engine = DeliberationEngine(cfg, base_dir=base, force_mock=True)
                self.assertTrue(local.is_file())
                self.assertEqual(engine.model_pool.settings_path, local)
                snap = engine.get_model_pool()
                self.assertEqual([m["id"] for m in snap["models"]], ["openai::gpt-test"])


if __name__ == "__main__":
    unittest.main()

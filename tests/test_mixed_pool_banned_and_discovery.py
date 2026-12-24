"""Self-contained tests for banned-model prefix blocking, Gemini Helium discovery/tags, and role claim routing fields."""

from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import model_library
from model_library import (
    ModelPoolStore,
    filter_auto_discovered_entries,
    infer_model_metadata,
    is_banned_model,
    normalize_pool_entry,
)
from se_contracts.model_pool import is_banned_model as contract_is_banned_model
from se_llm.discovery import discover_local_ecosystem


class TestMixedPoolBannedAndDiscovery(unittest.TestCase):
    def test_is_banned_model_reexported_and_blocks_channel_prefixes(self) -> None:
        self.assertIs(model_library.is_banned_model, contract_is_banned_model)

        banned = [
            "auto/deepseek-v4-pro",
            "doubao-work/deepseek-v4-pro",
            "opencode-go/deepseek-v4-pro",
            "group/free-deepseek-v4-pro",
            "opencode-go/qwen3.7-plus",
        ]
        allowed = [
            "opencode-go/qwen3.8-max",
            "doubao-work/glm-5.4",
            "workbuddy-ai/glm-5.4",
        ]
        for model in banned:
            self.assertTrue(is_banned_model(model), f"Expected banned: {model}")
        for model in allowed:
            self.assertFalse(is_banned_model(model), f"Expected allowed: {model}")

        entries = [
            {
                "id": f"magpie::{m}",
                "adapter": "api",
                "provider": "magpie",
                "model": m,
                "enabled": True,
                "available": True,
            }
            for m in (*banned, *allowed)
        ]
        kept, dropped = filter_auto_discovered_entries(
            entries,
            exclude_expensive=False,
            allow_non_magpie=True,
        )
        self.assertEqual(dropped["banned"], 5)
        self.assertEqual([e["model"] for e in kept], allowed)

    def test_infer_model_metadata_gemini_helium_has_code_and_gameplay(self) -> None:
        meta = infer_model_metadata("gemini-helium-high", provider="agy-cli", adapter="cli")
        self.assertEqual(meta["vendor"], "google")
        self.assertEqual(meta["modality"], "chat")
        for tag in ("code", "gameplay", "architect", "art", "vision", "review"):
            self.assertIn(tag, meta["tags"])

    def test_export_role_claims_includes_routing_fields_without_api_key(self) -> None:
        store = ModelPoolStore(settings_path=None, auto_discover=False)
        store.models = [
            normalize_pool_entry(
                {
                    "id": "magpie::opencode-go/qwen3.8-max",
                    "adapter": "api",
                    "provider": "magpie",
                    "runtime": "api",
                    "model": "opencode-go/qwen3.8-max",
                    "api_base": "http://127.0.0.1:3425/v1",
                    "api_key_env": "MAGPIE_API_KEY",
                    "api_key": "sk-secret-must-not-leak",
                    "vendor": "qwen",
                    "modality": "chat",
                    "enabled": True,
                    "available": True,
                    "tags": ["code", "gameplay", "architect"],
                }
            ),
            normalize_pool_entry(
                {
                    "id": "cli::agy-cli::gemini-helium-high",
                    "adapter": "cli",
                    "provider": "agy-cli",
                    "runtime": "agy-cli",
                    "model": "gemini-helium-high",
                    "api_base": "",
                    "api_key_env": "GEMINI_API_KEY",
                    "api_key": "sk-cli-secret-must-not-leak",
                    "vendor": "google",
                    "modality": "chat",
                    "enabled": True,
                    "available": True,
                }
            ),
        ]
        by_id = {m["id"]: m for m in store.models}
        claims = store.export_role_claims()

        serialized = json.dumps(claims, ensure_ascii=False)
        self.assertNotIn("sk-secret-must-not-leak", serialized)
        self.assertNotIn("sk-cli-secret-must-not-leak", serialized)

        expected_keys = {
            "role_id",
            "model_id",
            "model",
            "adapter",
            "provider",
            "runtime",
            "api_base",
            "api_key_env",
            "vendor",
            "source",
            "reason",
        }
        seen_claims = 0
        for layer in ("deliberation", "orchestrator", "execution"):
            self.assertTrue(claims["claims"][layer], f"Empty claims for layer {layer}")
            for key, claim in claims["claims"][layer].items():
                seen_claims += 1
                self.assertEqual(set(claim.keys()), expected_keys, f"{layer}.{key} keys mismatch")
                self.assertNotIn("api_key", claim)
                src = by_id[claim["model_id"]]
                self.assertEqual(claim["runtime"], src["runtime"])
                self.assertEqual(claim["api_base"], src["api_base"])
                self.assertEqual(claim["api_key_env"], src["api_key_env"])
        self.assertGreater(seen_claims, 0)

    def test_discover_local_ecosystem_enables_gemini_helium_defaults(self) -> None:
        fake_gateway_down = lambda name, provider: {
            "id": name,
            "name": name,
            "kind": "gateway",
            "provider": provider,
            "endpoint": "",
            "api_base": "",
            "api_key_env": "",
            "installed": False,
            "path": "",
            "running": False,
            "models": [],
            "model_count": 0,
            "error": "offline",
        }
        fake_agy_models = [
            ("gemini-helium-high", "Gemini Helium (High)"),
            ("gemini-helium-medium", "Gemini Helium (Medium)"),
            ("gemini-helium-low", "Gemini Helium (Low)"),
            ("claude-sonnet-4", "Claude Sonnet 4"),
        ]
        with (
            patch("se_llm.discovery.probe_magpie_gateway", return_value=fake_gateway_down("magpie", "magpie")),
            patch("se_llm.discovery.probe_ollama", return_value=fake_gateway_down("ollama", "compatible")),
            patch("se_llm.discovery.probe_lmstudio", return_value=fake_gateway_down("lmstudio", "compatible")),
            patch(
                "se_llm.discovery.resolve_cli_executable",
                side_effect=lambda rt: "/fake/bin/agy" if rt == "agy-cli" else None,
            ),
            patch("se_llm.discovery._probe_agy_models", return_value=fake_agy_models),
        ):
            result = discover_local_ecosystem(probe_clis=True)

        by_id = {m["id"]: m for m in result["discovered_models"]}
        self.assertTrue(by_id["cli::agy-cli::gemini-helium-high"]["enabled"])
        self.assertTrue(by_id["cli::agy-cli::gemini-helium-medium"]["enabled"])
        self.assertFalse(by_id["cli::agy-cli::gemini-helium-low"]["enabled"])
        self.assertFalse(by_id["cli::agy-cli::claude-sonnet-4"]["enabled"])


if __name__ == "__main__":
    unittest.main()

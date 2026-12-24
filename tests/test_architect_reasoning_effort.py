import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from se_contracts.model_pool import PoolModeError
from orchestrator.architecture_planner import _build_client, normalize_arch_config
from orchestrator.architect_registry import ArchitectModelRegistry


class ArchitectReasoningEffortTests(unittest.TestCase):
    def test_client_effort_defaults_override_and_invalid_fallback(self):
        glm = _build_client(normalize_arch_config({
            "dag_architect": {"enabled": True, "mode": "api", "model": "glm-5.4"},
        }))
        self.assertEqual(glm.reasoning_effort, "low")
        glm_off = _build_client(normalize_arch_config({
            "dag_architect": {"enabled": True, "mode": "api", "model": "glm-5.4", "reasoning_effort": "none"},
        }))
        self.assertEqual(glm_off.reasoning_effort, "none")
        qwen = _build_client(normalize_arch_config({
            "dag_architect": {"enabled": True, "mode": "api", "model": "qwen4-max"},
        }))
        self.assertIsNone(qwen.reasoning_effort)
        qwen_none = _build_client(normalize_arch_config({
            "dag_architect": {"enabled": True, "mode": "api", "model": "qwen4-max", "reasoning_effort": " NONE "},
        }))
        self.assertEqual(qwen_none.reasoning_effort, "none")
        invalid = normalize_arch_config({
            "dag_architect": {"enabled": True, "mode": "api", "model": "qwen4-max", "reasoning_effort": "unlimited"},
        })
        self.assertEqual(invalid["reasoning_effort"], "")

    def test_registry_persists_effort_and_rejects_unknown_values(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            reg = ArchitectModelRegistry({
                "dag_architect": {
                    "enabled": True, "mode": "api", "model": "qwen4-max", "reasoning_effort": "none",
                },
            }, state_root=state, force_mock=False)
            self.assertEqual(reg.get_planner_config()["reasoning_effort"], "none")
            snap = reg.apply_settings({"architect": {"reasoning_effort": "minimal"}})
            self.assertEqual(snap["architect"]["reasoning_effort"], "minimal")
            self.assertEqual(reg.get_planner_config()["reasoning_effort"], "minimal")
            reopened = ArchitectModelRegistry({
                "dag_architect": {"enabled": True, "mode": "api", "model": "qwen4-max"},
            }, state_root=state, force_mock=False)
            self.assertEqual(reopened.get_planner_config()["reasoning_effort"], "minimal")
            with self.assertRaises(PoolModeError):
                reg.apply_settings({"architect": {"reasoning_effort": "unlimited"}})
            self.assertEqual(reg.get_planner_config()["reasoning_effort"], "minimal")


if __name__ == "__main__":
    unittest.main()

"""Regression tests for agy-cli large-prompt deadlock fix, CLI L2 QA & scenario authoring,
and escalation / circuit-breaker guards against cross-protocol & banned channel-prefixed models.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deliberation.adapters.cli_adapter import CliRuntimeAdapter
from execution_plane.ai import (
    Calls,
    Model,
    ModelCircuitBreaker,
    Producer,
    normalize_model_identity,
)
from execution_plane.escalation import is_cli_model_compatible, resolve_escalation
from se_contracts import level2_qa as qa
from se_contracts.budget import BudgetGuard
from se_contracts.handoff import load_handoff_bundle
from se_contracts.scenario_runner import (
    author_scenarios_for_sys,
    author_seam_scenarios_for_matrix,
)
from se_contracts.schemas import (
    EventContractItem,
    InputActionDef,
    OrchestratorError,
    StateContractItem,
    StateEventsContract,
)
from se_llm.cli_client import CliCallResult, CliLlmClient
from tests import test_l2_l3_model_resilience as resilience

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


class _FakeProc:
    def __init__(self, stdout: str = '{"ok": true}', stderr: str = "", returncode: int = 0) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self.pid = 99999

    def communicate(self, input=None, timeout=None):
        return self._stdout, self._stderr


class TestAgyLargePromptFix(unittest.TestCase):
    def test_cli_client_large_prompt_uses_cwd_and_permission_flags(self) -> None:
        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["cwd"] = kwargs.get("cwd")
            idx = cmd.index("--add-dir")
            add_dir = Path(cmd[idx + 1])
            captured["add_dir"] = add_dir
            files = list(add_dir.glob("se_agy_prompt_*.txt"))
            captured["prompt_files_during_run"] = files
            return _FakeProc('{"ok": true}')

        client = CliLlmClient(runtime="agy-cli", model="gemini-helium-high")
        big_payload = {"blob": "x" * 25000}
        with tempfile.TemporaryDirectory() as tmp:
            with patch("se_llm.cli_client.resolve_cli_executable", return_value="agy.exe"), patch(
                "se_llm.cli_client.subprocess.Popen", side_effect=fake_popen
            ):
                res = client.invoke("test", "system", big_payload, cwd=tmp)

            self.assertTrue(res.ok, res.error_message)
            cmd = captured["cmd"]
            self.assertIn("--add-dir", cmd)
            self.assertIn("--dangerously-skip-permissions", cmd)
            self.assertEqual(captured["add_dir"].resolve(), Path(tmp).resolve())
            self.assertEqual(len(captured["prompt_files_during_run"]), 1)
            # Temp prompt file must be cleaned up in finally.
            self.assertEqual(list(Path(tmp).glob("se_agy_prompt_*.txt")), [])

    def test_cli_client_large_prompt_without_cwd_still_adds_parent_dir(self) -> None:
        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            idx = cmd.index("--add-dir")
            captured["add_dir"] = Path(cmd[idx + 1])
            # Extract temp path from -p argument
            p_arg = cmd[cmd.index("-p") + 1]
            captured["p_arg"] = p_arg
            return _FakeProc('{"ok": true}')

        client = CliLlmClient(runtime="agy-cli", model="gemini-helium-high")
        with patch("se_llm.cli_client.resolve_cli_executable", return_value="agy.exe"), patch(
            "se_llm.cli_client.subprocess.Popen", side_effect=fake_popen
        ):
            res = client.invoke("test", "system", {"blob": "y" * 25000}, cwd=None)

        self.assertTrue(res.ok, res.error_message)
        self.assertIn("--add-dir", captured["cmd"])
        self.assertIn("--dangerously-skip-permissions", captured["cmd"])
        self.assertIn(str(captured["add_dir"]), captured["p_arg"])

    def test_deliberation_cli_adapter_large_prompt_flags(self) -> None:
        captured: dict = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            idx = cmd.index("--add-dir")
            add_dir = Path(cmd[idx + 1])
            captured["add_dir"] = add_dir
            captured["prompt_files_during_run"] = list(add_dir.glob("se_agy_prompt_*.txt"))
            return _FakeProc('{"ok": true}')

        adapter = CliRuntimeAdapter("lead_designer", runtime="agy-cli", model="gemini-helium-high")
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "deliberation.adapters.cli_adapter.resolve_cli_executable", return_value="agy.exe"
            ), patch("deliberation.adapters.cli_adapter.subprocess.Popen", side_effect=fake_popen):
                res = adapter.invoke("test", "system", {"blob": "z" * 25000}, cwd=tmp)

            self.assertTrue(res.ok, res.error_message)
            self.assertIn("--add-dir", captured["cmd"])
            self.assertIn("--dangerously-skip-permissions", captured["cmd"])
            self.assertEqual(captured["add_dir"].resolve(), Path(tmp).resolve())
            self.assertEqual(len(captured["prompt_files_during_run"]), 1)
            self.assertEqual(list(Path(tmp).glob("se_agy_prompt_*.txt")), [])

    def test_execution_call_cli_instruction_allows_prompt_file_read(self) -> None:
        seen: dict = {}

        def fake_invoke(self, task_kind, system_prompt, user_payload, **kwargs):
            seen["system_prompt"] = system_prompt
            return CliCallResult(ok=True, payload={"ping": "ok"}, raw_text='{"ping":"ok"}')

        spec = Model(adapter="cli", provider="agy-cli", model="gemini-helium-high", max_attempts=1)
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker(threshold=99, cooldown_sec=60.0))
        with patch("execution_plane.ai.resolve_cli_executable", return_value="agy.exe"), patch.object(
            CliLlmClient, "invoke", autospec=True, side_effect=fake_invoke
        ):
            res = calls.call(spec, "返回结果", {"task_id": "SYS-001"})

        self.assertEqual(res, {"ping": "ok"})
        self.assertIn("仅返回结果数据，不执行命令，除读取提示文件外不修改工作区文件。", seen["system_prompt"])
        self.assertNotIn("或访问文件", seen["system_prompt"])


class TestCliLevel2QaAndScenarioAuthoring(unittest.TestCase):
    def setUp(self) -> None:
        self.case = resilience.TestL2QAModelResilience()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def test_resolve_l2_qa_route_cli_variants(self) -> None:
        route1 = qa.resolve_l2_qa_route(
            {"mode": "cli", "provider": "agy-cli", "model": "gemini-helium-high"},
            is_mock_mode=False,
        )
        self.assertEqual(route1["adapter"], "cli")
        self.assertEqual(route1["runtime"], "agy-cli")
        self.assertEqual(route1["api_base"], "")
        self.assertFalse(route1["vision_enabled"])

        # Roster.total_qa_config() shape: mode="api", adapter="cli", provider="agy-cli"
        route2 = qa.resolve_l2_qa_route(
            {"mode": "api", "adapter": "cli", "provider": "agy-cli", "model": "gemini-helium-high"},
            is_mock_mode=False,
        )
        self.assertEqual(route2["adapter"], "cli")
        self.assertEqual(route2["runtime"], "agy-cli")
        self.assertEqual(route2["api_base"], "")

    def test_run_level2_qa_with_cli_adapter_no_api_key_required(self) -> None:
        c = self.case
        payload = {
            "decision": "PASS",
            "findings": [{"ac_id": "SYS-001-AC1", "result": "PASS", "evidence": "满足需求"}],
            "notes": "cli qa ok",
        }
        calls_seen: list[dict] = []

        def fake_invoke(self, task_kind, system_prompt, user_payload, **kwargs):
            calls_seen.append({
                "runtime": self.runtime,
                "model": self.model,
                "task_kind": task_kind,
                "cwd": kwargs.get("cwd"),
            })
            return CliCallResult(
                ok=True,
                payload=payload,
                raw_text=json.dumps(payload, ensure_ascii=False),
                provider=self.runtime,
                model=self.model,
            )

        clean_env = {k: v for k, v in os.environ.items() if k not in ("QA_API_KEY", "OPENAI_API_KEY", "MAGPIE_API_KEY")}
        with patch.dict(os.environ, clean_env, clear=True), patch.object(
            CliLlmClient, "invoke", autospec=True, side_effect=fake_invoke
        ):
            report = qa.run_level2_qa(
                c.task,
                c.ctx,
                c.l1,
                c.bundle,
                c.workdir,
                changed_files=[c.sys_rel],
                is_mock_mode=False,
                qa_config={"mode": "cli", "provider": "agy-cli", "model": "gemini-helium-high"},
            )

        self.assertEqual(report.decision, "PASS")
        self.assertEqual(report.reviewer_model, "gemini-helium-high")
        self.assertEqual(len(calls_seen), 1)
        self.assertEqual(calls_seen[0]["runtime"], "agy-cli")
        self.assertEqual(calls_seen[0]["model"], "gemini-helium-high")

    def test_scenario_author_with_cli_adapter_no_api_key_or_base(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        deliverables = bundle.system_requirements.stage_deliverables
        sys_item = deliverables[-1]
        states = [
            StateContractItem(id=st.id, value_type=st.value_type, owner_req=d.req_id, meaning=st.meaning)
            for d in deliverables
            for st in d.exposed_state_ids
        ]
        events = [
            EventContractItem(id=ev.id, owner_req=d.req_id, meaning=ev.meaning)
            for d in deliverables
            for ev in d.emitted_event_ids
        ]
        inputs = [
            InputActionDef(id=inp, req_id=sys_item.req_id, source_text=inp)
            for inp in sys_item.inputs
        ]
        contract = StateEventsContract(source_sha256="test-sha", states=states, events=events, inputs=inputs)

        # Build valid CLI scenario response that satisfies validation/coverage by reusing mock output once.
        with tempfile.TemporaryDirectory() as tmp:
            mock_scenarios, _ = author_scenarios_for_sys(
                bundle, sys_item, contract, Path(tmp), is_mock_mode=True
            )
        cli_payload = {
            "scenarios": [s.model_dump(mode="json") for s in mock_scenarios],
        }
        seen: list[dict] = []

        def fake_invoke(self, task_kind, system_prompt, user_payload, **kwargs):
            seen.append({"runtime": self.runtime, "model": self.model, "task_kind": task_kind})
            return CliCallResult(
                ok=True,
                payload=cli_payload,
                raw_text=json.dumps(cli_payload, ensure_ascii=False),
                provider=self.runtime,
                model=self.model,
            )

        clean_env = {k: v for k, v in os.environ.items() if k not in ("QA_API_KEY", "OPENAI_API_KEY", "MAGPIE_API_KEY")}
        errors: list[str] = []
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, clean_env, clear=True), patch.object(
            CliLlmClient, "invoke", autospec=True, side_effect=fake_invoke
        ):
            scenarios, paths = author_scenarios_for_sys(
                bundle,
                sys_item,
                contract,
                Path(tmp),
                is_mock_mode=False,
                qa_config={"mode": "cli", "provider": "agy-cli", "model": "gemini-helium-high"},
                error_out=errors,
            )

        self.assertTrue(scenarios)
        self.assertTrue(paths)
        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(seen), 1)
        self.assertEqual(seen[0]["runtime"], "agy-cli")
        self.assertEqual(seen[0]["task_kind"], "scenario_author")

    def test_seam_scenario_author_with_cli_adapter(self) -> None:
        bundle = load_handoff_bundle(FIXTURE)
        deliverables = bundle.system_requirements.stage_deliverables
        states = [
            StateContractItem(id=st.id, value_type=st.value_type, owner_req=d.req_id, meaning=st.meaning)
            for d in deliverables
            for st in d.exposed_state_ids
        ]
        events = [
            EventContractItem(id=ev.id, owner_req=d.req_id, meaning=ev.meaning)
            for d in deliverables
            for ev in d.emitted_event_ids
        ]
        inputs = [
            InputActionDef(id=inp, req_id=d.req_id, source_text=inp)
            for d in deliverables
            for inp in d.inputs
        ]
        state_events = StateEventsContract(source_sha256="test-sha", states=states, events=events, inputs=inputs)
        inp_id = inputs[0].id
        st_id = states[0].id
        seam_clause = {
            "seam_id": "SEAM-TEST-01",
            "seam_tier": "replay_scenario",
            "source_req_ids": [deliverables[0].req_id, deliverables[1].req_id],
            "observable_statement": "cross module state transition",
        }
        seam_contract = SimpleNamespace(seam_clauses=[seam_clause], tasks=[])
        seam_payload = {
            "schema_version": "seam_scenario/v1",
            "scenario_id": "SEAM-TEST-01-S01",
            "checkpoint_id": "XINTEG-REPLAY-01",
            "req_ids": [deliverables[0].req_id, deliverables[1].req_id],
            "covers": ["SEAM-TEST-01"],
            "initial_state": {st_id: 0},
            "steps": [{"frame": 1, "actions": [{"input": inp_id}]}],
            "expect": {"final_state": {st_id: 1}, "events_include": [], "events_exclude": []},
        }
        seen: list[dict] = []

        def fake_invoke(self, task_kind, system_prompt, user_payload, **kwargs):
            seen.append({"runtime": self.runtime, "model": self.model, "task_kind": task_kind})
            return CliCallResult(
                ok=True,
                payload=seam_payload,
                raw_text=json.dumps(seam_payload, ensure_ascii=False),
                provider=self.runtime,
                model=self.model,
            )

        with tempfile.TemporaryDirectory() as tmp, patch.object(
            CliLlmClient, "invoke", autospec=True, side_effect=fake_invoke
        ):
            out = author_seam_scenarios_for_matrix(
                Path(tmp),
                bundle,
                seam_contract,
                state_events,
                qa_config={"mode": "cli", "provider": "agy-cli", "model": "gemini-helium-high"},
                is_mock_mode=False,
            )

        self.assertIn("SEAM-TEST-01", out)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["runtime"], "agy-cli")
        self.assertEqual(seen[0]["task_kind"], "seam_scenario_author")


class TestEscalationAndCircuitBreakerGuards(unittest.TestCase):
    def test_cli_producer_rejects_default_qwen4_max_escalation(self) -> None:
        cli_prod = Producer(
            id="system",
            discipline="system",
            adapter="cli",
            provider="agy-cli",
            model="gemini-helium-high",
        )
        reviewer = Model(adapter="api", provider="magpie", model="glm-5.4", api_base="http://127.0.0.1:3425/v1")
        task_item = {"task_id": "SYS-001", "machine_gap_count": 2, "god_reject_count": 0, "versions": [{}, {}]}

        effective, event = resolve_escalation(cli_prod, reviewer, discipline="system", item=task_item)
        self.assertIs(effective, cli_prod)
        self.assertIsNotNone(event)
        self.assertFalse(event["escalated"])
        self.assertEqual(event["reason"], "cli_adapter_incompatible")
        self.assertEqual(event["escalation_model"], "qwen4-max")

        self.assertFalse(is_cli_model_compatible("gemini-cli", "qwen4-max"))
        self.assertFalse(is_cli_model_compatible("claude-cli", "qwen4-max"))
        self.assertFalse(is_cli_model_compatible("codex-cli", "qwen4-max"))
        self.assertTrue(is_cli_model_compatible("agy-cli", "gemini-2.5-pro"))
        self.assertTrue(is_cli_model_compatible("agy-cli", "claude-sonnet-4"))
        self.assertTrue(is_cli_model_compatible("codex-cli", "codex-mini"))

    def test_circuit_breaker_blocks_channel_prefixed_banned_models(self) -> None:
        self.assertEqual(normalize_model_identity("opencode-go/qwen3.7-plus"), "qwen3.7-plus")
        self.assertEqual(normalize_model_identity("doubao-work/deepseek-v4-pro"), "deepseek-v4-pro")

        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker(threshold=2, cooldown_sec=60.0))
        for banned in ("opencode-go/qwen3.7-plus", "doubao-work/deepseek-v4-pro"):
            # On magpie multi-vendor gateway: skips banned fallback and uses peer mapping.
            spec = Model(
                provider="magpie",
                model="qwen3.8-max",
                api_base="http://127.0.0.1:9/v1",
                fallback_model=banned,
            )
            alt = calls._circuit_alternate(spec)
            self.assertIsNotNone(alt)
            self.assertEqual(alt.model, "qwen4-max")
            # On non-magpie compatible gateway: never injects hardcoded qwen4-max peer mapping.
            non_magpie = Model(
                provider="compatible",
                model="qwen3.8-max",
                api_base="http://127.0.0.1:9/v1",
                fallback_model=banned,
            )
            self.assertIsNone(calls._circuit_alternate(non_magpie))

    def test_configured_fallback_skips_banned_and_cross_protocol_cli_models(self) -> None:
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker(threshold=99, cooldown_sec=60.0))

        # API banned channel-prefixed fallback is skipped; original error is preserved.
        api_spec = Model(
            provider="compatible",
            model="qwen3.8-max",
            api_base="http://127.0.0.1:9/v1",
            fallback_model="opencode-go/qwen3.7-plus",
        )
        seen_api: list[str] = []

        def fail_primary(spec, _i, _c, *, attempts):
            seen_api.append(spec.model)
            raise OrchestratorError("ERR_EXEC_AI_PROVIDER", "boom", {"reason": "timeout"})

        with patch.object(calls, "_call_primary", side_effect=fail_primary):
            with self.assertRaises(OrchestratorError) as raised:
                calls._call_with_configured_fallback(api_spec, "sys", {})
        self.assertEqual(seen_api, ["qwen3.8-max"])
        self.assertEqual(raised.exception.message, "boom")

        # CLI cross-protocol API fallback is skipped in both _circuit_alternate and _call_with_configured_fallback.
        cli_spec = Model(
            adapter="cli",
            provider="agy-cli",
            model="gemini-helium-high",
            fallback_model="qwen4-max",
        )
        self.assertIsNone(calls._circuit_alternate(cli_spec))

        seen_cli: list[str] = []

        def fail_cli(spec, _i, _c, *, attempts):
            seen_cli.append(spec.model)
            raise OrchestratorError("ERR_EXEC_AI_PROVIDER", "cli boom", {"reason": "cli_error"})

        with patch.object(calls, "_call_primary", side_effect=fail_cli):
            with self.assertRaises(OrchestratorError) as raised_cli:
                calls._call_with_configured_fallback(cli_spec, "sys", {})
        self.assertEqual(seen_cli, ["gemini-helium-high"])
        self.assertEqual(raised_cli.exception.message, "cli boom")

    def test_cli_clean_model_drops_runtime_name_placeholder(self) -> None:
        from deliberation.adapters.cli_adapter import CliRuntimeAdapter

        for rt in ("claude-cli", "gemini-cli", "codex-cli", "agy-cli"):
            self.assertEqual(CliLlmClient(runtime=rt, model=rt)._clean_model(), "")
            self.assertEqual(CliRuntimeAdapter("role", runtime=rt, model=rt)._clean_model(), "")
        self.assertEqual(CliLlmClient(runtime="agy-cli", model="gemini-helium-high")._clean_model(), "gemini-helium-high")

    def test_cli_circuit_breaker_fails_over_to_live_api_roster_peer(self) -> None:
        from execution_plane.ai import Roster

        roster = Roster.model_validate({
            "mode": "live",
            "producers": [
                {"id": "system", "discipline": "system", "adapter": "cli", "provider": "agy-cli", "model": "gemini-helium-high"},
                {"id": "narrative", "discipline": "narrative", "adapter": "api", "provider": "compatible", "model": "opencode-go/qwen3.8-max", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "SE_REAL_API_KEY"},
                {"id": "art", "discipline": "art", "adapter": "api", "provider": "compatible", "model": "opencode-go/qwen3.8-max", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "SE_REAL_API_KEY"},
                {"id": "audio", "discipline": "audio", "adapter": "api", "provider": "compatible", "model": "opencode-go/deepseek-v4.1-flash", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "SE_REAL_API_KEY"},
            ],
            "reviewers": {
                "system": {"adapter": "api", "provider": "compatible", "model": "opencode-go/qwen4-max", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "SE_REAL_API_KEY"},
                "narrative": {"adapter": "cli", "provider": "agy-cli", "model": "gemini-helium-medium"},
                "art": {"adapter": "cli", "provider": "agy-cli", "model": "gemini-helium-high"},
                "audio": {"adapter": "cli", "provider": "agy-cli", "model": "gemini-helium-medium"},
            },
            "dispatch": {"adapter": "api", "provider": "compatible", "model": "opencode-go/qwen3.8-flash", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "SE_REAL_API_KEY"},
            "merge": {"adapter": "cli", "provider": "agy-cli", "model": "gemini-helium-medium"},
            "total_qa": {"adapter": "api", "provider": "compatible", "model": "opencode-go/glm-5.4", "api_base": "http://127.0.0.1:3425/v1", "api_key_env": "QA_API_KEY"},
        })
        calls = Calls(BudgetGuard({}), circuit_breaker=ModelCircuitBreaker(threshold=2, cooldown_sec=60.0), roster=roster)
        alt = calls._circuit_alternate(roster.producers[0])
        self.assertIsNotNone(alt)
        self.assertEqual(alt.adapter, "api")
        self.assertEqual(alt.provider, "compatible")
        self.assertEqual(alt.model, "opencode-go/qwen3.8-max")
        self.assertEqual(alt.api_base, "http://127.0.0.1:3425/v1")


if __name__ == "__main__":
    unittest.main()

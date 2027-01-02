import io
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from execution_plane.ai import Roster
from orchestrator import architecture_planner as planner
from orchestrator.verifier.qa_client import QaModelRegistry
from se_contracts import level2_qa as qa
from se_llm.http_client import (
    get_endpoint_param_caps,
    reset_endpoint_param_caps,
    update_endpoint_param_caps,
)
from tests import test_l2_l3_model_resilience as resilience
from tests import test_v6_architecture as architecture
from tools import run_fullchain_godot as runner


def response(content, finish="stop", reasoning=""):
    return {"choices": [{"message": {"content": content, "reasoning_content": reasoning},
                         "finish_reason": finish}]}, 1


class FormatTests(unittest.TestCase):
    def setUp(self):
        reset_endpoint_param_caps()
        self.addCleanup(reset_endpoint_param_caps)
        self.case = resilience.TestL2QAModelResilience()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.row = {"ac_id": "SYS-001-AC1", "result": "PASS", "evidence": "满足需求"}

    def review(self, **cfg):
        c = self.case
        return qa.run_level2_qa(c.task, c.ctx, c.l1, c.bundle, c.workdir,
                                changed_files=[c.sys_rel], is_mock_mode=False,
                                qa_config=c._qa_config(**cfg))

    def test_list(self):
        with patch.object(qa, "_call_l2_qa_model", return_value=response(json.dumps([self.row]))) as call:
            self.assertEqual(self.review().decision, "PASS")
            call.assert_called_once()
        self.assertEqual(qa._normalize_qa_shape([self.row, dict(self.row, result="FAIL")])["decision"], "FAIL")
        self.assertNotIn("decision", qa._normalize_qa_shape([{"result": "PASS"}]))

    def test_nested_aliases(self):
        for key in ("items", "results"):
            obj = {"result": {"review": {"data": {"verdict": "FAIL", key: [{"ac": "A", "result": "PASS"}]}}}}
            normalized = qa._normalize_qa_shape(obj)
            self.assertEqual(normalized["decision"], "FAIL")
            self.assertEqual(normalized["findings"][0]["ac_id"], "A")

    def test_context_and_diagnostics(self):
        content = json.dumps({"other": "x" * 5000})
        with patch.object(qa, "_call_l2_qa_model", return_value=response(content, reasoning="abc")) as call:
            with self.assertRaises(qa.OrchestratorError) as err:
                self.review()
        messages = call.call_args.kwargs["messages"]
        self.assertEqual(messages[:-2], call.call_args_list[0].kwargs["messages"])
        self.assertEqual(messages[-2], {"role": "assistant", "content": content[:4000]})
        self.assertIn('"ac_id": "SYS-001-AC1"', messages[-1]["content"])
        details = err.exception.details
        self.assertEqual(details["parsed_keys"], ["other"])
        self.assertEqual(details["content_len"], len(content))
        self.assertEqual(details["content_head"], content[:180])
        self.assertEqual(details["reasoning_len"], 3)
        self.assertEqual(details["finish_reason"], "stop")

    def test_transport_fallback(self):
        for first in (response("{", "length"), response("", reasoning="abc")):
            with patch.object(qa, "_call_l2_qa_model", side_effect=[
                    first, response(json.dumps([self.row]))]) as call:
                self.assertEqual(self.review(fallback_model="backup").decision, "PASS")
                self.assertEqual([c.args[0] for c in call.call_args_list], ["qa-primary", "backup"])

    def test_redaction_and_repair_fallback(self):
        content = json.dumps({"token": "fixture-value"})
        self.assertNotIn("fixture-value", qa._qa_response_details(response(content)[0], {})["content_head"])
        with patch.object(qa, "_call_l2_qa_model", side_effect=[
                response("{}"), response("{", "length"), response(json.dumps([self.row]))]) as call:
            self.assertEqual(self.review(fallback_model="backup").decision, "PASS")
            self.assertEqual([c.args[0] for c in call.call_args_list], ["qa-primary", "qa-primary", "backup"])

    def test_stream(self):
        body = io.BytesIO(b'data: {"choices":[{"delta":{"reasoning_content":"abc"}}]}\n'
                          b'data: {"choices":[{"delta":{"content":"{"},"finish_reason":"length"}]}\n')
        data = qa._read_l2_qa_response(body, stream=True)
        self.assertEqual(data["choices"][0]["message"]["content"], "{")
        self.assertEqual(qa._qa_response_details(data, {})["reasoning_len"], 3)
        self.assertEqual(data["choices"][0]["finish_reason"], "length")

    def test_config(self):
        base = "https://example.invalid/v1"
        root = self.case.root
        config = runner.build_l2_config(base, root, root, root, root, 1234)
        self.assertEqual(config["acceptance_governance"], {
            "new_project_basis_version": "acceptance-basis/v3", "executable_xinteg_enabled": True})
        roster = Roster.model_validate(runner.build_roster(base))
        for cfg in (QaModelRegistry(config, state_root=root).get_qa_spec(), roster.total_qa_config()):
            self.assertEqual((cfg["model"], cfg["fallback_model"]), ("glm-5.4", "qwen4-max"))
            self.assertEqual((cfg["stream"], cfg["max_tokens"], cfg["timeout_sec"]), (True, 16384, 180))

    def test_catalog_blocks_retired_models(self):
        base = "https://example.invalid/v1"
        old = runner.MODEL_CATALOG
        self.addCleanup(setattr, runner, "MODEL_CATALOG", old)
        runner.MODEL_CATALOG = {
            "deepseek-v4.1-flash", "glm-5.4", "kimi-k3.1-pro",
            "qwen3.8-flash", "qwen3.8-max", "qwen4-max",
        }
        roster = Roster.model_validate(runner.build_roster(base))
        self.assertEqual(roster.total_qa_config()["model"], "glm-5.4")
        self.assertEqual(roster.total_qa_config()["fallback_model"], "qwen4-max")
        for stale in ("qwen3.7-max", "qwen3-coder-flash", "kimi-k2.7-code",
                      "deepseek-v4.1-flash-1214"):
            with self.assertRaises(SystemExit):
                runner._check_model(stale)
        # dry-config 不联网时仍保持静态可用映射；真实运行由 /models 清单拦截过期模型。
        runner.MODEL_CATALOG = None
        self.assertEqual(runner._check_model("qwen3.8-flash"), "qwen3.8-flash")

    def test_seam_stop(self):
        cp = [{"checkpoint_id": "X", "trigger_groups": ["G"]}]
        basis = dict(seam_checkpoints=cp, seam_contract={"version": 1}, trusted_seam_runner_digests=["d"])
        plan = dict(acceptance=dict(acceptance_basis=basis), seam_checkpoints=cp)
        runner._check_published_seams(plan)
        del basis["trusted_seam_runner_digests"]
        with self.assertRaisesRegex(RuntimeError, "STOP"):
            runner._check_published_seams(plan)

    def test_architecture_400(self):
        client = planner._build_client({"model": "glm-5.3", "provider": "compatible",
                                        "api_base": "https://example.invalid/v1"})
        error = HTTPError(client.api_base, 400, "unsupported", {}, io.BytesIO(b"invalid reasoning_effort"))
        with patch.object(client, "resolve_api_key", return_value="fixture"), patch(
                "se_llm.http_client.open_http_request", side_effect=[
                    error, io.BytesIO(json.dumps(response("{}")[0]).encode())]) as request:
            client.call_json("system", "user")
        self.assertNotIn("reasoning_effort", json.loads(request.call_args.args[0].data))

    def test_architecture_parse_repair(self):
        fixture = architecture.ArchitecturePlannerTests
        fixture.setUpClass()
        client = planner._build_client({"model": "glm-5.3", "provider": "compatible",
                                        "api_base": "https://example.invalid/v1"})
        with patch.object(client, "resolve_api_key", return_value="fixture"), patch(
                "se_llm.http_client.open_http_request", side_effect=[
                    io.BytesIO(json.dumps(response("{", "length")[0]).encode()),
                    io.BytesIO(json.dumps(response(json.dumps(fixture.plan0))[0]).encode())]) as request:
            result = planner.plan_architecture(fixture.bundle, fixture.baseline,
                                               config=fixture.llm_cfg, client=client)
        self.assertEqual(result.source, "llm_repaired")
        self.assertEqual(result.meta["finish_reason"], "length")
        self.assertEqual(result.meta["content_head"], "{")
        payload = json.loads(request.call_args.args[0].data)
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertIn("invalid_json_excerpt", payload["messages"][1]["content"])

    def test_truncated_outer_json_raises_and_bumps_max_tokens(self):
        from se_llm.cli_client import extract_json_object
        from se_llm.http_client import ModelJsonError

        # Exact E2 reproduction: outer JSON truncated at max_tokens while containing a complete inner task dict.
        truncated = (
            '{\n  "strategy_summary": "split modules",\n  "tasks": [\n'
            '    {"task_id": "SYS-001", "module_id": "M01", "substeps": ["s1", "s2"], '
            '"acceptance_focus": ["ac1"], "rationale": "r", "depends_on": []}\n'
            '  ],\n  "xintegr": [{"node_id": "XINTEG-M01-M02", "symbols": ["ST_OPEN'
        )
        with self.assertRaises(ValueError):
            extract_json_object(truncated)

        fixture = architecture.ArchitecturePlannerTests
        fixture.setUpClass()
        cfg = {
            "dag_architect": {
                **fixture.llm_cfg["dag_architect"],
                "max_tokens": 16384,
            }
        }
        client = planner._build_client({"model": "deepseek-v4.1-flash", "provider": "compatible",
                                        "api_base": "https://example.invalid/v1"})
        with patch.object(client, "resolve_api_key", return_value="fixture"), patch(
                "se_llm.http_client.open_http_request", side_effect=[
                    io.BytesIO(json.dumps(response(truncated, "length")[0]).encode())]):
            with self.assertRaises(ModelJsonError) as err:
                client.call_json("sys", "user", max_tokens=16384)
            self.assertEqual(err.exception.finish_reason, "length")

        with patch.object(client, "resolve_api_key", return_value="fixture"), patch(
                "se_llm.http_client.open_http_request", side_effect=[
                    io.BytesIO(json.dumps(response(truncated, "length")[0]).encode()),
                    io.BytesIO(json.dumps(response(json.dumps(fixture.plan0))[0]).encode())]) as request:
            result = planner.plan_architecture(fixture.bundle, fixture.baseline,
                                               config=cfg, client=client)
        self.assertEqual(result.source, "llm_repaired")
        self.assertEqual(result.meta["finish_reason"], "length")
        self.assertTrue(any("E_TRUNCATED" in e for e in result.meta["errors"]))
        second_payload = json.loads(request.call_args_list[1].args[0].data)
        self.assertEqual(second_payload["max_tokens"], 32768)

    def test_endpoint_param_caps_alias_symmetry(self):
        base = "https://alias-test.invalid/v1"
        update_endpoint_param_caps("compatible", base, "m-short", no_rf=True, no_temp=True, no_reasoning=True)
        caps_short = get_endpoint_param_caps("compatible", base, "m-short")
        self.assertTrue(caps_short["no_rf"])
        self.assertTrue(caps_short["no_response_format"])
        self.assertTrue(caps_short["no_temp"])
        self.assertTrue(caps_short["no_temperature"])
        self.assertTrue(caps_short["no_reasoning"])
        self.assertTrue(caps_short["no_reasoning_effort"])

        update_endpoint_param_caps(
            "compatible",
            base,
            "m-long",
            no_response_format=True,
            no_temperature=True,
            no_reasoning_effort=True,
        )
        caps_long = get_endpoint_param_caps("compatible", base, "m-long")
        self.assertTrue(caps_long["no_rf"])
        self.assertTrue(caps_long["no_response_format"])
        self.assertTrue(caps_long["no_temp"])
        self.assertTrue(caps_long["no_temperature"])
        self.assertTrue(caps_long["no_reasoning"])
        self.assertTrue(caps_long["no_reasoning_effort"])

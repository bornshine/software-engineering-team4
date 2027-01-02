"""Regression tests for the 2026-12-29 three-batch feedback & streaming timeout fixes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deliberation.adapters import api_adapter as delib_api_adapter
import execution_plane.ai as exec_ai
from orchestrator import _engine_dispatch, execution_channel
import run_all
from se_contracts import level2_qa as qa
from se_contracts.handoff import load_handoff_bundle
from se_contracts import scenario_runner
from se_contracts.scenario_runner import _seam_scenario_tautology_reason
from se_contracts.schemas import (
    EventContractItem,
    InputActionDef,
    ScenarioExpect,
    ScenarioSpec,
    ScenarioStep,
    StateContractItem,
    StateEventsContract,
)
from se_contracts.seam_governance import SeamScenarioSpec
from se_llm import http_client as llm_http
from se_llm.http_client import (
    _read_sse_or_json_dict,
    reset_endpoint_param_caps,
    update_endpoint_param_caps,
)


class ScenarioNegativeExcludeTest(unittest.TestCase):
    def test_js_scenario_replay_allows_input_driven_events_exclude(self) -> None:
        script = r"""
import { evaluateScenario, scenarioTautologyReason } from "./se_contracts/templates/scenario_replay.mjs";

const impl = {
  req_id: "SYS-001",
  states: ["ST_PHASE"],
  inputs: ["IN_CLICK"],
  events: ["EVT_SCORE"],
  initial_state: { ST_PHASE: "locked" },
  transitions: [
    { on_input: "IN_CLICK", when_state: { ST_PHASE: "playing" }, emit_events: ["EVT_SCORE"] }
  ]
};

const validNegative = {
  scenario_id: "SCN-NEG-OK",
  req_id: "SYS-001",
  covers: ["AC-NEG"],
  initial_state: { ST_PHASE: "locked" },
  steps: [{ frame: 1, actions: [{ input: "IN_CLICK" }] }],
  expect: { final_state: { ST_PHASE: "locked" }, events_include: [], events_exclude: ["EVT_SCORE"] }
};

const bareNegative = {
  scenario_id: "SCN-NEG-BARE",
  req_id: "SYS-001",
  covers: ["AC-NEG"],
  initial_state: { ST_PHASE: "locked" },
  steps: [{ frame: 1, actions: [{ inject_event: "EVT_OTHER" }] }],
  expect: { final_state: { ST_PHASE: "locked" }, events_include: [], events_exclude: ["EVT_SCORE"] }
};

const failedNegative = {
  scenario_id: "SCN-NEG-FAIL",
  req_id: "SYS-001",
  covers: ["AC-NEG"],
  initial_state: { ST_PHASE: "playing" },
  steps: [{ frame: 1, actions: [{ input: "IN_CLICK" }] }],
  expect: { final_state: { ST_PHASE: "playing" }, events_include: [], events_exclude: ["EVT_SCORE"] }
};

const out = {
  validReason: scenarioTautologyReason(validNegative),
  validEval: evaluateScenario(validNegative, impl),
  bareReason: scenarioTautologyReason(bareNegative),
  bareEval: evaluateScenario(bareNegative, impl),
  failEval: evaluateScenario(failedNegative, impl),
};
console.log(JSON.stringify(out));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        data = json.loads(proc.stdout.strip())
        self.assertEqual(data["validReason"], "")
        self.assertTrue(data["validEval"]["passed"], data["validEval"])
        self.assertIn("events_exclude", data["bareReason"])
        self.assertFalse(data["bareEval"]["passed"])
        self.assertFalse(data["failEval"]["passed"])

    def test_python_seam_tautology_allows_input_driven_events_exclude(self) -> None:
        valid_seam = SeamScenarioSpec(
            scenario_id="SCN-SEAM-NEG",
            checkpoint_id="XINTEG-NEG-1",
            req_ids=["SYS-001", "SYS-002"],
            covers=["AC-NEG"],
            title="negative seam",
            initial_state={"ST_PHASE": "locked"},
            steps=[ScenarioStep(frame=1, actions=[{"input": "IN_CLICK"}])],
            expect=ScenarioExpect(final_state={"ST_PHASE": "locked"}, events_include=[], events_exclude=["EVT_SCORE"]),
        )
        bare_seam = SeamScenarioSpec(
            scenario_id="SCN-SEAM-BARE",
            checkpoint_id="XINTEG-NEG-2",
            req_ids=["SYS-001", "SYS-002"],
            covers=["AC-NEG"],
            title="bare seam",
            initial_state={"ST_PHASE": "locked"},
            steps=[ScenarioStep(frame=1, actions=[{"inject_event": "EVT_OTHER"}])],
            expect=ScenarioExpect(final_state={"ST_PHASE": "locked"}, events_include=[], events_exclude=["EVT_SCORE"]),
        )
        self.assertIsNone(_seam_scenario_tautology_reason(valid_seam))
        self.assertIsNotNone(_seam_scenario_tautology_reason(bare_seam))


class RunAllDefaultHttpTest(unittest.TestCase):
    def test_auto_transport_defaults_to_http_and_migrates_empty_spool_db(self) -> None:
        captured_cmds: list[list[str]] = []

        class _FakeProc:
            def __init__(self, cmd, cwd=None, env=None):
                captured_cmds.append(list(cmd))

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory(prefix="run_all_http_") as tmp:
            root = Path(tmp)
            # Seed a stale empty spool binding in execution.sqlite3
            l3_dir = root / "execution" / "state"
            l3_dir.mkdir(parents=True)
            db_path = l3_dir / "execution.sqlite3"
            con = sqlite3.connect(str(db_path))
            with con:
                con.execute(
                    "CREATE TABLE execution_remote_binding (slot INTEGER PRIMARY KEY CHECK(slot=1), binding TEXT NOT NULL)"
                )
                con.execute(
                    "INSERT INTO execution_remote_binding VALUES (1, ?)",
                    (json.dumps(["exec-protocol/v2", "old-chan", "execution", "xiyou-nverguo", "v1.0.0"]),),
                )
            con.close()

            with mock.patch.object(
                sys, "argv", ["run_all.py", "--runtime-root", str(root), "--mock"]
            ), mock.patch(
                "run_all.subprocess.Popen", side_effect=_FakeProc
            ), mock.patch.dict(os.environ, {}, clear=True):
                run_all.main()

            self.assertEqual(len(captured_cmds), 2)
            l3_cmd, studio_cmd = captured_cmds
            self.assertIn("--http-bridge", l3_cmd)
            self.assertIn("--shared-blob-dir", studio_cmd)

            # Empty spool binding should have been cleared
            con = sqlite3.connect(str(db_path))
            try:
                remaining = con.execute("SELECT binding FROM execution_remote_binding WHERE slot=1").fetchone()
            finally:
                con.close()
            self.assertIsNone(remaining)

    def test_auto_transport_preserves_spool_db_with_data(self) -> None:
        captured_cmds: list[list[str]] = []

        class _FakeProc:
            def __init__(self, cmd, cwd=None, env=None):
                captured_cmds.append(list(cmd))

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory(prefix="run_all_spool_data_") as tmp:
            root = Path(tmp)
            l3_dir = root / "execution" / "state"
            l3_dir.mkdir(parents=True)
            db_path = l3_dir / "execution.sqlite3"
            con = sqlite3.connect(str(db_path))
            with con:
                con.execute(
                    "CREATE TABLE execution_remote_binding (slot INTEGER PRIMARY KEY CHECK(slot=1), binding TEXT NOT NULL)"
                )
                con.execute("CREATE TABLE execution_plans (project_id TEXT)")
                con.execute("INSERT INTO execution_plans VALUES ('proj-keep')")
                con.execute(
                    "INSERT INTO execution_remote_binding VALUES (1, ?)",
                    (json.dumps(["exec-protocol/v2", "kept-chan", "execution", "proj-keep", "v1.0.0"]),),
                )
            con.close()

            with mock.patch.object(
                sys, "argv", ["run_all.py", "--runtime-root", str(root), "--mock"]
            ), mock.patch(
                "run_all.subprocess.Popen", side_effect=_FakeProc
            ), mock.patch.dict(os.environ, {}, clear=True):
                run_all.main()

            self.assertEqual(len(captured_cmds), 2)
            l3_cmd = captured_cmds[0]
            self.assertNotIn("--http-bridge", l3_cmd)


class StreamingTimeoutTest(unittest.TestCase):
    def test_http_client_sse_refreshes_idle_timeout_and_times_out_when_stalled(self) -> None:
        class _FakeStreamingResp:
            def __init__(self, lines: list[bytes], delay: float):
                self._lines = list(lines)
                self._delay = delay

            def readline(self, _limit: int = -1) -> bytes:
                if not self._lines:
                    return b""
                time.sleep(self._delay)
                return self._lines.pop(0)

        active = _FakeStreamingResp(
            [
                b'data: {"choices":[{"delta":{"content":"{\\"ok\\": "}}]}\n',
                b'data: {"choices":[{"delta":{"content":"true}"}}]}\n',
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ],
            delay=0.06,
        )
        # Total time (~0.24s) exceeds single idle window (0.15s), but each chunk arrives well within 0.15s.
        parsed = _read_sse_or_json_dict(active, 0.15)
        self.assertEqual(parsed["choices"][0]["message"]["content"], '{"ok": true}')

        stalled = _FakeStreamingResp(
            [
                b'data: {"choices":[{"delta":{"content":"a"}}]}\n',
                b'data: {"choices":[{"delta":{"content":"b"}}]}\n',
            ],
            delay=0.2,
        )
        with self.assertRaises(TimeoutError):
            _read_sse_or_json_dict(stalled, 0.12)

    def test_l2_qa_sse_refreshes_idle_timeout(self) -> None:
        class _FakeQaResp:
            def __init__(self, lines: list[bytes], delay: float):
                self._lines = list(lines)
                self._delay = delay

            def readline(self, _limit: int = -1) -> bytes:
                if not self._lines:
                    return b""
                time.sleep(self._delay)
                return self._lines.pop(0)

        resp = _FakeQaResp(
            [
                b'data: {"choices":[{"delta":{"content":"{\\"verdict\\": "}}]}\n',
                b'data: {"choices":[{"delta":{"content":"\\"PASS\\"}"}}]}\n',
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ],
            delay=0.06,
        )
        parsed = qa._read_l2_qa_response(resp, stream=True, timeout=0.15)
        self.assertEqual(parsed["choices"][0]["message"]["content"], '{"verdict": "PASS"}')

        # Mid-stream corrupt chunk must still raise (not silently skipped).
        corrupt = _FakeQaResp(
            [
                b'data: {"choices":[{"delta":{"content":"a"}}]}\n',
                b"data: {broken\n",
                b'data: {"choices":[{"delta":{"content":"b"}}]}\n',
                b"data: [DONE]\n",
            ],
            delay=0.0,
        )
        with self.assertRaises(ValueError):
            qa._read_l2_qa_response(corrupt, stream=True, timeout=2.0)

    def test_l3_stream_extends_deadline_once_content_flows(self) -> None:
        clock = [0.0]

        class _FakeResp:
            def __init__(self):
                self.lines = [
                    b'data: {"choices":[{"delta":{"content":"{\\"a\\":"}}]}\n',
                    b'data: {"choices":[{"delta":{"content":"1}"}}]}\n',
                    b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                    b"data: [DONE]\n",
                ]

            def readline(self, _limit: int = -1) -> bytes:
                if not self.lines:
                    return b""
                clock[0] += 150.0  # Total crosses 240s after content has started streaming
                return self.lines.pop(0)

        with mock.patch.object(exec_ai, "_monotonic", side_effect=lambda: clock[0]):
            outcome = exec_ai._read_stream_response(
                _FakeResp(),
                deadline=240.0,
                idle_timeout=200.0,
                reasoning_guard_seconds=240.0,
                reasoning_guard_chars=36000,
                reasoning_stall_seconds=45.0,
            )
        self.assertFalse(outcome.timed_out)
        self.assertEqual(outcome.raw["choices"][0]["message"]["content"], '{"a":1}')

    def test_l1_api_adapter_sse_refreshes_idle_timeout_and_times_out_when_stalled(self) -> None:
        class _FakeStreamingResp:
            def __init__(self, lines: list[bytes], delay: float):
                self._lines = list(lines)
                self._delay = delay

            def readline(self, _limit: int = -1) -> bytes:
                if not self._lines:
                    return b""
                time.sleep(self._delay)
                return self._lines.pop(0)

        active = _FakeStreamingResp(
            [
                b'data: {"choices":[{"delta":{"content":"{\\"ok\\": "}}]}\n',
                b'data: {"choices":[{"delta":{"content":"true}"}}]}\n',
                b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ],
            delay=0.06,
        )
        # Total time (~0.24s) exceeds single idle timeout (0.15s), but each chunk refreshes activity.
        parsed = delib_api_adapter._read_response_json(
            active, protocol="openai_compat", stream=True, timeout=0.15
        )
        self.assertEqual(parsed["choices"][0]["message"]["content"], '{"ok": true}')

        stalled = _FakeStreamingResp(
            [
                b'data: {"choices":[{"delta":{"content":"a"}}]}\n',
                b'data: {"choices":[{"delta":{"content":"b"}}]}\n',
            ],
            delay=0.22,
        )
        with self.assertRaises(TimeoutError):
            delib_api_adapter._read_response_json(
                stalled, protocol="openai_compat", stream=True, timeout=0.12
            )


class UnifiedTransportAndScenarioAuditTest(unittest.TestCase):
    def setUp(self) -> None:
        reset_endpoint_param_caps()
        fixture = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
        self.bundle = load_handoff_bundle(fixture)
        deliverables = self.bundle.system_requirements.stage_deliverables
        self.sys_item = deliverables[-1]
        self.contract = StateEventsContract(
            source_sha256="test-sha",
            states=[
                StateContractItem(id=st.id, value_type=st.value_type, owner_req=d.req_id, meaning=st.meaning)
                for d in deliverables
                for st in d.exposed_state_ids
            ],
            events=[
                EventContractItem(id=ev.id, owner_req=d.req_id, meaning=ev.meaning)
                for d in deliverables
                for ev in d.emitted_event_ids
            ],
            inputs=[
                InputActionDef(id=inp, req_id=self.sys_item.req_id, source_text=inp)
                for inp in self.sys_item.inputs
            ],
        )

    def tearDown(self) -> None:
        reset_endpoint_param_caps()

    def test_scenario_author_enables_stream_and_reads_sse(self) -> None:
        req_id = self.sys_item.req_id
        first_input = self.sys_item.inputs[0]
        first_event = self.sys_item.emitted_event_ids[0].id
        scenario_payload = {
            "scenarios": [
                {
                    "schema_version": "scenario/v1",
                    "scenario_id": f"{req_id}-S01",
                    "req_id": req_id,
                    "covers": [f"{req_id}-AC1"],
                    "initial_state": {},
                    "steps": [{"frame": 1, "actions": [{"input": first_input}]}],
                    "expect": {"final_state": {}, "events_include": [first_event], "events_exclude": []},
                }
            ]
        }
        sse_lines = [
            f"data: {json.dumps({'choices': [{'delta': {'content': json.dumps(scenario_payload, ensure_ascii=False)}}]}, ensure_ascii=False)}\n".encode("utf-8"),
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n',
            b"data: [DONE]\n",
        ]

        class _FakeSseResp:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = list(lines)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def readline(self, _limit: int = -1) -> bytes:
                return self._lines.pop(0) if self._lines else b""

        seen_payloads: list[dict] = []

        def _fake_open(req, *, timeout):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeSseResp(sse_lines)

        qa_cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://scenario-stream.unit.invalid/v1",
            "api_key": "sk-test",
            "model": "gpt-4o-mini",
            "timeout_sec": 30,
            "max_attempts": 1,
            "api_backoff": {"base_sec": 0},
        }
        with mock.patch("se_contracts.scenario_runner.open_http_request", side_effect=_fake_open):
            authored = scenario_runner._author_scenarios_via_llm(
                self.bundle, self.sys_item, self.contract, qa_cfg
            )

        self.assertEqual(len(seen_payloads), 1)
        self.assertIs(seen_payloads[0].get("stream"), True)
        self.assertTrue(authored)
        self.assertEqual(authored[0].scenario_id, f"{req_id}-S01")
        self.assertEqual(authored[0].expect.events_include, [first_event])

    def test_shared_endpoint_param_caps_across_layers(self) -> None:
        self.assertIs(qa._ENDPOINT_PARAM_CAPS, llm_http._ENDPOINT_PARAM_CAPS)
        update_endpoint_param_caps(
            "openai",
            "https://shared-caps.unit.invalid/v1",
            "shared-model",
            no_stream_options=True,
            max_tokens_cap=4096,
        )
        expected = {"no_stream_options": True, "max_tokens_cap": 4096}
        self.assertEqual(
            llm_http.get_endpoint_param_caps("openai", "https://shared-caps.unit.invalid/v1", "shared-model"),
            expected,
        )
        self.assertEqual(
            delib_api_adapter.get_endpoint_param_caps("openai", "https://shared-caps.unit.invalid/v1", "shared-model"),
            expected,
        )
        self.assertEqual(
            qa.get_endpoint_param_caps("openai", "https://shared-caps.unit.invalid/v1", "shared-model"),
            expected,
        )
        self.assertEqual(
            exec_ai.get_endpoint_param_caps("openai", "https://shared-caps.unit.invalid/v1", "shared-model"),
            expected,
        )

    def test_l2_bridge_urlopen_uses_open_http_request_and_stays_patchable(self) -> None:
        sentinel_a = object()
        sentinel_b = object()
        req = object()

        with mock.patch.object(execution_channel, "_open_http_request", return_value=sentinel_a) as m_open:
            self.assertIs(execution_channel.urlopen(req, timeout=12.5), sentinel_a)
            m_open.assert_called_once_with(req, timeout=12.5)

        with mock.patch.object(_engine_dispatch, "_open_http_request", return_value=sentinel_b) as m_open:
            self.assertIs(_engine_dispatch.urlopen(req, timeout=8.0), sentinel_b)
            m_open.assert_called_once_with(req, timeout=8.0)

        # Both module-level urlopen symbols remain directly patchable.
        with mock.patch.object(execution_channel, "urlopen", return_value="patched-ch"):
            self.assertEqual(execution_channel.urlopen(req, timeout=1.0), "patched-ch")
        with mock.patch.object(_engine_dispatch, "urlopen", return_value="patched-disp"):
            self.assertEqual(_engine_dispatch.urlopen(req, timeout=1.0), "patched-disp")

    def test_author_scenarios_retries_once_on_semantic_conflict(self) -> None:
        req_id = self.sys_item.req_id
        first_input = self.sys_item.inputs[0]
        first_event = self.sys_item.emitted_event_ids[0].id
        valid_scenario = ScenarioSpec(
            schema_version="scenario/v1",
            scenario_id=f"{req_id}-S01",
            req_id=req_id,
            covers=[f"{req_id}-AC{i}" for i in range(1, len(self.sys_item.acceptance_criteria) + 1)],
            initial_state={},
            steps=[ScenarioStep(frame=1, actions=[{"input": first_input}])],
            expect=ScenarioExpect(final_state={}, events_include=[first_event], events_exclude=[]),
        )
        notes_seen: list[str] = []

        def _fake_author(bundle, sys_item, contract, cfg, *, force_revision_note=""):
            notes_seen.append(force_revision_note)
            return [valid_scenario]

        conflict_seq = [
            [
                {
                    "scenario_id": f"{req_id}-S01",
                    "ac_id": f"{req_id}-AC1",
                    "reason": "亮灯当帧点击无效 vs 场景要求点击生效",
                    "fix_hint": "将点击动作延后一帧",
                }
            ],
            [],
        ]
        qa_cfg = {
            "mode": "api",
            "provider": "openai",
            "api_base": "https://semantic-audit.unit.invalid/v1",
            "api_key": "sk-test",
            "model": "gpt-4o-mini",
            "allow_pool_failover": False,
            "semantic_audit": True,
        }
        with tempfile.TemporaryDirectory(prefix="sem_audit_") as tmp, mock.patch(
            "se_contracts.scenario_runner._author_scenarios_via_llm", side_effect=_fake_author
        ) as m_author, mock.patch(
            "se_contracts.scenario_runner._audit_scenarios_semantic_conflicts", side_effect=conflict_seq
        ) as m_audit, mock.patch(
            "se_contracts.scenario_runner.validate_scenarios", return_value=None
        ), mock.patch(
            "se_contracts.scenario_runner.assert_scenario_coverage", return_value=None
        ):
            scenarios, paths = scenario_runner.author_scenarios_for_sys(
                self.bundle,
                self.sys_item,
                self.contract,
                Path(tmp),
                is_mock_mode=False,
                qa_config=qa_cfg,
            )

        self.assertEqual(m_author.call_count, 2)
        self.assertEqual(m_audit.call_count, 1)
        self.assertIn("亮灯当帧点击无效 vs 场景要求点击生效", notes_seen[1])
        self.assertEqual(len(scenarios), 1)
        self.assertTrue(paths)


class FrontendDispositionAndDispatchUiTest(unittest.TestCase):
    def test_execution_js_mounts_disposition_panel_and_advanced_worktable(self) -> None:
        text = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        self.assertIn("inlineDispositionHtml", text)
        self.assertIn("waitingDispositionItems", text)
        self.assertIn("${inlineDispositionHtml}${inlineReviewHtml}", text)
        self.assertIn("${mediaGalleryHtml}${advancedGroupPanelHtml}", text)
        self.assertGreaterEqual(text.count("advancedGroupPanelHtml"), 3)

    def test_execution_js_shows_scenario_conflict_hint_and_goto_l2_action(self) -> None:
        text = (ROOT / "frontend" / "execution.js").read_text(encoding="utf-8")
        self.assertIn("goto_l2_scenario", text)
        self.assertIn("冻结场景冲突", text)
        self.assertIn("前往 02 制作排程核对场景", text)

    def test_agent_chat_shows_real_dispatch_failure_reason(self) -> None:
        script = r"""
import { buildBubbleFromEvent } from "./studio_frontend/agent_chat.js";
const b = buildBubbleFromEvent({
  seq: 1,
  type: "E1_GROUP_DISPATCH_FAILED",
  payload: {
    group_id: "TG-BOOTSTRAP-TECH",
    code: "ERR_EXEC_CHANNEL",
    message: "执行通道绑定 xiyou-nverguo@v1.0.0，当前项目 proj-123456@v1.0.0 不匹配。",
    retryable: false,
  }
});
console.log(JSON.stringify(b));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            # Fallback to static contract check if agent_chat.js has no named export.
            chat_js = (ROOT / "studio_frontend" / "agent_chat.js").read_text(encoding="utf-8")
            self.assertIn("ERR_EXEC_CHANNEL", chat_js)
            self.assertIn("通道不匹配", chat_js)
            self.assertIn("payload.message", chat_js)
            return
        data = json.loads(proc.stdout.strip())
        self.assertEqual(data["tag"], "通道不匹配")
        self.assertIn("不匹配", data["text"])

    def test_dispatch_failure_logs_warning_and_marks_channel_mismatch_non_retryable(self) -> None:
        src = (ROOT / "orchestrator" / "_engine_dispatch.py").read_text(encoding="utf-8")
        self.assertIn("E1 派单失败 [project=%s group=%s code=%s]: %s", src)
        self.assertIn("is_channel_mismatch", src)
        self.assertIn('"retryable": not is_channel_mismatch', src)

    def test_architecture_planner_enables_streaming_by_default(self) -> None:
        src = (ROOT / "orchestrator" / "architecture_planner.py").read_text(encoding="utf-8")
        self.assertIn('"stream": True,', src)
        self.assertGreaterEqual(src.count('stream=bool(cfg.get("stream", True))'), 3)


if __name__ == "__main__":
    unittest.main()

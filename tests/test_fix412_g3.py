"""第 8 项：编排层派发先落盘待发事件，丢回包后重启重送复用事件/授权 ID。

模拟：执行层已接单（spool 消息已被 L3 sync 消费建单）但编排层收到
异常（回包丢失）。重启编排引擎后再次 dispatch，必须复用同一
event_id / authorization_id 恢复为 DISPATCHED，且执行层不重复建单、
预算预留不重复累计。
"""

import gc
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from orchestrator.engine import OrchestratorEngine, build_e1_plan
from execution_plane.service import ExecutionService
from se_contracts.schemas import OrchestratorError
from run_all import _load_base_yaml, configure_execution_integration
try:
    from tests.test_total_merger import BOOT, FIXTURE, PROJECT, ROOT, SPEC, ServiceChainFixture
except ModuleNotFoundError:
    from test_total_merger import BOOT, FIXTURE, PROJECT, ROOT, SPEC, ServiceChainFixture


class TestDispatchPendingResend(ServiceChainFixture):
    def _new_runtime(self, extra_config=None):
        self.addCleanup(gc.collect)
        l2 = _load_base_yaml(ROOT / "orchestrator_runtime.yaml")
        l2.update(
            state_root=str(self.root / "l2"),
            workspace_root=str(self.root / "workspace"),
            dag_architect={"mode": "deterministic"},
            test_mode={"all_workers_mock": True, "allow_mock_verification_for_tests": True},
        )
        l3 = {"state_root": str(self.state_root)}
        configure_execution_integration(l2, l3, ROOT)
        common = {
            "project_id": PROJECT, "spec_version": SPEC, "channel_id": uuid4().hex,
            "directory": str(self.root / "spool"), "protocol": "exec-protocol/v2",
        }
        env = patch.dict(os.environ, SE_TEST_L2_KEY="a" * 64, SE_TEST_L3_KEY="b" * 64)
        env.start()
        self.addCleanup(env.stop)
        l2["execution_remote"] = dict(common, role="orchestrator",
                                      send_key_env="SE_TEST_L2_KEY", receive_key_env="SE_TEST_L3_KEY")
        l3["execution_remote"] = dict(common, role="execution",
                                      send_key_env="SE_TEST_L3_KEY", receive_key_env="SE_TEST_L2_KEY")
        self._l2_config = l2
        self.eng = OrchestratorEngine(l2, base_dir=ROOT, force_mock=True)
        # ServiceChainFixture 固定加载 web-canvas-ts；L2 也必须显式同引擎，
        # 不读取本机 .studio_engine_plugins.json 的默认选型（否则本机切到
        # Godot 后，同一夹具会出现 L2/L3 验收依据 engine 不一致的假失败）。
        self.eng.load_project(FIXTURE, engine_plugin_id="web-canvas-ts")
        self.eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        return super()._new_runtime({**l3, "execution_templates": []})

    def _e1_e8_state_on_disk(self) -> dict:
        path = Path(self._l2_config["state_root"]) / PROJECT / "e1_e8_state.json"
        if not path.is_file():
            # state_root 布局若多一层 projects/，按文件名兜底查找
            hits = list(Path(self._l2_config["state_root"]).rglob("e1_e8_state.json"))
            self.assertEqual(len(hits), 1, hits)
            path = hits[0]
        return json.loads(path.read_text(encoding="utf-8"))

    def test_checkpoint_stays_local_and_does_not_break_dispatch(self):
        checkpoint = "XINTEG-M01-M02"

        def with_checkpoint(*args, **kwargs):
            plan = build_e1_plan(*args, **kwargs)
            plan["task_edges"][checkpoint] = ["SYS-001"]
            plan["task_edges"]["QA-FINAL"].append(checkpoint)
            return plan

        self.eng.integration_owner = "execution"
        with patch("orchestrator.engine.build_e1_plan", side_effect=with_checkpoint):
            self.assertEqual(self.eng.dispatch_ready_groups(PROJECT)["dispatched_groups"], [BOOT])
        plan = self._e1_e8_state_on_disk()["plan"]
        self.assertIn(checkpoint, plan["task_edges"])
        self.assertNotIn(checkpoint, json.dumps(plan["published_plan"]))

        # A recovered session may still have a checkpoint absent from the dispatch graph.
        dispatch = ExecutionService._dispatch

        def with_legacy_task(session, bundle, draft, entry, active):
            session.tasks[checkpoint] = session.tasks["TECH-001"].model_copy(
                update={"task_id": checkpoint})
            return dispatch(session, bundle, draft, entry, active)

        with patch.object(ExecutionService, "_dispatch", staticmethod(with_legacy_task)):
            self.assertEqual(self.cmd("sync")["errors"], [])
        self.assertNotIn(checkpoint, json.dumps(self.group(BOOT)["manifest"]))

    def test_one_pending_failure_does_not_block_next_group(self):
        state = self.eng._load_e1_e8_state(self.eng._load_session(PROJECT))
        for gid in list(state["plan"]["groups"])[:2]:
            state["dispatched"][gid] = {
                "group_id": gid, "authorization_id": str(uuid4()), "status": "DISPATCH_PENDING",
                "pending_event": {"event_id": str(uuid4()), "payload": {"group_id": gid}},
            }
        self.eng._save_e1_e8_state(PROJECT, state)
        failure = OrchestratorError("ERR_EXEC_CONFLICT", "'XINTEG-M01-M02'", {"http_status": 500})
        with patch.object(self.eng.channel, "send_event", side_effect=[failure, {}]) as send:
            result = self.eng.dispatch_ready_groups(PROJECT)
        first, second = [call.args[3]["group_id"] for call in send.call_args_list]
        self.assertEqual(result["dispatched_groups"], [second])
        error, = result["dispatch_errors"]
        self.assertEqual((error["group_id"], error["http_status"]), (first, 500))
        self.assertEqual(error["code"], "ERR_EXEC_CONFLICT")

    def test_lost_response_restart_resend_reuses_ids_without_duplicate_order(self):
        captured = {}
        real_send = self.eng.channel.send_event

        def send_then_lose_response(project_id, spec_version, event_type, payload,
                                    attachment=None, actor="orchestrator", **kwargs):
            # 发送前，待发事件必须已经落盘（先持久化、后发送）。
            disk = self._e1_e8_state_on_disk()
            rec = (disk.get("dispatched") or {}).get(BOOT) or {}
            captured["disk_status_before_send"] = rec.get("status")
            captured["disk_auth_before_send"] = rec.get("authorization_id")
            captured["disk_event_before_send"] = rec.get("event_id")
            captured["payload"] = payload
            captured["attachment"] = attachment
            result = real_send(project_id, spec_version, event_type, payload,
                               attachment=attachment, actor=actor, **kwargs)
            captured["sent_event_id"] = result["event"]["event_id"]
            # 执行层接单建单，然后回包丢失：编排层只看到异常。
            sync = self.cmd("sync")
            assert sync["errors"] == [], sync
            raise RuntimeError("simulated lost dispatch response")

        with patch.object(self.eng.channel, "send_event", side_effect=send_then_lose_response):
            result = self.eng.dispatch_ready_groups(PROJECT)
            self.assertEqual(result["dispatched_groups"], [])
            error, = result["dispatch_errors"]
            self.assertEqual(error["group_id"], BOOT)
            self.assertIn("lost dispatch response", error["message"])
            self.assertEqual(self._e1_e8_state_on_disk()["dispatched"][BOOT]["last_dispatch_error"], error)
            retry = self.eng.dispatch_ready_groups(PROJECT)
            self.assertEqual(retry["dispatch_errors"][0]["event_id"], error["event_id"])

        auth_id = captured["payload"]["authorization_id"]
        self.assertEqual(captured["disk_status_before_send"], "DISPATCH_PENDING")
        self.assertEqual(captured["disk_auth_before_send"], auth_id)
        self.assertEqual(captured["disk_event_before_send"], captured["sent_event_id"])

        # 执行层已建单；编排层磁盘上保留待发记录（未被异常抹掉）。
        group_before = self.group(BOOT)
        self.assertIsNotNone(group_before)
        self.assertEqual(group_before["manifest"]["authorization_id"], auth_id)
        disk = self._e1_e8_state_on_disk()
        self.assertEqual(disk["dispatched"][BOOT]["status"], "DISPATCH_PENDING")
        self.assertEqual(disk["dispatched"][BOOT]["authorization_id"], auth_id)
        reserved_before = self.eng._load_session(PROJECT).budget.calls_reserved
        self.assertGreater(reserved_before, 0)

        # 重启编排引擎（新进程等价：新引擎 + 新通道对象，只读磁盘状态）。
        eng2 = OrchestratorEngine(self._l2_config, base_dir=ROOT, force_mock=True)
        result = eng2.dispatch_ready_groups(PROJECT)
        self.assertEqual(result["dispatched_groups"], [BOOT])

        disk = self._e1_e8_state_on_disk()
        rec = disk["dispatched"][BOOT]
        self.assertEqual(rec["status"], "DISPATCHED")
        self.assertEqual(rec["authorization_id"], auth_id)
        self.assertEqual(rec["event_id"], captured["sent_event_id"])
        self.assertNotIn("pending_event", rec)
        # 重送不重复预留预算。
        self.assertEqual(eng2._load_session(PROJECT).budget.calls_reserved, reserved_before)

        # 执行层再 sync：不报错、不重复建单，组状态修订不变。
        sync = self.cmd("sync")
        self.assertEqual(sync["errors"], [], sync)
        group_after = self.group(BOOT)
        self.assertEqual(group_after["manifest"]["authorization_id"], auth_id)
        self.assertEqual(group_after["state_revision"], group_before["state_revision"])
        self.assertEqual(
            [g for g in self.snapshot()["groups"] if g == BOOT], [BOOT]
        )

    def test_execution_same_authorization_new_event_is_duplicate_not_rejected(self):
        captured = {}
        real_send = self.eng.channel.send_event

        def capture(project_id, spec_version, event_type, payload,
                    attachment=None, actor="orchestrator", **kwargs):
            captured["payload"] = payload
            captured["attachment"] = attachment
            return real_send(project_id, spec_version, event_type, payload,
                             attachment=attachment, actor=actor, **kwargs)

        with patch.object(self.eng.channel, "send_event", side_effect=capture):
            dispatched = self.eng.dispatch_ready_groups(PROJECT)
        self.assertEqual(dispatched["dispatched_groups"], [BOOT])
        first_sync = self.cmd("sync")
        self.assertEqual(first_sync["errors"], [])
        group_before = self.group(BOOT)
        self.assertIsNotNone(group_before)

        # 同一授权、换新事件 ID 重送：执行层应判重而非拒绝/重复建单。
        self.eng.channel.send_event(
            PROJECT, SPEC, "group_dispatched", captured["payload"],
            attachment=captured["attachment"], event_id=str(uuid4()),
        )
        sync = self.cmd("sync")
        self.assertEqual(sync["errors"], [], sync)
        # spool sync 会重扫原文件；重送件应新增一次判重且不报错。
        self.assertEqual(sync["duplicates"], first_sync["duplicates"] + 2, sync)
        self.assertEqual(sync["received"], 0, sync)
        group_after = self.group(BOOT)
        self.assertEqual(
            group_after["manifest"]["authorization_id"],
            group_before["manifest"]["authorization_id"],
        )
        self.assertEqual(group_after["state_revision"], group_before["state_revision"])




class TestDispatchHttpError(unittest.TestCase):
    def test_http_500_preserves_status_and_checkpoint(self):
        from io import BytesIO
        from urllib.error import HTTPError
        from orchestrator.execution_channel import HttpExecutionChannel

        channel = HttpExecutionChannel("http://localhost", request_attempts=1)
        body = BytesIO(b'{"message":"XINTEG-M01-M02"}')
        failure = HTTPError(channel.base_url, 500, "error", {}, body)
        with patch("orchestrator.execution_channel.urlopen", side_effect=failure):
            with self.assertRaises(OrchestratorError) as caught:
                channel.send_event(PROJECT, SPEC, "group_dispatched", {})
        self.assertEqual(caught.exception.code, "ERR_EXEC_CONFLICT")
        self.assertEqual(caught.exception.details["http_status"], 500)
        self.assertIn("XINTEG-M01-M02", str(caught.exception))


if __name__ == "__main__":
    unittest.main()

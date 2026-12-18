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

from orchestrator.engine import OrchestratorEngine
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
        self.eng.load_project(FIXTURE)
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
            with self.assertRaises(RuntimeError):
                self.eng.dispatch_ready_groups(PROJECT)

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


if __name__ == "__main__":
    unittest.main()

"""清单第 11、12 项修复测试（new-SE b53b9dd 快照复核后）。

第 11 项：失败处理先验证授权与世代再记录错误；迟到的旧授权/旧世代
错误不修改当前状态、feedback、last_ai_error 或重试计数；不可重试
错误不消耗 autorun 重试次数。
第 12 项：autorun 默认不自动通过待批件、不重开阻塞；自动审批须显式
授权（approve_pending=True 或配置 execution_autorun.auto_approve_pending
等），审计区分 human_director 与 auto_approver 及其授权来源。

mock 只作单测替身，不调真实 API。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
V2_TPL = ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
G4 = "TG-G4"


def _no_auto_approve_env():
    env = patch.dict(os.environ)
    env.start()
    os.environ.pop("SE_EXEC_AUTORUN_AUTO_APPROVE_PENDING", None)
    return env


class _Fixture(unittest.TestCase):
    def setUp(self):
        self._env = _no_auto_approve_env()
        self.addCleanup(self._env.stop)
        temp = tempfile.TemporaryDirectory(prefix="se-fix412-g4-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self._counter = 0

    def _runtime(self, template: Path, config=None):
        from execution_plane.server import StandaloneExecutionRuntime

        self._counter += 1
        rt = StandaloneExecutionRuntime(
            {"state_root": str(self.root / f"state{self._counter}"),
             "execution_templates": [str(template)],
             "integration_owner": "execution",
             **(config or {})},
            base_dir=ROOT, force_mock=True,
        )
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        return rt

    def _g4_runtime(self, config=None):
        """单组模板：SYS-001 AUTO + NAR-001 RIGID（待批件）。"""
        from se_contracts.schemas import TaskStatus

        tpl = self.root / "g4_template.yaml"
        if not tpl.exists():
            tpl.write_text("\n".join([
                "schema_version: execution-template/v1",
                f"project_id: {PROJECT}",
                f"spec_versions: [{SPEC}]",
                "groups:",
                f"  - group_id: {G4}",
                f"    checkpoint: {G4}-M1",
                "    items:",
                "      - {task_id: SYS-001, rigidity: AUTO}",
                "      - {task_id: NAR-001, rigidity: RIGID, landing: required}",
                "",
            ]), encoding="utf-8")
        rt = self._runtime(tpl, config=config)
        session = rt._sessions[PROJECT]
        session.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        session.tasks["TECH-001"].last_commit = "a" * 40
        rt.service.command(
            session, rt._bundles[PROJECT], "dispatch",
            {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": G4},
            prepare_ai=False,
        )
        return rt

    @staticmethod
    def group(rt, gid):
        return rt.get_snapshot(PROJECT)["groups"][gid]

    def cmd(self, rt, action, gid, **values):
        grp = self.group(rt, gid)
        body = {"command_id": str(uuid4()), "spec_version": SPEC,
                "group_id": gid,
                "authorization_id": grp["manifest"]["authorization_id"],
                "expected_revision": grp["state_revision"]}
        body.update(values)
        return rt.apply_command(PROJECT, action, body)

    def record_failure(self, rt, gid, tid, claim, auth, code, message, details=None):
        from se_contracts.schemas import OrchestratorError

        body = {"group_id": gid, "task_id": tid, "authorization_id": auth,
                "generation": claim["generation"], "claim_token": claim["token"]}
        rt.service._record_ai_failure(
            rt._sessions[PROJECT], rt._bundles[PROJECT], "submit", body,
            SimpleNamespace(last_error=None, count=1, cost=0.0),
            OrchestratorError(code, message, details or {}),
        )


class TestStaleFailureDoesNotPollute(_Fixture):
    """第 11 项：迟到的旧世代错误不修改当前状态或重试计数。"""

    def _boot_claimed(self):
        rt = self._runtime(V2_TPL)
        # BOOT 尚未派发时 group 不存在，dispatch 走 apply_command 直发。
        rt.apply_command(PROJECT, "dispatch",
                         {"command_id": str(uuid4()), "spec_version": SPEC,
                          "group_id": BOOT})
        return rt

    def _claim(self, rt, tid="TECH-001", **kw):
        item = self.group(rt, BOOT)["items"][tid]
        self.cmd(rt, "claim", BOOT, task_id=tid,
                 expected_revision=item["state_revision"], **kw)
        return self.group(rt, BOOT)["items"][tid]

    def test_late_old_generation_and_old_authorization_errors_are_dropped(self):
        rt = self._boot_claimed()
        auth = self.group(rt, BOOT)["manifest"]["authorization_id"]
        item = self._claim(rt)
        gen1 = dict(item["claim"])
        # 第一代正常失败：记录错误、回 QUEUED。
        self.record_failure(rt, BOOT, "TECH-001", gen1, auth,
                            "ERR_EXEC_AI_PROVIDER", "gen1 timeout")
        item = self.group(rt, BOOT)["items"]["TECH-001"]
        self.assertEqual(item["state"], "QUEUED")
        self.assertEqual(item["last_ai_error"]["message"], "gen1 timeout")
        # 第二代以 autorun 重试领取；机器失败不计重试计数（NO_VERDICT）。
        item = self._claim(rt, autorun_retry=True)
        gen2 = dict(item["claim"])
        self.assertEqual(gen2["generation"], gen1["generation"] + 1)
        self.assertEqual(item["autorun_retry_count"], 0)
        self.assertEqual(item["machine_failure_streak"], 1)

        before_item = self.group(rt, BOOT)["items"]["TECH-001"]
        before_revision = self.group(rt, BOOT)["state_revision"]
        before_events = len([e for e in rt.list_events(PROJECT)
                             if e["event_type"] == "ai_call_failed"])

        # 迟到错误一：旧授权 + 旧世代（旧实现回落 group_id 查找污染）。
        self.record_failure(rt, BOOT, "TECH-001", gen1, "old-auth-id",
                            "ERR_EXEC_AI_PROVIDER", "LATE old-auth failure")
        # 迟到错误二：当前授权 + 旧世代/旧 token。
        self.record_failure(rt, BOOT, "TECH-001", gen1, auth,
                            "ERR_EXEC_AI_PROVIDER", "LATE old-gen failure")

        after = self.group(rt, BOOT)["items"]["TECH-001"]
        self.assertEqual(after["state"], "EXECUTING")
        self.assertEqual(after["claim"]["generation"], gen2["generation"])
        self.assertEqual(after["claim"]["token"], gen2["token"])
        self.assertEqual(after["autorun_retry_count"], 0)
        self.assertEqual(after["machine_failure_streak"], 1)
        self.assertEqual(after["last_ai_error"], before_item["last_ai_error"])
        self.assertEqual(after.get("feedback"), before_item.get("feedback"))
        self.assertEqual(self.group(rt, BOOT)["state_revision"], before_revision)
        after_events = len([e for e in rt.list_events(PROJECT)
                            if e["event_type"] == "ai_call_failed"])
        self.assertEqual(after_events, before_events)

        # 当前世代失败仍正常记录（防过度拦截）。
        self.record_failure(rt, BOOT, "TECH-001", gen2, auth,
                            "ERR_EXEC_AI_PROVIDER", "gen2 timeout")
        item = self.group(rt, BOOT)["items"]["TECH-001"]
        self.assertEqual(item["state"], "QUEUED")
        self.assertIsNone(item["claim"])
        self.assertEqual(item["last_ai_error"]["message"], "gen2 timeout")
        self.assertTrue(item["last_ai_error"]["retryable"])

    def test_non_retryable_error_does_not_consume_retry_count(self):
        rt = self._boot_claimed()
        auth = self.group(rt, BOOT)["manifest"]["authorization_id"]
        item = self._claim(rt)
        # 不可重试错误（非 provider/response/internal 且未标 retryable）。
        self.record_failure(rt, BOOT, "TECH-001", dict(item["claim"]), auth,
                            "ERR_EXEC_CONFIG", "配置错误，不可重试")
        item = self.group(rt, BOOT)["items"]["TECH-001"]
        self.assertEqual(item["state"], "QUEUED")
        self.assertFalse(item["last_ai_error"]["retryable"])
        # 即使调用方误标 autorun_retry，也不消耗重试次数。
        item = self._claim(rt, autorun_retry=True)
        self.assertEqual(item["autorun_retry_count"], 0)
        # 机器失败（provider 超时）走 NO_VERDICT：不消耗返工/重试计数，
        # 只记 machine_failure_streak（2026-12-21 三态语义）。
        self.record_failure(rt, BOOT, "TECH-001", dict(item["claim"]), auth,
                            "ERR_EXEC_AI_PROVIDER", "provider timeout")
        item = self._claim(rt, autorun_retry=True)
        self.assertEqual(item["autorun_retry_count"], 0)
        self.assertEqual(item["machine_failure_streak"], 1)
        self.assertEqual(item["last_ai_error"]["verdict"], "NO_VERDICT")

    def test_autorun_retries_only_retryable_failures(self):
        rt = self._boot_claimed()
        rt.config["autorun_max_item_retries"] = 0
        auth = self.group(rt, BOOT)["manifest"]["authorization_id"]
        item = self._claim(rt)
        self.record_failure(rt, BOOT, "TECH-001", dict(item["claim"]), auth,
                            "ERR_EXEC_CONFIG", "配置错误，不可重试")
        # 重试上限为 0：若不可重试错误被误判为可重试，autorun 会停在
        # 上限不再 claim；正确行为是按普通 claim 继续推进。
        out = rt.autorun_group(PROJECT, group_id=BOOT, max_workers=1)
        self.assertNotIn("连续失败已达自动重试上限", out["stopped_reason"] or "")
        self.assertTrue(any(s["action"] == "claim" for s in out["steps"]), out)
        item = self.group(rt, BOOT)["items"]["TECH-001"]
        self.assertNotEqual(item["state"], "QUEUED")


class TestAutoApproveRequiresExplicitAuthorization(_Fixture):
    """第 12 项：默认待审；显式授权才自动审批，审计来源可辨认。"""

    def _approved_events(self, rt, tid):
        return [e for e in rt.list_events(PROJECT)
                if e["event_type"] == "artifact_state_changed"
                and e["payload"].get("task_id") == tid
                and e["payload"].get("to_state") == "APPROVED"]

    def test_default_keeps_pending_and_manual_approve_is_human(self):
        rt = self._g4_runtime()
        out = rt.autorun_group(PROJECT, group_id=G4, max_workers=1)
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "PENDING_GOD")
        self.assertFalse(out["delivered"])
        self.assertFalse([s for s in out["steps"] if s["action"] == "approve"])
        self.assertIn("待人工审批", out["stopped_reason"] or "")

        # 人工批准：审计为 human / human_director。
        art = item["artifact"]
        self.cmd(rt, "approve", G4, task_id="NAR-001",
                 expected_revision=item["state_revision"],
                 artifact_version=art["version"], sha256=art["sha256"],
                 reason="人工检验通过")
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "APPROVED")
        self.assertEqual(item["last_approval"]["approval_mode"], "human")
        self.assertEqual(item["last_approval"]["actor"], "human_director")
        events = self._approved_events(rt, "NAR-001")
        self.assertEqual(events[-1]["emitted_by"], "human_director")
        self.assertEqual(events[-1]["payload"]["approval_mode"], "human")
        self.assertEqual(events[-1]["payload"]["approval_source"], "manual")

    def test_explicit_request_auto_approve_audited_as_auto(self):
        rt = self._g4_runtime()
        out = rt.autorun_group(PROJECT, group_id=G4, max_workers=1,
                               approve_pending=True)
        self.assertTrue(out["delivered"], out)
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "APPROVED")
        self.assertEqual(item["last_approval"]["approval_mode"], "auto")
        self.assertEqual(item["last_approval"]["actor"], "auto_approver")
        self.assertEqual(item["last_approval"]["approval_source"],
                         "explicit_request:approve_pending")
        events = self._approved_events(rt, "NAR-001")
        self.assertEqual(events[-1]["emitted_by"], "auto_approver")
        self.assertEqual(events[-1]["payload"]["approval_mode"], "auto")
        self.assertEqual(events[-1]["payload"]["approval_source"],
                         "explicit_request:approve_pending")
        approve_steps = [s for s in out["steps"] if s["action"] == "approve"]
        self.assertEqual(approve_steps[0]["approval_source"],
                         "explicit_request:approve_pending")

    def test_config_auto_approve_audited_with_config_source(self):
        rt = self._g4_runtime(
            config={"execution_autorun": {"auto_approve_pending": True}})
        out = rt.autorun_group(PROJECT, group_id=G4, max_workers=1)
        self.assertTrue(out["delivered"], out)
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["last_approval"]["approval_mode"], "auto")
        self.assertEqual(item["last_approval"]["approval_source"],
                         "config:execution_autorun.auto_approve_pending")
        events = self._approved_events(rt, "NAR-001")
        self.assertEqual(events[-1]["emitted_by"], "auto_approver")

    def test_explicit_false_overrides_config(self):
        rt = self._g4_runtime(
            config={"execution_autorun": {"auto_approve_pending": True}})
        out = rt.autorun_group(PROJECT, group_id=G4, max_workers=1,
                               approve_pending=False)
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "PENDING_GOD")
        self.assertFalse(out["delivered"])

    def test_auto_approve_without_source_is_rejected(self):
        rt = self._g4_runtime()
        rt.autorun_group(PROJECT, group_id=G4, max_workers=1)
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "PENDING_GOD")
        art = item["artifact"]
        with self.assertRaises(Exception):
            self.cmd(rt, "approve", G4, task_id="NAR-001",
                     expected_revision=item["state_revision"],
                     artifact_version=art["version"], sha256=art["sha256"],
                     approval_mode="auto")
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "PENDING_GOD")

    def test_blocking_reopen_requires_explicit_authorization(self):
        rt = self._g4_runtime()
        # 七次人工打回 -> 三级警告阻塞 WAITING_DISPOSITION
        # （WARNING_LEVELS={3:1, 5:2, 7:3}）。
        for _ in range(7):
            rt.autorun_group(PROJECT, group_id=G4, max_workers=1)
            item = self.group(rt, G4)["items"]["NAR-001"]
            self.assertEqual(item["state"], "PENDING_GOD", item["state"])
            art = item["artifact"]
            self.cmd(rt, "reject", G4, task_id="NAR-001",
                     expected_revision=item["state_revision"],
                     artifact_version=art["version"], sha256=art["sha256"],
                     reason="人工打回")
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "WAITING_DISPOSITION")
        self.assertTrue(item.get("blocking"))
        self.assertEqual(item["blocking"]["kind"], "total_rework_exhausted")

        # 默认 autorun 不重开阻塞。
        out = rt.autorun_group(PROJECT, group_id=G4, max_workers=1)
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "WAITING_DISPOSITION")
        self.assertFalse([s for s in out["steps"]
                          if s["action"] == "retryround"])

        # 硬停车 kind=total_rework_exhausted 的 level3 挂起必须人工裁决：
        # 显式 approve_pending 的 auto retryround 也不得自动重开。
        out_auto = rt.autorun_group(PROJECT, group_id=G4, max_workers=1,
                                    approve_pending=True)
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "WAITING_DISPOSITION")
        self.assertFalse(out_auto["delivered"])
        self.assertFalse([s for s in out_auto["steps"]
                          if s["action"] == "retryround"])
        # Step 1.1 后 server._HARD_PARKED_KINDS 引用 rework.HARD_PARKED_KINDS
        # （含 total_rework_exhausted），自动审批直接预跳过硬挂起并写入
        # stopped_reason「自动审批不得重开」；若服务端层拒绝也会记录
        # action=retryround 的错误。两种拒绝路径都必须阻断自动重开。
        self.assertTrue(
            any(e.get("action") == "retryround"
                for e in out_auto.get("errors") or [])
            or "自动审批不得重开" in str(out_auto.get("stopped_reason") or ""),
            out_auto,
        )

        # 人工显式 retryround 解挂后，autorun 可继续完成。
        grp = self.group(rt, G4)
        block = item["blocking"]
        self.cmd(rt, "retryround", G4, task_id="NAR-001",
                 expected_revision=grp["state_revision"],
                 block_id=block["block_id"],
                 reason="人工确认开启新一轮重做")
        item = self.group(rt, G4)["items"]["NAR-001"]
        self.assertEqual(item["state"], "REJECTED_BY_GOD")
        out = rt.autorun_group(PROJECT, group_id=G4, max_workers=1,
                               approve_pending=True)
        self.assertTrue(out["delivered"], out)
        # list_events 只回最近 100 条中的前段，七轮打回后改看组 timeline。
        dispositions = [e for e in self.group(rt, G4).get("timeline", [])
                        if e["event_type"] == "god_disposition"]
        self.assertTrue(any(e["payload"].get("approval_mode") == "human"
                            for e in dispositions))


if __name__ == "__main__":
    unittest.main()

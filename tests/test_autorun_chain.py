"""R-01 regression tests: 跨组链式自动推进（mock only，不触真实 API）。

覆盖：
- 依赖两组夹具连续推进：第一组到达 MILESTONE_ACTIVE 解锁下游，第二组被自动推进；
- 原有 ``autorun_group`` 单组默认行为不变（不会顺带推进下游）；
- 第二组遇人工审批门（PENDING_GOD）/ L2 激活门（TECH_ACCEPTED）停住，不越权派发、不自动过门；
- 第一组总合流退回 TECH_REJECTED 立即熔断，不派发下游；重跑仍停，不自动返工；
- PAUSE / REVOKE_SPEC 在组间生效，链式停住且不派发下一组；
- max_groups / 时间预算 / 累计错误（max_errors）熔断；
- command_id 重送/换 id 重试幂等：不重复授权、不重复派发、不重复交付；
- integration_owner 策略：orchestrator 在 L2 激活门停住（不伪造跨组闭环）；未允许的 owner 被拒绝；
- terminal_statuses 等策略显式配置，人工门状态不可被配置为“终态”。
"""

from __future__ import annotations

import copy
import json
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

from execution_plane import StandaloneExecutionRuntime
from execution_plane.server import ExecutionHTTPServer
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

UP = "TG-R01-UP"
DOWN = "TG-R01-DOWN"

# 两组依赖夹具：UP 组全 AUTO，达到 MILESTONE_ACTIVE 后解锁 DOWN。
TWO_GROUPS = """schema_version: execution-template/v1
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-R01-UP
    checkpoint: TG-R01-UP-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-R01-DOWN
    checkpoint: TG-R01-DOWN-M1
    depends_on: [TG-R01-UP]
    items:
      - {task_id: SYS-002, rigidity: AUTO}
"""

# 第二组包含 RIGID+landing=required 的 NAR-002：mock 模式下会停在 PENDING_GOD 人工审批门。
TWO_GROUPS_MANUAL = """schema_version: execution-template/v1
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-R01-UP
    checkpoint: TG-R01-UP-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-R01-DOWN
    checkpoint: TG-R01-DOWN-M1
    depends_on: [TG-R01-UP]
    items:
      - {task_id: SYS-002, rigidity: AUTO}
      - {task_id: NAR-002, rigidity: RIGID, landing: required}
"""

# 两个“无依赖、初始均就绪”的组：用于累计错误熔断（第一组失败后仍尝试第二组，直到累计到阈值）。
TWO_READY_GROUPS = """schema_version: execution-template/v1
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-R01-A
    checkpoint: TG-R01-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-R01-B
    checkpoint: TG-R01-B-M1
    items:
      - {task_id: SYS-002, rigidity: AUTO}
      - {task_id: NAR-002, rigidity: RIGID, landing: required}
"""

# v2 模板允许同模块纯 ART/AUD 组；三组初始均就绪，便于测试 max_groups 预算与续跑。
THREE_READY_GROUPS_V2 = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-R01-A
    checkpoint: TG-R01-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-R01-B
    checkpoint: TG-R01-B-M1
    items:
      - {task_id: ART-001, rigidity: AUTO}
      - {task_id: AUD-001, rigidity: AUTO}
  - group_id: TG-R01-C
    checkpoint: TG-R01-C-M1
    items:
      - {task_id: SYS-002, rigidity: AUTO}
"""


class AutorunChainTest(unittest.TestCase):
    """显式链式推进的 API 层验收（StandaloneExecutionRuntime + mock）。"""

    # ------------------------------------------------------------------ helpers
    def _new_runtime(self, template_text: str, config: dict | None = None):
        tmp = tempfile.TemporaryDirectory(prefix="r01-chain-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "template.yaml"
        tpl.write_text(template_text, encoding="utf-8")
        opts = {
            "state_root": str(root / "state"),
            "execution_templates": [str(tpl)],
            "integration_owner": "execution",
        }
        opts.update(config or {})
        self.rt = StandaloneExecutionRuntime(opts, base_dir=ROOT, force_mock=True)
        self.rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        self.session = self.rt._sessions[PROJECT]
        self.session.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        self.session.tasks["TECH-001"].last_commit = "a" * 40
        self.bundle = self.rt._bundles[PROJECT]
        self._seq = 0
        return self.rt

    def _control(self, action: str, **payload):
        """通过远端控制面事件注入 PAUSE / RESUME / REVOKE_SPEC（同 test_fix412_g1）。"""
        self._seq += 1
        attachment: dict = {}
        event = {
            "event_id": str(uuid4()),
            "event_type": "execution_control",
            "interface_version": "exec-v2",
            "source": "orchestrator",
            "project_id": PROJECT,
            "spec_version": SPEC,
            "emitted_at": "2026-12-18T00:00:00Z",
            "emitted_by": "orchestrator",
            "payload": {"action": action, **payload},
        }
        digest = stable_json_sha256(
            {"seq": self._seq, "event": event, "attachment": attachment})
        with closing(self.rt.service._connect()) as db:
            # _receive_remote 会在本次事务里写入 execution_remote_inbox；该表只在
            # 配置了 remote（HTTP 桥/共享 spool）时由服务建表。本用例不启用桥
            # （桥模式会改变派发可用性），因此按同一 DDL 建出收件箱表，让控制面
            # 事件仍走真实的 _receive_remote 校验/幂等/状态落盘路径。
            db.execute(
                "CREATE TABLE IF NOT EXISTS execution_remote_inbox ("
                "project_id TEXT, spec_version TEXT, event_id TEXT, digest TEXT NOT NULL, "
                "PRIMARY KEY (project_id, spec_version, event_id))")
            db.execute("BEGIN IMMEDIATE")
            try:
                self.rt.service._receive_remote(
                    db, (PROJECT, SPEC), self.session, self.bundle,
                    self._seq, event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise

    def _activate_human(self, gid: str):
        """显式人工批准 activate（链式自身从不调用 activate）。"""
        grp = self.rt.get_snapshot(PROJECT)["groups"][gid]
        delivery = grp["delivery"]
        candidate = grp.get("candidate") or {}
        return self.rt.apply_command(
            PROJECT,
            "activate",
            {
                "spec_version": SPEC,
                "group_id": gid,
                "authorization_id": grp["manifest"]["authorization_id"],
                "expected_revision": grp["state_revision"],
                "candidate_id": delivery.get("candidate_id") or candidate.get("candidate_id"),
                "package_sha256": delivery.get("package_sha256") or candidate.get("package_sha256"),
                "integration_commit": delivery.get("candidate_commit"),
                "integration_base": delivery.get("integration_base"),
                "approved_by": "human_director",
                "audit_id": f"audit-{uuid4().hex[:8]}",
                "command_id": str(uuid4()),
            },
            allow_live=True,
        )

    @staticmethod
    def _steps(res: dict, gid: str | None = None) -> list[str]:
        return [
            str(step.get("action"))
            for step in (res.get("steps") or [])
            if gid is None or step.get("group_id") == gid
        ]

    # ------------------------------------------------------------------ tests
    def test_chain_completes_two_groups_and_unlocks_downstream(self):
        rt = self._new_runtime(TWO_GROUPS)
        before = rt.get_snapshot(PROJECT)["plan"]["groups"]
        self.assertEqual([(e["group_id"], e["can_dispatch"]) for e in before],
                         [(UP, True), (DOWN, False)],
                         "初始仅第一组就绪，第二组被依赖阻塞")

        res = rt.autorun_chain(PROJECT, command_id="chain-two-1", allow_live=True)

        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["stopped_reason"], "completed")
        self.assertTrue(res["completed"])
        self.assertIs(res["replayed"], False)
        self.assertEqual(res["budget"]["groups_driven"], 2)
        self.assertEqual([rec["group_id"] for rec in res["groups"]], [UP, DOWN])
        self.assertEqual([rec["outcome"] for rec in res["groups"]], ["completed", "completed"])
        self.assertEqual([rec["delivery_status"] for rec in res["groups"]],
                         ["MILESTONE_ACTIVE", "MILESTONE_ACTIVE"])
        self.assertEqual(res["errors"], [])
        self.assertTrue(res["delivered"])

        expected_steps = ["claim", "submit", "candidate", "deliver", "receive"]
        for gid in (UP, DOWN):
            self.assertEqual(self._steps(res, gid), expected_steps,
                             f"{gid} 应按原单组状态机完成全部步骤，不应跳步")

        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["groups"][UP]["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertEqual(snap["groups"][DOWN]["delivery"]["status"], "MILESTONE_ACTIVE")
        plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
        self.assertEqual(plan[DOWN]["status"], "MILESTONE_ACTIVE")
        self.assertFalse(plan[DOWN]["can_dispatch"])

        # 默认策略显式且保守：owner 白名单 / 终态 / 预算均可审计。
        policy = res["policy"]
        self.assertEqual(policy["allowed_integration_owners"], ["execution", "orchestrator"])
        self.assertEqual(policy["terminal_statuses"]["execution"], ["MILESTONE_ACTIVE"])
        self.assertEqual(policy["terminal_statuses"]["orchestrator"], ["MILESTONE_ACTIVE"])
        self.assertEqual(policy["max_groups"], 3)
        self.assertEqual(policy["max_errors"], 1)
        self.assertEqual(policy["approve_pending"], False)

        # 只留一条链式结果，命令重放不会重复驱动组。
        self.assertEqual(res["command_id"], "chain-two-1")
        self.assertEqual(len(res["groups"]), 2)

    def test_single_group_autorun_default_is_unchanged(self):
        rt = self._new_runtime(TWO_GROUPS)
        res = rt.autorun_group(PROJECT, allow_live=True)

        self.assertTrue(res["delivered"])
        self.assertEqual(res["group_id"], UP)
        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["groups"][UP]["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertNotIn(DOWN, snap["groups"],
                         "原有 autorun_group 默认仍是单组执行，不得顺带推进下游组")
        plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
        self.assertTrue(plan[DOWN]["can_dispatch"], "第一组激活后第二组已就绪，等待显式链式/单组调用")
        self.assertEqual(plan[DOWN]["status"], "READY")

    def test_manual_gate_on_second_group_stops_without_overreach(self):
        rt = self._new_runtime(TWO_GROUPS_MANUAL)
        res = rt.autorun_chain(PROJECT, command_id="chain-manual-1", allow_live=True)

        self.assertEqual(res["status"], "waiting_manual_approval")
        self.assertEqual(res["stopped_reason"], "waiting_manual_approval")
        self.assertFalse(res["completed"])
        self.assertEqual(res["budget"]["groups_driven"], 2)
        up_rec, down_rec = res["groups"]
        self.assertEqual(up_rec["group_id"], UP)
        self.assertEqual(up_rec["outcome"], "completed")
        self.assertEqual(up_rec["delivery_status"], "MILESTONE_ACTIVE")
        self.assertEqual(down_rec["group_id"], DOWN)
        self.assertEqual(down_rec["outcome"], "waiting_manual_approval")
        self.assertIsNone(down_rec["delivery_status"])
        self.assertIn("NAR-002", down_rec["stopped_reason"])
        self.assertIn("人工", res["stop_detail"])
        self.assertFalse(res["delivered"], "第二组未交付，不得宣称整链已交付")
        self.assertEqual(res["errors"], [])

        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["groups"][UP]["delivery"]["status"], "MILESTONE_ACTIVE")
        down = snap["groups"][DOWN]
        self.assertIsNone(down.get("delivery"))
        self.assertIsNone(down.get("candidate"))
        states = {tid: item["state"] for tid, item in down["items"].items()}
        self.assertEqual(states["NAR-002"], "PENDING_GOD", "RIGID+landing 子项必须等待人工审批")
        self.assertEqual(states["SYS-002"], "APPROVED")
        self.assertEqual(states["SYS-LND-NAR-002"], "QUEUED")
        plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
        self.assertEqual(plan[DOWN]["status"], "DISPATCHED")

        # 从未越权：没有 approve / retryround / resolve / activate；DOWN 未走到 deliver。
        down_steps = self._steps(res, DOWN)
        for forbidden in ("approve", "retryround", "resolve", "activate", "deliver"):
            self.assertNotIn(forbidden, down_steps, f"链式不得自动执行 {forbidden}")
        self.assertIn("claim", down_steps)

        # 相同状态重复调用（新 command_id）：仍停在人工门，不重复派发或交付。
        res2 = rt.autorun_chain(PROJECT, command_id="chain-manual-2", allow_live=True)
        self.assertEqual(res2["status"], "waiting_manual_approval")
        self.assertEqual(res2["budget"]["groups_driven"], 0)
        self.assertEqual(res2["groups"], [])
        self.assertEqual(res2["steps"], [])
        self.assertEqual(res2["errors"], [])
        snap2 = rt.get_snapshot(PROJECT)
        self.assertEqual({tid: it["state"] for tid, it in snap2["groups"][DOWN]["items"].items()},
                         {tid: it["state"] for tid, it in down["items"].items()},
                         "重复调用不得改变人工门子项状态或产生自动审批")
        self.assertNotIn(DOWN, snap2.get("historical_deliveries") or {})

    def test_activation_gate_on_second_group_stops_without_overreach(self):
        rt = self._new_runtime(TWO_GROUPS, {"total_merge_require_human_approval": True})

        first = rt.autorun_chain(PROJECT, command_id="chain-act-1", allow_live=True)
        self.assertEqual(first["status"], "waiting_activation")
        self.assertEqual(first["budget"]["groups_driven"], 1)
        self.assertEqual(first["groups"][0]["outcome"], "waiting_activation")
        self.assertEqual(first["groups"][0]["delivery_status"], "TECH_ACCEPTED")
        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["groups"][UP]["delivery"]["status"], "TECH_ACCEPTED")
        self.assertNotIn(DOWN, snap["groups"])
        self.assertEqual(self._steps(first), ["claim", "submit", "candidate", "deliver", "receive"])

        # 人工批准第一组激活后，第二组才可派发；链式继续推进第二组并在其激活门前停下。
        self._activate_human(UP)
        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["groups"][UP]["delivery"]["status"], "MILESTONE_ACTIVE")
        plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
        self.assertTrue(plan[DOWN]["can_dispatch"])

        second = rt.autorun_chain(PROJECT, command_id="chain-act-2", allow_live=True)
        self.assertEqual(second["status"], "waiting_activation")
        self.assertEqual(second["budget"]["groups_driven"], 1)
        self.assertEqual([rec["group_id"] for rec in second["groups"]], [DOWN])
        self.assertEqual(second["groups"][0]["outcome"], "waiting_activation")
        self.assertEqual(second["groups"][0]["delivery_status"], "TECH_ACCEPTED")
        self.assertIn("activate", second["stop_detail"] + second["groups"][0]["stopped_reason"])
        self.assertNotIn("activate", self._steps(second), "链式不得自动 activate（必须人工批准）")

        snap2 = rt.get_snapshot(PROJECT)
        second_delivery = snap2["groups"][DOWN]["delivery"]
        self.assertEqual(second_delivery["status"], "TECH_ACCEPTED",
                         "第二组只可到技术验收（TECH_ACCEPTED），不得自动跨过激活门")
        self.assertTrue(second_delivery.get("promotion_pending"),
                        "应保留待人工激活的 promotion_pending 标记")
        self.assertEqual(snap2["groups"][UP]["delivery"]["status"], "MILESTONE_ACTIVE")

        # 不自动过门：再次调用（新 command_id）仍停在等待激活，不重复派发/交付。
        third = rt.autorun_chain(PROJECT, command_id="chain-act-3", allow_live=True)
        self.assertEqual(third["status"], "waiting_activation")
        self.assertEqual(third["budget"]["groups_driven"], 0)
        self.assertEqual(third["steps"], [])
        self.assertEqual(rt.get_snapshot(PROJECT)["groups"][DOWN]["delivery"]["status"],
                         "TECH_ACCEPTED")

    def test_tech_rejected_first_group_trips_breaker(self):
        rt = self._new_runtime(TWO_GROUPS)
        original_apply = rt.apply_command
        original_artifacts = rt.service._total_artifacts

        def tampered_artifacts(group, *args, **kwargs):
            arts = original_artifacts(group, *args, **kwargs)
            if group.get("group_id") == UP:
                arts = copy.deepcopy(arts)
                # 交付后篡改工件摘要，让总合流校验给出确定性的 TECH_REJECTED。
                arts["SYS-001"]["files"][0]["sha256"] = "0" * 64
            return arts

        def hooked_apply(project_id, action, body, **kwargs):
            out = original_apply(project_id, action, body, **kwargs)
            if action == "deliver" and (body or {}).get("group_id") == UP:
                rt.service._total_artifacts = tampered_artifacts
            return out

        rt.apply_command = hooked_apply
        res = rt.autorun_chain(PROJECT, command_id="chain-reject-1", allow_live=True)

        self.assertEqual(res["status"], "tech_rejected")
        self.assertEqual(res["stopped_reason"], "tech_rejected")
        self.assertFalse(res["completed"])
        self.assertEqual(res["budget"]["groups_driven"], 1, "TECH_REJECTED 后必须立即熔断，不得继续推进")
        self.assertEqual(len(res["groups"]), 1)
        rec = res["groups"][0]
        self.assertEqual(rec["group_id"], UP)
        self.assertEqual(rec["outcome"], "tech_rejected")
        self.assertIn("TECH_REJECTED", res["stop_detail"])
        self.assertIn("E8_ARTIFACT_DIGEST", res["stop_detail"])
        self.assertEqual(rec["rejection"]["failure"]["code"], "E8_ARTIFACT_DIGEST")
        self.assertEqual(rec["rejection"]["failure"]["evidence"]["task_id"], "SYS-001")
        self.assertEqual(rec["rejection"]["package_sha256"], rec["rejection"]["package_sha256"])
        self.assertTrue(rec["rejection"]["package_sha256"])
        self.assertIn("TECH_REJECTED", rec["stopped_reason"])

        snap = rt.get_snapshot(PROJECT)
        self.assertNotIn(DOWN, snap["groups"], "第一组被拒收时不得派发依赖它的第二组")
        plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
        self.assertEqual(plan[DOWN]["status"], "BLOCKED")
        self.assertFalse(plan[DOWN]["can_dispatch"])
        up = snap["groups"][UP]
        self.assertIsNone(up["delivery"])
        self.assertEqual(up["items"]["SYS-001"]["state"], "REJECTED_BY_GOD")
        self.assertIn("last_total_rejection", up)
        for forbidden in ("retryround", "approve", "resolve", "activate"):
            self.assertNotIn(forbidden, self._steps(res), f"TECH_REJECTED 后链式不得自动 {forbidden}")

        # 响应丢失后换 command_id 重跑：仍是同一熔断停因，不会自动返工/重新派发。
        res2 = rt.autorun_chain(PROJECT, command_id="chain-reject-2", allow_live=True)
        self.assertEqual(res2["status"], "tech_rejected")
        self.assertEqual(res2["budget"]["groups_driven"], 0)
        self.assertEqual(res2["steps"], [])
        self.assertEqual(res2["groups"], [])
        self.assertNotIn(DOWN, rt.get_snapshot(PROJECT)["groups"])

    def test_pause_and_revoke_stop_between_groups(self):
        for action, expected, snapshot_flag in (
            ("PAUSE", "paused", "paused"),
            ("REVOKE_SPEC", "authorization_revoked", "authorization_revoked"),
        ):
            with self.subTest(action=action):
                rt = self._new_runtime(TWO_GROUPS)
                original_apply = rt.apply_command
                fired = {"done": False}

                def hooked(project_id, act, body, _orig=original_apply, **kwargs):
                    out = _orig(project_id, act, body, **kwargs)
                    if (act == "receive" and (body or {}).get("group_id") == UP
                            and not fired["done"]):
                        fired["done"] = True
                        # 第一组刚激活、链式尚未选下一组时注入暂停/撤销控制事件。
                        if action == "PAUSE":
                            self._control("PAUSE", reason="链式测试暂停")
                        else:
                            self._control("REVOKE_SPEC")
                    return out

                rt.apply_command = hooked
                res = rt.autorun_chain(PROJECT, command_id=f"chain-stop-{action}", allow_live=True)

                self.assertTrue(fired["done"], "控制事件应在第一组 receive 之后注入")
                self.assertEqual(res["status"], expected)
                self.assertEqual(res["stopped_reason"], expected)
                self.assertFalse(res["completed"])
                self.assertEqual(res["budget"]["groups_driven"], 1)
                self.assertEqual([rec["group_id"] for rec in res["groups"]], [UP])
                self.assertEqual(res["groups"][0]["outcome"], "completed")
                self.assertEqual(res["groups"][0]["delivery_status"], "MILESTONE_ACTIVE")

                snap = rt.get_snapshot(PROJECT)
                self.assertTrue(snap.get(snapshot_flag), f"快照应反映 {snapshot_flag}=True")
                self.assertEqual(snap["groups"][UP]["delivery"]["status"], "MILESTONE_ACTIVE")
                self.assertNotIn(DOWN, snap["groups"],
                                 f"{action} 后链式不得继续派发/驱动下游组")
                plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
                # 第一组已激活，下游在计划上已就绪（READY/can_dispatch=True）；
                # 链式仍因 PAUSE/REVOKE 闸门在组间停下，未真正派发下游。
                self.assertEqual(plan[DOWN]["status"], "READY")
                self.assertTrue(plan[DOWN]["can_dispatch"])

                # 停住后同一 command_id 重放返回缓存结果，不再驱动任何组。
                replay = rt.autorun_chain(PROJECT, command_id=f"chain-stop-{action}", allow_live=True)
                self.assertTrue(replay["replayed"])
                self.assertEqual(replay["status"], expected)
                self.assertEqual(replay["budget"]["groups_driven"], 1)

    def test_max_groups_time_budget_and_resume(self):
        rt = self._new_runtime(THREE_READY_GROUPS_V2,
                               {"execution_autorun_chain": {"max_groups": 2}})

        # 时间预算：极小 max_duration_sec 在推进任何组前触发 budget_exhausted。
        timed = rt.autorun_chain(PROJECT, command_id="chain-time-1",
                                 max_duration_sec=1e-9, allow_live=True)
        self.assertEqual(timed["status"], "budget_exhausted")
        self.assertEqual(timed["stopped_reason"], "budget_exhausted")
        self.assertEqual(timed["budget"]["groups_driven"], 0)
        self.assertEqual(timed["budget"]["max_duration_sec"], 1e-9)
        self.assertEqual(timed["groups"], [])
        self.assertEqual(rt.get_snapshot(PROJECT)["groups"], {})

        # max_groups 来自配置：推进前两组后停在第三组之前。
        first = rt.autorun_chain(PROJECT, command_id="chain-max-1", allow_live=True)
        self.assertEqual(first["status"], "max_groups_exceeded")
        self.assertEqual(first["stopped_reason"], "max_groups_exceeded")
        self.assertEqual(first["policy"]["max_groups"], 2)
        self.assertEqual(first["budget"]["max_groups"], 2)
        self.assertEqual(first["budget"]["groups_driven"], 2)
        self.assertEqual([rec["group_id"] for rec in first["groups"]],
                         ["TG-R01-A", "TG-R01-B"])
        self.assertEqual([rec["outcome"] for rec in first["groups"]],
                         ["completed", "completed"])
        self.assertIn("TG-R01-C", first["stop_detail"])
        self.assertIn("max_groups=2", first["stop_detail"])
        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(set(snap["groups"]), {"TG-R01-A", "TG-R01-B"})
        plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
        self.assertEqual(plan["TG-R01-C"]["status"], "READY")
        self.assertTrue(plan["TG-R01-C"]["can_dispatch"])
        self.assertNotIn("TG-R01-C", snap["groups"], "预算耗尽时第三组不得被派发")

        # 显式 max_groups=1 + 新 command_id 续跑：推进剩余第三组并完成整链。
        second = rt.autorun_chain(PROJECT, command_id="chain-max-2",
                                  max_groups=1, allow_live=True)
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["policy"]["max_groups"], 1)
        self.assertEqual(second["budget"]["groups_driven"], 1)
        self.assertEqual([rec["group_id"] for rec in second["groups"]], ["TG-R01-C"])
        self.assertEqual(second["groups"][0]["outcome"], "completed")
        snap = rt.get_snapshot(PROJECT)
        self.assertEqual({gid: grp["delivery"]["status"] for gid, grp in snap["groups"].items()},
                         {"TG-R01-A": "MILESTONE_ACTIVE", "TG-R01-B": "MILESTONE_ACTIVE",
                          "TG-R01-C": "MILESTONE_ACTIVE"})

    def test_cumulative_error_breaker(self):
        rt = self._new_runtime(TWO_READY_GROUPS)
        original_apply = rt.apply_command

        def flaky(project_id, action, body, **kwargs):
            if action == "dispatch" and (body or {}).get("group_id") in ("TG-R01-A", "TG-R01-B"):
                raise RuntimeError(f"模拟派发故障:{(body or {}).get('group_id')}")
            return original_apply(project_id, action, body, **kwargs)

        rt.apply_command = flaky

        # max_errors=2：第一组失败（累计 1）不立刻熔断，继续尝试第二组；累计 2 时停。
        res = rt.autorun_chain(PROJECT, command_id="chain-err-1",
                               max_errors=2, allow_live=True)
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["stopped_reason"], "error")
        self.assertEqual(res["policy"]["max_errors"], 2)
        self.assertEqual(res["budget"]["max_errors"], 2)
        self.assertEqual(res["budget"]["errors"], 2)
        self.assertEqual(res["budget"]["groups_driven"], 2)
        self.assertIn("max_errors=2", res["stop_detail"])
        self.assertIn("累计 2 个", res["stop_detail"])
        self.assertEqual([rec["group_id"] for rec in res["groups"]],
                         ["TG-R01-A", "TG-R01-B"])
        self.assertEqual([rec["outcome"] for rec in res["groups"]], ["error", "error"])
        for i, gid in enumerate(("TG-R01-A", "TG-R01-B")):
            self.assertEqual(len(res["groups"][i]["errors"]), 1)
            err = res["groups"][i]["errors"][0]
            self.assertEqual(err["action"], "dispatch")
            self.assertEqual(err["group_id"], gid)
            self.assertEqual(err["error_code"], "RuntimeError")
            self.assertIn("模拟派发故障", err["message"])
            self.assertIn("派发失败", res["groups"][i]["stopped_reason"])
        self.assertEqual(len(res["errors"]), 2)
        self.assertEqual(res["steps"], [])

        # 默认 max_errors=1（保守）：同样故障下第一组失败即熔断，第二组不再尝试。
        res2 = rt.autorun_chain(PROJECT, command_id="chain-err-2", allow_live=True)
        self.assertEqual(res2["status"], "error")
        self.assertEqual(res2["policy"]["max_errors"], 1)
        self.assertEqual(res2["budget"]["errors"], 1)
        self.assertEqual(res2["budget"]["groups_driven"], 1)
        self.assertIn("max_errors=1", res2["stop_detail"])
        self.assertIn("累计 1 个", res2["stop_detail"])
        self.assertEqual([rec["group_id"] for rec in res2["groups"]], ["TG-R01-A"])
        self.assertEqual(res2["groups"][0]["outcome"], "error")
        self.assertNotIn("TG-R01-B", rt.get_snapshot(PROJECT)["groups"],
                         "默认 max_errors=1 时第二组不应被派发")

    def test_command_replay_and_retry_idempotent(self):
        rt = self._new_runtime(TWO_GROUPS)
        original_apply = rt.apply_command
        calls: list[tuple[str, str | None]] = []

        def counting(project_id, action, body, **kwargs):
            calls.append((action, (body or {}).get("group_id")))
            return original_apply(project_id, action, body, **kwargs)

        rt.apply_command = counting
        first = rt.autorun_chain(PROJECT, command_id="idem-chain-1", allow_live=True)
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["budget"]["groups_driven"], 2)
        self.assertIs(first["replayed"], False)
        self.assertEqual(sum(1 for a, _ in calls if a == "dispatch"), 2)
        self.assertEqual(sum(1 for a, _ in calls if a == "deliver"), 2)
        self.assertEqual(sum(1 for a, _ in calls if a == "receive"), 2)
        calls_after_first = list(calls)

        snap = rt.get_snapshot(PROJECT)
        auth_before = {gid: grp["manifest"]["authorization_id"] for gid, grp in snap["groups"].items()}
        packages_before = {gid: grp["delivery"]["package_sha256"] for gid, grp in snap["groups"].items()}
        revisions_before = {gid: grp["state_revision"] for gid, grp in snap["groups"].items()}

        # 同 command_id 重送（响应丢失场景）：命中重放缓存，不再执行任何命令。
        replay = rt.autorun_chain(PROJECT, command_id="idem-chain-1", allow_live=True)
        self.assertIs(replay["replayed"], True)
        self.assertEqual(replay["status"], "completed")
        self.assertEqual(replay["command_id"], "idem-chain-1")
        self.assertEqual(replay["groups"], first["groups"])
        self.assertEqual(replay["steps"], first["steps"])
        self.assertEqual(replay["budget"]["groups_driven"], 2)
        self.assertEqual(calls, calls_after_first, "重放不得产生任何新的状态机命令")

        snap = rt.get_snapshot(PROJECT)
        self.assertEqual({gid: grp["manifest"]["authorization_id"] for gid, grp in snap["groups"].items()},
                         auth_before, "重放不得重新授权或更换 authorization_id")
        self.assertEqual({gid: grp["delivery"]["package_sha256"] for gid, grp in snap["groups"].items()},
                         packages_before, "重放不得重复交付或更换包摘要")
        self.assertEqual({gid: grp["state_revision"] for gid, grp in snap["groups"].items()},
                         revisions_before)

        # 调用方换了新 command_id 重试：所有组已达终态，无候选组 → completed 且零驱动。
        retry = rt.autorun_chain(PROJECT, command_id="idem-chain-2", allow_live=True)
        self.assertIs(retry["replayed"], False)
        self.assertEqual(retry["status"], "completed")
        self.assertEqual(retry["budget"]["groups_driven"], 0)
        self.assertEqual(retry["groups"], [])
        self.assertEqual(retry["steps"], [])
        self.assertEqual(retry["errors"], [])
        self.assertEqual(calls, calls_after_first,
                         "已全部完成的链用新 command_id 重试也不得重复派发/交付")

        snap = rt.get_snapshot(PROJECT)
        self.assertEqual({gid: grp["manifest"]["authorization_id"] for gid, grp in snap["groups"].items()},
                         auth_before)
        self.assertEqual({gid: grp["delivery"]["package_sha256"] for gid, grp in snap["groups"].items()},
                         packages_before)
        self.assertEqual({gid: grp["state_revision"] for gid, grp in snap["groups"].items()},
                         revisions_before)

    def test_orchestrator_owner_stops_at_l2_activation_gate(self):
        rt = self._new_runtime(TWO_GROUPS, {"integration_owner": "orchestrator"})
        res = rt.autorun_chain(PROJECT, command_id="chain-l2-1", allow_live=True)

        self.assertEqual(res["status"], "waiting_activation")
        self.assertEqual(res["stopped_reason"], "waiting_activation")
        self.assertFalse(res["completed"])
        self.assertEqual(res["budget"]["groups_driven"], 1)
        self.assertEqual([rec["group_id"] for rec in res["groups"]], [UP])
        self.assertEqual(res["groups"][0]["outcome"], "waiting_activation")
        self.assertEqual(res["groups"][0]["delivery_status"], "DELIVERED")
        self.assertEqual(res["policy"]["allowed_integration_owners"], ["execution", "orchestrator"])
        self.assertIn("L2", res["stop_detail"])
        self.assertEqual(res["errors"], [])

        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["integration_owner"], "orchestrator")
        self.assertEqual(snap["groups"][UP]["delivery"]["status"], "DELIVERED",
                         "orchestrator owner 下交付止于 DELIVERED，由 L2 负责合流/激活")
        self.assertNotIn(DOWN, snap["groups"], "未激活前不得派发依赖组")
        plan = {e["group_id"]: e for e in snap["plan"]["groups"]}
        self.assertEqual(plan[DOWN]["status"], "BLOCKED")
        self.assertFalse(plan[DOWN]["can_dispatch"])
        for forbidden in ("activate", "retryround", "approve", "resolve"):
            self.assertNotIn(forbidden, self._steps(res))
        self.assertNotIn("receive", self._steps(res),
                         "orchestrator owner 的执行面不应伪造 receive/激活")

        # 再调用一次：仍停在 L2 激活门，不重复交付/派发。
        res2 = rt.autorun_chain(PROJECT, command_id="chain-l2-2", allow_live=True)
        self.assertEqual(res2["status"], "waiting_activation")
        self.assertEqual(res2["budget"]["groups_driven"], 0)
        self.assertEqual(res2["steps"], [])
        self.assertNotIn(DOWN, rt.get_snapshot(PROJECT)["groups"])

    def test_http_route_exposes_chain_and_replays(self):
        """HTTP 路由 `/api/projects/<id>/execution/autorun_chain` 暴露链式入口且可重送。"""
        rt = self._new_runtime(TWO_GROUPS)
        srv = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        port = srv.server_address[1]
        url = f"http://127.0.0.1:{port}/api/projects/{PROJECT}/execution/autorun_chain"

        import time as _time

        def post_and_wait(payload: dict):
            req = Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Origin": f"http://127.0.0.1:{port}",
                },
                method="POST",
            )
            with urlopen(req, timeout=120) as resp:
                status = resp.status
                ticket = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(status, 202, ticket)
            job_url = f"http://127.0.0.1:{port}/api/projects/{PROJECT}/execution/jobs/{ticket['job_id']}"
            for _ in range(600):
                with urlopen(job_url, timeout=30) as jresp:
                    job = json.loads(jresp.read().decode("utf-8"))
                if job.get("status") not in ("queued", "running"):
                    return status, job.get("result") or job
                _time.sleep(0.05)
            self.fail(f"autorun_chain job {ticket['job_id']} timed out")

        # 第一次：只允许驱动 1 组 → 第一组激活、第二组已就绪但被预算截停。
        code, res = post_and_wait({"max_groups": 1, "command_id": "route-chain-1"})
        self.assertEqual(code, 202)
        self.assertEqual(res["command_id"], "route-chain-1")
        self.assertEqual(res["status"], "max_groups_exceeded")
        self.assertFalse(res["completed"])
        self.assertEqual(res["budget"]["groups_driven"], 1)
        self.assertEqual([rec["group_id"] for rec in res["groups"]], [UP])
        self.assertEqual(res["groups"][0]["outcome"], "completed")
        self.assertFalse(res["delivered"])

        # 同一 command_id 重送：HTTP 层同样命中缓存，不重复授权/交付。
        code, replay = post_and_wait({"max_groups": 1, "command_id": "route-chain-1"})
        self.assertEqual(code, 202)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["status"], "max_groups_exceeded")
        self.assertEqual(replay["budget"]["groups_driven"], 1)
        self.assertEqual(replay["groups"], res["groups"])

        # 新的 command_id 续跑剩余组 → 全链 completed。
        code, done = post_and_wait({"command_id": "route-chain-2"})
        self.assertEqual(code, 202)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["stopped_reason"], "completed")
        self.assertTrue(done["completed"])
        self.assertTrue(done["delivered"])
        self.assertEqual([rec["group_id"] for rec in done["groups"]], [DOWN])
        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["groups"][UP]["delivery"]["status"], "MILESTONE_ACTIVE")
        self.assertEqual(snap["groups"][DOWN]["delivery"]["status"], "MILESTONE_ACTIVE")

    def test_owner_policy_and_terminal_status_policy_are_explicit(self):
        # 未允许的 owner：在执行任何命令之前拒绝。
        rt = self._new_runtime(TWO_GROUPS, {
            "integration_owner": "orchestrator",
            "execution_autorun_chain": {"allowed_integration_owners": ["execution"]},
        })
        res = rt.autorun_chain(PROJECT, command_id="chain-owner-1", allow_live=True)
        self.assertEqual(res["status"], "unsupported_owner")
        self.assertEqual(res["stopped_reason"], "unsupported_owner")
        self.assertFalse(res["completed"])
        self.assertEqual(res["budget"]["groups_driven"], 0)
        self.assertEqual(res["groups"], [])
        self.assertEqual(res["steps"], [])
        self.assertEqual(res["policy"]["allowed_integration_owners"], ["execution"])
        self.assertIn("allowed_integration_owners", res["stop_detail"])
        snap = rt.get_snapshot(PROJECT)
        self.assertEqual(snap["groups"], {}, "owner 未允许时不得派发或授权任何组")

        # terminal_statuses 不允许把人工门/失败状态当作可继续终态。
        for bad in ("TECH_ACCEPTED", "TECH_REJECTED", "DELIVERED"):
            with self.subTest(terminal=bad):
                rt2 = self._new_runtime(TWO_GROUPS, {
                    "execution_autorun_chain": {
                        "terminal_statuses": {"execution": [bad]},
                    },
                })
                with self.assertRaises(OrchestratorError) as ctx:
                    rt2.autorun_chain(PROJECT, command_id=f"chain-bad-{bad}", allow_live=True)
                self.assertEqual(ctx.exception.code, "ERR_SCHEMA_INVALID")
                self.assertEqual(rt2.get_snapshot(PROJECT)["groups"], {})

        # 显式策略回显：只配置 execution 时，orchestrator 仍保留默认保守终态
        # （只允许 MILESTONE_ACTIVE，不允许把 DELIVERED/TECH_ACCEPTED 当终态）。
        rt3 = self._new_runtime(TWO_GROUPS, {
            "execution_autorun_chain": {
                "allowed_integration_owners": ["execution"],
                "terminal_statuses": {"execution": ["MILESTONE_ACTIVE"]},
                "max_groups": 1,
                "max_errors": 2,
            },
        })
        res3 = rt3.autorun_chain(PROJECT, command_id="chain-policy-1", allow_live=True)
        self.assertEqual(res3["status"], "max_groups_exceeded")
        self.assertEqual(res3["policy"]["max_groups"], 1)
        self.assertEqual(res3["policy"]["max_errors"], 2)
        self.assertEqual(res3["policy"]["terminal_statuses"],
                         {"execution": ["MILESTONE_ACTIVE"],
                          "orchestrator": ["MILESTONE_ACTIVE"]})
        self.assertEqual(res3["budget"]["groups_driven"], 1)


if __name__ == "__main__":
    unittest.main()

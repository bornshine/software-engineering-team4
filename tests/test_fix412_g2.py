"""第 7/9/10 项定向回归（new-SE 剩余问题清单，b53b9dd 副本）。

7  同 command_id 并发提交最多触发一次 QA、返回同一执行结果；
   external_done 登记可接管补投影、不重跑外部调用。
9  E1 budget_slice 上限 1：用量按授权持久化，重启（重建运行时/会话）
   后第二次仍被拒绝；多项目有效租约受同一执行层容量约束。
10 合流成功后状态投影写入前中断：重启启动对账按包摘要恢复投影且
   不重复合流；定期对账处理到期冻结。

全部 mock/替身，不调真实 API。
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, TaskStatus

from execution_plane.server import StandaloneExecutionRuntime

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/handoff/xiyou-nverguo/v1.0.0"
V2_TPL = ROOT / "examples/execution/xiyou_v2_full.yaml"
XIYOU_TPL = ROOT / "examples/execution/xiyou.yaml"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
FIRST_PILOT = "TG-GDD-M01-PILOT"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(prefix="se-fix412-g2-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state_root = self.root / "state"
        self._runtimes = []
        self.addCleanup(self._close_runtimes)

    def _close_runtimes(self):
        for rt in self._runtimes:
            rt.close()

    def new_runtime(self, **extra) -> StandaloneExecutionRuntime:
        config = {
            "state_root": str(self.state_root),
            "execution_templates": [str(V2_TPL)],
            "integration_owner": "execution",
            "execution_reconcile_interval_seconds": 0,
        }
        config.update(extra)
        rt = StandaloneExecutionRuntime(config, base_dir=ROOT, force_mock=True)
        self._runtimes.append(rt)
        return rt

    def group(self, rt, gid):
        return rt.get_snapshot(PROJECT)["groups"].get(gid)

    def cmd(self, rt, action, gid=None, **values):
        body = {"command_id": str(uuid4()), "spec_version": SPEC}
        if gid:
            body["group_id"] = gid
            grp = self.group(rt, gid)
            if grp:
                body["authorization_id"] = grp["manifest"]["authorization_id"]
                body.setdefault("expected_revision", grp["state_revision"])
                if grp.get("candidate"):
                    body.setdefault("candidate_id", grp["candidate"]["candidate_id"])
                    body.setdefault("package_sha256", grp["candidate"]["package_sha256"])
        body.update(values)
        return rt.apply_command(PROJECT, action, body)

    def merge_boot(self, rt):
        self.cmd(rt, "dispatch", BOOT)
        for _ in range(20):
            items = self.group(rt, BOOT)["items"]
            if all(i["state"] == "APPROVED" for i in items.values()):
                break
            for tid, item in items.items():
                if item["state"] == "PENDING_GOD":
                    art = item["artifact"]
                    self.cmd(rt, "approve", BOOT, task_id=tid,
                             expected_revision=item["state_revision"],
                             artifact_version=art["version"], sha256=art["sha256"])
                elif item.get("can_claim"):
                    self.cmd(rt, "claim", BOOT, task_id=tid,
                             expected_revision=item["state_revision"])
                    item = self.group(rt, BOOT)["items"][tid]
                    self.cmd(rt, "submit", BOOT, task_id=tid,
                             expected_revision=item["state_revision"],
                             generation=item["claim"]["generation"],
                             claim_token=item["claim"]["token"])
        self.cmd(rt, "candidate", BOOT)
        self.cmd(rt, "deliver", BOOT)
        self.cmd(rt, "receive", BOOT)
        delivery = self.group(rt, BOOT)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE", delivery)
        return delivery

    def edit_plan(self, mutate):
        db_path = self.state_root / "execution.sqlite3"
        with closing(sqlite3.connect(db_path)) as db, db:
            row = db.execute(
                "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                (PROJECT, SPEC)).fetchone()
            plan = json.loads(row[0])
            mutate(plan)
            db.execute(
                "UPDATE execution_plans SET state=? WHERE project_id=? AND spec_version=?",
                (json.dumps(plan, ensure_ascii=False), PROJECT, SPEC))


class TestItem7CommandRegistration(_Base):
    def _new_boot_only_runtime(self):
        tpl = self.root / "boot_only_v2.yaml"
        tpl.write_text(
            "schema_version: execution-template/v2\n"
            "project_id: xiyou-nverguo\n"
            "spec_versions: [v1.0.0, v1.1.0]\n"
            "example: true\n"
            "groups:\n"
            "  - group_id: TG-BOOTSTRAP-TECH\n"
            "    group_kind: bootstrap\n"
            "    checkpoint: TG-BOOTSTRAP-TECH-M0\n"
            "    items:\n"
            "      - {task_id: TECH-001, rigidity: AUTO}\n",
            encoding="utf-8",
        )
        return self.new_runtime(execution_templates=[str(tpl)])

    def test_concurrent_same_command_id_runs_qa_once_same_result(self):
        rt = self._new_boot_only_runtime()
        rt.load_handoff(FIXTURE)
        self.cmd(rt, "set_expected_groups", expected_groups=[BOOT])
        self.merge_boot(rt)

        merger = rt.service._total_merger
        self.assertIsNotNone(merger)
        calls = []
        lock = threading.Lock()

        def fake_qa(project_id, spec_version, **kwargs):
            with lock:
                calls.append((project_id, spec_version))
            time.sleep(0.4)  # 给并发重复方留出撞登记的窗口
            return {"passed": True, "release_eligible": False,
                    "verification_mode": "mock", "head_commit": "h" * 40,
                    "head_tree": "t" * 40, "blocking_reasons": [],
                    "release_blockers": [], "verified_at": "2026-12-18T00:00:00Z"}

        merger.run_qa_final = fake_qa
        body = {"command_id": str(uuid4()), "spec_version": SPEC,
                "triggered_by": "human_director", "actor": "human_director"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda _: rt.apply_command(PROJECT, "run_qa_final", dict(body)),
                range(2)))
        self.assertEqual(len(calls), 1, f"同 command_id 并发只应触发一次 QA: {calls}")
        self.assertEqual(results[0]["integration_action"],
                         results[1]["integration_action"])
        self.assertEqual(sorted(bool(r.get("replayed")) for r in results),
                         [False, True])

    def test_external_done_reservation_recovers_without_rerunning_qa(self):
        rt = self._new_boot_only_runtime()
        rt.load_handoff(FIXTURE)
        self.cmd(rt, "set_expected_groups", expected_groups=[BOOT])
        self.merge_boot(rt)
        merger = rt.service._total_merger
        calls = []
        merger.run_qa_final = lambda *a, **k: calls.append(1) or {"passed": True}

        # 模拟外部 QA 已完成、投影写入前进程中断：登记行停在
        # external_done 且心跳停滞，结果已落盘。
        body = {"command_id": str(uuid4()), "spec_version": SPEC,
                "triggered_by": "human_director", "actor": "human_director"}
        stored = {"action": "run_qa_final", "status": "PASSED",
                  "qa_final": {"passed": True, "release_eligible": False,
                               "verification_mode": "mock"}}
        signature = stable_json_sha256({"action": "run_qa_final", "body": body})
        with closing(sqlite3.connect(self.state_root / "execution.sqlite3")) as db, db:
            db.execute(
                "INSERT INTO execution_commands(project_id,spec_version,command_id,"
                "fingerprint,status,result,owner,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (PROJECT, SPEC, body["command_id"], signature, "external_done",
                 json.dumps(stored), "dead-owner", 0))
        result = rt.apply_command(PROJECT, "run_qa_final", dict(body))
        self.assertEqual(calls, [], "external_done 接管不得重跑 QA")
        self.assertEqual(result["integration_action"], stored)
        with closing(sqlite3.connect(self.state_root / "execution.sqlite3")) as db:
            status = db.execute(
                "SELECT status FROM execution_commands WHERE command_id=?",
                (body["command_id"],)).fetchone()[0]
        self.assertEqual(status, "completed")


class TestItem9PersistedUsage(_Base):
    def _send_e1_boot(self, rt, session, bundle, budget_slice):
        with closing(rt.service._connect()) as db, db:
            draft = rt.service._draft(session, bundle)
            plan = {**draft, "dispatched": {}}
            rt.service._save(db, (PROJECT, SPEC), plan)
        auth = str(uuid4())
        payload = {"group_id": BOOT, "group_kind": "bootstrap",
                   "authorization_id": auth,
                   "revision_seq": plan["revision_seq"],
                   "budget_slice": budget_slice}
        attachment = {
            "handoff_dir": str(FIXTURE), "engine_plugin_id": "html5-web",
            "engine_selection_source": "test", "baseline": "test-baseline",
            "head_commit": "0" * 40, "tech_commit": None, "external_tasks": {},
            "write_scopes": {"TECH-001": ["game/"]},
            "task_contexts": {"TECH-001": {"task_id": "TECH-001"}},
        }
        event = {"event_id": str(uuid4()), "event_type": "group_dispatched",
                 "interface_version": "exec-v2", "source": "orchestrator",
                 "project_id": PROJECT, "spec_version": SPEC,
                 "emitted_at": "2026-12-18T00:00:00Z",
                 "emitted_by": "orchestrator", "payload": payload}
        digest = stable_json_sha256({"seq": 1, "event": event, "attachment": attachment})
        with closing(rt.service._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rt.service._receive_remote(
                    db, (PROJECT, SPEC), session, bundle, 1, event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise
        return auth

    def test_e1_slice_cap1_usage_survives_restart_second_call_rejected(self):
        rt = self.new_runtime(execution_http_bridge=True)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web",
                                  selection_source="test")
        bundle = rt._bundles[PROJECT]
        self.assertEqual(session.budget.calls_cap, 2000)
        auth = self._send_e1_boot(
            rt, session, bundle,
            {"calls_cap": 1, "cost_cap": 10.0, "per_attempt_call_cap": 40})
        budget = rt.get_snapshot(PROJECT)["capacity"]["budget"]
        self.assertEqual(budget["calls_cap"], 1,
                         f"E1 限 1 次时容量上限不得仍为 2000: {budget}")
        self.assertFalse(budget["blocked"], budget)

        rt.service.record_usage(session, calls=1, cost=0.0, authorization_id=auth)

        # 重启：重建运行时 + 会话（会话预算回落默认 2000/已用 0）。
        rt2 = self.new_runtime(execution_http_bridge=True)
        session2 = rt2.load_handoff(FIXTURE, engine_plugin_id="html5-web",
                                    selection_source="test")
        self.assertEqual((session2.budget.calls_cap, session2.budget.calls_used),
                         (2000, 0))
        budget2 = rt2.get_snapshot(PROJECT)["capacity"]["budget"]
        self.assertEqual((budget2["calls_cap"], budget2["calls_used"]), (1, 1), budget2)
        self.assertTrue(budget2["blocked"], budget2)

        grp = self.group(rt2, BOOT)
        item = grp["items"]["TECH-001"]
        with self.assertRaises(OrchestratorError):
            rt2.apply_command(PROJECT, "claim", {
                "command_id": str(uuid4()), "spec_version": SPEC,
                "group_id": BOOT, "authorization_id": auth,
                "task_id": "TECH-001",
                "expected_revision": item["state_revision"],
            })

    def test_other_project_lease_counts_toward_same_capacity(self):
        rt = self.new_runtime(
            execution_templates=[str(XIYOU_TPL)],
            execution_capacity={"total": 1, "system": 1, "narrative": 1})
        sess = rt.load_handoff(FIXTURE)
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
        self.cmd(rt, "dispatch", FIRST_PILOT)

        # 另一项目在同一执行层 DB 里持有一张有效租约（独立服务
        # workspace_mgr=None，旧逻辑漏算）。
        other_plan = {"dispatched": {"TG-OTHER": {"items": {"SYS-OTHER": {
            "state": "EXECUTING", "discipline": "system",
            "claim": {"expires_at": time.time() + 3600}}}}}}
        with closing(sqlite3.connect(self.state_root / "execution.sqlite3")) as db, db:
            db.execute("INSERT INTO execution_plans VALUES (?,?,?)",
                       ("other-project", SPEC, json.dumps(other_plan)))
        capacity = rt.get_snapshot(PROJECT)["capacity"]
        self.assertEqual(capacity["slots"]["total"]["used"], 1, capacity)

        grp = self.group(rt, FIRST_PILOT)
        item = grp["items"]["SYS-001"]
        with self.assertRaises(OrchestratorError):
            rt.apply_command(PROJECT, "claim", {
                "command_id": str(uuid4()), "spec_version": SPEC,
                "group_id": FIRST_PILOT,
                "authorization_id": grp["manifest"]["authorization_id"],
                "task_id": "SYS-001",
                "expected_revision": item["state_revision"],
            })

        # 租约消失后同一容量放行，证明拒绝来自跨项目汇总而非本地状态。
        with closing(sqlite3.connect(self.state_root / "execution.sqlite3")) as db, db:
            db.execute("DELETE FROM execution_plans WHERE project_id='other-project'")
        self.cmd(rt, "claim", FIRST_PILOT, task_id="SYS-001",
                 expected_revision=item["state_revision"])
        self.assertEqual(
            self.group(rt, FIRST_PILOT)["items"]["SYS-001"]["state"], "EXECUTING")


class TestItem10StartupReconcile(_Base):
    def test_restart_recovers_projection_by_package_digest_without_remerge(self):
        rt = self.new_runtime()
        rt.load_handoff(FIXTURE)
        delivery = self.merge_boot(rt)
        head_before = rt.get_snapshot(PROJECT)["integration"]["head_commit"]
        candidate_commit = delivery["candidate_commit"]

        # 模拟合流成功后、状态投影写入前中断：投影停在 DELIVERED，
        # 回执字段未落盘，总合流器里该包已 MERGED。
        def crash(plan):
            d = plan["dispatched"][BOOT]["delivery"]
            d["status"] = "DELIVERED"
            d.pop("candidate_commit", None)
            d.pop("activated_at", None)
        self.edit_plan(crash)
        self.assertEqual(self.group(rt, BOOT)["delivery"]["status"], "DELIVERED")

        # 重启：新运行时恢复已加载项目 + load_handoff 启动对账。
        rt2 = self.new_runtime()
        rt2.load_handoff(FIXTURE)
        recovered = self.group(rt2, BOOT)["delivery"]
        self.assertEqual(recovered["status"], "MILESTONE_ACTIVE", recovered)
        self.assertEqual(recovered.get("candidate_commit"), candidate_commit)
        integration = rt2.get_snapshot(PROJECT)["integration"]
        self.assertEqual(integration["head_commit"], head_before,
                         "对账恢复不得重复合流（head 不得前进）")
        self.assertEqual((integration.get("counts") or {}).get("merged"), 1)

    def test_periodic_reconcile_freezes_due_items(self):
        rt = self.new_runtime()
        rt.load_handoff(FIXTURE)
        self.cmd(rt, "dispatch", BOOT)

        def make_due(plan):
            item = plan["dispatched"][BOOT]["items"]["TECH-001"]
            item["blocking"] = {
                "block_id": str(uuid4()), "task_id": "TECH-001", "level": 3,
                "affected_items": ["TECH-001"], "affected_tasks": ["TECH-001"],
                "affected_groups": [BOOT], "blocked_artifact_ids": ["TECH-001"],
                "freeze_due_at": time.time() - 1,
            }
        self.edit_plan(make_due)
        self.assertNotIn("frozen_at",
                         self.group(rt, BOOT)["items"]["TECH-001"]["blocking"])

        result = rt.run_periodic_reconcile()
        self.assertEqual(result["errors"], [], result)
        blocking = self.group(rt, BOOT)["items"]["TECH-001"]["blocking"]
        self.assertTrue(blocking.get("frozen_at"),
                        f"定期对账应处理到期冻结: {blocking}")


if __name__ == "__main__":
    unittest.main()

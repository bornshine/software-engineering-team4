"""restore_version 正式回退命令机制测试。

背景：联调组 revise 多轮整包重产回归、老大拍板回退历史真过版时，
正式通道只有 submit 模型生产。本命令在组已重开（delivery/candidate
未生效、无 pending_review、子项 QUEUED 或 REJECTED_BY_GOD 且未被
领取）时把源版本深拷贝为新版本，
不调模型：确定性检查重跑、AI.REVIEW 携带源结果、verification_mode
必须仍是 real；可选 file_overrides 只改源版本已有文件。

夹具与 test_integ_runtime 同搭法（force_mock 全链），历史 real 版本
靠直接改落盘 plan 构造（模拟 v4 真过版 + 后续回归版），不调真实 API。
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
V2_TPL = ROOT / "examples" / "execution" / "xiyou_v2_full.yaml"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
BOOT = "TG-BOOTSTRAP-TECH"
TID = "TECH-001"
MAIN_JS = "game/src/main.js"


def _runtime(state_root: Path):
    from execution_plane.server import StandaloneExecutionRuntime

    rt = StandaloneExecutionRuntime(
        {"state_root": str(state_root),
         "execution_templates": [str(V2_TPL)],
         "integration_owner": "execution"},
        base_dir=ROOT, force_mock=True,
    )
    rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
    return rt


def _retweak(version: dict, marker: str) -> None:
    """给版本 main.js 换标记并重算逐文件/版本 sha（构造可区分的历史版）。"""
    from se_contracts.hashing import stable_json_sha256

    declared = {}
    for entry in version["files"]:
        if entry["path"] == MAIN_JS:
            entry["text"] = entry["text"] + f"\n// {marker}\n"
            entry["bytes"] = len(entry["text"].encode("utf-8"))
            entry["sha256"] = hashlib.sha256(
                entry["text"].encode("utf-8")).hexdigest()
        declared[entry["path"]] = entry["sha256"]
    version["sha256"] = stable_json_sha256(declared)


class RestoreFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="se-restore-")
        self.addCleanup(temp.cleanup)
        self.rt = _runtime(Path(temp.name) / "state")
        self.cmd("dispatch", BOOT)
        item = self.item()
        self.cmd("claim", BOOT, task_id=TID,
                 expected_revision=item["state_revision"])
        item = self.item()
        self.cmd("submit", BOOT, task_id=TID,
                 expected_revision=item["state_revision"],
                 generation=item["claim"]["generation"],
                 claim_token=item["claim"]["token"])
        self.assertEqual(self.item()["state"], "APPROVED")
        self.make_history()

    # -- snapshot / command helpers（同 test_integ_runtime ChainFixture） --
    def snapshot(self):
        return self.rt.get_snapshot(PROJECT)

    def group(self):
        return self.snapshot()["groups"][BOOT]

    def item(self):
        return self.group()["items"][TID]

    def cmd(self, action, gid=None, **values):
        body = {"command_id": str(uuid4()), "spec_version": SPEC}
        if gid:
            body["group_id"] = gid
            grp = self.snapshot()["groups"].get(gid)
            if grp:
                body["authorization_id"] = grp["manifest"]["authorization_id"]
                body.setdefault("expected_revision", grp["state_revision"])
                if grp.get("candidate"):
                    body.setdefault("candidate_id",
                                    grp["candidate"]["candidate_id"])
                    body.setdefault("package_sha256",
                                    grp["candidate"]["package_sha256"])
        body.update(values)
        return self.rt.apply_command(PROJECT, action, body)

    def restore(self, **values):
        values.setdefault("task_id", TID)
        values.setdefault("actor", "human_director")
        values.setdefault("audit_id", "audit-restore-1")
        values.setdefault("reason", "revise 回归，回退历史真过版")
        return self.cmd("restore_version", BOOT, **values)

    # -- 落盘 plan 手术：历史 real v1 + 回归 v2 + 组重开 --
    def load_plan(self):
        # sqlite3.Connection's context manager only commits/rolls back; it does
        # not close the handle. On Windows an unclosed handle keeps the DB file
        # locked past TemporaryDirectory cleanup (WinError 32), so close it.
        with closing(sqlite3.connect(self.rt.service.database)) as db:
            row = db.execute(
                "SELECT state FROM execution_plans "
                "WHERE project_id=? AND spec_version=?",
                (PROJECT, SPEC)).fetchone()
        return json.loads(row[0])

    def save_plan(self, plan):
        with closing(sqlite3.connect(self.rt.service.database)) as db:
            db.execute(
                "UPDATE execution_plans SET state=? "
                "WHERE project_id=? AND spec_version=?",
                (json.dumps(plan, ensure_ascii=False), PROJECT, SPEC))
            db.commit()

    def plan_item(self, plan=None):
        plan = plan or self.load_plan()
        return plan["dispatched"][BOOT]["items"][TID]

    def make_history(self):
        plan = self.load_plan()
        group = plan["dispatched"][BOOT]
        item = group["items"][TID]
        good = item["versions"][0]
        _retweak(good, "historical-good-v4")
        good.update(
            verification_mode="real", producer="worker-program-1",
            worker_model="qwen-test", worker_provider="test-provider",
            worker_mode="api")
        good["checks"].append({
            "check_id": "AI.REVIEW.v1", "result": "PASS",
            "detail": "异构验收 AI 核对通过。",
            "evidence": {"provider": "test-provider",
                         "model": "glm-test", "adapter": "api"}})
        regressed = copy.deepcopy(good)
        regressed["version"] = 2
        _retweak(regressed, "revise-regression")
        item["versions"] = [good, regressed]
        # 组重开形态：delivery/candidate 未生效、无待裁决、子项 QUEUED。
        group.update(delivery=None, candidate=None, pending_review=None)
        item.update(state="QUEUED", claim=None)
        self.save_plan(plan)
        self.good_sha = good["sha256"]
        self.regressed_sha = regressed["sha256"]


class TestRestoreVersion(RestoreFixture):
    def test_restore_reopened_old_version(self):
        out = self.restore(source_version=1,
                           source_package_sha256=self.good_sha)
        self.assertFalse(out["replayed"])
        item = self.item()
        self.assertEqual(item["state"], "APPROVED")
        artifact = item["artifact"]
        self.assertEqual(artifact["version"], 3)
        self.assertEqual(artifact["sha256"], self.good_sha)
        self.assertEqual(artifact["verification_mode"], "real")
        self.assertEqual(artifact["worker_model"], "qwen-test")
        self.assertEqual(artifact["worker_provider"], "test-provider")
        restored = artifact["restored_from"]
        self.assertEqual(restored["version"], 1)
        self.assertEqual(restored["artifact_sha256"], self.good_sha)
        self.assertEqual(restored["audit_id"], "audit-restore-1")
        self.assertEqual(restored["review_carried_from_version"], 1)
        self.assertEqual(restored["override_paths"], [])
        checks = {c["check_id"]: c for c in artifact["checks"]}
        self.assertEqual(checks["TECH.L1.v1"]["result"], "PASS")
        self.assertEqual(checks["FILE.MANIFEST.v1"]["result"], "PASS")
        self.assertEqual(checks["AI.REVIEW.v1"]["result"], "PASS")
        self.assertEqual(
            checks["AI.REVIEW.v1"]["evidence"]["carried_from_version"], 1)
        # 新版本文件与源版本逐字一致（落盘 versions 全量比对）。
        versions = self.plan_item()["versions"]
        self.assertEqual(len(versions), 3)
        self.assertEqual(versions[2]["files"], versions[0]["files"])
        self.assertEqual(versions[2]["bindings"], versions[0]["bindings"])
        # 事件留痕。
        events = [e for e in self.group()["timeline"]
                  if e["event_type"] == "artifact_restored"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["source_version"], 1)
        self.assertEqual(events[0]["payload"]["artifact_version"], 3)
        # 之后 candidate 走既有通道。
        self.cmd("candidate", BOOT)
        self.assertIsNotNone(self.group()["candidate"])

    def test_restore_rejected_by_god_unclaimed(self):
        """总合流 QA 打回→三级警告→retryround 后 REJECTED_BY_GOD 可再恢复。

        已被领取时仍拒绝（claim 非空），未领取时恢复成功且走既有
        SUBMITTED→SCREENING→APPROVED 迁移。
        """
        from se_contracts.schemas import OrchestratorError

        plan = self.load_plan()
        item = self.plan_item(plan)
        item.update(state="REJECTED_BY_GOD",
                    claim={"generation": 99, "token": "held",
                           "expires_at": 9999999999})
        self.save_plan(plan)
        with self.assertRaises(OrchestratorError) as ctx:
            self.restore(source_version=1)
        self.assertEqual(ctx.exception.details["reason"],
                         "restore_item_not_queued")
        self.assertEqual(ctx.exception.details["item_state"],
                         "REJECTED_BY_GOD")
        self.assertTrue(ctx.exception.details["has_claim"])
        self.assertEqual(len(self.plan_item()["versions"]), 2)

        plan = self.load_plan()
        self.plan_item(plan).update(state="REJECTED_BY_GOD", claim=None)
        self.save_plan(plan)
        out = self.restore(source_version=1,
                           source_package_sha256=self.good_sha)
        self.assertFalse(out["replayed"])
        item = self.item()
        self.assertEqual(item["state"], "APPROVED")
        self.assertIsNone(item.get("claim"))
        artifact = item["artifact"]
        self.assertEqual(artifact["version"], 3)
        self.assertEqual(artifact["sha256"], self.good_sha)
        self.assertEqual(artifact["verification_mode"], "real")
        self.assertEqual(artifact["restored_from"]["version"], 1)
        versions = self.plan_item()["versions"]
        self.assertEqual(len(versions), 3)
        self.assertEqual(versions[2]["files"], versions[0]["files"])
        events = [e for e in self.group()["timeline"]
                  if e["event_type"] == "artifact_restored"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["artifact_version"], 3)
        # 之后 candidate 走既有通道。
        self.cmd("candidate", BOOT)
        self.assertIsNotNone(self.group()["candidate"])

    def test_restore_by_sha_only_and_rigid_pending_god(self):
        plan = self.load_plan()
        self.plan_item(plan)["rigidity"] = "RIGID"
        self.save_plan(plan)
        self.restore(source_package_sha256=self.good_sha)
        item = self.item()
        self.assertEqual(item["state"], "PENDING_GOD")
        artifact = item["artifact"]
        self.cmd("approve", BOOT, task_id=TID,
                 expected_revision=item["state_revision"],
                 artifact_version=artifact["version"],
                 sha256=artifact["sha256"])
        self.assertEqual(self.item()["state"], "APPROVED")

    def test_restore_rejected_while_delivery_or_candidate_active(self):
        from se_contracts.schemas import OrchestratorError

        for patch in ({"delivery": {"status": "MILESTONE_ACTIVE"}},
                      {"candidate": {"candidate_id": "c1",
                                     "package_sha256": "0" * 64,
                                     "items": {}, "bindings": []}}):
            plan = self.load_plan()
            group = plan["dispatched"][BOOT]
            group.update(delivery=None, candidate=None)
            group.update(patch)
            self.save_plan(plan)
            with self.assertRaises(OrchestratorError) as ctx:
                self.restore(source_version=1)
            self.assertEqual(ctx.exception.details["reason"],
                             "restore_group_not_reopened")
            self.assertEqual(len(self.plan_item()["versions"]), 2)
            self.assertEqual(self.item()["state"], "QUEUED")

    def test_restore_source_not_found_mismatch_and_missing(self):
        from se_contracts.schemas import OrchestratorError

        cases = [
            ({"source_version": 99}, "restore_source_not_found"),
            ({"source_package_sha256": "0" * 64},
             "restore_source_not_found"),
            ({"source_version": 1,
              "source_package_sha256": self.regressed_sha},
             "restore_source_mismatch"),
            ({}, "restore_source_missing"),
        ]
        for values, reason in cases:
            with self.assertRaises(OrchestratorError) as ctx:
                self.restore(**values)
            self.assertEqual(ctx.exception.details["reason"], reason, values)
        self.assertEqual(len(self.plan_item()["versions"]), 2)
        self.assertEqual(self.item()["state"], "QUEUED")

    def test_restore_mock_source_rejected(self):
        from se_contracts.schemas import OrchestratorError

        plan = self.load_plan()
        self.plan_item(plan)["versions"][0]["verification_mode"] = "mock"
        self.save_plan(plan)
        with self.assertRaises(OrchestratorError) as ctx:
            self.restore(source_version=1)
        self.assertEqual(ctx.exception.details["reason"],
                         "restore_source_not_real")
        self.assertEqual(len(self.plan_item()["versions"]), 2)

    def test_restore_command_id_replay_idempotent(self):
        from se_contracts.schemas import OrchestratorError

        grp = self.group()
        body = {
            "command_id": str(uuid4()), "spec_version": SPEC,
            "group_id": BOOT, "task_id": TID,
            "authorization_id": grp["manifest"]["authorization_id"],
            "expected_revision": grp["state_revision"],
            "source_version": 1, "actor": "human_director",
            "audit_id": "audit-restore-replay", "reason": "回退真过版",
        }
        out = self.rt.apply_command(PROJECT, "restore_version", dict(body))
        self.assertFalse(out["replayed"])
        self.assertEqual(len(self.plan_item()["versions"]), 3)
        # 同号同 body 重放 no-op（expected_revision 已过期也不报错）。
        out = self.rt.apply_command(PROJECT, "restore_version", dict(body))
        self.assertTrue(out["replayed"])
        self.assertEqual(len(self.plan_item()["versions"]), 3)
        self.assertEqual(self.item()["artifact"]["version"], 3)
        # 同号异 body 仍被框架拒绝。
        with self.assertRaises(OrchestratorError):
            self.rt.apply_command(
                PROJECT, "restore_version",
                {**body, "reason": "换个说法"})

    def test_restore_file_overrides(self):
        from se_contracts.schemas import OrchestratorError

        # override 不存在路径被拒，不落新版本。
        with self.assertRaises(OrchestratorError) as ctx:
            self.restore(
                source_version=1,
                file_overrides={
                    "game/tests/integration/nope.mjs": "console.log(95);\n"})
        self.assertEqual(ctx.exception.details["reason"],
                         "restore_override_path_invalid")
        self.assertEqual(len(self.plan_item()["versions"]), 2)

        source_files = {f["path"]: f
                        for f in self.plan_item()["versions"][0]["files"]}
        fixed = source_files[MAIN_JS]["text"].replace(
            "historical-good-v4", "historical-good-v4 override-fix-95")
        self.restore(source_version=1, file_overrides={MAIN_JS: fixed})
        item = self.item()
        self.assertEqual(item["state"], "APPROVED")
        artifact = item["artifact"]
        self.assertEqual(artifact["version"], 3)
        self.assertNotEqual(artifact["sha256"], self.good_sha)
        self.assertEqual(artifact["verification_mode"], "real")
        versions = self.plan_item()["versions"]
        new_files = {f["path"]: f for f in versions[2]["files"]}
        self.assertEqual(new_files[MAIN_JS]["text"], fixed)
        for path, entry in source_files.items():
            if path != MAIN_JS:
                self.assertEqual(new_files[path], entry, path)
        restored = artifact["restored_from"]
        self.assertEqual(restored["override_paths"], [MAIN_JS])
        self.assertEqual(len(restored["overrides"]), 1)
        record = restored["overrides"][0]
        self.assertEqual(record["path"], MAIN_JS)
        self.assertEqual(record["before_sha256"],
                         source_files[MAIN_JS]["sha256"])
        self.assertEqual(record["after_sha256"],
                         new_files[MAIN_JS]["sha256"])
        self.assertNotEqual(record["before_sha256"],
                            record["after_sha256"])
        checks = {c["check_id"]: c for c in artifact["checks"]}
        self.assertTrue(all(c["result"] == "PASS"
                            for c in checks.values()))

    def test_restore_deterministic_check_failure_rejected(self):
        from se_contracts.schemas import OrchestratorError

        # override 把入口改成空壳：真实口径 L1 必 FAIL，整单拒绝。
        with self.assertRaises(OrchestratorError) as ctx:
            self.restore(source_version=1,
                         file_overrides={MAIN_JS: "// tiny\n"})
        self.assertEqual(ctx.exception.details["reason"],
                         "restore_checks_failed")
        failed_ids = [c["check_id"]
                      for c in ctx.exception.details["failed_checks"]]
        self.assertIn("TECH.L1.v1", failed_ids)
        self.assertEqual(len(self.plan_item()["versions"]), 2)
        self.assertEqual(self.item()["state"], "QUEUED")


if __name__ == "__main__":
    unittest.main()

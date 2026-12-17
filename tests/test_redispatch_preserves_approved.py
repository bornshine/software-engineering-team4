"""Regression tests for L3 re-dispatch reusing unaffected APPROVED items.

Covers:
1. First dispatch still queues every item.
2. Group re-dispatch after G2 REWORK_TASK preserves APPROVED items/artifact/checks/
   feedback/retry counters, re-queues only the rework target, and supersedes old auth.
3. REWORK_TASK invalidates the target and its downstream intra-group dependents while
   unrelated APPROVED items are retained.
4. E8 TECH_REJECTED per-task failure reworks only the failed item and its downstream;
   unrelated APPROVED items are retained. Group-level failures conservatively rework all.
"""

from __future__ import annotations

import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from execution_plane import StandaloneExecutionRuntime
from execution_plane.service import ExecutionService
from se_contracts.hashing import stable_json_sha256

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"
GROUP = "TG-REUSE-M01"
TIDS = ("SYS-001", "ART-001", "AUD-001")

TEMPLATE_INDEPENDENT = """\
schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-REUSE-M01
    group_kind: production
    checkpoint: TG-REUSE-M01-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
      - {task_id: ART-001, rigidity: AUTO}
      - {task_id: AUD-001, rigidity: AUTO}
"""

TEMPLATE_DEPENDENT = """\
schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-REUSE-M01
    group_kind: production
    checkpoint: TG-REUSE-M01-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
      - {task_id: ART-001, rigidity: AUTO, depends_on: [SYS-001]}
      - {task_id: AUD-001, rigidity: AUTO}
"""


def _approved_item(task_id: str, *, retries: int = 0, feedback=None) -> dict:
    return {
        "state": "APPROVED",
        "state_revision": 2,
        "generation": 1,
        "claim": None,
        "autorun_retry_count": retries,
        "feedback": list(feedback or []),
        "versions": [
            {
                "artifact_id": task_id,
                "version": 1,
                "sha256": f"sha-{task_id}",
                "files": [{"path": f"mock/{task_id}.txt", "sha256": f"f-{task_id}", "bytes": 1}],
                "bindings": [],
                "checks": [{"check_id": "L1.TEST", "result": "PASS", "detail": "ok"}],
                "created_at": "2026-12-17T00:00:00Z",
                "producer": "test",
                "verification_mode": "mock",
            }
        ],
    }


class TestRedispatchPreservesApproved(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_redispatch_reuse_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _setup(self, template: str):
        tpl_path = self.root / "template.yaml"
        tpl_path.write_text(template, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.root / "l3_state"),
                "execution_templates": [str(tpl_path)],
                "execution_http_bridge": True,
            },
            base_dir=ROOT,
            force_mock=False,
        )
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", selection_source="test")
        # Isolate these tasks from TECH-001 so the production group can be dispatched directly.
        for tid in TIDS:
            session.tasks[tid] = session.tasks[tid].model_copy(update={"depends_on": []})
        bundle = rt._bundles[PROJECT]
        key = (PROJECT, SPEC)
        with closing(rt.service._connect()) as db, db:
            draft = rt.service._draft(session, bundle)
            plan = {**draft, "dispatched": {}}
            rt.service._save(db, key, plan)
        return rt, session, bundle, plan["revision_seq"], key

    def _send(self, rt, session, bundle, event_type, payload, attachment, seq):
        event = {
            "event_id": str(uuid4()),
            "event_type": event_type,
            "interface_version": "exec-v2",
            "source": "orchestrator",
            "project_id": PROJECT,
            "spec_version": SPEC,
            "emitted_at": "2026-12-17T00:00:00Z",
            "emitted_by": "orchestrator",
            "payload": payload,
        }
        key = (session.project_id, session.spec_version)
        digest = stable_json_sha256({"seq": seq, "event": event, "attachment": attachment})
        with closing(rt.service._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rt.service._receive_remote(db, key, session, bundle, seq, event, attachment, digest)
                db.commit()
            except Exception:
                db.rollback()
                raise
        return event

    def _grant(self, session, guidance=None):
        contexts = {}
        for tid in TIDS:
            ctx = {"task_id": tid}
            if guidance is not None:
                ctx["guidance_notes"] = list(guidance.get(tid, []))
            contexts[tid] = ctx
        return {
            "handoff_dir": str(FIXTURE),
            "engine_plugin_id": "html5-web",
            "engine_selection_source": "test",
            "baseline": "test-baseline",
            "head_commit": "0" * 40,
            "tech_commit": "0" * 40,
            "external_tasks": {},
            "write_scopes": {tid: list(session.tasks[tid].writable_paths) for tid in TIDS},
            "task_contexts": contexts,
        }

    def _dispatch(self, rt, session, bundle, revision_seq, seq, guidance=None):
        authorization_id = str(uuid4())
        self._send(
            rt,
            session,
            bundle,
            "group_dispatched",
            {
                "group_id": GROUP,
                "group_kind": "production",
                "authorization_id": authorization_id,
                "revision_seq": revision_seq,
            },
            self._grant(session, guidance=guidance),
            seq,
        )
        return authorization_id

    def _mutate_plan(self, rt, key, mutate):
        with closing(rt.service._connect()) as db, db:
            plan = rt.service._load(db, key)
            mutate(plan)
            rt.service._save(db, key, plan)

    def _stored_group(self, rt, key):
        with closing(rt.service._connect()) as db:
            return rt.service._load(db, key)["dispatched"][GROUP]

    def test_redispatch_preserves_approved_and_requeues_rework_target(self) -> None:
        rt, session, bundle, revision_seq, key = self._setup(TEMPLATE_INDEPENDENT)
        auth1 = self._dispatch(rt, session, bundle, revision_seq, 1)

        snap1 = rt.get_snapshot(PROJECT)["groups"][GROUP]
        self.assertEqual({tid: item["state"] for tid, item in snap1["items"].items()},
                         {tid: "QUEUED" for tid in TIDS})

        def _approve_two(plan):
            group = plan["dispatched"][GROUP]
            for tid in ("SYS-001", "ART-001"):
                group["items"][tid].update(
                    _approved_item(tid, retries=2, feedback=[f"{tid} 已批准反馈"])
                )

        self._mutate_plan(rt, key, _approve_two)
        self._send(
            rt,
            session,
            bundle,
            "execution_control",
            {"action": "REWORK_TASK", "reason": "音频缺陷返工", "target_task_ids": ["AUD-001"]},
            {},
            2,
        )
        before = rt.get_snapshot(PROJECT)["groups"][GROUP]
        self.assertEqual(before["items"]["AUD-001"]["state"], "REJECTED_BY_GOD")

        auth2 = self._dispatch(rt, session, bundle, revision_seq, 3)
        snap2 = rt.get_snapshot(PROJECT)["groups"][GROUP]
        for tid in ("SYS-001", "ART-001"):
            item = snap2["items"][tid]
            self.assertEqual(item["state"], "APPROVED", tid)
            self.assertFalse(item["can_claim"], tid)
            self.assertEqual(item["artifact"]["checks"],
                             [{"check_id": "L1.TEST", "result": "PASS", "detail": "ok"}])
            self.assertIn(f"{tid} 已批准反馈", item["feedback"])
            self.assertEqual(item["autorun_retry_count"], 2)
        aud = snap2["items"]["AUD-001"]
        self.assertEqual(aud["state"], "QUEUED")
        self.assertTrue(aud["can_claim"])
        self.assertEqual(snap2["manifest"]["authorization_id"], auth2)
        self.assertEqual(snap2["authorization_epoch"], 2)
        self.assertEqual(snap2["superseded_authorizations"], [auth1])

        stored = self._stored_group(rt, key)
        for tid in ("SYS-001", "ART-001"):
            item = stored["items"][tid]
            self.assertEqual(item["state"], "APPROVED", tid)
            self.assertIsNone(item["claim"], tid)
            self.assertEqual(len(item["versions"]), 1)
            self.assertEqual(item["versions"][-1]["checks"][0]["check_id"], "L1.TEST")
            self.assertEqual(item["versions"][-1]["sha256"], f"sha-{tid}")

    def test_rework_task_invalidates_target_and_downstream_but_keeps_unrelated_approved(self) -> None:
        rt, session, bundle, revision_seq, key = self._setup(TEMPLATE_DEPENDENT)
        self._dispatch(rt, session, bundle, revision_seq, 1)

        def _approve_all(plan):
            group = plan["dispatched"][GROUP]
            for tid in TIDS:
                group["items"][tid].update(
                    _approved_item(tid, feedback=[f"{tid} 批准记录"])
                )

        self._mutate_plan(rt, key, _approve_all)
        self._send(
            rt,
            session,
            bundle,
            "execution_control",
            {"action": "REWORK_TASK", "reason": "系统逻辑返工", "target_task_ids": ["SYS-001"]},
            {},
            2,
        )
        before = self._stored_group(rt, key)
        self.assertEqual(before["items"]["SYS-001"]["state"], "REJECTED_BY_GOD")
        self.assertEqual(before["items"]["ART-001"]["state"], "QUEUED")
        self.assertIsNone(before["items"]["ART-001"]["claim"])
        self.assertEqual(before["items"]["AUD-001"]["state"], "APPROVED")

        self._dispatch(rt, session, bundle, revision_seq, 3)
        snap = rt.get_snapshot(PROJECT)["groups"][GROUP]
        self.assertEqual(snap["items"]["SYS-001"]["state"], "QUEUED")
        self.assertTrue(snap["items"]["SYS-001"]["can_claim"])
        self.assertIn("系统逻辑返工", snap["items"]["SYS-001"]["feedback"])
        self.assertEqual(snap["items"]["ART-001"]["state"], "QUEUED")
        self.assertFalse(snap["items"]["ART-001"]["can_claim"])
        aud = snap["items"]["AUD-001"]
        self.assertEqual(aud["state"], "APPROVED")
        self.assertFalse(aud["can_claim"])
        self.assertEqual(aud["artifact"]["checks"][0]["result"], "PASS")
        self.assertIn("AUD-001 批准记录", aud["feedback"])
        stored = self._stored_group(rt, key)
        self.assertEqual(len(stored["items"]["AUD-001"]["versions"]), 1)
        self.assertEqual(stored["items"]["AUD-001"]["state"], "APPROVED")

    def test_e8_failure_reworks_only_affected_task_and_downstream(self) -> None:
        rt, session, bundle, revision_seq, key = self._setup(TEMPLATE_DEPENDENT)
        self._dispatch(rt, session, bundle, revision_seq, 1)

        def _approve_and_reject(plan):
            group = plan["dispatched"][GROUP]
            for tid in TIDS:
                group["items"][tid].update(_approved_item(tid))
            group["delivery"] = {
                "status": "TECH_REJECTED",
                "failure": {
                    "code": "E8_L1_FAILED",
                    "detail": "[SYS-001] SYS-001 缺少入口文件",
                    "evidence": {
                        "l1": {
                            "SYS-001": {
                                "passed": False,
                                "failed_checks": ["SYS-001 缺少入口文件"],
                            }
                        }
                    },
                },
            }

        self._mutate_plan(rt, key, _approve_and_reject)
        self._dispatch(rt, session, bundle, revision_seq, 3)
        snap = rt.get_snapshot(PROJECT)["groups"][GROUP]
        sys_item = snap["items"]["SYS-001"]
        self.assertEqual(sys_item["state"], "QUEUED")
        self.assertTrue(any("E8_L1_FAILED" in fb and "缺少入口文件" in fb
                            for fb in sys_item["feedback"]), sys_item["feedback"])
        # Downstream dependent is invalidated by the E8 failure rework.
        self.assertEqual(snap["items"]["ART-001"]["state"], "QUEUED")
        # Unrelated APPROVED item is retained verbatim.
        aud = snap["items"]["AUD-001"]
        self.assertEqual(aud["state"], "APPROVED")
        self.assertFalse(aud["can_claim"])
        self.assertEqual(aud["artifact"]["checks"][0]["check_id"], "L1.TEST")
        self.assertFalse(any("E8" in fb for fb in aud["feedback"]))
        stored = self._stored_group(rt, key)
        self.assertEqual(stored["items"]["AUD-001"]["state"], "APPROVED")
        self.assertEqual(len(stored["items"]["AUD-001"]["versions"]), 1)

    def test_e8_group_level_failure_conservatively_reworks_all_items(self) -> None:
        old_group = {
            "manifest": {"authorization_id": "auth-old"},
            "items": {
                tid: {
                    "task_id": tid,
                    "source_task_id": tid,
                    "state": "APPROVED",
                    "state_revision": 2,
                    "feedback": ["old"],
                    "versions": _approved_item(tid)["versions"],
                }
                for tid in TIDS
            },
            "delivery": {
                "status": "TECH_REJECTED",
                "failure": {
                    "code": "E8_BUILD_FAILED",
                    "detail": "构建/冒烟失败",
                    "evidence": {"build_smoke": {"detail": "构建/冒烟失败: exit 1"}},
                },
            },
        }

        def _new_group():
            return {
                "manifest": {"authorization_id": "auth-new"},
                "items": {
                    tid: {
                        "task_id": tid,
                        "source_task_id": tid,
                        "state": "QUEUED",
                        "state_revision": 0,
                        "feedback": [],
                        "versions": [],
                    }
                    for tid in TIDS
                },
            }

        new_group = _new_group()
        ExecutionService._apply_rework_carryover(new_group, old_group)
        for tid in TIDS:
            item = new_group["items"][tid]
            self.assertEqual(item["state"], "QUEUED", tid)
            self.assertTrue(any("E8_BUILD_FAILED" in fb for fb in item["feedback"]), item["feedback"])
            self.assertEqual(item["autorun_retry_count"], 0)

    def test_revoke_spec_after_cancel_running_allows_redispatch_with_current_guidance(self) -> None:
        rt, session, bundle, revision_seq, key = self._setup(TEMPLATE_INDEPENDENT)
        old_guidance = {
            "SYS-001": ["旧轮 guidance SYS"],
            "ART-001": ["旧轮 guidance ART"],
            "AUD-001": ["旧轮 guidance AUD"],
        }
        auth1 = self._dispatch(rt, session, bundle, revision_seq, 1, guidance=old_guidance)

        def _approve_and_start(plan):
            group = plan["dispatched"][GROUP]
            for tid in ("SYS-001", "ART-001"):
                group["items"][tid].update(
                    _approved_item(tid, retries=2, feedback=[f"{tid} 已批准反馈"])
                )
            aud = group["items"]["AUD-001"]
            aud["state"] = "EXECUTING"
            aud["claim"] = {"generation": 1, "token": "tok-old", "expires_at": 9999999999.0}

        self._mutate_plan(rt, key, _approve_and_start)
        # L2 cancel_running emits E1_CONTROL(REVOKE_SPEC).
        self._send(
            rt,
            session,
            bundle,
            "execution_control",
            {"action": "REVOKE_SPEC", "reason": "取消所有在途执行任务"},
            {},
            2,
        )
        revoked = self._stored_group(rt, key)
        self.assertTrue(revoked.get("revoke_requested"))
        self.assertEqual(revoked["items"]["AUD-001"]["state"], "QUEUED")
        self.assertIsNone(revoked["items"]["AUD-001"]["claim"])
        self.assertEqual(revoked["items"]["SYS-001"]["state"], "APPROVED")
        self.assertEqual(revoked["items"]["ART-001"]["state"], "APPROVED")
        self.assertTrue(ExecutionService._redispatchable_group(revoked))

        new_guidance = {
            "SYS-001": ["本轮 guidance SYS：只改 SYS-001"],
            "ART-001": ["本轮 guidance ART"],
            "AUD-001": ["本轮 guidance AUD：先补缺失导出"],
        }
        # Must be accepted (HTTP 200 semantics) instead of 409 ERR_EXEC_CONFLICT.
        auth2 = self._dispatch(rt, session, bundle, revision_seq, 3, guidance=new_guidance)
        snap = rt.get_snapshot(PROJECT)["groups"][GROUP]
        self.assertEqual(snap["manifest"]["authorization_id"], auth2)
        self.assertEqual(snap["authorization_epoch"], 2)
        self.assertEqual(snap["superseded_authorizations"], [auth1])

        # APPROVED items keep their artifacts/checks/feedback/retry counters.
        for tid in ("SYS-001", "ART-001"):
            item = snap["items"][tid]
            self.assertEqual(item["state"], "APPROVED", tid)
            self.assertFalse(item["can_claim"], tid)
            self.assertEqual(item["artifact"]["checks"],
                             [{"check_id": "L1.TEST", "result": "PASS", "detail": "ok"}])
            self.assertIn(f"{tid} 已批准反馈", item["feedback"])
            self.assertEqual(item["autorun_retry_count"], 2)
        aud = snap["items"]["AUD-001"]
        self.assertEqual(aud["state"], "QUEUED")
        self.assertTrue(aud["can_claim"])
        # Current-round attachment guidance replaces stale item guidance.
        for tid, expected in new_guidance.items():
            item = snap["items"][tid]
            self.assertEqual(item["guidance_notes"], expected, tid)
            for stale in old_guidance[tid]:
                self.assertNotIn(stale, item["guidance_notes"])
            self.assertIn(expected[0], item["feedback"])


if __name__ == "__main__":
    unittest.main()

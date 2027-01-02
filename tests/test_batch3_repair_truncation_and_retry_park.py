"""Batch 3 regression tests:
- 3.1 REPAIR.PATCH.v1 union scope authorization, concrete invalid_patch sub-reasons,
      and format-correction retry headroom under default max_calls=4.
- 3.2 output_truncated dynamic budget bump to 32768 + compact retry + cap at 1 retry,
      and generic incremental rework carry-forward for multi-file SYS/ART.
- 3.3 retry-exhausted persistent parking to WAITING_DISPOSITION(kind='retry_exhausted'),
      _is_dispatched_group_runnable exclusion, snapshot autorun_max_item_retries exposure,
      and human unpark contract preservation.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from se_contracts.budget import BudgetGuard
from se_contracts.hashing import stable_json_sha256
from se_contracts.schemas import OrchestratorError, TaskKind

from execution_plane._service_produce import (
    _merge_incremental_rework_files,
    _supports_incremental_rework,
)
from execution_plane.ai import (
    Calls,
    Producer,
    RepairPatchRejected,
    apply_repair_patch,
)
from execution_plane.repair import (
    localize_repair_scope,
    normalize_repair_policy,
    repair_budget_stop,
    repair_failure_check,
)
from execution_plane.server import (
    StandaloneExecutionRuntime,
    _is_dispatched_group_runnable,
    _is_item_retry_exhausted,
)
from tests.test_execution_ai import SseResponse

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"


def _content_sse(text: str, finish_reason: str = "stop") -> list[bytes]:
    chunk = json.dumps(
        {"choices": [{"delta": {"content": text}, "finish_reason": None}]},
        ensure_ascii=False,
    ).encode("utf-8")
    done = json.dumps(
        {"choices": [{"delta": {}, "finish_reason": finish_reason}]},
        ensure_ascii=False,
    ).encode("utf-8")
    return [b"data: " + chunk + b"\n", b"data: " + done + b"\n", b"data: [DONE]\n"]


class TestBatch3RepairScopeSubReasonsAndHeadroom(unittest.TestCase):
    def test_localize_repair_scope_unions_target_files_and_text_hits_within_write_scope(self) -> None:
        files = [
            {"path": "game/src/systems/sys-001/sys-001_system.json"},
            {"path": "game/src/systems/sys-001/sys-001.test.ts"},
            {"path": "game/src/systems/sys-001/README.md"},
        ]
        checks = [
            {
                "check_id": "SYS.L1.v1",
                "result": "FAIL",
                "detail": (
                    "SYS.TEST.EXECUTION_FAILED: game/src/systems/sys-001/sys-001.test.ts failed assertion; "
                    "also mentioned out-of-scope game/src/main.js"
                ),
                "evidence": {
                    "target_files": ["game/src/systems/sys-001/sys-001_system.json"],
                    "failed_checks": [
                        {
                            "check_id": "SYS.TEST.EXECUTION",
                            "detail": "Error in game/src/systems/sys-001/sys-001.test.ts: expected 3 got 1",
                        }
                    ],
                },
            }
        ]
        scope = localize_repair_scope(files, checks, max_files=3)
        self.assertIsNone(scope["stop_reason"])
        self.assertEqual(
            scope["authorized_files"],
            [
                "game/src/systems/sys-001/sys-001_system.json",
                "game/src/systems/sys-001/sys-001.test.ts",
            ],
        )
        self.assertNotIn("game/src/main.js", scope["authorized_files"])

    def test_apply_repair_patch_and_failure_check_expose_concrete_sub_reasons(self) -> None:
        content = '{"ok": true}\n'
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        current_files = [
            {
                "path": "game/src/systems/sys-001/sys-001_system.json",
                "sha256": sha,
                "text": content,
            }
        ]
        base_artifact_sha = stable_json_sha256({f["path"]: f["sha256"] for f in current_files})
        opts = dict(
            base_artifact_sha256=base_artifact_sha,
            authorized_files=["game/src/systems/sys-001/sys-001_system.json"],
            write_scope=["game/src/systems/sys-001/"],
            max_patch_chars=50000,
            max_files=3,
        )

        with self.assertRaises(RepairPatchRejected) as ctx1:
            apply_repair_patch(
                {
                    "base_artifact_sha256": base_artifact_sha,
                    "files": [{"path": "game/src/systems/sys-001/sys-001_system.json", "content": "{}"}],
                },
                current_files,
                **opts,
            )
        self.assertEqual(ctx1.exception.reason, "invalid_patch")
        self.assertTrue(
            any(v.get("reason") == "returned_files_instead_of_patches" for v in ctx1.exception.violations)
        )

        audit1 = {
            "rounds": [
                {
                    "round": 1,
                    "outcome": "rejected",
                    "stop_reason": ctx1.exception.reason,
                    "detail": ctx1.exception.message,
                    "violations": ctx1.exception.violations,
                }
            ],
            "calls": {"total": 4},
        }
        chk1 = repair_failure_check(audit1, "invalid_patch")
        self.assertEqual(chk1["result"], "FAIL")
        self.assertIn("returned_files_instead_of_patches", chk1["detail"])
        self.assertIn("returned_files_instead_of_patches", chk1["evidence"]["sub_reasons"])
        self.assertIn("files", chk1["detail"])

        with self.assertRaises(RepairPatchRejected) as ctx2:
            apply_repair_patch(
                {
                    "base_artifact_sha256": base_artifact_sha,
                    "patches": [
                        {
                            "path": "game/src/systems/sys-001/sys-001_system.json",
                            "base_sha256": sha,
                            "content": content,
                        }
                    ],
                },
                current_files,
                **opts,
            )
        self.assertEqual(ctx2.exception.reason, "invalid_patch")
        self.assertTrue(any(v.get("reason") == "unchanged_content" for v in ctx2.exception.violations))
        audit2 = {
            "rounds": [
                {
                    "round": 1,
                    "outcome": "rejected",
                    "stop_reason": ctx2.exception.reason,
                    "detail": ctx2.exception.message,
                    "violations": ctx2.exception.violations,
                }
            ],
            "calls": {"total": 4},
        }
        chk2 = repair_failure_check(audit2, "invalid_patch")
        self.assertIn("unchanged_content", chk2["detail"])
        self.assertIn("unchanged_content", chk2["evidence"]["sub_reasons"])

    def test_format_correction_headroom_not_killed_by_default_max_calls_4(self) -> None:
        policy = normalize_repair_policy(None)  # max_calls=4
        budget = {"per_attempt_call_cap": 12}
        # 1 producer + 1 live reviewer + 1 failed patch = 3 used; next round_cost=2 (repair + re-review).
        # Normal round would hit 3+2 > 4 -> budget_exceeded; format_correction grants +1 headroom -> allowed.
        self.assertEqual(
            repair_budget_stop(policy, budget, logical_used=3, actual_used=3, round_cost=2, format_correction=False),
            "budget_exceeded",
        )
        self.assertIsNone(
            repair_budget_stop(policy, budget, logical_used=3, actual_used=3, round_cost=2, format_correction=True),
        )
        # Hard per_attempt_call_cap still respected even with format_correction=True.
        self.assertEqual(
            repair_budget_stop(
                policy,
                {"per_attempt_call_cap": 4},
                logical_used=3,
                actual_used=3,
                round_cost=2,
                format_correction=True,
            ),
            "budget_exceeded",
        )

    def test_produce_invalid_patch_format_correction_succeeds_under_default_max_calls_4(self) -> None:
        from tests.test_v64_l3_repair_turn import (
            WEB_FILES,
            _RepairFakeCalls,
            _declared,
            _repaired_css,
            TestProduceRepairRound,
        )

        base = _declared(WEB_FILES)
        seen_prompts: list[str] = []
        seen_contexts: list[dict] = []

        def _patch_fn(context, index):
            seen_contexts.append(context)
            if len(seen_contexts) == 1:
                # Misnamed top-level key: "files" instead of "patches" -> invalid_patch.
                return {
                    "base_artifact_sha256": context["base_artifact_sha256"],
                    "files": [
                        {
                            "path": "game/styles.css",
                            "content": _repaired_css(WEB_FILES["game/styles.css"]),
                        }
                    ],
                }
            # Correction retry returns valid REPAIR.PATCH.v1 patches array.
            return {
                "base_artifact_sha256": context["base_artifact_sha256"],
                "patches": [
                    {
                        "path": "game/styles.css",
                        "base_sha256": base["game/styles.css"],
                        "content": _repaired_css(WEB_FILES["game/styles.css"]),
                    }
                ],
                "reason": "改用 patches 数组修复样式。",
            }

        class _CapturingRepairCalls(_RepairFakeCalls):
            def call(self, spec, instructions, context):
                if isinstance(context, dict) and "base_artifact_sha256" in context:
                    seen_prompts.append(instructions)
                return super().call(spec, instructions, context)

        calls = _CapturingRepairCalls(patch=_patch_fn)
        with tempfile.TemporaryDirectory(prefix="se-batch3-repair-") as tmp:
            helper = TestProduceRepairRound()
            helper.root = Path(tmp)
            _rt, _session, artifact = helper._produce(calls, repair={"enabled": True})
            self.addCleanup(_rt.close)
        self.assertEqual(calls.kinds, ["produce", "review", "repair", "repair", "review"])
        self.assertEqual(artifact["repair"]["outcome"], "repaired")
        self.assertTrue(artifact["repair"]["rounds"][0].get("correction_retried"))
        self.assertIn("files", seen_prompts[-1])
        self.assertIn("patches", seen_prompts[-1])
        self.assertEqual(
            seen_contexts[-1]["patch_correction"]["returned_keys"],
            ["base_artifact_sha256", "files"],
        )


class TestBatch3TruncationRecoveryAndIncrementalRework(unittest.TestCase):
    def test_call_api_bumps_max_tokens_and_retries_once_on_content_truncation(self) -> None:
        seen_payloads: list[dict] = []

        def _fake_open(req, timeout=None):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            if len(seen_payloads) == 1:
                return SseResponse(
                    _content_sse('{"files":[{"path":"a.json","content":"partial', finish_reason="length")
                )
            return SseResponse(
                _content_sse('{"files":[{"path":"a.json","content":"{}"}]}', finish_reason="stop")
            )

        opener = Mock()
        opener.open.side_effect = _fake_open
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Producer(
            id="sys-1",
            discipline="system",
            provider="compatible",
            model="deepseek-chat",
            api_base="http://127.0.0.1:9999/v1",
            api_key_env="SE_TEST_UNUSED_KEY",
            max_attempts=3,
        )
        with patch.dict("os.environ", {"SE_TEST_UNUSED_KEY": "sk-test"}):
            out = client.call(spec, "Return JSON.", {"task": "SYS-001"})
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual(seen_payloads[0]["max_tokens"], 16384)
        self.assertEqual(seen_payloads[1]["max_tokens"], 32768)
        self.assertIn("【输出截断紧凑恢复指令】", seen_payloads[1]["messages"][-1]["content"])
        self.assertEqual(out, {"files": [{"path": "a.json", "content": "{}"}]})

    def test_call_api_stops_after_single_truncation_retry_if_still_truncated(self) -> None:
        seen_payloads: list[dict] = []

        def _fake_open(req, timeout=None):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            return SseResponse(
                _content_sse('{"files":[{"path":"a.json","content":"still_cut', finish_reason="length")
            )

        opener = Mock()
        opener.open.side_effect = _fake_open
        client = Calls(BudgetGuard({}), opener=opener)
        spec = Producer(
            id="sys-1",
            discipline="system",
            provider="compatible",
            model="deepseek-chat",
            api_base="http://127.0.0.1:9999/v1",
            api_key_env="SE_TEST_UNUSED_KEY",
            max_attempts=3,
        )
        with patch.dict("os.environ", {"SE_TEST_UNUSED_KEY": "sk-test"}):
            with self.assertRaises(OrchestratorError) as raised:
                client.call(spec, "Return JSON.", {"task": "SYS-001"})
        self.assertEqual(raised.exception.code, "ERR_EXEC_AI_RESPONSE")
        self.assertEqual(raised.exception.details["reason"], "output_truncated")
        # Attempt 1 (16384) + single bumped retry (32768) = 2 calls max, never burns attempt 3.
        self.assertEqual(opener.open.call_count, 2)
        self.assertEqual(seen_payloads[0]["max_tokens"], 16384)
        self.assertEqual(seen_payloads[1]["max_tokens"], 32768)

    def test_generic_incremental_rework_supports_multifile_sys_and_carries_unchanged(self) -> None:
        prev_files = [
            {"path": "game/src/systems/sys-001/sys-001_system.json", "text": '{"v":1}\n'},
            {"path": "game/src/systems/sys-001/sys-001.test.ts", "text": "console.log('test');\n"},
            {"path": "game/src/outside.js", "text": "should_not_carry\n"},
        ]
        item = {
            "write_scope": ["game/src/systems/sys-001/"],
            "versions": [{"version": 1, "files": prev_files}],
            "claim": {},
        }
        self.assertTrue(_supports_incremental_rework(TaskKind.SYS, False, item))
        self.assertTrue(_supports_incremental_rework(TaskKind.ART, False, item))
        self.assertFalse(
            _supports_incremental_rework(
                TaskKind.SYS, False, {**item, "claim": {"strategy": "rebuild_sys"}}
            )
        )
        merged = _merge_incremental_rework_files(
            {
                "files": [
                    {"path": "game/src/systems/sys-001/sys-001_system.json", "content": '{"v":2}\n'}
                ]
            },
            prev_files,
            item["write_scope"],
            label="SYS-001 返工",
        )
        by_path = {f["path"]: f["content"] for f in merged["files"]}
        self.assertEqual(
            set(by_path.keys()),
            {
                "game/src/systems/sys-001/sys-001_system.json",
                "game/src/systems/sys-001/sys-001.test.ts",
            },
        )
        self.assertEqual(by_path["game/src/systems/sys-001/sys-001_system.json"], '{"v":2}\n')
        self.assertEqual(by_path["game/src/systems/sys-001/sys-001.test.ts"], "console.log('test');\n")


class TestBatch3RetryExhaustedParkAndRunnable(unittest.TestCase):
    def _build_runtime(self, root: Path, max_retries: int = 2):
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "test_mode": {"all_workers_mock": True},
                "autorun_max_item_retries": max_retries,
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        loaded = rt.load_handoff(FIXTURE, _persist=False)
        return rt, loaded.project_id

    def _force_item_retry_exhausted_screen_rejected(
        self, rt: StandaloneExecutionRuntime, project_id: str, group_id: str, task_id: str, retries: int
    ) -> None:
        with rt._lock:
            session, _bundle = rt._require_project(project_id)
            key = (session.project_id, session.spec_version)
            with closing(rt.service._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                plan = rt.service._load(db, key)
                grp = plan["dispatched"][group_id]
                item = grp["items"][task_id]
                item["state"] = "SCREEN_REJECTED"
                item["claim"] = None
                item["autorun_retry_count"] = retries
                item["state_revision"] = int(item.get("state_revision") or 0) + 1
                grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
                rt.service._save(db, key, plan)
        rt.invalidate_snapshot_cache(project_id)

    def test_retry_exhausted_parks_in_db_excludes_runnable_exposes_threshold_and_human_unparks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-batch3-park-") as tmp:
            rt, pid = self._build_runtime(Path(tmp), max_retries=2)
            snap = rt.get_snapshot(pid)
            self.assertEqual(snap.get("autorun_max_item_retries"), 2)
            session, bundle = rt._require_project(pid)
            light_snap = rt.service.snapshot(session, bundle, include_heavy=False)
            self.assertEqual(light_snap.get("autorun_max_item_retries"), 2)
            screen_snap = rt.service.screen_snapshot(session, bundle)
            self.assertEqual(screen_snap.get("autorun_max_item_retries"), 2)

            ready = next(g for g in snap["plan"]["groups"] if g["can_dispatch"])
            gid = ready["group_id"]
            snap = rt.apply_command(
                pid,
                "dispatch",
                {
                    "spec_version": snap["spec_version"],
                    "group_id": gid,
                    "plan_revision": snap["plan"]["revision_seq"],
                    "command_id": str(uuid4()),
                },
                allow_live=False,
            )
            grp = snap["groups"][gid]
            tids = list(grp["items"].keys())
            for tid in tids:
                self._force_item_retry_exhausted_screen_rejected(rt, pid, gid, tid, retries=5)

            snap_before = rt.get_snapshot(pid)
            grp_before = snap_before["groups"][gid]
            for tid in tids:
                self.assertTrue(_is_item_retry_exhausted(grp_before["items"][tid], max_item_retries=2))
            self.assertFalse(
                _is_dispatched_group_runnable(grp_before, approve_pending=False, max_item_retries=2)
            )
            self.assertFalse(
                _is_dispatched_group_runnable(grp_before, approve_pending=True, max_item_retries=2)
            )

            # Serial autorun_group directly on gid -> must persist WAITING_DISPOSITION(kind='retry_exhausted').
            res = rt.autorun_group(pid, group_id=gid, approve_pending=True, allow_live=False, max_workers=1)
            self.assertTrue(any(s.get("action") == "park_retry_exhausted" for s in res["steps"]))
            snap_after = rt.get_snapshot(pid)
            grp_after = snap_after["groups"][gid]
            for tid in tids:
                it = grp_after["items"][tid]
                self.assertEqual(it["state"], "WAITING_DISPOSITION")
                self.assertEqual(it["blocking"]["kind"], "retry_exhausted")
                self.assertEqual(it["blocking"]["max_item_retries"], 2)
                self.assertFalse(it["can_claim"])
            self.assertFalse(
                _is_dispatched_group_runnable(grp_after, approve_pending=True, max_item_retries=2)
            )

            # Auto retryround must be rejected for kind='retry_exhausted'.
            first_tid = tids[0]
            first_blk = grp_after["items"][first_tid]["blocking"]
            with self.assertRaises(OrchestratorError):
                rt.apply_command(
                    pid,
                    "retryround",
                    {
                        "spec_version": snap_after["spec_version"],
                        "group_id": gid,
                        "authorization_id": grp_after["manifest"]["authorization_id"],
                        "task_id": first_tid,
                        "expected_revision": grp_after["state_revision"],
                        "block_id": first_blk["block_id"],
                        "reason": "auto retry should be blocked",
                        "approval_mode": "auto",
                        "approval_source": "explicit_request:approve_pending",
                        "command_id": str(uuid4()),
                    },
                    allow_live=False,
                )

            # Explicit human reset_autorun_retries unparks retry_exhausted -> QUEUED.
            snap_unparked = rt.apply_command(
                pid,
                "reset_autorun_retries",
                {
                    "spec_version": snap_after["spec_version"],
                    "group_id": gid,
                    "authorization_id": grp_after["manifest"]["authorization_id"],
                    "task_id": first_tid,
                    "expected_revision": grp_after["state_revision"],
                    "reason": "人工排查完成，重置重试解挂",
                    "command_id": str(uuid4()),
                },
                allow_live=False,
            )
            unparked_item = snap_unparked["groups"][gid]["items"][first_tid]
            self.assertEqual(unparked_item["state"], "QUEUED")
            self.assertEqual(unparked_item.get("autorun_retry_count", 0), 0)
            self.assertIsNone(unparked_item.get("blocking"))

    def test_parallel_autorun_also_parks_retry_exhausted_item_in_db(self) -> None:
        with tempfile.TemporaryDirectory(prefix="se-batch3-park-par-") as tmp:
            rt, pid = self._build_runtime(Path(tmp), max_retries=2)
            snap = rt.get_snapshot(pid)
            ready = next(g for g in snap["plan"]["groups"] if g["can_dispatch"])
            gid = ready["group_id"]
            snap = rt.apply_command(
                pid,
                "dispatch",
                {
                    "spec_version": snap["spec_version"],
                    "group_id": gid,
                    "plan_revision": snap["plan"]["revision_seq"],
                    "command_id": str(uuid4()),
                },
                allow_live=False,
            )
            tids = list(snap["groups"][gid]["items"].keys())
            for tid in tids:
                self._force_item_retry_exhausted_screen_rejected(rt, pid, gid, tid, retries=5)

            res = rt.autorun_group(pid, group_id=gid, approve_pending=False, allow_live=False, max_workers=2)
            self.assertTrue(any(s.get("action") == "park_retry_exhausted" for s in res["steps"]))
            snap_after = rt.get_snapshot(pid)
            for tid in tids:
                it = snap_after["groups"][gid]["items"][tid]
                self.assertEqual(it["state"], "WAITING_DISPOSITION")
                self.assertEqual(it["blocking"]["kind"], "retry_exhausted")


if __name__ == "__main__":
    unittest.main()

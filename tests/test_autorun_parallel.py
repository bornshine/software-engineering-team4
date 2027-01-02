"""Tests for dependency-aware parallel L3 autorun (execution_plane.server.autorun_group).

Covers:
1. Parallel items overlap in time and finish significantly faster than serial.
2. Downstream items are not claimed before their dependencies are APPROVED.
3. One item failure does not cancel other in-flight items; errors/steps stay compatible.
4. SE_EXEC_AUTORUN_WORKERS=1 / max_workers=1 keeps the legacy serial behavior.
5. Retry cap semantics (max_item_retries) are preserved in parallel mode.
6. Real ExecutionService path: 4 disciplines run concurrently while producer-slot gating
   prevents same-discipline collisions; dependency unlock works with real SQLite state.
"""

from __future__ import annotations

import base64
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from execution_plane import Calls, MockWorker, StandaloneExecutionRuntime
from execution_plane.service import ExecutionService
from se_contracts.schemas import OrchestratorError, TaskStatus

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


class _FakeRuntime(StandaloneExecutionRuntime):
    """In-memory runtime double implementing the snapshot/apply_command surface used by autorun."""

    def __init__(
        self,
        items,
        *,
        group_id: str = "G-FAKE",
        submit_delay: float = 0.0,
        fail_task: str | None = None,
        screen_reject_task: str | None = None,
        config=None,
    ) -> None:
        self.config = dict(config or {})
        self.spec_version = SPEC
        self.group_id = group_id
        self.auth_id = "auth-fake"
        self.submit_delay = submit_delay
        self.fail_task = fail_task
        self.screen_reject_task = screen_reject_task
        self._lock = threading.RLock()
        self._autorun_locks = {}
        self._active = 0
        self.max_active = 0
        self._active_by_discipline: dict[str, int] = {}
        self.max_active_by_discipline: dict[str, int] = {}
        self.submit_counts: dict[str, int] = {}
        self._events = []
        self._items = {}
        for entry in items:
            tid = entry["task_id"]
            self._items[tid] = {
                "task_id": tid,
                "discipline": entry.get("discipline", "system"),
                "rigidity": entry.get("rigidity", "AUTO"),
                "depends_on": list(entry.get("depends_on", [])),
                "state": "QUEUED",
                "state_revision": 0,
                "generation": 0,
                "autorun_retry_count": 0,
                "claim": None,
                "versions": [],
                "last_ai_error": None,
            }
        self._group = {
            "group_id": group_id,
            "mutable": True,
            "manifest": {"authorization_id": self.auth_id},
            "state_revision": 1,
        }
        self._candidate = None
        self._delivery = None

    # --- helpers ---------------------------------------------------------
    def _can_claim(self, item) -> bool:
        if self._delivery or item["state"] not in {"QUEUED", "SCREEN_REJECTED", "REJECTED_BY_GOD"}:
            return False
        return all(self._items[dep]["state"] == "APPROVED" for dep in item["depends_on"])

    def _item_view(self, item):
        view = {
            "task_id": item["task_id"],
            "discipline": item["discipline"],
            "rigidity": item["rigidity"],
            "depends_on": list(item["depends_on"]),
            "state": item["state"],
            "state_revision": item["state_revision"],
            "autorun_retry_count": item["autorun_retry_count"],
            "last_ai_error": item["last_ai_error"],
            "claim": dict(item["claim"]) if item["claim"] else None,
            "can_claim": self._can_claim(item),
        }
        if item["versions"]:
            view["artifact"] = dict(item["versions"][-1])
        return view

    def _snapshot_locked(self):
        group = {
            "group_id": self.group_id,
            "mutable": bool(self._group["mutable"]) and not self._delivery,
            "delivery": dict(self._delivery) if self._delivery else None,
            "candidate": dict(self._candidate) if self._candidate else None,
            "manifest": {"authorization_id": self.auth_id},
            "state_revision": self._group["state_revision"],
            "items": {tid: self._item_view(item) for tid, item in self._items.items()},
        }
        group["blockers"] = [tid for tid, item in self._items.items() if item["state"] != "APPROVED"]
        return {"spec_version": self.spec_version, "groups": {self.group_id: group}}

    def _record(self, action: str, task_id: str | None = None) -> None:
        self._events.append({
            "action": action,
            "task_id": task_id,
            "states": {tid: it["state"] for tid, it in self._items.items()},
        })

    def events(self):
        with self._lock:
            return [dict(ev) for ev in self._events]

    # --- runtime surface -------------------------------------------------
    def get_snapshot(self, project_id: str):
        with self._lock:
            return self._snapshot_locked()

    def apply_command(self, project_id, action, body, *, allow_live=True):
        if action == "claim":
            with self._lock:
                tid = body["task_id"]
                item = self._items[tid]
                if item["state_revision"] != body["expected_revision"] or not self._can_claim(item):
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "子项已变化，请刷新后重试。")
                if body.get("autorun_retry"):
                    item["autorun_retry_count"] = int(item.get("autorun_retry_count") or 0) + 1
                item["generation"] += 1
                item["claim"] = {"generation": item["generation"], "token": f"tok-{tid}-{item['generation']}"}
                item["state"] = "EXECUTING"
                item["state_revision"] += 1
                self._group["state_revision"] += 1
                self._record("claim", tid)
                return self._snapshot_locked()
        if action == "submit":
            tid = body["task_id"]
            with self._lock:
                item = self._items[tid]
                if item["state"] != "EXECUTING" or not item["claim"]:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "子项已不在执行中。")
                if (item["claim"]["generation"] != body["generation"]
                        or item["claim"]["token"] != body["claim_token"]):
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "领取凭证已被替换。")
                if item["state_revision"] != body["expected_revision"]:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "子项已变化，请刷新后重试。")
                self._active += 1
                self.max_active = max(self.max_active, self._active)
                discipline = item["discipline"]
                self._active_by_discipline[discipline] = self._active_by_discipline.get(discipline, 0) + 1
                self.max_active_by_discipline[discipline] = max(
                    self.max_active_by_discipline.get(discipline, 0),
                    self._active_by_discipline[discipline],
                )
                self.submit_counts[tid] = self.submit_counts.get(tid, 0) + 1
            try:
                if self.submit_delay:
                    time.sleep(self.submit_delay)
            finally:
                with self._lock:
                    self._active -= 1
                    item = self._items[tid]
                    self._active_by_discipline[item["discipline"]] = max(
                        0, self._active_by_discipline.get(item["discipline"], 1) - 1
                    )
            with self._lock:
                item = self._items[tid]
                if tid == self.fail_task:
                    item["state"] = "QUEUED"
                    item["claim"] = None
                    item["last_ai_error"] = {"error_code": "ERR_EXEC_AI_PROVIDER", "message": "模型调用失败。"}
                    item["state_revision"] += 1
                    self._group["state_revision"] += 1
                    self._record("submit_failed", tid)
                    raise OrchestratorError("ERR_EXEC_AI_PROVIDER", "模型调用失败。", {"reason": "timeout"})
                artifact = {"version": 1, "sha256": f"sha-{tid}"}
                item["versions"].append(artifact)
                item["claim"] = None
                if tid == self.screen_reject_task:
                    item["state"] = "SCREEN_REJECTED"
                    self._record("submit_screen_rejected", tid)
                else:
                    item["state"] = "PENDING_GOD" if item["rigidity"] == "RIGID" else "APPROVED"
                    if item["state"] == "APPROVED":
                        item["autorun_retry_count"] = 0
                    self._record("submit", tid)
                item["state_revision"] += 1
                self._group["state_revision"] += 1
                return self._snapshot_locked()
        if action == "approve":
            with self._lock:
                tid = body["task_id"]
                item = self._items[tid]
                if item["state"] != "PENDING_GOD" or item["state_revision"] != body["expected_revision"]:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "只有待批件可以审批或打回。")
                item["state"] = "APPROVED"
                item["autorun_retry_count"] = 0
                item["state_revision"] += 1
                self._group["state_revision"] += 1
                self._record("approve", tid)
                return self._snapshot_locked()
        if action == "candidate":
            with self._lock:
                if self._group["state_revision"] != body["expected_revision"]:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "执行组已变化，请刷新后重试。")
                if any(it["state"] != "APPROVED" for it in self._items.values()):
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "合流门未满足，仍有缺件、待批或阻塞。")
                self._candidate = {"candidate_id": "cand-1", "package_sha256": "sha-cand"}
                self._group["state_revision"] += 1
                self._record("candidate")
                return self._snapshot_locked()
        if action == "deliver":
            with self._lock:
                if not self._candidate or self._group["state_revision"] != body["expected_revision"]:
                    raise OrchestratorError("ERR_EXEC_CONFLICT", "候选包不存在或执行组已变化。")
                self._delivery = {**self._candidate, "status": "DELIVERED"}
                self._group["state_revision"] += 1
                self._record("deliver")
                return self._snapshot_locked()
        raise OrchestratorError("ERR_SCHEMA_INVALID", f"未知命令: {action}")


def _four_discipline_items():
    return [
        {"task_id": "SYS-001", "discipline": "system"},
        {"task_id": "NAR-001", "discipline": "narrative", "rigidity": "RIGID"},
        {"task_id": "ART-001", "discipline": "art"},
        {"task_id": "AUD-001", "discipline": "audio"},
    ]


def _eight_items():
    items = []
    for idx in range(8):
        items.append({"task_id": f"T-{idx:02d}", "discipline": "system"})
    return items


class TestAutorunParallelScheduler(unittest.TestCase):
    def test_parallel_overlaps_items_and_beats_serial_latency(self) -> None:
        delay = 0.12
        serial_rt = _FakeRuntime(_eight_items(), submit_delay=delay)
        t0 = time.monotonic()
        serial = StandaloneExecutionRuntime.autorun_group(serial_rt, PROJECT, group_id=serial_rt.group_id, max_workers=1)
        serial_elapsed = time.monotonic() - t0
        self.assertTrue(serial["delivered"], serial)
        self.assertEqual(serial_rt.max_active, 1)
        self.assertEqual(serial["errors"], [])

        parallel_rt = _FakeRuntime(_eight_items(), submit_delay=delay)
        t0 = time.monotonic()
        parallel = StandaloneExecutionRuntime.autorun_group(parallel_rt, PROJECT, group_id=parallel_rt.group_id, max_workers=4)
        parallel_elapsed = time.monotonic() - t0
        self.assertTrue(parallel["delivered"], parallel)
        self.assertEqual(parallel["errors"], [])
        self.assertGreaterEqual(parallel_rt.max_active, 3)
        self.assertLess(parallel_rt.max_active, 8)
        # 8 项串行至少 8*delay；并行（4 worker）应显著更短。
        self.assertLess(parallel_elapsed, serial_elapsed * 0.7, (parallel_elapsed, serial_elapsed))
        self.assertEqual(len([s for s in parallel["steps"] if s["action"] == "submit"]), 8)
        self.assertEqual(len([s for s in parallel["steps"] if s["action"] == "claim"]), 8)
        self.assertTrue(any(s["action"] == "candidate" for s in parallel["steps"]))
        self.assertTrue(any(s["action"] == "deliver" for s in parallel["steps"]))

    def test_downstream_item_not_claimed_before_dependencies_approved(self) -> None:
        items = [
            {"task_id": "SYS-001", "discipline": "system"},
            {"task_id": "NAR-001", "discipline": "narrative", "rigidity": "RIGID"},
            {"task_id": "SYS-LND-001", "discipline": "system", "depends_on": ["SYS-001", "NAR-001"]},
        ]
        rt = _FakeRuntime(items, submit_delay=0.08)
        # RIGID 待批件须显式授权自动审批（默认关闭，清单第 12 项）。
        result = StandaloneExecutionRuntime.autorun_group(
            rt, PROJECT, group_id=rt.group_id, max_workers=4, approve_pending=True)
        self.assertEqual(result["errors"], [], result)
        self.assertTrue(result["delivered"], result)
        events = rt.events()
        landing_claim = next(ev for ev in events if ev["action"] == "claim" and ev["task_id"] == "SYS-LND-001")
        self.assertEqual(landing_claim["states"]["SYS-001"], "APPROVED")
        self.assertEqual(landing_claim["states"]["NAR-001"], "APPROVED")
        # 下游 claim 必须晚于两个上游的 submit/approve。
        idx = {(ev["action"], ev["task_id"]): i for i, ev in enumerate(events)}
        self.assertGreater(idx[("claim", "SYS-LND-001")], idx[("submit", "SYS-001")])
        self.assertGreater(idx[("claim", "SYS-LND-001")], idx[("submit", "NAR-001")])
        self.assertGreater(idx[("claim", "SYS-LND-001")], idx[("approve", "NAR-001")])
        steps = result["steps"]
        step_idx = {(s["action"], s.get("task_id")): i for i, s in enumerate(steps)}
        self.assertGreater(step_idx[("claim", "SYS-LND-001")], step_idx[("approve", "NAR-001")])
        self.assertGreater(step_idx[("claim", "SYS-LND-001")], step_idx[("submit", "SYS-001")])

    def test_one_item_failure_does_not_cancel_other_in_flight_items(self) -> None:
        items = _four_discipline_items()
        rt = _FakeRuntime(items, submit_delay=0.08, fail_task="NAR-001")
        result = StandaloneExecutionRuntime.autorun_group(rt, PROJECT, group_id=rt.group_id, max_workers=4)
        self.assertFalse(result["delivered"], result)
        self.assertGreaterEqual(rt.max_active, 2)
        self.assertEqual(len(result["errors"]), 1, result["errors"])
        err = result["errors"][0]
        self.assertEqual(err["action"], "submit")
        self.assertEqual(err["task_id"], "NAR-001")
        self.assertEqual(err["error_code"], "ERR_EXEC_AI_PROVIDER")
        self.assertIn("message", err)
        self.assertEqual(err.get("details", {}).get("reason"), "timeout")
        snapshot_items = result["snapshot"]["groups"][rt.group_id]["items"]
        self.assertEqual(snapshot_items["NAR-001"]["state"], "QUEUED")
        self.assertTrue(snapshot_items["NAR-001"]["last_ai_error"])
        for tid in ("SYS-001", "ART-001", "AUD-001"):
            self.assertEqual(snapshot_items[tid]["state"], "APPROVED", tid)
            self.assertIsNotNone(snapshot_items[tid].get("artifact"), tid)
        submit_tids = {s["task_id"] for s in result["steps"] if s["action"] == "submit"}
        self.assertEqual(submit_tids, {"SYS-001", "ART-001", "AUD-001"})

    def test_workers_one_env_keeps_legacy_serial_behavior(self) -> None:
        items = [
            {"task_id": "SYS-001", "discipline": "system"},
            {"task_id": "NAR-001", "discipline": "narrative", "rigidity": "RIGID"},
            {"task_id": "ART-001", "discipline": "art"},
        ]
        rt = _FakeRuntime(items, submit_delay=0.02, config={})
        with patch.dict(os.environ, {"SE_EXEC_AUTORUN_WORKERS": "1"}):
            # RIGID 待批件须显式授权自动审批（默认关闭，清单第 12 项）。
            result = StandaloneExecutionRuntime.autorun_group(
                rt, PROJECT, group_id=rt.group_id, approve_pending=True)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(rt.max_active, 1)
        self.assertEqual(
            [(s["action"], s.get("task_id")) for s in result["steps"]],
            [
                ("claim", "SYS-001"),
                ("submit", "SYS-001"),
                ("claim", "NAR-001"),
                ("submit", "NAR-001"),
                ("approve", "NAR-001"),
                ("claim", "ART-001"),
                ("submit", "ART-001"),
                ("candidate", None),
                ("deliver", None),
            ],
        )
        self.assertEqual(
            set(result.keys()),
            {
                "snapshot", "steps", "group_id", "delivered", "errors", "stopped_reason",
                "paused_for_human", "stop_category", "pending_review_tasks", "waiting_disposition_tasks",
            },
        )
        self.assertEqual(result["errors"], [])
        self.assertIsNone(result["stopped_reason"])

    def test_workers_resolution_param_config_env_and_default(self) -> None:
        rt = _FakeRuntime(_four_discipline_items(), config={})
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SE_EXEC_AUTORUN_WORKERS", None)
            self.assertEqual(rt._autorun_max_workers(), 4)
            os.environ["SE_EXEC_AUTORUN_WORKERS"] = "1"
            self.assertEqual(rt._autorun_max_workers(), 1)
            self.assertEqual(rt._autorun_max_workers(3), 3)
            rt.config = {"execution_autorun": {"max_workers": 2}}
            self.assertEqual(rt._autorun_max_workers(), 2)
            self.assertEqual(rt._autorun_max_workers(5), 5)
            rt.config = {"execution_autorun_workers": 6}
            self.assertEqual(rt._autorun_max_workers(), 6)
            os.environ["SE_EXEC_AUTORUN_WORKERS"] = "not-a-number"
            rt.config = {}
            self.assertEqual(rt._autorun_max_workers(), 4)
            os.environ["SE_EXEC_AUTORUN_WORKERS"] = "0"
            self.assertEqual(rt._autorun_max_workers(), 4)
        with patch.dict(os.environ, {"SE_EXEC_AUTORUN_WORKERS": "2"}):
            rt.config = {}
            self.assertEqual(rt._autorun_max_workers(), 2)
        caps = {"system": 2, "narrative": 1}
        self.assertEqual(rt._autorun_slot_key("system", caps), "system")
        self.assertEqual(rt._autorun_slot_key("tech", caps), "system")
        self.assertEqual(rt._autorun_slot_key("art", caps), "art")
        self.assertEqual(rt._autorun_slot_key("system", None), "_all")

    def test_discipline_slot_gating_prevents_same_discipline_overlap(self) -> None:
        class _CappedFakeRuntime(_FakeRuntime):
            def _autorun_discipline_caps(self, project_id: str, workers: int):
                return {"system": 1, "narrative": 1}

        items = [
            {"task_id": "SYS-001", "discipline": "system"},
            {"task_id": "SYS-002", "discipline": "system"},
            {"task_id": "NAR-001", "discipline": "narrative"},
        ]
        rt = _CappedFakeRuntime(items, submit_delay=0.08)
        result = StandaloneExecutionRuntime.autorun_group(rt, PROJECT, group_id=rt.group_id, max_workers=4)
        self.assertEqual(result["errors"], [], result)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(rt.max_active_by_discipline.get("system"), 1)
        self.assertGreaterEqual(rt.max_active, 2)

    def test_sys_gets_one_rebuild_after_cap(self):
        for workers in (1, 4):
            rt = _FakeRuntime(
                [{"task_id": "SYS-001", "discipline": "system"}],
                submit_delay=0, screen_reject_task="SYS-001",
                config={"execution_autorun": {"max_item_retries": 1}},
            )
            with patch.object(rt, "apply_command", wraps=rt.apply_command) as calls:
                rt.autorun_group(PROJECT, group_id=rt.group_id, max_workers=workers)
            claims = [c.args[2] for c in calls.call_args_list if c.args[1] == "claim"]
            self.assertEqual([c.get("rebuild_sys", False) for c in claims], [False, False, True])
            self.assertEqual(rt.submit_counts["SYS-001"], 3)

    def test_parallel_retry_cap_matches_serial_semantics(self) -> None:
        items = [
            {"task_id": "SYS-001", "discipline": "system"},
            {"task_id": "NAR-001", "discipline": "narrative"},
        ]
        rt = _FakeRuntime(
            items,
            submit_delay=0.02,
            screen_reject_task="NAR-001",
            config={"execution_autorun": {"max_item_retries": 1}},
        )
        result = StandaloneExecutionRuntime.autorun_group(rt, PROJECT, group_id=rt.group_id, max_workers=4)
        self.assertEqual(result["errors"], [], result)
        self.assertEqual(rt.submit_counts["NAR-001"], 2)
        self.assertEqual(
            len([s for s in result["steps"] if s["action"] == "submit" and s["task_id"] == "NAR-001"]), 2
        )
        self.assertIn("NAR-001", result["stopped_reason"] or "")
        snapshot_items = result["snapshot"]["groups"][rt.group_id]["items"]
        self.assertEqual(snapshot_items["NAR-001"]["state"], "SCREEN_REJECTED")
        self.assertEqual(snapshot_items["NAR-001"]["autorun_retry_count"], 1)
        self.assertTrue(snapshot_items["NAR-001"]["can_claim"])
        self.assertEqual(snapshot_items["SYS-001"]["state"], "APPROVED")
        # 第二次调用不再继续重试 NAR-001
        second = StandaloneExecutionRuntime.autorun_group(rt, PROJECT, group_id=rt.group_id, max_workers=4)
        self.assertIn("NAR-001", second["stopped_reason"] or "")
        self.assertEqual(rt.submit_counts["NAR-001"], 2)
        self.assertFalse(
            [s for s in second["steps"] if s["action"] == "submit" and s.get("task_id") == "NAR-001"]
        )

    def test_steps_and_errors_structure_compatible(self) -> None:
        rt = _FakeRuntime(_four_discipline_items(), submit_delay=0.01, fail_task="AUD-001")
        result = StandaloneExecutionRuntime.autorun_group(rt, PROJECT, group_id=rt.group_id, max_workers=4)
        self.assertEqual(
            set(result.keys()),
            {
                "snapshot", "steps", "group_id", "delivered", "errors", "stopped_reason",
                "paused_for_human", "stop_category", "pending_review_tasks", "waiting_disposition_tasks",
            },
        )
        self.assertEqual(result["group_id"], rt.group_id)
        for step in result["steps"]:
            self.assertIn(step["action"], {"claim", "submit", "approve", "candidate", "deliver"})
            if step["action"] in {"claim", "submit", "approve"}:
                self.assertIn("task_id", step)
            else:
                self.assertIn("group_id", step)
        for error in result["errors"]:
            self.assertIn("action", error)
            self.assertIn("error_code", error)
            self.assertIn("message", error)
            if error["action"] in {"claim", "submit", "approve"}:
                self.assertIn("task_id", error)


class TestAutorunParallelRealService(unittest.TestCase):
    """Exercises the real ExecutionService/SQLite path with a live roster and fake model calls."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="l3_autorun_parallel_")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.template = self.root / "parallel_template.yaml"
        self.template.write_text(
            "\n".join([
                "schema_version: execution-template/v1",
                f"project_id: {PROJECT}",
                f"spec_versions: [{SPEC}]",
                "groups:",
                "  - group_id: TG-PAR-M01",
                "    checkpoint: TG-PAR-M01-M1",
                "    items:",
                "      - {task_id: SYS-001, rigidity: AUTO}",
                "      - {task_id: NAR-001, rigidity: RIGID, landing: required}",
                "      - {task_id: ART-001, rigidity: AUTO}",
                "      - {task_id: AUD-001, rigidity: AUTO}",
                "",
            ]),
            encoding="utf-8",
        )

    def _fake_calls(self, tracker: dict):
        lock = threading.Lock()

        def _fake_call(self, spec, instructions, context):
            with lock:
                tracker["active"] += 1
                tracker["max_active"] = max(tracker["max_active"], tracker["active"])
                tracker["calls"] += 1
            try:
                time.sleep(0.05)
                if "独立核对" in instructions:
                    return {"passed": True, "reason": "验收通过。"}
                if "集成顺序" in instructions:
                    items = context.get("items") or {}
                    order: list[str] = []
                    while len(order) < len(items):
                        for tid, item in items.items():
                            if tid not in order and set(item.get("depends_on") or []) <= set(order):
                                order.append(tid)
                    return {"order": order, "summary": "按依赖合流。"}
                if "运行时索引" in instructions:
                    with lock:
                        tracker["producers"].append(context.get("task_id"))
                    return {"summary": "运行时索引接入说明。"}
                tid = context.get("task_id")
                with lock:
                    tracker["producers"].append(tid)
                with tempfile.TemporaryDirectory() as directory:
                    worker_root = Path(directory)
                    manifest = MockWorker("test").run(context, worker_root, 10).manifest
                    return {
                        "files": [
                            {
                                "path": entry.path,
                                "base64": base64.b64encode((worker_root / entry.path).read_bytes()).decode("ascii"),
                            }
                            for entry in manifest.files
                        ]
                    }
            finally:
                with lock:
                    tracker["active"] -= 1

        return _fake_call

    def _run(self, *, workers: int):
        # 每次使用独立 state_root，避免两次运行共享状态
        sub = self.root / f"run_{workers}"
        sub.mkdir(parents=True, exist_ok=True)
        state_root = sub / "l3_state"
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(state_root),
                "execution_templates": [str(self.template)],
                "execution_autorun": {"max_item_retries": 0},
                # 本用例验证 L3 并发调度/依赖门控与旧式 E8 交付，不覆盖执行层
                # 总合流；旧 roster 的 total_qa 是 mock 占位，默认
                # integration_owner=execution 会额外触发 receive/总合流并以
                # TOTAL_QA_CONFIG_UNAVAILABLE 拒绝。显式走 legacy E8 路径，
                # 保持原断言（步序只到 candidate/deliver）不变。
                "integration_owner": "orchestrator",
            },
            base_dir=ROOT,
            force_mock=False,
        )
        session = rt.load_handoff(FIXTURE)
        session.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        session.tasks["TECH-001"].last_commit = "a" * 40
        roster = rt.ai_settings(PROJECT)["roster"]
        roster["mode"] = "api"
        for agent in roster["producers"]:
            agent.update(provider="magpie", model="fake-producer")
        for agent in roster["reviewers"].values():
            agent.update(provider="magpie", model="fake-reviewer")
        for role in ("dispatch", "merge"):
            roster[role].update(provider="magpie", model=f"fake-{role}")
        revision = rt.ai_settings(PROJECT)["revision"]
        rt.ai_settings(PROJECT, {"revision": revision, "roster": roster})
        rt.service.command(
            session,
            rt._bundles[PROJECT],
            "dispatch",
            {"command_id": str(uuid4()), "spec_version": SPEC, "group_id": "TG-PAR-M01"},
            prepare_ai=False,
        )
        tracker = {"active": 0, "max_active": 0, "calls": 0, "producers": []}
        with patch.object(Calls, "call", new=self._fake_calls(tracker)):
            result = rt.autorun_group(
                PROJECT,
                group_id="TG-PAR-M01",
                approve_pending=True,
                allow_live=True,
                max_workers=workers,
            )
        return rt, result, tracker

    def test_real_service_parallel_dependency_and_discipline_gating(self) -> None:
        rt, result, tracker = self._run(workers=4)
        self.assertEqual(result["errors"], [], result)
        self.assertTrue(result["delivered"], result)
        self.assertGreaterEqual(tracker["max_active"], 3)
        caps = rt._autorun_discipline_caps(PROJECT, 4)
        self.assertEqual(caps, {"system": 1, "narrative": 1, "art": 1, "audio": 1})
        self.assertEqual(rt._autorun_slot_key("tech", caps), "system")
        self.assertEqual(
            set(tracker["producers"]), {"SYS-001", "NAR-001", "ART-001", "AUD-001", "SYS-LND-NAR-001"}
        )
        steps = result["steps"]
        step_idx = {(s["action"], s.get("task_id")): i for i, s in enumerate(steps)}
        self.assertGreater(step_idx[("claim", "SYS-LND-NAR-001")], step_idx[("submit", "SYS-001")])
        self.assertGreater(step_idx[("claim", "SYS-LND-NAR-001")], step_idx[("submit", "NAR-001")])
        self.assertGreater(step_idx[("claim", "SYS-LND-NAR-001")], step_idx[("approve", "NAR-001")])
        group = result["snapshot"]["groups"]["TG-PAR-M01"]
        for tid in ("SYS-001", "NAR-001", "ART-001", "AUD-001", "SYS-LND-NAR-001"):
            self.assertEqual(group["items"][tid]["state"], "APPROVED", tid)
            self.assertIsNotNone(group["items"][tid].get("artifact"), tid)
        self.assertIsNotNone(group["delivery"])

    def test_real_service_workers_one_is_serial(self) -> None:
        rt, result, tracker = self._run(workers=1)
        self.assertEqual(result["errors"], [], result)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(tracker["max_active"], 1)
        self.assertEqual(
            [s["action"] for s in result["steps"]],
            ["claim", "submit", "claim", "submit", "claim", "submit", "approve",
             "claim", "submit", "claim", "submit", "candidate", "deliver"],
        )


if __name__ == "__main__":
    unittest.main()

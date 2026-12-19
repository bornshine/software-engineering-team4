"""L2-2 regression tests: scenario authoring must never block HTTP dispatch or project reads.

Covers:
1. ``POST /execution/dispatch`` returns 202 + pending job immediately while a deliberately slow
   scenario-authoring LLM call is running outside the project lock; concurrent reads/health
   requests are not blocked; the job eventually finishes and the project state advances.
2. Direct Python callers of ``OrchestratorEngine.dispatch_ready_groups`` keep synchronous
   semantics (authoring + dispatch completed before return) and idempotency.
3. Two concurrent direct dispatch callers author each missing scenario only once; exactly one
   of them receives the ``dispatched_groups`` result.
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from orchestrator import engine as engine_module
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.server import OrchestratorHTTPServer
from se_contracts.state_owner import force_rmtree

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = REPO_ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
BOOT = "TG-BOOTSTRAP-TECH"
M01 = "TG-GDD-M01"
REAL_AUTHOR = engine_module.author_scenarios_for_sys


def _make_config(root: Path) -> dict:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True},
    }


class TestAsyncDispatch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="orch_l22_async_"))
        self._engines: list[OrchestratorEngine] = []

    def tearDown(self) -> None:
        for eng in self._engines:
            try:
                eng.job_runner.shutdown()
            except Exception:
                pass
        force_rmtree(self._tmp)

    def _new_running_project(self, name: str) -> tuple[OrchestratorEngine, InMemoryExecutionChannel]:
        root = self._tmp / name
        root.mkdir(parents=True, exist_ok=True)
        ch = InMemoryExecutionChannel(blob_root=root / "blobs")
        eng = OrchestratorEngine(
            _make_config(root),
            base_dir=REPO_ROOT,
            force_mock=True,
            channel=ch,
            integration_owner="orchestrator",
        )
        self._engines.append(eng)
        eng.load_project(FIXTURE_V1)
        eng.apply_gate_decision(PROJECT, "G1", {"option": "confirm"})
        # The bootstrap group only owns the TECH scaffold task (no QA scenario authoring). Simulate
        # that bootstrap milestone as already active so the next production group -- which carries
        # the SYS task whose lock-independent QA scenarios must be authored -- is the ready group.
        sess = eng.get_session(PROJECT)
        bundle = eng._get_bundle(sess)
        state = eng._load_e1_e8_state(sess, bundle)
        state["dispatched"][BOOT] = {
            "status": "MILESTONE_ACTIVE",
            "group_id": BOOT,
            "activated_at": "2026-01-01T00:00:00Z",
        }
        eng._save_e1_e8_state(PROJECT, state)
        return eng, ch

    @staticmethod
    def _slow_author_factory(delay: float, started: threading.Event | None = None, seen: list[str] | None = None):
        """Wrap the real deterministic authoring with an artificial LLM-like delay."""

        def slow_author(bundle, sys_item, events, target_root, **kwargs):
            if seen is not None:
                seen.append(str(getattr(sys_item, "req_id", "")))
            if started is not None:
                started.set()
            time.sleep(delay)
            return REAL_AUTHOR(bundle, sys_item, events, target_root, **kwargs)

        return slow_author

    def _req(self, base: str, path: str, body: dict | None = None, timeout: float = 15.0) -> tuple[int, dict, float]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, data=data, headers=headers), timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8")), time.monotonic() - t0
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read().decode("utf-8")), time.monotonic() - t0

    def test_http_dispatch_returns_202_with_pending_job_while_authoring_is_slow(self) -> None:
        delay = 2.5
        eng, ch = self._new_running_project("http")
        started = threading.Event()
        slow = self._slow_author_factory(delay, started=started)

        with OrchestratorHTTPServer(("127.0.0.1", 0), eng, REPO_ROOT / "frontend") as srv:
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_port}"
            try:
                with patch.object(engine_module, "author_scenarios_for_sys", slow):
                    # 1) Dispatch must return immediately with 202 + pending job, not wait for the LLM.
                    code, job, elapsed = self._req(base, f"/api/projects/{PROJECT}/execution/dispatch", {"group_id": M01})
                    self.assertEqual(code, 202, job)
                    self.assertIn("job_id", job)
                    self.assertEqual(job["status"], "PENDING")
                    self.assertLess(elapsed, 1.0, f"dispatch blocked for {elapsed:.3f}s")
                    jid = job["job_id"]

                    # 2) Authoring is now in flight (sleeping inside the job thread).
                    self.assertTrue(started.wait(10), "scenario authoring never started")
                    code_j, mid_job, _ = self._req(base, f"/api/projects/{PROJECT}/control-jobs/{jid}")
                    self.assertEqual(code_j, 200)
                    self.assertIn(mid_job["status"], ("PENDING", "QUEUED", "RUNNING"), mid_job)

                    # 3) Concurrent reads/health requests must NOT be blocked by the project lock.
                    for path in (
                        "/api/health",
                        f"/api/projects/{PROJECT}/runtime-status",
                        f"/api/projects/{PROJECT}/session",
                    ):
                        code_r, payload, elapsed_r = self._req(base, path)
                        self.assertEqual(code_r, 200, (path, payload))
                        self.assertLess(
                            elapsed_r,
                            delay * 0.75,
                            f"GET {path} blocked {elapsed_r:.3f}s during slow authoring ({delay}s)",
                        )
                    code_h, health, _ = self._req(base, "/api/health")
                    self.assertEqual(code_h, 200)
                    self.assertEqual(health["layer"], "orchestrator_control_plane")

                    # 4) The job eventually completes and advances project state.
                    deadline = time.monotonic() + 60
                    status = mid_job
                    while time.monotonic() < deadline and status["status"] in ("PENDING", "QUEUED", "RUNNING"):
                        time.sleep(0.05)
                        _, status, _ = self._req(base, f"/api/projects/{PROJECT}/control-jobs/{jid}")
                    self.assertEqual(status["status"], "SUCCEEDED", status)
                    self.assertEqual(status["result"]["dispatched_groups"], [M01], status)

                _, sess_doc, _ = self._req(base, f"/api/projects/{PROJECT}/session")
                sess = sess_doc.get("session", sess_doc)
                states = {t["task_id"]: t["state"] for t in sess["tasks"].values()}
                self.assertTrue(any(s == "RUNNING" for s in states.values()), states)
                dispatched = [
                    ev["event"]["payload"]["group_id"]
                    for ev in ch.sent_events
                    if ev["event"].get("event_type") == "group_dispatched"
                ]
                self.assertIn(M01, dispatched)
                _, rs, _ = self._req(base, f"/api/projects/{PROJECT}/runtime-status")
                self.assertEqual(rs["project_state"], "RUNNING")
            finally:
                srv.shutdown()
                t.join(timeout=5)

    def test_failed_author_isolated_from_other_ready_group(self) -> None:
        eng, _ = self._new_running_project("isolated")

        def author(bundle, item, *args, **kwargs):
            if item.req_id == "SYS-001":
                raise engine_module.OrchestratorError("ERR_SCENARIO_COVERAGE_GAP", "door_progress")
            return REAL_AUTHOR(bundle, item, *args, **kwargs)

        with patch.object(engine_module, "author_scenarios_for_sys", side_effect=author), \
             patch.object(engine_module, "group_is_ready", return_value=True), \
             patch.object(eng, "_emit", wraps=eng._emit) as emit:
            result = eng.dispatch_ready_groups(PROJECT)
        self.assertNotIn(M01, result["dispatched_groups"])
        self.assertTrue(result["dispatched_groups"], result)
        failure, = result["scenario_authoring_errors"]
        self.assertEqual(result["dispatch_blockers"][M01],
                         {"stage": "scenario_authoring", "failures": [failure]})
        self.assertEqual(failure["group_id"], M01)
        self.assertEqual(failure["message"], "door_progress")
        self.assertEqual([c.kwargs["payload"] for c in emit.call_args_list
                          if c.args[1] == "SCENARIO_AUTHOR_FAILED"], [failure])

    def test_failed_author_can_retry_next_dispatch(self) -> None:
        eng, _ = self._new_running_project("retry")
        with patch.object(engine_module, "author_scenarios_for_sys", side_effect=ValueError("bad scenario")):
            result = eng.dispatch_ready_groups(PROJECT, group_id=M01)
        self.assertEqual(result["dispatched_groups"], [])
        self.assertEqual(result["scenario_authoring_errors"][0]["code"], "ValueError")
        self.assertEqual(eng.dispatch_ready_groups(PROJECT, group_id=M01)["dispatched_groups"], [M01])

    def test_direct_dispatch_keeps_synchronous_semantics_and_idempotency(self) -> None:
        delay = 1.0
        eng, ch = self._new_running_project("sync")
        seen: list[str] = []
        slow = self._slow_author_factory(delay, seen=seen)

        with patch.object(engine_module, "author_scenarios_for_sys", slow):
            t0 = time.monotonic()
            first = eng.dispatch_ready_groups(PROJECT, group_id=M01)
            elapsed = time.monotonic() - t0
            self.assertEqual(first["dispatched_groups"], [M01], first)
            self.assertGreaterEqual(elapsed, delay, "synchronous caller returned before authoring finished")
            self.assertGreaterEqual(len(seen), 1)
            authored_once = len(seen)

            # Idempotency: a second synchronous call finds nothing ready and does not re-author.
            second = eng.dispatch_ready_groups(PROJECT, group_id=M01)
            self.assertEqual(second["dispatched_groups"], [], second)
            self.assertEqual(len(seen), authored_once)

        sess = eng.get_session(PROJECT)
        self.assertTrue(any(t.state.value == "RUNNING" for t in sess.tasks.values()))
        self.assertEqual(
            [ev["event"]["payload"]["group_id"] for ev in ch.sent_events if ev["event"].get("event_type") == "group_dispatched"],
            [M01],
        )

    def test_concurrent_direct_dispatch_authors_scenarios_once(self) -> None:
        eng, ch = self._new_running_project("concurrent")
        seen: list[str] = []
        slow = self._slow_author_factory(0.6, seen=seen)
        barrier = threading.Barrier(2)
        results: list[dict] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker() -> None:
            try:
                barrier.wait(timeout=10)
                res = eng.dispatch_ready_groups(PROJECT, group_id=M01)
                with lock:
                    results.append(res)
            except BaseException as exc:  # pragma: no cover - surfaced by assertion below
                with lock:
                    errors.append(exc)

        with patch.object(engine_module, "author_scenarios_for_sys", slow):
            threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=60)
                self.assertFalse(th.is_alive(), "direct dispatch thread hung")

        self.assertEqual(errors, [], errors)
        self.assertEqual(len(results), 2, results)
        self.assertEqual(sorted(len(r["dispatched_groups"]) for r in results), [0, 1], results)
        winner = next(r for r in results if r["dispatched_groups"])
        self.assertEqual(winner["dispatched_groups"], [M01])
        # Every missing SYS requirement was authored exactly once despite two racing callers.
        self.assertGreaterEqual(len(seen), 1)
        self.assertEqual(len(seen), len(set(seen)), seen)
        self.assertEqual(
            [ev["event"]["payload"]["group_id"] for ev in ch.sent_events if ev["event"].get("event_type") == "group_dispatched"],
            [M01],
        )
        sess = eng.get_session(PROJECT)
        self.assertTrue(any(t.state.value == "RUNNING" for t in sess.tasks.values()))

    def test_g2_rewrite_scenario_authors_outside_project_lock(self) -> None:
        delay = 1.5
        eng, _ = self._new_running_project("g2")
        started = threading.Event()
        slow = self._slow_author_factory(delay, started=started)
        outcome: dict = {}

        def worker() -> None:
            try:
                outcome["session"] = eng.apply_gate_decision(
                    PROJECT, "G2", {"task_id": "SYS-001", "action": "rewrite_scenario", "note": "L2-2 rewrite"}
                )
            except BaseException as exc:  # pragma: no cover - surfaced below
                outcome["error"] = exc

        with patch.object(engine_module, "author_scenarios_for_sys", slow):
            th = threading.Thread(target=worker, daemon=True)
            th.start()
            self.assertTrue(started.wait(10), "G2 scenario authoring never started")
            # The project lock must be free while the G2 rewrite authoring LLM is running.
            t0 = time.monotonic()
            eng.get_session(PROJECT)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, delay * 0.75, f"G2 rewrite blocked project reads for {elapsed:.3f}s")
            th.join(timeout=30)
            self.assertFalse(th.is_alive(), "G2 rewrite thread hung")

        self.assertNotIn("error", outcome, outcome.get("error"))
        sess = eng.get_session(PROJECT)
        task = sess.tasks["SYS-001"]
        self.assertEqual(task.state.value, "READY")
        self.assertTrue(task.scenario_paths)
        self.assertTrue(
            any(g.gate_id == "G2" and g.option == "rewrite_scenario" for g in sess.gate_decisions),
            sess.gate_decisions,
        )


if __name__ == "__main__":
    unittest.main()

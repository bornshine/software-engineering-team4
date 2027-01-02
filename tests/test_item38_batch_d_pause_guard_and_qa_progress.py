"""Item 38 batch D (backend track) regression tests.

Covers:
1. Paused-state guards: ``_autorun_group_impl`` / ``_autorun_wave_impl`` return
   ``stopped_reason="paused"`` with a Chinese ``stop_detail``; HTTP async
   autorun entry points reject paused projects with HTTP 409 ``ERR_EXEC_PAUSED``
   instead of queueing a no-op 202 job; Studio failover-model switches the
   healthy model but skips ``autorun_group`` when the project is paused.
2. P0-4B: QA-FINAL emits ``build_smoke`` -> ``release_gate`` ->
   ``scenario_replay`` (with per-SYS ``current/total`` callbacks from
   ``run_level1_checks``) -> ``deliverable_audit`` progress callbacks.
3. P1-1F: ``_infer_rework_target_task_ids`` resolves a single failing item in
   a multi-task group from ``findings[].failing_symbol_or_path`` / ``path``
   (including ``res://`` and ``::symbol`` forms) via item write_scope / known
   historical files.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.server import (
    ExecutionHTTPServer,
    StandaloneExecutionRuntime,
    _infer_rework_target_task_ids,
)
from se_contracts.level1 import run_level1_checks
from se_contracts.schemas import (
    ArtifactManifest,
    Level1Report,
    Level2Report,
)
from studio.server import StudioRequestHandler
from tests.test_total_merger import (
    BOOT,
    M01_CORE,
    DirectMergerFixture,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


def _mutate_plan(rt: StandaloneExecutionRuntime, project_id: str, mutator) -> None:
    session, _ = rt._require_project(project_id)
    key = (session.project_id, session.spec_version)
    with closing(rt.service._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        plan = rt.service._load(db, key)
        mutator(plan)
        rt.service._save(db, key, plan)
    rt.invalidate_snapshot_cache(project_id)


def _pause_plan(rt: StandaloneExecutionRuntime, project_id: str) -> None:
    def _pause(plan):
        plan["paused_by_orchestrator"] = True
        plan["pause_reason"] = "人工暂停"
        plan["paused_by_cancel_inflight"] = False

    _mutate_plan(rt, project_id, _pause)


def _http_json(
    method: str, url: str, body: dict | None = None, timeout: float = 15.0
) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


class TestPausedGuards(unittest.TestCase):
    def _setup_runtime(self):
        tmp = tempfile.TemporaryDirectory(prefix="item38d-pause-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "test_mode": {"all_workers_mock": True},
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE_V1, _persist=False)
        snap = rt.get_snapshot(PROJECT)
        ready = next(g for g in snap["plan"]["groups"] if g["can_dispatch"])
        gid = ready["group_id"]
        rt.apply_command(
            PROJECT,
            "dispatch",
            {
                "spec_version": snap["spec_version"],
                "group_id": gid,
                "plan_revision": snap["plan"]["revision_seq"],
                "command_id": str(uuid4()),
            },
            allow_live=False,
        )
        return rt, gid

    def test_autorun_group_and_wave_paused_return_chinese_stop_detail(self) -> None:
        rt, gid = self._setup_runtime()
        _pause_plan(rt, PROJECT)

        group_res = rt._autorun_group_impl(
            PROJECT, group_id=gid, approve_pending=True, allow_live=False
        )
        self.assertEqual(group_res["stopped_reason"], "paused")
        self.assertEqual(group_res["steps"], [])
        self.assertFalse(group_res["delivered"])
        self.assertIn("暂停态", group_res["stop_detail"])
        self.assertIn("恢复执行", group_res["stop_detail"])

        wave_res = rt.autorun_wave(PROJECT, allow_live=False)
        self.assertEqual(wave_res["stopped_reason"], "paused")
        self.assertEqual(wave_res["steps"], [])
        self.assertFalse(wave_res["delivered"])
        self.assertIn("暂停态", wave_res["stop_detail"])
        self.assertIn("恢复执行", wave_res["stop_detail"])

        # Public group API also exposes the same contract.
        public_res = rt.autorun_group(PROJECT, group_id=gid, allow_live=False)
        self.assertEqual(public_res["stopped_reason"], "paused")
        self.assertIn("暂停态", public_res["stop_detail"])

    def test_http_autorun_paused_returns_409_without_queuing_job(self) -> None:
        rt, gid = self._setup_runtime()
        _pause_plan(rt, PROJECT)
        server = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
        port = server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{port}"

        for route, body in (
            ("autorun", {"group_id": gid, "approve_pending": False}),
            ("autorun_wave", {"max_parallel_groups": 2}),
            ("autorun_chain", {"max_groups": 1}),
        ):
            with self.subTest(route=route):
                status, payload = _http_json(
                    "POST",
                    f"{base}/api/projects/{PROJECT}/execution/{route}",
                    body,
                )
                self.assertEqual(status, 409, payload)
                self.assertEqual(payload.get("error_code"), "ERR_EXEC_PAUSED", payload)
                message = str(payload.get("message") or "")
                self.assertIn("暂停态", message)
                self.assertIn("恢复执行", message)
        self.assertEqual(
            [
                job
                for job in server.autorun_jobs.jobs.values()
                if job.get("project_id") == PROJECT
            ],
            [],
            "paused HTTP autorun must not queue any 202 job",
        )


class TestFailoverPausedGuard(unittest.TestCase):
    def _make_handler(self, runtime, *, execution_url=None):
        handler = object.__new__(StudioRequestHandler)
        handled = {"switched": True, "new_model": "healthy-model", "new_model_id": "m-new"}

        class _Pool:
            def failover_failed_model(self, **kwargs):
                return handled

        d_eng = SimpleNamespace(
            model_pool=_Pool(),
            apply_model_pool=lambda payload: None,
        )
        handler.server = SimpleNamespace(
            execution_runtime=runtime,
            execution_url=execution_url,
            deliberation_engine=d_eng,
            orchestrator_engine=SimpleNamespace(orchestrator_registry=object()),
        )
        handler._sync_pool_to_l2_and_l3 = lambda **kwargs: {"ok": True, "errors": []}
        return handler

    def test_failover_switches_model_but_skips_autorun_when_project_paused(self) -> None:
        class _PausedRuntime:
            def __init__(self):
                self.autorun_jobs = AutorunJobs()
                self.submitted = False

            def get_snapshot(self, project_id):
                return {"paused": True, "project_id": project_id}

            def autorun_group(self, *args, **kwargs):
                self.submitted = True
                raise AssertionError("paused project must not submit autorun_group")

            def invalidate_snapshot_cache(self, project_id):
                return None

        rt = _PausedRuntime()
        handler = self._make_handler(rt)
        res = handler._handle_failover_model_pool(
            {
                "project_id": PROJECT,
                "retry_group_id": "TG-RETRY-1",
                "approve_pending": True,
                "max_workers": 2,
            }
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["failover"]["switched"])
        self.assertEqual(
            res["autorun"],
            {
                "accepted": False,
                "reason": "paused",
                "message": "已切换健康模型，但项目处于暂停态，请先点击「▶ 恢复执行」后继续。",
            },
        )
        self.assertFalse(rt.submitted)
        self.assertEqual(rt.autorun_jobs.jobs, {})

    def test_failover_over_http_detects_paused_live_status_and_skips_submit(self) -> None:
        handler = self._make_handler(None, execution_url="http://127.0.0.1:9")
        with patch(
            "studio.server._fetch_l3_json", return_value={"paused": True}
        ), patch(
            "studio.server._open_exec_connection",
            side_effect=AssertionError("paused failover must not POST autorun"),
        ):
            res = handler._handle_failover_model_pool(
                {
                    "project_id": PROJECT,
                    "retry_group_id": "TG-RETRY-1",
                    "allow_live": True,
                }
            )
        self.assertTrue(res["failover"]["switched"])
        self.assertEqual(res["autorun"].get("reason"), "paused")
        self.assertFalse(res["autorun"].get("accepted"))


class TestQaFinalProgressStages(unittest.TestCase):
    def test_run_level1_checks_qa_final_emits_per_sys_progress_safely(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item38d-l1-progress-") as tmp:
            root = Path(tmp)
            rt = StandaloneExecutionRuntime(
                {
                    "state_root": str(root / "state"),
                    "integration_owner": "execution",
                    "execution_reconcile_interval_seconds": 0,
                },
                base_dir=ROOT,
                force_mock=True,
            )
            self.addCleanup(rt.close)
            session = rt.load_handoff(FIXTURE_V1, engine_plugin_id="html5-web")
            bundle = rt._bundles[PROJECT]
            qa_task = session.tasks["QA-FINAL"]
            sys_ids = sorted(
                t.task_id
                for t in session.tasks.values()
                if t.kind.value == "SYS" and t.req_id
            )
            self.assertEqual(sys_ids, ["SYS-001", "SYS-002"])
            events: list[tuple] = []
            workdir = root / "work"
            workdir.mkdir()

            def _fake_load(_workdir, req_id):
                events.append(("load_scenarios", req_id))
                return []

            def _fake_replay(_scenarios, _workdir, req_id, **kwargs):
                events.append(("replay", req_id))
                return True, [], {"req_id": req_id, "run_mode": "REAL"}

            def _progress(idx, total, req_id):
                events.append(("progress", idx, total, req_id))

            manifest = ArtifactManifest(task_id="QA-FINAL", attempt=1, files=[])
            with patch(
                "se_contracts.level1.load_scenarios_from_dir", side_effect=_fake_load
            ), patch(
                "se_contracts.level1.run_scenarios_replay_with_evidence",
                side_effect=_fake_replay,
            ), patch(
                "se_contracts.level1.find_tautological_scenarios", return_value=[]
            ):
                report = run_level1_checks(
                    session,
                    bundle,
                    qa_task,
                    manifest,
                    workdir,
                    [],
                    is_mock_mode=True,
                    progress_cb=_progress,
                )
            self.assertTrue(report.passed, report.failed_checks)
            progress_events = [e for e in events if e and e[0] == "progress"]
            self.assertEqual(
                progress_events,
                [
                    ("progress", 1, 2, "SYS-001"),
                    ("progress", 2, 2, "SYS-002"),
                ],
            )
            self.assertLess(
                events.index(("progress", 1, 2, "SYS-001")),
                events.index(("replay", "SYS-001")),
            )
            self.assertLess(
                events.index(("progress", 2, 2, "SYS-002")),
                events.index(("replay", "SYS-002")),
            )

            # Faulty callback must never affect QA-FINAL acceptance.
            def _boom(_idx, _total, _req_id):
                raise RuntimeError("progress callback exploded")

            with patch(
                "se_contracts.level1.load_scenarios_from_dir", return_value=[]
            ), patch(
                "se_contracts.level1.run_scenarios_replay_with_evidence",
                return_value=(True, [], {"req_id": "SYS-001", "run_mode": "REAL"}),
            ), patch(
                "se_contracts.level1.find_tautological_scenarios", return_value=[]
            ):
                report2 = run_level1_checks(
                    session,
                    bundle,
                    qa_task,
                    manifest,
                    workdir,
                    [],
                    is_mock_mode=True,
                    progress_cb=_boom,
                )
            self.assertTrue(report2.passed, report2.failed_checks)


class TestQaFinalStageProgressOrder(DirectMergerFixture):
    def test_qa_final_emits_stage_progress_in_order_with_per_sys_callbacks(self) -> None:
        self.driver.merger.release_plan_provider = (
            lambda pid, spec: {"groups": {BOOT: {}, M01_CORE: {}}}
        )
        self.assert_merged(self.driver.merge(self.factory.build(BOOT)), BOOT)
        self.assert_merged(self.driver.merge(self.factory.build(M01_CORE)), M01_CORE)
        merger = self.driver.merger
        merger.declare_complete(PROJECT, SPEC, declared_by="human_director")
        merger.qa_config = {
            "adapter": "openai-compat",
            "provider": "real-provider",
            "model": "item38-real-qa",
        }
        events: list[dict] = []
        order_checks: dict[str, list[str]] = {}
        bs_rec = SimpleNamespace(
            result="PASS",
            run_mode="REAL",
            evidence={},
            model_dump=lambda mode="json": {
                "result": "PASS",
                "run_mode": "REAL",
                "evidence": {},
            },
        )
        gate_contract = SimpleNamespace(engine="web-canvas-ts", identity={})
        gate = {
            "approval_id": "item38-gate",
            "acceptance_basis_sha256": "a" * 64,
            "head_commit": "b" * 40,
            "head_tree": "c" * 40,
        }

        def _fake_release_gate(*_args, **_kwargs):
            order_checks["release_gate"] = [ev.get("stage") for ev in events]
            return gate_contract, gate

        def _fake_l1(
            _session, _bundle, _task, _manifest, _workdir, _changed,
            *, is_mock_mode=False, progress_cb=None, **_kwargs
        ):
            order_checks["scenario_replay"] = [ev.get("stage") for ev in events]
            self.assertFalse(is_mock_mode)
            self.assertTrue(callable(progress_cb), "QA-FINAL must pass per-SYS progress_cb")
            progress_cb(1, 2, "SYS-001")
            progress_cb(2, 2, "SYS-002")
            return Level1Report(
                passed=True,
                failed_checks=[],
                manual_required=[],
                details={},
                check_records=[],
            )

        def _auditor(_sess, _checkout):
            order_checks["deliverable_audit"] = [ev.get("stage") for ev in events]
            return {
                "passed": True,
                "errors": [],
                "checks": {"engine_plugin_registered": True},
            }

        merger.deliverable_auditor = _auditor
        with patch.object(
            merger._manager,
            "run_build_and_smoke",
            return_value=(True, bs_rec, None),
        ), patch.object(
            merger, "_release_gate", side_effect=_fake_release_gate
        ), patch.object(
            merger, "_release_contract", return_value=None
        ), patch.object(
            merger, "_frozen_scenarios", return_value={}
        ), patch(
            "execution_plane.total_merger.run_release_entry",
            return_value=({}, []),
        ), patch(
            "execution_plane.total_merger.run_level1_checks",
            side_effect=_fake_l1,
        ), patch(
            "execution_plane.total_merger.run_level2_qa",
            return_value=Level2Report(
                decision="PASS",
                reviewer_model="item38-real-reviewer",
                findings=[],
                notes="终检通过",
            ),
        ):
            report = merger.run_qa_final(
                PROJECT,
                SPEC,
                session=self.factory.session,
                bundle=self.factory.bundle,
                progress_cb=events.append,
            )

        self.assertIsNotNone(report)
        stages = [str(ev.get("stage") or "") for ev in events]
        for stage in (
            "build_smoke",
            "release_gate",
            "scenario_replay",
            "deliverable_audit",
        ):
            self.assertIn(stage, stages, stages)
        self.assertLess(stages.index("build_smoke"), stages.index("release_gate"))
        self.assertLess(stages.index("release_gate"), stages.index("scenario_replay"))
        self.assertLess(stages.index("scenario_replay"), stages.index("deliverable_audit"))

        # Each stage callback fires before its actual heavy operation starts.
        self.assertIn("release_gate", order_checks.get("release_gate", []))
        self.assertIn("build_smoke", order_checks.get("release_gate", []))
        self.assertIn("scenario_replay", order_checks.get("scenario_replay", []))
        self.assertIn("deliverable_audit", order_checks.get("deliverable_audit", []))

        per_sys = [
            (ev.get("current"), ev.get("total"), ev.get("req_id"))
            for ev in events
            if ev.get("stage") == "scenario_replay" and ev.get("current") is not None
        ]
        self.assertEqual(
            per_sys,
            [
                (1, 2, "SYS-001"),
                (2, 2, "SYS-002"),
            ],
        )


class TestReworkTargetAttribution(unittest.TestCase):
    def _multi_task_group(self):
        return {
            "items": {
                "SYS-001": {
                    "task_id": "SYS-001",
                    "write_scope": ["game/src/"],
                    "versions": [
                        {
                            "version": 1,
                            "files": [
                                {"path": "game/src/systems/sys-001/sys-001_system.json"}
                            ],
                        }
                    ],
                },
                "NAR-001": {
                    "task_id": "NAR-001",
                    "write_scope": ["game/src/narrative/"],
                    "versions": [
                        {
                            "version": 1,
                            "files": [{"path": "game/src/narrative/story.json"}],
                        }
                    ],
                },
                "ART-001": {
                    "task_id": "ART-001",
                    "write_scope": ["game/assets/art/"],
                    "versions": [
                        {
                            "version": 1,
                            "files": [
                                {"path": "game/assets/art/art-001/index.yaml"}
                            ],
                        }
                    ],
                },
                "AUD-001": {
                    "task_id": "AUD-001",
                    "write_scope": ["game/scripts/"],
                    "versions": [
                        {
                            "version": 1,
                            "files": [
                                {"path": "game/assets/audio/aud-001/index.yaml"}
                            ],
                        }
                    ],
                },
            },
            "candidate": {
                "items": {
                    "SYS-001": {
                        "files": {
                            "game/src/systems/sys-001/sys-001_system.json": "1" * 64
                        }
                    },
                    "NAR-001": {
                        "files": {"game/src/narrative/story.json": "2" * 64}
                    },
                    "ART-001": {
                        "files": {
                            "game/assets/art/art-001/index.yaml": "3" * 64
                        }
                    },
                    "AUD-001": {
                        "files": {
                            "game/assets/audio/aud-001/index.yaml": "4" * 64
                        }
                    },
                }
            },
        }

    @staticmethod
    def _pending_review(**overrides):
        pr = {
            "stage": "total_reject",
            "reason": "终检退回：多任务组中单个子项失败",
            "proposed_scope": None,
            "proposed_task_id": None,
        }
        pr.update(overrides)
        return pr

    def test_finding_res_symbol_path_targets_single_task_by_known_files(self) -> None:
        group = self._multi_task_group()
        failure = {
            "code": "E8_L2_QA_FAILED",
            "detail": "终检多任务组退回",
            "evidence": {
                "findings": [
                    {
                        "ac_id": "AC-1",
                        "result": "FAIL",
                        "failing_symbol_or_path": (
                            "res://game/src/narrative/story.json::show_line:42"
                        ),
                    },
                    {
                        "ac_id": "AC-PASS",
                        "result": "PASS",
                        "failing_symbol_or_path": "game/src/systems/sys-001/sys-001_system.json",
                    },
                ]
            },
        }
        ids = _infer_rework_target_task_ids(group, self._pending_review(), failure)
        self.assertEqual(ids, ["NAR-001"])

    def test_finding_res_script_path_targets_single_task_by_write_scope(self) -> None:
        group = self._multi_task_group()
        failure = {
            "code": "E8_L2_QA_FAILED",
            "detail": "终检退回",
            "evidence": {
                "findings": [
                    {
                        "ac_id": "AC-2",
                        "result": "FAIL",
                        "failing_symbol_or_path": (
                            "res://scripts/audio_bus.gd::play_sfx:42"
                        ),
                    }
                ]
            },
        }
        ids = _infer_rework_target_task_ids(group, self._pending_review(), failure)
        self.assertEqual(ids, ["AUD-001"])

    def test_finding_path_with_line_suffix_targets_single_task_not_whole_group(self) -> None:
        group = self._multi_task_group()
        failure = {
            "code": "E8_L2_QA_FAILED",
            "detail": "终检退回",
            "evidence": {
                "findings": [
                    {
                        "ac_id": "AC-3",
                        "result": "FAIL",
                        "path": "game/src/main.gd:88",
                    }
                ]
            },
        }
        ids = _infer_rework_target_task_ids(group, self._pending_review(), failure)
        self.assertEqual(ids, ["SYS-001"])
        self.assertNotIn("ART-001", ids)
        self.assertNotIn("AUD-001", ids)
        self.assertNotIn("NAR-001", ids)


if __name__ == "__main__":
    unittest.main()

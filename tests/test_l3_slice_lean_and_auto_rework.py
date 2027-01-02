"""Tests for L3 3-tier slice verification, 0-token lean coordination, auto-rework, and reload-binding."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from execution_plane import StandaloneExecutionRuntime
from execution_plane._service_produce import _inspect_svg_telemetry
from execution_plane.ai import ExecutionAiRunner, Calls, Roster, _lean_coord_enabled
from execution_plane.server import (
    ExecutionHTTPServer,
    _extract_deterministic_rejection_code,
    _is_auto_reworkable_total_rejection,
)
from se_contracts.budget import BudgetGuard
from se_contracts.schemas import BudgetState, OrchestratorError

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

ART_AUD_NAR_SYS_TEMPLATE = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-SLICE-A
    checkpoint: TG-SLICE-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
"""


@contextmanager
def _env(overrides: dict[str, str | None]):
    saved = {k: os.environ.get(k) for k in overrides}
    try:
        for k, v in overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class _SpyCalls:
    """Fake Calls instance recording every LLM invocation without network I/O."""

    def __init__(self, responses=None):
        self.invocations: list[tuple[str, str]] = []
        self._responses = list(responses or [])
        self.roster = None
        self.last_model_used = "spy-model"
        self.last_served_model = "spy-model"
        self.last_used_fallback = False

    def call(self, spec, prompt, payload):
        self.invocations.append((spec.model or spec.provider, prompt))
        if self._responses:
            return self._responses.pop(0)
        return {"passed": True, "reason": "spy ok"}

    @staticmethod
    def note(text):
        return str(text or "").strip()[:400]


def _make_live_roster() -> Roster:
    roster = Roster.defaults().model_copy(deep=True)
    roster.mode = "api"
    for agent in roster.producers:
        agent.adapter = "http"
        agent.provider = "compatible"
        agent.model = f"prod-{agent.discipline}"
        agent.api_base = "http://127.0.0.1:1/v1"
        agent.api_key_env = "SE_EXEC_TEST_API_KEY"
    for disc, agent in roster.reviewers.items():
        agent.adapter = "http"
        agent.provider = "compatible"
        agent.model = f"rev-{disc}"
        agent.api_base = "http://127.0.0.1:1/v1"
        agent.api_key_env = "SE_EXEC_TEST_API_KEY"
    roster.dispatch.adapter = "http"
    roster.dispatch.provider = "compatible"
    roster.dispatch.model = "live-dispatch"
    roster.dispatch.api_base = "http://127.0.0.1:1/v1"
    roster.dispatch.api_key_env = "SE_EXEC_TEST_API_KEY"
    roster.merge.adapter = "http"
    roster.merge.provider = "compatible"
    roster.merge.model = "live-merge"
    roster.merge.api_base = "http://127.0.0.1:1/v1"
    roster.merge.api_key_env = "SE_EXEC_TEST_API_KEY"
    return roster


def _http_post_json(url: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = Request(
        url,
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Origin": url.split("/api/")[0]},
    )
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class LeanCoordTest(unittest.TestCase):
    def test_lean_coord_flag(self):
        with _env({"SE_EXEC_LEAN_VERIFY": None, "SE_EXEC_REQUIRE_MERGE_AI": None}):
            self.assertFalse(_lean_coord_enabled())
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_EXEC_REQUIRE_MERGE_AI": None}):
            self.assertTrue(_lean_coord_enabled())
        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_EXEC_REQUIRE_MERGE_AI": "1"}):
            self.assertFalse(_lean_coord_enabled())

    def test_dispatch_and_merge_are_zero_token_deterministic_in_lean_mode(self):
        runner = ExecutionAiRunner(BudgetGuard())
        roster = _make_live_roster()
        session = type("Sess", (), {"project_id": PROJECT, "spec_version": SPEC})()
        budget = BudgetState(calls_cap=10, cost_cap=10.0, per_attempt_call_cap=4)

        prepared_dispatch = {
            "roster": roster,
            "plan_pin": "pin-1",
            "groups": [
                {
                    "group_id": "TG-A",
                    "tasks": [
                        {"task_id": "SYS-001", "discipline": "system"},
                        {"task_id": "ART-001", "discipline": "art"},
                    ],
                },
                {
                    "group_id": "TG-B",
                    "tasks": [{"task_id": "NAR-001", "discipline": "narrative"}],
                },
            ],
        }
        prepared_merge = {
            "roster": roster,
            "group": {
                "group_id": "TG-A",
                "items": {
                    "C": {"depends_on": ["B"]},
                    "B": {"depends_on": ["A"]},
                    "A": {"depends_on": []},
                },
            },
            "package": {
                "items": {
                    "A": {"files": []},
                    "B": {"files": []},
                    "C": {"files": []},
                },
                "bindings": [],
            },
            "package_sha256": "deadbeef" * 8,
        }

        with _env({"SE_EXEC_LEAN_VERIFY": "1", "SE_EXEC_REQUIRE_MERGE_AI": None}):
            d_key = runner.reserve_inflight(PROJECT, "dispatch", prepared_dispatch, budget)
            self.assertEqual(runner._inflight[d_key], 0)
            runner.release_inflight(d_key)

            m_key = runner.reserve_inflight(PROJECT, "merge", prepared_merge, budget)
            self.assertEqual(runner._inflight[m_key], 0)
            runner.release_inflight(m_key)

            spy = _SpyCalls()
            d_out = runner.run_prepared(None, session, None, "dispatch", prepared_dispatch, spy)
            self.assertEqual(d_out["group_id"], "TG-A")
            self.assertEqual(d_out["decision"]["model"], "deterministic-lean")
            self.assertIn("0-Token", d_out["decision"]["reason"])
            self.assertEqual(spy.invocations, [])

            m_out = runner.run_prepared(None, session, None, "merge", prepared_merge, spy)
            self.assertEqual(m_out["merge_ai"]["order"], ["A", "B", "C"])
            self.assertEqual(m_out["merge_ai"]["model"], "deterministic-lean")
            self.assertIn("Kahn", m_out["merge_ai"]["summary"])
            self.assertEqual(spy.invocations, [])

        # Default off keeps LLM invocation path active.
        with _env({"SE_EXEC_LEAN_VERIFY": None, "SE_EXEC_REQUIRE_MERGE_AI": None}):
            d_key = runner.reserve_inflight(PROJECT, "dispatch", prepared_dispatch, budget)
            self.assertEqual(runner._inflight[d_key], 1)
            runner.release_inflight(d_key)

            spy = _SpyCalls([
                {
                    "group_id": "TG-A",
                    "reason": "llm dispatch",
                    "assignments": {
                        "SYS-001": d_out["decision"]["assignments"]["SYS-001"],
                        "ART-001": d_out["decision"]["assignments"]["ART-001"],
                    },
                },
                {"order": ["A", "B", "C"], "summary": "llm merge"},
            ])
            d_live = runner.run_prepared(None, session, None, "dispatch", prepared_dispatch, spy)
            m_live = runner.run_prepared(None, session, None, "merge", prepared_merge, spy)
            self.assertEqual(len(spy.invocations), 2)
            self.assertEqual(d_live["decision"]["model"], "live-dispatch")
            self.assertEqual(m_live["merge_ai"]["model"], "live-merge")


class SvgTelemetryAndTier1LeanReviewTest(unittest.TestCase):
    def test_inspect_svg_telemetry_cases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(_inspect_svg_telemetry([{"path": "a.txt"}], root))

            valid_svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
                '<rect x="4" y="4" width="56" height="56" fill="#224466"/></svg>'
            )
            (root / "ok.svg").write_text(valid_svg, encoding="utf-8")
            res_ok = _inspect_svg_telemetry([{"path": "ok.svg"}], root)
            self.assertEqual(res_ok["check_id"], "ART.SVG.PHYSICAL.v1")
            self.assertEqual(res_ok["result"], "PASS")
            self.assertTrue(res_ok["evidence"]["passed"])

            (root / "broken.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><rect>', encoding="utf-8")
            res_broken = _inspect_svg_telemetry([{"path": "broken.svg"}], root)
            self.assertEqual(res_broken["result"], "FAIL")
            self.assertIn("invalid_svg_xml", res_broken["detail"])

            (root / "tiny.svg").write_text('<svg><rect/></svg>', encoding="utf-8")
            res_tiny = _inspect_svg_telemetry([{"path": "tiny.svg"}], root)
            self.assertEqual(res_tiny["result"], "FAIL")
            self.assertIn("svg_too_small", res_tiny["detail"])

            empty_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">   </svg>'
            (root / "empty.svg").write_text(empty_svg, encoding="utf-8")
            res_empty = _inspect_svg_telemetry([{"path": "empty.svg"}], root)
            self.assertEqual(res_empty["result"], "FAIL")
            self.assertIn("no_graphic_elements", res_empty["detail"])

            not_svg = '<div xmlns="http://www.w3.org/1999/xhtml"><rect x="0" y="0" width="10" height="10"/></div>'
            (root / "not.svg").write_text(not_svg, encoding="utf-8")
            res_not = _inspect_svg_telemetry([{"path": "not.svg"}], root)
            self.assertEqual(res_not["result"], "FAIL")
            self.assertIn("root_not_svg", res_not["detail"])

    def _new_runtime(self):
        tmp = tempfile.TemporaryDirectory(prefix="l3-tier1-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "tpl.yaml"
        tpl.write_text(ART_AUD_NAR_SYS_TEMPLATE, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=False,
        )
        self.addCleanup(rt.close)
        sess = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        return rt, sess, rt._bundles[sess.project_id]

    def _run_produce_with_kind(self, kind_value: str, task_id: str, rel_path: str, content: bytes):
        rt, sess, bundle = self._new_runtime()
        roster = _make_live_roster()
        from se_contracts.schemas import TaskKind, TaskRecord

        kind = TaskKind(kind_value)
        sess.tasks[task_id] = TaskRecord(
            task_id=task_id,
            title=f"Test {task_id}",
            kind=kind,
            dev_stage="DEV_STAGE_2",
            role=f"ROLE_{kind_value}",
            gdd_ref="GDD-001",
            priority="P0",
            depends_on=[],
            writable_paths=[rel_path.rsplit("/", 1)[0] + "/"],
        )
        disc_map = {
            TaskKind.ART: "art",
            TaskKind.AUD: "audio",
            TaskKind.NAR: "narrative",
            TaskKind.SYS: "system",
            TaskKind.TECH: "system",
        }
        target_disc = disc_map[kind]
        agent = next(a for a in roster.producers if a.discipline == target_disc)
        reviewer = roster.reviewer_for(agent.discipline)
        sha = hashlib.sha256(content).hexdigest()
        item = {
            "task_id": task_id,
            "source_task_id": task_id,
            "title": f"Test {task_id}",
            "discipline": agent.discipline,
            "write_scope": [rel_path.rsplit("/", 1)[0] + "/"],
            "versions": [],
            "feedback": [],
            "acceptance_criteria": [],
            "depends_on": [],
        }
        group = {"group_id": "TG-TEST", "items": {task_id: item}}
        budget = {"calls_cap": 10, "cost_cap": 10.0, "per_attempt_call_cap": 4, "calls_used": 0, "cost_used": 0.0}

        class _PassReport:
            passed = True
            manual_required = False

            @staticmethod
            def model_dump(mode="json"):
                return {"passed": True, "manual_required": False}

        def _fake_materialize(files, root, **_kwargs):
            return None

        spy = _SpyCalls([{"passed": True, "reason": "full review executed"}])

        def _fake_producer(spec, prompt, payload):
            if spec is reviewer:
                return spy.call(spec, prompt, payload)
            return {
                "files": [{"path": rel_path, "text": content.decode("utf-8", errors="replace")}],
                "summary": "produced",
            }

        fake_calls = type(
            "FC",
            (),
            {
                "call": staticmethod(_fake_producer),
                "note": staticmethod(lambda x: str(x or "")[:400]),
                "last_model_used": "prod-model",
                "last_served_model": "prod-model",
                "last_used_fallback": False,
                "roster": roster,
            },
        )()

        with patch("execution_plane._service_produce._svc") as mock_svc:
            real_svc = __import__("execution_plane.service", fromlist=["*"])
            mock_svc.side_effect = lambda: real_svc
            # Keep real _svc helpers while stubbing only L1 checks for isolated unit test.
            with (
                patch.object(real_svc, "run_level1_checks_guarded", return_value=_PassReport()),
                patch.object(real_svc, "stage_l1_replay_harness", return_value=None),
                patch.object(real_svc, "_stage_sys_scenarios", return_value=[]),
            ):
                mock_svc.side_effect = None
                mock_svc.return_value = real_svc
                with _env({"SE_EXEC_LEAN_VERIFY": "1"}):
                    artifact = rt.service._produce(
                        sess,
                        bundle,
                        group,
                        item,
                        budget,
                        agent=agent,
                        reviewer=reviewer,
                        calls=fake_calls,
                        review_lock=threading.Lock(),
                    )
        return artifact, spy.invocations

    def test_tier1_skips_llm_review_and_enforces_svg_while_sys_keeps_review(self):
        valid_svg = (
            b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            b'<rect x="2" y="2" width="60" height="60" fill="#112233"/></svg>'
        )
        broken_svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect x="2" y="2"'

        art_ok, rev_calls_ok = self._run_produce_with_kind(
            "ART", "ART-901", "game/assets/art/hero.svg", valid_svg
        )
        self.assertEqual(rev_calls_ok, [])
        checks_ok = {c["check_id"]: c for c in art_ok["checks"]}
        self.assertEqual(checks_ok["ART.SVG.PHYSICAL.v1"]["result"], "PASS")
        self.assertEqual(checks_ok["AI.REVIEW.v1"]["result"], "PASS")
        self.assertEqual(checks_ok["AI.REVIEW.v1"]["evidence"]["run_mode"], "LEAN_PHYSICAL_ONLY")
        self.assertTrue(checks_ok["AI.REVIEW.v1"]["evidence"]["lean_skipped"])

        art_bad, rev_calls_bad = self._run_produce_with_kind(
            "ART", "ART-902", "game/assets/art/bad.svg", broken_svg
        )
        self.assertEqual(rev_calls_bad, [])
        checks_bad = {c["check_id"]: c for c in art_bad["checks"]}
        self.assertEqual(checks_bad["ART.SVG.PHYSICAL.v1"]["result"], "FAIL")
        self.assertEqual(checks_bad["AI.REVIEW.v1"]["result"], "FAIL")
        self.assertEqual(checks_bad["AI.REVIEW.v1"]["evidence"]["run_mode"], "LEAN_PHYSICAL_ONLY")

        nar_ok, rev_calls_nar = self._run_produce_with_kind(
            "NAR", "NAR-901", "game/assets/narrative/intro.yaml", b"scene: intro\nlines: ['hi']\n"
        )
        self.assertEqual(rev_calls_nar, [])
        nar_checks = {c["check_id"]: c for c in nar_ok["checks"]}
        self.assertEqual(nar_checks["AI.REVIEW.v1"]["evidence"]["run_mode"], "LEAN_PHYSICAL_ONLY")

        # Tier 2 SYS MUST still call reviewer LLM even when SE_EXEC_LEAN_VERIFY=1.
        sys_ok, rev_calls_sys = self._run_produce_with_kind(
            "SYS", "SYS-901", "game/src/systems/demo.js", b"export const ok = true;\n"
        )
        self.assertEqual(len(rev_calls_sys), 1)
        sys_checks = {c["check_id"]: c for c in sys_ok["checks"]}
        self.assertEqual(sys_checks["AI.REVIEW.v1"]["result"], "PASS")
        self.assertNotIn("lean_skipped", sys_checks["AI.REVIEW.v1"]["evidence"])


class AutoReworkTotalRejectTest(unittest.TestCase):
    def test_classifier_distinguishes_deterministic_build_vs_human_review(self):
        self.assertTrue(_is_auto_reworkable_total_rejection({
            "stage": "total_reject",
            "failure_code": "E8_BUILD_SMOKE_FAILED",
            "reason": "node syntax check failed",
        }))
        self.assertTrue(_is_auto_reworkable_total_rejection({
            "stage": "total_reject",
            "reason": "SyntaxError: Unexpected token ',' in main.js",
        }))
        self.assertEqual(
            _extract_deterministic_rejection_code({
                "stage": "total_reject",
                "reason": "ReferenceError: foo is not defined",
            }),
            "REFERENCEERROR",
        )
        self.assertTrue(_is_auto_reworkable_total_rejection(
            {"stage": "total_reject", "reason": "failed"},
            {"code": "E8_UNIT_TEST_FAILED", "detail": "CONTRACT.ID.CLOSED violated"},
        ))
        self.assertFalse(_is_auto_reworkable_total_rejection({
            "stage": "total_reject",
            "reason": "美术风格与预期主题不一致，请人工审阅调色板。",
        }))
        self.assertFalse(_is_auto_reworkable_total_rejection({
            "stage": "accept_reject",
            "failure_code": "E8_BUILD_SMOKE_FAILED",
            "reason": "not total_reject stage",
        }))
        self.assertFalse(_is_auto_reworkable_total_rejection({
            "stage": "total_reject",
            "failure_code": "SUSPENDED_REQ_DEFECT",
            "reason": "SyntaxError in spec",
        }))

    def test_autorun_auto_resolves_deterministic_pending_review_and_pauses_on_human(self):
        tmp = tempfile.TemporaryDirectory(prefix="l3-autorework-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "tpl.yaml"
        tpl.write_text(ART_AUD_NAR_SYS_TEMPLATE, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
                "execution_autorun": {"max_item_retries": 2},
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        sess = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        from se_contracts.schemas import TaskStatus
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "0123456789abcdef"
        rt.apply_command(PROJECT, "dispatch", {"group_id": "TG-SLICE-A", "spec_version": SPEC, "command_id": "cmd-disp"})

        def _seed_pending_review(pr: dict, failure: dict | None = None):
            with closing(rt.service._connect()) as db, db:
                row = db.execute(
                    "SELECT state FROM execution_plans WHERE project_id=? AND spec_version=?",
                    (PROJECT, SPEC),
                ).fetchone()
                plan = json.loads(row[0])
                grp = plan["dispatched"]["TG-SLICE-A"]
                grp["candidate"] = {
                    "candidate_id": "cand-1",
                    "package_sha256": "a" * 64,
                    "items": {"SYS-001": {"sha256": "b" * 64, "files": [], "checks": []}},
                }
                grp["delivery"] = {"status": "TECH_REJECTED", "package_sha256": "a" * 64}
                grp["pending_review"] = pr
                if failure:
                    grp["last_total_rejection"] = {"status": "TECH_REJECTED", "failure": failure}
                db.execute(
                    "UPDATE execution_plans SET state=? WHERE project_id=? AND spec_version=?",
                    (json.dumps(plan, ensure_ascii=False), PROJECT, SPEC),
                )
            rt.invalidate_snapshot_cache(PROJECT)

        # Case 1: human/aesthetic review MUST stay paused.
        _seed_pending_review({
            "review_id": "rev-human-1",
            "stage": "total_reject",
            "reason": "整体美术氛围需要人类总监确认",
            "candidate_id": "cand-1",
            "package_sha256": "a" * 64,
        })
        res_human = rt.autorun_group(PROJECT, group_id="TG-SLICE-A", approve_pending=True, allow_live=False)
        self.assertIn("待人工裁决", res_human["stopped_reason"] or "")
        self.assertFalse(any(s.get("action") == "auto_resolve_total_reject" for s in res_human["steps"]))

        # Case 2: deterministic E8_BUILD_SMOKE_FAILED / SyntaxError auto-resolves into rework.
        _seed_pending_review(
            {
                "review_id": "rev-syntax-1",
                "stage": "total_reject",
                "failure_code": "E8_BUILD_SMOKE_FAILED",
                "reason": "SyntaxError: missing comma in [SYS-001]",
                "candidate_id": "cand-1",
                "package_sha256": "a" * 64,
                "proposed_scope": "item",
                "proposed_task_id": "SYS-001",
            },
            failure={"code": "E8_BUILD_SMOKE_FAILED", "detail": "SyntaxError: missing comma"},
        )
        res_auto = rt.autorun_group(PROJECT, group_id="TG-SLICE-A", approve_pending=True, allow_live=False)
        self.assertTrue(
            any(s.get("action") == "auto_resolve_total_reject" and s.get("target_task_id") == "SYS-001"
                for s in res_auto["steps"]),
            res_auto["steps"],
        )


class ReloadProjectBindingTest(unittest.TestCase):
    def _new_runtime(self):
        tmp = tempfile.TemporaryDirectory(prefix="l3-reload-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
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
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        return rt, root

    def test_reload_binding_succeeds_pre_merge_and_rejects_after_merge(self):
        rt, _root = self._new_runtime()
        # Seed a stale pre-merge plan row (0 merged packages).
        with closing(rt.service._connect()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO execution_plans (project_id, spec_version, state) VALUES (?, ?, ?)",
                (PROJECT, SPEC, json.dumps({"graph_sha256": "stale-plan-sha", "dispatched": {}})),
            )

        res = rt.reload_project_binding(
            PROJECT,
            handoff_dir=str(FIXTURE),
            engine_plugin_id="godot4-2d",
            plan_sha256="stale-plan-sha",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["engine_plugin_id"], "godot4-2d")
        self.assertEqual(res["merged_packages"], 0)
        self.assertTrue(res["plan_sha256_reset"])

        loaded = json.loads((rt.state_root / "_loaded_projects.json").read_text(encoding="utf-8"))
        self.assertEqual(loaded[PROJECT]["engine_plugin_id"], "godot4-2d")
        with closing(rt.service._connect()) as db:
            cnt = db.execute("SELECT COUNT(*) FROM execution_plans WHERE project_id=?", (PROJECT,)).fetchone()[0]
        self.assertEqual(cnt, 0)

        # Now insert a MERGED package row -> reload MUST refuse with 409 ERR_EXEC_CONFLICT.
        with closing(rt.service._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS total_packages ("
                "project_id TEXT, spec_version TEXT, group_id TEXT, package_sha256 TEXT, status TEXT)"
            )
            db.execute(
                "INSERT INTO total_packages (project_id, spec_version, group_id, package_sha256, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (PROJECT, SPEC, "TG-1", "c" * 64, "MERGED"),
            )
        with self.assertRaises(OrchestratorError) as ctx:
            rt.reload_project_binding(
                PROJECT,
                handoff_dir=str(FIXTURE),
                engine_plugin_id="html5-web",
            )
        self.assertEqual(ctx.exception.code, "ERR_EXEC_CONFLICT")

    def test_http_reload_binding_route(self):
        rt, _root = self._new_runtime()
        srv = ExecutionHTTPServer(("127.0.0.1", 0), rt, ROOT / "frontend")
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/api/projects/{PROJECT}/reload-binding"
            code, body = _http_post_json(url, {
                "handoff_dir": str(FIXTURE),
                "engine_plugin_id": "godot4-2d",
                "plan_sha256": "old-sha",
            })
            self.assertEqual(code, 200, body)
            self.assertEqual(body["engine_plugin_id"], "godot4-2d")

            with closing(rt.service._connect()) as db, db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS total_packages ("
                    "project_id TEXT, spec_version TEXT, group_id TEXT, package_sha256 TEXT, status TEXT)"
                )
                db.execute(
                    "INSERT INTO total_packages (project_id, spec_version, group_id, package_sha256, status) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (PROJECT, SPEC, "TG-1", "d" * 64, "MERGED"),
                )
            code2, body2 = _http_post_json(url, {
                "handoff_dir": str(FIXTURE),
                "engine_plugin_id": "html5-web",
            })
            self.assertEqual(code2, 409, body2)
            self.assertEqual(body2["error_code"], "ERR_EXEC_CONFLICT")
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2)


class RunAllDefaultsTest(unittest.TestCase):
    def test_run_all_sets_lean_defaults_without_overriding(self):
        text = (ROOT / "run_all.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.setdefault("SE_EXEC_LEAN_VERIFY", "1")', text)
        self.assertIn('os.environ.setdefault("SE_SCENARIO_LEAN_MODE", "1")', text)


if __name__ == "__main__":
    unittest.main()

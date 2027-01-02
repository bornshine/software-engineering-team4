"""Item 45 Batch 2 regression tests.

Covers:
1. ``server._build_total_merger`` injects the real ``deliverable_auditor`` and
   real-mode QA-FINAL hard-blocks shell deliverables with ``deliverable:*``;
2. ``auto_model_failover``: strict producer call_role, same-adapter isolation
   (cross-adapter only with explicit opt-in), project-local cooldown without
   polluting global ``pool_store.probe_status``;
3. B-03: four deterministic rejection codes are auto-reworkable and
   ``force_rework_pending`` accepts a validated ``override_model`` (invalid
   models fail closed);
4. F-03: L2 ``orchestrator/e8_receiver.py`` cross-scope finding classification
   matches L3 ``execution_plane/total_verify.py``;
5. F-04: authorization auto-renewal succeeds up to 8 times, 9th rejected.
"""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane.server import (
    StandaloneExecutionRuntime,
    _AUTO_REWORKABLE_TOTAL_CODES,
    _DETERMINISTIC_TOTAL_REJECT_CODES,
    _extract_deterministic_rejection_code,
)
from execution_plane.service import ExecutionService
from se_contracts.deliverable_audit import audit_deliverable
from se_contracts.hashing import stable_json_sha256
from se_contracts.limits import (
    MAX_AUTO_AUTHORIZATION_RENEWALS,
    MODEL_FAILOVER_COOLDOWN_SEC,
)
from se_contracts.schemas import (
    Level1Report,
    Level2Report,
    OrchestratorError,
    ProjectState,
    TaskKind,
    TaskRecord,
    TaskStatus,
    TechProfile,
    VerifyFinding,
    SessionState,
)
from tests.test_item31_failover_and_cli_compact import (
    BOOT,
    FIXTURE,
    ROOT,
    V2_TPL,
    _live_roster,
    _pool_entry,
    _write_pool,
)
from tests.test_total_merger import (
    BOOT as T_BOOT,
    M01_CORE,
    PROJECT as T_PROJECT,
    SPEC as T_SPEC,
    DirectMergerFixture,
    PackageFactory,
)

PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


# ---------------------------------------------------------------------------
# 2a: deliverable_auditor injection + real-mode block / real tree calibration
# ---------------------------------------------------------------------------


def _valid_web_session(*, engine: str = "html5-web") -> SessionState:
    return SessionState(
        project_id="audit-check",
        spec_version="v1.0.0",
        canonical_sha256="0" * 64,
        scope_tier="micro_2d",
        handoff_dir=".",
        tech_profile=TechProfile(
            engine_plugin_id=engine,
            engine_selection_source="explicit_request",
            engine_selection_reason="calibration",
            runtime_harness={
                "build": "echo build-ok",
                "unit_test": "echo test-ok",
            },
        ),
    )


def _write_valid_html5_tree(root: Path) -> None:
    (root / "game" / "src").mkdir(parents=True, exist_ok=True)
    (root / "game" / "index.html").write_text(
        '<!doctype html><html><head><meta charset="utf-8"><title>Audit Valid</title>'
        "<style>body{margin:0;font-family:sans-serif}</style></head><body>"
        '<main id="app"><h1>Audit Valid Game</h1>'
        '<button data-testid="game-start">开始</button>'
        '<output data-testid="game-state" data-game-state="playing">playing</output>'
        '<section id="instructions">Click start and complete three clicks to win.</section>'
        "</main>"
        '<script type="module" src="./src/main.js"></script>'
        "</body></html>\n",
        encoding="utf-8",
    )
    (root / "game" / "styles.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    (root / "game" / "package.json").write_text(
        json.dumps({"name": "audit-valid", "version": "1.0.0", "scripts": {"build": "node tools/build.mjs", "test": "node tools/test.mjs"}}),
        encoding="utf-8",
    )
    (root / "game" / "src" / "main.js").write_text(
        "export function startGame() {\n"
        "  let score = 0;\n"
        "  const state = { playing: true };\n"
        "  function click() { score += 1; if (score >= 3) state.playing = false; }\n"
        "  return { state, click };\n"
        "}\n" + "// gameplay logic line\n" * 60,
        encoding="utf-8",
    )


def _write_shell_html5_tree(root: Path) -> None:
    (root / "game" / "src").mkdir(parents=True, exist_ok=True)
    (root / "game" / "index.html").write_text(
        '<!doctype html><html><body><script type="module" src="./src/main.js"></script></body></html>\n',
        encoding="utf-8",
    )
    (root / "game" / "styles.css").write_text("body { margin: 0; }\n", encoding="utf-8")
    (root / "game" / "package.json").write_text(
        json.dumps({"name": "audit-shell", "version": "1.0.0", "scripts": {"build": "echo build", "test": "echo test"}}),
        encoding="utf-8",
    )
    (root / "game" / "src" / "main.js").write_text(
        "export const ENGINE_READY = true;\nconsole.log('shell');\n",
        encoding="utf-8",
    )


class DeliverableAuditWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="item45b2-audit-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_standalone_merger_is_injected_with_real_auditor(self) -> None:
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.tmp / "state"),
                "execution_templates": [str(V2_TPL)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        merger = rt.service._get_total_merger()
        self.assertIsNotNone(merger)
        self.assertIsNotNone(merger.deliverable_auditor)
        self.assertIs(merger.deliverable_auditor, audit_deliverable)

    def test_real_auditor_blocks_shell_and_passes_valid_tree(self) -> None:
        valid = self.tmp / "valid"
        shell = self.tmp / "shell"
        _write_valid_html5_tree(valid)
        _write_shell_html5_tree(shell)
        session = _valid_web_session()
        valid_audit = audit_deliverable(session, valid)
        shell_audit = audit_deliverable(session, shell)
        self.assertTrue(valid_audit["passed"], valid_audit)
        self.assertFalse(shell_audit["passed"], shell_audit)
        self.assertTrue(shell_audit["errors"], shell_audit)

class QaFinalDeliverableAuditIntegrationTest(DirectMergerFixture):
    def test_real_mode_qa_final_blocks_shell_with_deliverable_reason(self) -> None:
        self.driver.merger.release_plan_provider = (
            lambda _pid, _spec: {"groups": {T_BOOT: {}, M01_CORE: {}}}
        )
        self.assert_merged(self.driver.merge(self.factory.build(T_BOOT)), T_BOOT)
        self.assert_merged(self.driver.merge(self.factory.build(M01_CORE)), M01_CORE)
        merger = self.driver.merger
        session = self.factory.session
        session.tech_profile.engine_selection_source = "studio_handoff"
        session.tech_profile.engine_selection_reason = "audit calibration"
        session.tech_profile.runtime_harness = {
            "build": "echo build-ok",
            "unit_test": "echo test-ok",
        }
        merger.declare_complete(T_PROJECT, T_SPEC, declared_by="human_director")
        # Mark merged package receipts real so QA-FINAL verification_mode is real
        # (the direct-merger fixture produces mock receipts by default).
        for row in merger.store.list_packages(T_PROJECT, T_SPEC):
            receipt = copy.deepcopy(row.get("receipt") or {})
            receipt["verification_mode"] = "real"
            merger.store.update_package(
                T_PROJECT,
                T_SPEC,
                row["group_id"],
                row["package_sha256"],
                receipt=receipt,
            )
        merger.qa_config = {
            "adapter": "openai-compat",
            "provider": "real-provider",
            "model": "item45b2-real-qa",
        }
        bs_rec = SimpleNamespace(
            result="PASS",
            run_mode="REAL",
            evidence={},
            model_dump=lambda mode="json": {"result": "PASS", "run_mode": "REAL", "evidence": {}},
        )
        gate_contract = SimpleNamespace(engine="web-canvas-ts", identity={})
        gate = {
            "approval_id": "item45b2-gate",
            "acceptance_basis_sha256": "a" * 64,
            "head_commit": "b" * 40,
            "head_tree": "c" * 40,
        }
        merger.deliverable_auditor = lambda _sess, _wd: {
            "passed": False,
            "errors": ["game/src/main.js 过小或仍为引擎插件空壳模板。"],
            "checks": {"engine_plugin_registered": True},
        }
        with patch.object(
            merger._manager, "run_build_and_smoke", return_value=(True, bs_rec, None)
        ), patch.object(
            merger, "_release_gate", return_value=(gate_contract, gate)
        ), patch.object(
            merger, "_release_contract", return_value=None
        ), patch.object(
            merger, "_frozen_scenarios", return_value={}
        ), patch(
            "execution_plane.total_merger.run_release_entry", return_value=({}, [])
        ), patch(
            "execution_plane.total_merger.run_level1_checks",
            return_value=Level1Report(
                passed=True, failed_checks=[], manual_required=[], details={}, check_records=[]
            ),
        ), patch(
            "execution_plane.total_merger.run_level2_qa",
            return_value=Level2Report(
                decision="PASS",
                reviewer_model="item45b2-real-reviewer",
                findings=[],
                notes="终检通过",
            ),
        ):
            report = merger.run_qa_final(
                T_PROJECT, T_SPEC, session=session, bundle=self.factory.bundle
            )
        data = report.model_dump(mode="json") if hasattr(report, "model_dump") else dict(report)
        self.assertFalse(data.get("passed"), data)
        self.assertTrue(
            any(
                str(reason).startswith("deliverable:")
                for reason in (data.get("blocking_reasons") or [])
            ),
            data.get("blocking_reasons"),
        )
        self.assertFalse(data.get("release_eligible"), data)


# ---------------------------------------------------------------------------
# 2b: auto_model_failover strict role, same-adapter isolation, project cooldown
# ---------------------------------------------------------------------------


def _api_roster(*, producer_adapter: str = "api", producer_provider: str = "deepseek",
                producer_model: str = "deepseek-flash") -> dict:
    return _live_roster(
        system_producer={
            "adapter": producer_adapter,
            "provider": producer_provider,
            "model": producer_model,
            "api_base": "https://api.deepseek.com/v1" if producer_adapter == "api" else "",
            "api_key_env": "DEEPSEEK_API_KEY" if producer_adapter == "api" else "GEMINI_API_KEY",
        },
        system_reviewer_model="auto/glm-5.4",
        total_qa_model="auto/deepseek-v4.1-flash",
    )


class AutoFailoverPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="item45b2-fo-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _runtime(self):
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(self.tmp / f"state_{len(list(self.tmp.iterdir()))}"),
                "execution_templates": [str(V2_TPL)],
                "integration_owner": "execution",
                "execution_reconcile_interval_seconds": 0,
            },
            base_dir=ROOT,
            force_mock=False,
        )
        self.addCleanup(rt.close)
        session = rt.load_handoff(FIXTURE, engine_plugin_id="html5-web", _persist=False)
        return rt, session.project_id

    def _seed_roster(self, rt, project_id, roster):
        cur = rt.ai_settings(project_id)
        saved = rt.ai_settings(
            project_id,
            {
                "revision": cur["revision"],
                "roster": roster,
                "actor": "test",
                "reason": "seed_item45b2",
            },
        )
        return saved["revision"]

    def _producer_exc(self, *, call_role="producer", model="deepseek-flash", provider="deepseek"):
        details = {
            "reason": "reasoning_runaway",
            "attempts": 1,
            "model": model,
            "requested_model": model,
            "provider": provider,
        }
        if call_role is not None:
            details["call_role"] = call_role
        return OrchestratorError(
            "ERR_EXEC_AI_PROVIDER",
            "模型 deepseek-flash 只输出推理、未在 77.333 秒内产出内容。",
            details,
        )

    def test_empty_call_role_rejected(self) -> None:
        rt, project_id = self._runtime()
        rev_before = self._seed_roster(rt, project_id, _api_roster())
        pool = _write_pool(
            self.tmp / "pool_role.json",
            [
                _pool_entry("magpie::auto/kimi-k3", "auto/kimi-k3", provider="magpie", adapter="api"),
            ],
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool)}):
            switched = rt._try_pool_model_failover(
                project_id,
                self._producer_exc(call_role=None),
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps,
            )
        self.assertFalse(switched)
        self.assertEqual(steps, [])
        self.assertEqual(rt.ai_settings(project_id)["revision"], rev_before)

    def test_default_blocks_cross_adapter_and_opt_in_allows_without_pool_pollution(self) -> None:
        rt, project_id = self._runtime()
        rev_before = self._seed_roster(rt, project_id, _api_roster())
        pool_path = _write_pool(
            self.tmp / "pool_cross.json",
            [
                _pool_entry(
                    "codex-cli::gpt-5-codex",
                    "gpt-5-codex",
                    provider="codex-cli",
                    adapter="cli",
                    probe_status="ok",
                ),
            ],
        )
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}):
            switched = rt._try_pool_model_failover(
                project_id,
                self._producer_exc(),
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps,
            )
        self.assertFalse(switched)
        self.assertEqual(steps, [])
        self.assertEqual(rt.ai_settings(project_id)["revision"], rev_before)
        sys_prod = next(
            p for p in rt.ai_settings(project_id)["roster"]["producers"]
            if p["discipline"] == "system"
        )
        self.assertEqual(sys_prod["adapter"], "api")
        self.assertEqual(sys_prod["model"], "deepseek-flash")
        # Structured skip event names the same-adapter isolation reason.
        with closing(sqlite3.connect(str(rt.service.database))) as db:
            rows = db.execute(
                "SELECT event FROM execution_events WHERE project_id=? ORDER BY seq",
                (project_id,),
            ).fetchall()
        events = [json.loads(row[0]) for row in rows]
        skipped = [
            e for e in events
            if e.get("event_type") == "auto_model_failover_skipped"
        ]
        self.assertTrue(skipped, events[-5:])
        self.assertEqual(skipped[-1]["payload"]["reason"], "no_same_adapter_candidate")
        # Project-local cooldown recorded; global pool probe_status not mutated to fail.
        cooldown_until = rt._model_failover_cooldown_until(
            project_id, "deepseek-flash", "deepseek"
        )
        self.assertGreater(cooldown_until, 0.0)
        saved_pool = json.loads(pool_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_pool["models"][0]["probe_status"], "ok")

        # Explicit opt-in allows the cross-adapter switch without pool pollution.
        steps2: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool_path)}):
            switched2 = rt._try_pool_model_failover(
                project_id,
                self._producer_exc(),
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps2,
                allow_cross_adapter_failover=True,
            )
        self.assertTrue(switched2)
        self.assertEqual(len(steps2), 1)
        self.assertTrue(steps2[0]["allow_cross_adapter_failover"])
        self.assertEqual(steps2[0]["to_adapter"], "cli")
        after = rt.ai_settings(project_id)
        sys_prod2 = next(p for p in after["roster"]["producers"] if p["discipline"] == "system")
        self.assertEqual(sys_prod2["adapter"], "cli")
        self.assertEqual(sys_prod2["model"], "gpt-5-codex")
        saved_pool2 = json.loads(pool_path.read_text(encoding="utf-8"))
        self.assertEqual(saved_pool2["models"][0]["probe_status"], "ok")

    def test_project_cooldown_skips_recent_failed_candidate(self) -> None:
        rt, project_id = self._runtime()
        self._seed_roster(rt, project_id, _api_roster())
        pool = _write_pool(
            self.tmp / "pool_cd.json",
            [
                _pool_entry("magpie::auto/kimi-k3", "auto/kimi-k3", provider="magpie", adapter="api"),
            ],
        )
        rt._record_model_failover_cooldown(project_id, "auto/kimi-k3", "magpie")
        steps: list[dict] = []
        with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool)}):
            switched = rt._try_pool_model_failover(
                project_id,
                self._producer_exc(),
                task_id="INTEG-RUNTIME",
                discipline="system",
                allow_live=True,
                group_id="TG-INTEG-RUNTIME",
                steps=steps,
            )
        self.assertFalse(switched)
        self.assertGreater(float(MODEL_FAILOVER_COOLDOWN_SEC), 0.0)


# ---------------------------------------------------------------------------
# B-03: deterministic codes + force_rework_pending override_model
# ---------------------------------------------------------------------------


def _override_runtime(tmp: Path) -> StandaloneExecutionRuntime:
    tpl = tmp / "template.yaml"
    tpl.write_text(
        "schema_version: execution-template/v2\n"
        "project_id: xiyou-nverguo\n"
        "spec_versions: [v1.0.0]\n"
        "groups:\n"
        "  - group_id: TG-HR-A\n"
        "    checkpoint: TG-HR-A-M1\n"
        "    items:\n"
        "      - {task_id: SYS-001, rigidity: AUTO}\n",
        encoding="utf-8",
    )
    rt = StandaloneExecutionRuntime(
        {
            "state_root": str(tmp / "state"),
            "execution_templates": [str(tpl)],
            "integration_owner": "execution",
            "execution_reconcile_interval_seconds": 0,
        },
        base_dir=ROOT,
        force_mock=True,
    )
    rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
    sess = rt._sessions[PROJECT]
    sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
    sess.tasks["TECH-001"].last_commit = "a" * 40
    return rt


def _seed_pending_review(rt: StandaloneExecutionRuntime) -> str:
    key = (PROJECT, SPEC)
    with closing(rt.service._connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        plan = rt.service._load(db, key)
        grp = plan["dispatched"]["TG-HR-A"]
        tid = next(iter(grp["items"]))
        item = grp["items"][tid]
        item["state"] = "APPROVED"
        item["claim"] = None
        item["autorun_retry_count"] = 2
        item["machine_failure_streak"] = 2
        grp["candidate"] = {
            "candidate_id": "cand-b2-1",
            "package_sha256": "3" * 64,
            "items": {tid: {"version": 1, "sha256": "1" * 64, "files": ["game/src/main.js"]}},
        }
        grp["delivery"] = {
            "status": "TECH_REJECTED",
            "candidate_id": "cand-b2-1",
            "package_sha256": "3" * 64,
            "failure": {
                "code": "E8_RELEASE_EVIDENCE",
                "detail": "unattributed_candidate_change: game/src/main.js",
                "evidence": {"reason": "unattributed_candidate_change"},
            },
        }
        grp["last_total_rejection"] = {
            "status": "TECH_REJECTED",
            "failure": {
                "code": "E8_RELEASE_EVIDENCE",
                "detail": "unattributed_candidate_change: game/src/main.js",
                "evidence": {"reason": "unattributed_candidate_change"},
            },
            "package_sha256": "3" * 64,
        }
        grp["pending_review"] = {
            "review_id": "rev-b2-1",
            "stage": "total_reject",
            "reason": "unattributed_candidate_change: game/src/main.js",
            "failure_code": "E8_RELEASE_EVIDENCE",
            "candidate_id": "cand-b2-1",
            "package_sha256": "3" * 64,
            "proposed_scope": None,
            "proposed_task_id": None,
            "proposed_evidence": None,
        }
        rt.service._save(db, key, plan)
    rt.invalidate_snapshot_cache(PROJECT)
    return tid


class B03AutoReworkAndOverrideModelTests(unittest.TestCase):
    def test_four_deterministic_codes_are_registered(self) -> None:
        for code in (
            "E8_BUILD_OVERWROTE_CANDIDATE",
            "E8_INTEG_RUNTIME_STATIC",
            "E8_L1_FAILED",
            "INTEG_L1_FAILED",
        ):
            self.assertIn(code, _AUTO_REWORKABLE_TOTAL_CODES, code)
            self.assertIn(code, _DETERMINISTIC_TOTAL_REJECT_CODES, code)
            self.assertEqual(
                _extract_deterministic_rejection_code(
                    {"failure_code": code, "reason": "deterministic failure"},
                    {},
                ),
                code,
            )

    def test_force_rework_pending_override_model_valid_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory(prefix="item45b2-ov-") as tmp:
            rt = _override_runtime(Path(tmp))
            self.addCleanup(rt.close)
            rt.apply_command(
                PROJECT,
                "dispatch",
                {"group_id": "TG-HR-A", "spec_version": SPEC, "command_id": "d-b2-1"},
            )
            tid = _seed_pending_review(rt)
            pool = _write_pool(
                Path(tmp) / "pool_override.json",
                [
                    _pool_entry(
                        "magpie::auto/kimi-k3",
                        "auto/kimi-k3",
                        provider="magpie",
                        adapter="api",
                        probe_status="ok",
                    ),
                ],
            )
            with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool)}):
                res = rt.autorun_group(
                    PROJECT,
                    group_id="TG-HR-A",
                    approve_pending=False,
                    allow_live=False,
                    force_rework_pending=True,
                    override_model="magpie::auto/kimi-k3",
                )
            actions = [str(s.get("action") or "") for s in (res.get("steps") or [])]
            self.assertIn("human_triggered_rework", actions, res)
            hr_step = next(
                s for s in res["steps"] if s.get("action") == "human_triggered_rework"
            )
            self.assertEqual(hr_step.get("override_model"), "magpie::auto/kimi-k3")
            self.assertIn("claim", actions)
            self.assertIn("submit", actions)
            grp = res["snapshot"]["groups"]["TG-HR-A"]
            item = grp["items"][tid]
            latest_version = (item.get("versions") or [{}])[-1]
            applied_override = (
                item.get("next_round_model_override")
                or (latest_version.get("model_override") or {}).get("model_id")
            )
            with closing(rt.service._connect()) as db:
                rows = db.execute(
                    "SELECT event FROM execution_events WHERE project_id=? ORDER BY seq",
                    (PROJECT,),
                ).fetchall()
            events = [json.loads(row[0]) for row in rows]
            override_events = [
                e for e in events
                if e.get("event_type") == "model_override_applied"
                and (e.get("payload") or {}).get("task_id") == tid
            ]
            self.assertTrue(
                applied_override == "magpie::auto/kimi-k3"
                or any(
                    (e.get("payload") or {}).get("model_id") == "magpie::auto/kimi-k3"
                    for e in override_events
                ),
                (applied_override, override_events),
            )

        with tempfile.TemporaryDirectory(prefix="item45b2-ov-bad-") as tmp:
            rt = _override_runtime(Path(tmp))
            self.addCleanup(rt.close)
            rt.apply_command(
                PROJECT,
                "dispatch",
                {"group_id": "TG-HR-A", "spec_version": SPEC, "command_id": "d-b2-2"},
            )
            _seed_pending_review(rt)
            pool = _write_pool(Path(tmp) / "pool_bad.json", [])
            before_events = self._event_count(rt)
            with patch.dict(os.environ, {"SE_MODEL_POOL_PATH": str(pool)}):
                with self.assertRaises(OrchestratorError) as raised:
                    rt.autorun_group(
                        PROJECT,
                        group_id="TG-HR-A",
                        approve_pending=False,
                        allow_live=False,
                        force_rework_pending=True,
                        override_model="magpie::not-in-pool",
                    )
            self.assertEqual(raised.exception.code, "ERR_EXEC_CONFLICT")
            self.assertEqual(
                (raised.exception.details or {}).get("reason"),
                "override_model_rejected",
            )
            snap = rt.get_snapshot(PROJECT)
            self.assertIsNotNone(
                snap["groups"]["TG-HR-A"].get("pending_review")
            )
            self.assertEqual(self._event_count(rt), before_events)

    @staticmethod
    def _event_count(rt) -> int:
        with closing(rt.service._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM execution_events WHERE project_id=?",
                (PROJECT,),
            ).fetchone()
            return int(row[0] or 0)


# ---------------------------------------------------------------------------
# F-03: L2 e8_receiver cross-scope classification parity with L3 total_verify
# ---------------------------------------------------------------------------


class F03CrossScopeParityTests(unittest.TestCase):
    def test_l2_receiver_matches_total_verify_cross_scope_routing(self) -> None:
        from execution_plane import total_verify
        from orchestrator import e8_receiver

        with tempfile.TemporaryDirectory(prefix="item45b2-f03-") as tmp:
            factory = PackageFactory(Path(tmp))
            workdir = Path(tmp) / "work"
            (workdir / "game" / "src" / "systems" / "sys-001").mkdir(parents=True)
            (workdir / "game" / "src" / "generated").mkdir(parents=True)
            (workdir / "game" / "src" / "systems" / "sys-001" / "sys-001_system.json").write_text(
                "{}\n", encoding="utf-8"
            )
            upstream = workdir / "game" / "src" / "generated" / "narrative_index.json"
            upstream.write_text('{"entries":[]}\n', encoding="utf-8")
            group_entry = {
                "group_id": "TG-GDD-M01",
                "group_kind": "production",
                "gdd_ref": "GDD-M01",
                "task_ids": ["SYS-001"],
                "item_policies": {
                    "SYS-001": {
                        "task_id": "SYS-001",
                        "write_scope": ["game/src/systems/sys-001/"],
                    }
                },
            }
            artifacts = {
                "SYS-001": {
                    "files": [
                        {"path": "game/src/systems/sys-001/sys-001_system.json"}
                    ]
                }
            }
            l1_reports = {
                "SYS-001": Level1Report(
                    passed=True, failed_checks=[], manual_required=[], details={}
                ).model_dump(mode="json")
            }
            report = Level2Report(
                decision="FAIL",
                reviewer_model="qa-parity",
                findings=[
                    VerifyFinding(
                        ac_id="SYS-001-AC1",
                        result="FAIL",
                        defect_type="IMPLEMENTATION",
                        failure_category="OTHER",
                        failing_symbol_or_path="game/src/generated/narrative_index.json",
                        evidence="upstream generated note placeholder",
                        fix_hint="fix upstream narrative source",
                        suspect_upstream_task_id="NAR-COPY-GUIDE",
                    )
                ],
            )
            with patch(
                "orchestrator.e8_receiver.run_level2_qa",
                return_value=copy.deepcopy(report),
            ) as qa_l2, patch(
                "execution_plane.total_verify.run_level2_qa",
                return_value=copy.deepcopy(report),
            ) as qa_l3:
                l2_result = e8_receiver.run_l2_group_reviews(
                    factory.session,
                    factory.bundle,
                    group_entry,
                    artifacts,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config={},
                )
                l3_result = total_verify.run_l2_group_reviews(
                    factory.session,
                    factory.bundle,
                    group_entry,
                    artifacts,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config={},
                )
            for label, result in (("L2", l2_result), ("L3", l3_result)):
                self.assertEqual(result["failures"], [], (label, result))
                self.assertEqual(len(result["cross_scope_upstream_findings"]), 1, (label, result))
                record = result["cross_scope_upstream_findings"][0]
                self.assertTrue(record["ac_id"], (label, record))
                self.assertEqual(
                    record["failing_path"],
                    "game/src/generated/narrative_index.json",
                )
                self.assertEqual(record["suspect_upstream_task_id"], "NAR-COPY-GUIDE")
                rep = result["reports"]["SYS-001"]
                self.assertEqual(rep["decision"], "PASS", (label, rep))
                self.assertEqual(rep["original_decision"], "FAIL", (label, rep))
                self.assertTrue(
                    any(f.get("cross_scope_upstream") for f in rep["findings"]),
                    (label, rep),
                )
                self.assertTrue(rep.get("cross_scope_upstream_findings"), (label, rep))
            for qa_mock in (qa_l2, qa_l3):
                scope = qa_mock.call_args.kwargs["review_scope"]
                self.assertEqual(scope["review_mode"], "single_package")
                self.assertIn("game/src/systems/sys-001/", scope["write_scope"])

    def test_in_scope_finding_still_blocks_in_both_layers(self) -> None:
        from execution_plane import total_verify
        from orchestrator import e8_receiver

        with tempfile.TemporaryDirectory(prefix="item45b2-f03-block-") as tmp:
            factory = PackageFactory(Path(tmp))
            workdir = Path(tmp) / "work"
            (workdir / "game" / "src" / "systems" / "sys-001").mkdir(parents=True)
            (workdir / "game" / "src" / "systems" / "sys-001" / "sys-001_system.json").write_text(
                "{}\n", encoding="utf-8"
            )
            group_entry = {
                "group_id": "TG-GDD-M01",
                "group_kind": "production",
                "gdd_ref": "GDD-M01",
                "task_ids": ["SYS-001"],
                "item_policies": {
                    "SYS-001": {
                        "task_id": "SYS-001",
                        "write_scope": ["game/src/systems/sys-001/"],
                    }
                },
            }
            artifacts = {
                "SYS-001": {
                    "files": [
                        {"path": "game/src/systems/sys-001/sys-001_system.json"}
                    ]
                }
            }
            l1_reports = {
                "SYS-001": Level1Report(
                    passed=True, failed_checks=[], manual_required=[], details={}
                ).model_dump(mode="json")
            }
            report = Level2Report(
                decision="FAIL",
                reviewer_model="qa-parity",
                findings=[
                    VerifyFinding(
                        ac_id="SYS-001-AC1",
                        result="FAIL",
                        defect_type="IMPLEMENTATION",
                        failure_category="OTHER",
                        failing_symbol_or_path="game/src/systems/sys-001/sys-001_system.json",
                        evidence="in-scope defects must block",
                    )
                ],
            )
            with patch(
                "orchestrator.e8_receiver.run_level2_qa",
                return_value=copy.deepcopy(report),
            ), patch(
                "execution_plane.total_verify.run_level2_qa",
                return_value=copy.deepcopy(report),
            ):
                l2_result = e8_receiver.run_l2_group_reviews(
                    factory.session,
                    factory.bundle,
                    group_entry,
                    artifacts,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config={},
                )
                l3_result = total_verify.run_l2_group_reviews(
                    factory.session,
                    factory.bundle,
                    group_entry,
                    artifacts,
                    workdir,
                    l1_reports,
                    is_mock_mode=False,
                    qa_config={},
                )
            for label, result in (("L2", l2_result), ("L3", l3_result)):
                self.assertTrue(result["failures"], (label, result))
                self.assertEqual(result["cross_scope_upstream_findings"], [], label)
                self.assertEqual(result["reports"]["SYS-001"]["decision"], "FAIL")


# ---------------------------------------------------------------------------
# F-04: authorization auto-renewal limit 2 -> 8
# ---------------------------------------------------------------------------


class F04AuthorizationRenewalLimitTests(unittest.TestCase):
    def test_renewal_limit_is_eight(self) -> None:
        self.assertEqual(MAX_AUTO_AUTHORIZATION_RENEWALS, 8)

        class _Svc(ExecutionService):
            def __init__(self) -> None:
                pass

            def _pin_upstream(self, group, active) -> None:
                group["upstream"] = {
                    dep: {
                        key: active[dep][key]
                        for key in ("package_sha256", "candidate_commit", "milestone_id")
                    }
                    for dep in group["upstream"]
                    if dep in active
                }

        svc = _Svc()
        group = {
            "group_id": "TG-M1",
            "manifest": {
                "authorization_id": "auth-1",
                "groups": [{"depends_on": ["TG-UP"]}],
            },
            "upstream": {
                "TG-UP": {
                    "package_sha256": "oldpkg",
                    "candidate_commit": "a" * 40,
                    "milestone_id": "M1",
                }
            },
            "items": {"T1": {"versions": [{"sha256": "1" * 64}]}},
            "state_revision": 1,
        }
        new_receipt = {
            "package_sha256": "newpkg",
            "candidate_commit": "b" * 40,
            "milestone_id": "M1",
        }
        new_receipt["receipt_sha256"] = stable_json_sha256(new_receipt)
        active = {"TG-UP": new_receipt}
        for attempt in range(1, 9):
            group["upstream"]["TG-UP"]["package_sha256"] = "oldpkg"
            self.assertTrue(
                svc._try_auto_renew_expired_authorization(None, {}, group, active),
                f"attempt {attempt} should auto-renew",
            )
            self.assertEqual(
                group["authorization_recovery_attempts"]["TG-M1:authorization_expired"],
                attempt,
            )
        group["upstream"]["TG-UP"]["package_sha256"] = "oldpkg"
        self.assertFalse(
            svc._try_auto_renew_expired_authorization(None, {}, group, active)
        )
        self.assertEqual(
            group["recovery_audit"][-1]["reason"], "auto_renewal_limit_exceeded"
        )
        self.assertEqual(
            group["authorization_recovery_attempts"]["TG-M1:authorization_expired"], 8
        )


if __name__ == "__main__":
    unittest.main()

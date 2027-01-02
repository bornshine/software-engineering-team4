"""Batch A-1 backend hardening regression tests (2026-12-30).

Covers:
1. max_tokens=0 semantics across Roster.total_qa_config / QaModelRegistry /
   ArchitectModelRegistry / architecture_planner / http_client builder.
2. L3 derived-item rendering under SE_EXEC_LEAN_VERIFY=1 and mock reviewer
   evidence (no UnboundLocalError / reviewer_served_model).
3. Internal runtime exception classification vs AI provider failure.
4. Default roster sync preserves live roles / total_qa and records actor.
5. Single-model live expansion refuses silent mock fallback when requested.
6. Wave waiting-disposition diagnostics and /live-status contracts.
7. Studio failover async job ticket / allow_live resolution.
8. Stream truncation metadata and atomic model library/pool saves.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from execution_plane.ai import Model, Roster
from execution_plane.autorun_jobs import AutorunJobs
from execution_plane.server import ExecutionRequestHandler, StandaloneExecutionRuntime
from execution_plane.service import ExecutionService
from model_library import ModelLibraryStore, ModelPoolStore
from orchestrator import architecture_planner as ap
from orchestrator.architect_registry import ArchitectModelRegistry
from orchestrator.dag_builder import build_task_graph
from orchestrator.verifier.qa_client import (
    QA_DEFAULT_MAX_TOKENS,
    QaModelRegistry,
)
from se_contracts.handoff import load_handoff_bundle
from se_contracts.model_pool import (
    ERR_MOCK_NOT_EXPLICIT,
    PoolModeError,
    atomic_write_json,
)
from se_contracts.schemas import OrchestratorError, TaskStatus
from se_llm.http_client import build_messages_http_request, read_openai_stream
from studio.server import (
    StudioRequestHandler,
    _merge_roster_preserve_live,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"

TWO_AUTO_GROUPS = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-PAR-A
    checkpoint: TG-PAR-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
  - group_id: TG-PAR-B
    checkpoint: TG-PAR-B-M1
    items:
      - {task_id: SYS-002, rigidity: AUTO}
"""

ONE_AUTO_GROUP = """schema_version: execution-template/v2
project_id: xiyou-nverguo
spec_versions: [v1.0.0]
groups:
  - group_id: TG-PAR-A
    checkpoint: TG-PAR-A-M1
    items:
      - {task_id: SYS-001, rigidity: AUTO}
"""


class _FakeCalls:
    def __init__(self, landing: str = "runtime landing index"):
        self.count = 0
        self.cost = 0.0
        self.last_error = None
        self.last_model_used = "fake-model"
        self.last_served_model = "fake-model"
        self.last_used_fallback = False
        self.roster = Roster.defaults()
        self._landing = landing

    def call(self, spec, instructions, context):
        self.count += 1
        return {"summary": self._landing}

    def note(self, text):
        return str(text or "")[:400]


class _LineResp:
    def __init__(self, lines):
        self._lines = list(lines)

    def readline(self, limit=-1):
        if not self._lines:
            return b""
        return self._lines.pop(0)

    def read1(self, limit=-1):
        return self.readline(limit)

    def read(self, limit=-1):
        out = b"".join(self._lines)
        self._lines = []
        return out


class MaxTokensDefaultsTest(unittest.TestCase):
    def test_roster_total_qa_config_zero_defaults_for_live_and_keeps_positive(self):
        roster = Roster.defaults().model_copy(deep=True)
        roster.total_qa = Model(
            adapter="api",
            provider="anthropic",
            model="qa-live-model",
            api_key_env="ANTHROPIC_API_KEY",
            max_tokens=0,
        )
        cfg = roster.total_qa_config()
        self.assertEqual(cfg["max_tokens"], 24576)
        roster.total_qa.max_tokens = 12345
        self.assertEqual(roster.total_qa_config()["max_tokens"], 12345)
        self.assertEqual(Roster.defaults().total_qa_config()["max_tokens"], 0)

    def test_qa_registry_zero_max_tokens_clamps_to_safe_default_not_one(self):
        with TemporaryDirectory() as tmp:
            reg = QaModelRegistry(
                {"qa_verifier": {
                    "mode": "api",
                    "provider": "openai",
                    "model": "qa-model",
                    "max_tokens": 0,
                    "timeout_sec": 0,
                    "max_attempts": 0,
                }},
                state_root=Path(tmp),
                force_mock=False,
            )
            spec = reg.get_qa_spec()
            self.assertEqual(spec["max_tokens"], QA_DEFAULT_MAX_TOKENS)
            self.assertGreater(spec["timeout_sec"], 0)
            self.assertGreaterEqual(spec["max_attempts"], 1)
            self.assertNotEqual(spec["max_tokens"], 1)

    def test_architect_registry_zero_max_tokens_defaults_not_512(self):
        with TemporaryDirectory() as tmp:
            arch = ArchitectModelRegistry(
                {"dag_architect": {
                    "enabled": True,
                    "mode": "api",
                    "provider": "openai",
                    "model": "arch-model",
                    "max_tokens": 0,
                }},
                state_root=Path(tmp),
                force_mock=False,
            )
            spec = arch.get_arch_spec()
            self.assertGreaterEqual(spec["max_tokens"], 1024)
            self.assertNotEqual(spec["max_tokens"], 512)

    def test_architecture_planner_zero_max_tokens_uses_default(self):
        bundle = load_handoff_bundle(FIXTURE_V2)
        baseline = {t.task_id: t for t in build_task_graph(bundle).tasks}
        seen = {}

        class _CaptureClient:
            def call_json(self, sys_prompt, user_prompt, **kwargs):
                seen.update(kwargs)
                raise RuntimeError("simulated gateway failure")

        cfg = {
            "dag_architect": {
                "enabled": True,
                "mode": "api",
                "provider": "fake",
                "model": "fake-arch",
                "fallback": "deterministic",
                "max_repair_rounds": 0,
                "max_attempts": 1,
                "max_tokens": 0,
            }
        }
        res = ap.plan_architecture(
            bundle, baseline, config=cfg, client=_CaptureClient(), is_mock=False
        )
        self.assertEqual(res.source, "deterministic_fallback")
        self.assertEqual(seen.get("max_tokens"), 6144)

    def test_http_builder_normalizes_zero_max_tokens(self):
        req, protocol = build_messages_http_request(
            provider="openai",
            model="m",
            api_key="k",
            messages=[{"role": "user", "content": "hi"}],
            max_tokens=0,
        )
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(protocol, "openai_compat")
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("max_completion_tokens", payload)


class DerivedItemProduceTest(unittest.TestCase):
    def test_derived_item_with_lean_verify_and_mock_reviewer_does_not_crash(self):
        tmp = tempfile.TemporaryDirectory(prefix="l3-derived-")
        self.addCleanup(tmp.cleanup)
        rt = StandaloneExecutionRuntime(
            {"state_root": str(Path(tmp.name) / "state"), "integration_owner": "orchestrator"},
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        session = SimpleNamespace(project_id="derived-proj", spec_version="v1.0.0")
        group = {
            "group_id": "TG-DERIVED",
            "items": {
                "SYS-001": {
                    "task_id": "SYS-001",
                    "versions": [{"version": 1, "sha256": "a" * 64, "files": []}],
                },
            },
            "state_revision": 1,
        }
        item = {
            "task_id": "SYS-001-LND",
            "source_task_id": "SYS-001",
            "derived": True,
            "write_scope": ["game/src/"],
            "acceptance_criteria": ["运行时索引指向已批版本"],
            "versions": [],
            "feedback": [],
            "depends_on": [],
        }
        roster = Roster.defaults().model_copy(deep=True)
        agent = roster.producers[0]
        reviewer = roster.total_qa  # mock placeholder reviewer
        budget = {"calls_cap": 10, "cost_cap": 1.0, "per_attempt_call_cap": 4,
                  "calls_used": 0, "cost_used": 0.0}
        calls = _FakeCalls()
        with patch.dict(os.environ, {"SE_EXEC_LEAN_VERIFY": "1"}, clear=False):
            artifact = rt.service._produce(
                session, None, group, item, budget,
                agent=agent, reviewer=reviewer, calls=calls,
                review_lock=threading.Lock(),
            )
        self.assertEqual(artifact["artifact_id"], "SYS-001-LND")
        self.assertEqual(artifact["verification_mode"], "mock")
        review = next(c for c in artifact["checks"] if c["check_id"] == "AI.REVIEW.v1")
        self.assertEqual(review["result"], "PASS")
        self.assertNotIn("served_model", review["evidence"])
        self.assertEqual(artifact["bindings"][0]["source_version"], 1)


def _seed_service(root: Path) -> ExecutionService:
    svc = ExecutionService(root)
    auth = "11111111-1111-4111-8111-111111111111"
    item = {
        "task_id": "ART-001", "state": "EXECUTING", "state_revision": 1,
        "versions": [], "god_reject_count": 0, "machine_gap_count": 0,
        "autorun_retry_count": 0, "feedback": [], "reject_round": 1,
        "round_rejects": 0,
        "claim": {"generation": 1, "token": "tok", "expires_at": 9999999999},
    }
    group = {"group_id": "TG-M01", "manifest": {"authorization_id": auth, "revision_seq": 0},
             "items": {"ART-001": item}, "state_revision": 1, "delivery": None}
    plan = {"dispatched": {"TG-M01": group}, "authorization_generation": 0,
            "revision_seq": 0, "graph_sha256": "g" * 64}
    with closing(svc._connect()) as db, db:
        svc._save(db, ("proj", "v1"), plan)
    return svc


class InternalFailureClassificationTest(unittest.TestCase):
    def _record(self, svc, exc):
        session = SimpleNamespace(project_id="proj", spec_version="v1")
        body = {
            "group_id": "TG-M01",
            "authorization_id": "11111111-1111-4111-8111-111111111111",
            "task_id": "ART-001",
            "generation": 1,
            "claim_token": "tok",
        }
        svc._record_ai_failure(
            session, None, "submit", body,
            SimpleNamespace(last_error=None, count=1, cost=0.0), exc,
        )
        with closing(svc._connect()) as db:
            plan = svc._load(db, ("proj", "v1"))
            event_types = []
            for (raw_event,) in db.execute(
                "SELECT event FROM execution_events WHERE project_id=? AND spec_version=?",
                ("proj", "v1"),
            ).fetchall():
                try:
                    event_types.append(json.loads(raw_event).get("event_type"))
                except Exception:
                    continue
        return plan["dispatched"]["TG-M01"], plan["dispatched"]["TG-M01"]["items"]["ART-001"], event_types

    def test_internal_runtime_exception_parks_without_feedback(self):
        with TemporaryDirectory() as tmp:
            svc = _seed_service(Path(tmp))
            group, item, events = self._record(svc, UnboundLocalError("local variable used"))
            self.assertEqual(item["state"], "WAITING_DISPOSITION")
            self.assertEqual(item["blocking"]["kind"], "internal_error")
            self.assertEqual(item["blocking"]["verdict"], "INTERNAL_ERROR")
            self.assertEqual(item["feedback"], [])
            self.assertEqual(item["machine_failure_streak"], 0)
            err = item["last_ai_error"]
            self.assertEqual(err["error_code"], "ERR_INTERNAL_RUNTIME")
            self.assertEqual(err["verdict"], "INTERNAL_ERROR")
            self.assertFalse(err["retryable"])
            self.assertEqual(err["error_class"], "internal")
            self.assertEqual(err["details"]["error_type"], "UnboundLocalError")
            self.assertIn("internal_error", events)
            self.assertNotIn("ai_call_failed", events)

    def test_orchestrator_ai_failure_keeps_no_verdict_and_ai_call_failed_event(self):
        with TemporaryDirectory() as tmp:
            svc = _seed_service(Path(tmp))
            group, item, events = self._record(
                svc,
                OrchestratorError("ERR_EXEC_AI_PROVIDER", "上游 503", {"http_status": 503, "retryable": True}),
            )
            self.assertEqual(item["state"], "QUEUED")
            self.assertEqual(item["last_ai_error"]["verdict"], "NO_VERDICT")
            self.assertEqual(item["last_ai_error"]["error_code"], "ERR_EXEC_AI_PROVIDER")
            self.assertIn("ai_call_failed", events)
            self.assertNotIn("internal_error", events)


class RosterSyncAndPoolFallbackTest(unittest.TestCase):
    def _live_roster(self) -> Roster:
        roster = Roster.defaults().model_copy(deep=True)
        roster.total_qa = Model(
            adapter="api",
            provider="anthropic",
            model="qa-live-model",
            api_key_env="ANTHROPIC_API_KEY",
        )
        for prod in roster.producers:
            prod.adapter = "api"
            prod.provider = "openai"
            prod.model = f"prod-{prod.discipline}"
            prod.api_base = "http://127.0.0.1:1/v1"
            prod.api_key_env = "OPENAI_API_KEY"
        for disc, rev in roster.reviewers.items():
            rev.adapter = "api"
            rev.provider = "openai"
            rev.model = f"rev-{disc}"
            rev.api_base = "http://127.0.0.1:1/v1"
            rev.api_key_env = "OPENAI_API_KEY"
        roster.dispatch.adapter = "api"
        roster.dispatch.provider = "openai"
        roster.dispatch.model = "live-dispatch"
        roster.merge.adapter = "api"
        roster.merge.provider = "openai"
        roster.merge.model = "live-merge"
        roster.mode = "live"
        return roster

    def _mock_roster(self) -> Roster:
        roster = Roster.defaults().model_copy(deep=True)
        roster.mode = "mock"
        for prod in roster.producers:
            prod.adapter = "mock"
            prod.provider = "mock"
            prod.model = "mock-model"
        for rev in roster.reviewers.values():
            rev.adapter = "mock"
            rev.provider = "mock"
            rev.model = "mock-model"
        for role in (roster.dispatch, roster.merge, roster.total_qa):
            role.adapter = "mock"
            role.provider = "mock"
            role.model = "mock-model"
        return roster

    def test_set_default_roster_preserves_live_total_qa_and_records_actor(self):
        tmp = tempfile.TemporaryDirectory(prefix="l3-sync-")
        self.addCleanup(tmp.cleanup)
        rt = StandaloneExecutionRuntime(
            {"state_root": str(Path(tmp.name) / "state"), "integration_owner": "orchestrator"},
            base_dir=ROOT,
            force_mock=False,
        )
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        cur = rt.ai_settings(PROJECT)
        rt.ai_settings(PROJECT, {
            "revision": cur["revision"],
            "roster": self._live_roster().model_dump(mode="json"),
            "actor": "human_director",
            "reason": "initial_live_config",
        })
        rt.set_default_roster(
            self._mock_roster().model_dump(mode="json"),
            actor="system_pool_sync",
            reason="pool_reset_attempt",
        )
        new = rt.ai_settings(PROJECT)
        self.assertEqual(new["effective_mode"], "live")
        roster = new["roster"]
        self.assertEqual(roster["total_qa"]["adapter"], "api")
        self.assertEqual(roster["total_qa"]["model"], "qa-live-model")
        self.assertNotEqual(roster["total_qa"]["provider"], "mock")
        self.assertTrue(all(p["adapter"] != "mock" for p in roster["producers"]))
        with closing(rt.service._connect()) as db:
            row = db.execute(
                "SELECT change_meta FROM execution_ai_audit WHERE project_id=? ORDER BY revision DESC LIMIT 1",
                (PROJECT,),
            ).fetchone()
        meta = json.loads(row[0])
        self.assertEqual(meta["actor"], "system_pool_sync")
        self.assertEqual(meta["reason"], "pool_reset_attempt")
        tmp_files = list((Path(tmp.name) / "state").glob("_default_ai_roster.json.*.tmp"))
        self.assertEqual(tmp_files, [])

    def test_merge_helper_never_overwrites_live_with_mock(self):
        incoming = self._mock_roster().public_settings()
        existing = self._live_roster().public_settings()
        merged = _merge_roster_preserve_live(incoming, existing)
        self.assertEqual(merged["total_qa"]["adapter"], "api")
        self.assertEqual(merged["total_qa"]["model"], "qa-live-model")
        self.assertEqual(merged["pool_mode"], "live")

    def test_single_model_live_pool_forbid_mock_fallback(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = ModelPoolStore(
                root / "pool.json",
                auto_discover=False,
                allow_cli=False,
                exclude_expensive=False,
                allow_non_magpie=True,
            )
            pool.refresh_local_models(
                discovery_override={
                    "scanned_at": "2026-12-30T00:00:00Z",
                    "sources": [],
                    "discovered_models": [{
                        "id": "magpie::auto/only-one",
                        "adapter": "api",
                        "provider": "magpie",
                        "model": "auto/only-one",
                        "api_base": "http://127.0.0.1:3425/v1",
                        "api_key_env": "MAGPIE_API_KEY",
                        "source_id": "magpie",
                        "source_name": "Magpie",
                    }],
                    "clis": [],
                    "magpie": {"running": True, "models": []},
                    "env_keys": {},
                },
                save=True,
            )
            legacy = pool.expand_execution_roster(existing_roster=None, mode="api")
            self.assertEqual(Roster.model_validate(legacy).total_qa.adapter, "mock")
            with self.assertRaises(PoolModeError) as ctx:
                pool.expand_execution_roster(
                    existing_roster=None, mode="api", forbid_mock_fallback=True
                )
            self.assertEqual(ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)
            self.assertIn("mock", ctx.exception.message.lower())

            lib = ModelLibraryStore(root / "library.json")
            lib.update({"preset_id": "magpie_free_economy"})
            live = lib.expand_execution_roster(mode="api", forbid_mock_fallback=True)
            self.assertEqual(live["total_qa"]["adapter"], "api")
            mock_slots = [
                {"slot": meta["slot"], "adapter": "mock", "provider": "mock", "model": "mock-model"}
                for meta in __import__("model_library").MODEL_LIBRARY_SLOTS
            ]
            lib.update({"slots": mock_slots})
            with self.assertRaises(PoolModeError) as lib_ctx:
                lib.expand_execution_roster(mode="api", forbid_mock_fallback=True)
            self.assertEqual(lib_ctx.exception.code, ERR_MOCK_NOT_EXPLICIT)


class WaveWaitingDispositionTest(unittest.TestCase):
    def _new_runtime(self, template_text: str = TWO_AUTO_GROUPS):
        tmp = tempfile.TemporaryDirectory(prefix="l3-wave-a1-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tpl = root / "template.yaml"
        tpl.write_text(template_text, encoding="utf-8")
        rt = StandaloneExecutionRuntime(
            {
                "state_root": str(root / "state"),
                "execution_templates": [str(tpl)],
                "integration_owner": "execution",
            },
            base_dir=ROOT,
            force_mock=True,
        )
        self.addCleanup(rt.close)
        rt.load_handoff(FIXTURE, engine_plugin_id="html5-web")
        sess = rt._sessions[PROJECT]
        sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
        sess.tasks["TECH-001"].last_commit = "a" * 40
        return rt

    def _dispatch(self, rt, gid):
        rt.apply_command(PROJECT, "dispatch", {
            "group_id": gid, "spec_version": SPEC, "command_id": f"cmd-{gid}",
        })

    def _seed_waiting(self, rt, gid, tid="SYS-001"):
        with closing(rt.service._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            plan = rt.service._load(db, (PROJECT, SPEC))
            grp = plan["dispatched"][gid]
            item = grp["items"][tid]
            item["state"] = "WAITING_DISPOSITION"
            item["claim"] = None
            item["blocking"] = {
                "block_id": "BLK-WAVE-1",
                "task_id": tid,
                "kind": "convergence_gate",
                "verdict": "REJECT",
                "round": 2,
                "reason": "连续返工未收敛，请人工裁决",
                "blocked_since": "2026-12-30T00:00:00Z",
            }
            grp["state_revision"] = int(grp.get("state_revision") or 0) + 1
            rt.service._save(db, (PROJECT, SPEC), plan)
        rt.invalidate_snapshot_cache(PROJECT)

    def test_wave_waiting_disposition_fields_on_no_runnable_and_normal_return(self):
        rt = self._new_runtime(ONE_AUTO_GROUP)
        self._dispatch(rt, "TG-PAR-A")
        self._seed_waiting(rt, "TG-PAR-A")
        res_empty = rt.autorun_wave(
            PROJECT, max_parallel_groups=2, approve_pending=False, allow_live=True
        )
        self.assertEqual(res_empty["stopped_reason"], "no_runnable_groups")
        self.assertEqual(res_empty["waiting_disposition_groups"], ["TG-PAR-A"])
        self.assertTrue(res_empty["waiting_disposition_items"])
        entry = res_empty["waiting_disposition_items"][0]
        self.assertEqual(entry["group_id"], "TG-PAR-A")
        self.assertEqual(entry["task_id"], "SYS-001")
        self.assertEqual(entry["block_id"], "BLK-WAVE-1")
        self.assertEqual(entry["disposition_kind"], "waiting_disposition")
        self.assertIn("diagnostic_summary", entry)

        rt2 = self._new_runtime()
        self._dispatch(rt2, "TG-PAR-A")
        self._dispatch(rt2, "TG-PAR-B")
        self._seed_waiting(rt2, "TG-PAR-A")

        def _stub_b(project_id, *, group_id=None, **kwargs):
            return {
                "group_id": group_id,
                "delivered": True,
                "steps": [{"action": "stub", "group_id": group_id}],
                "errors": [],
                "stopped_reason": None,
            }

        rt2._autorun_group_impl = _stub_b  # type: ignore[method-assign]
        res = rt2.autorun_wave(
            PROJECT, max_parallel_groups=2, approve_pending=False, allow_live=True
        )
        self.assertEqual(res["waiting_disposition_groups"], ["TG-PAR-A"])
        self.assertEqual(len(res["waiting_disposition_items"]), 1)
        self.assertEqual(res["waiting_disposition_items"][0]["task_id"], "SYS-001")


class LiveStatusContractTest(unittest.TestCase):
    def _capture(self, snapshot: dict) -> dict:
        captured = {}

        class _Handler:
            server = SimpleNamespace(runtime=SimpleNamespace(
                get_live_status_snapshot=lambda _pid: snapshot,
            ))

            def _send_json(self, code, data):
                captured["code"] = code
                captured["data"] = data

            def _send_error_json(self, code, err_code, msg, details=None):
                raise AssertionError(f"unexpected error {code} {err_code}: {msg}")

        ExecutionRequestHandler._live_status(_Handler(), PROJECT)
        self.assertEqual(captured.get("code"), 200)
        return captured["data"]

    def test_live_status_capacity_qa_final_and_requirement_defects(self):
        defect = {
            "ac_id": "SYS-001-AC1",
            "result": "FAIL",
            "defect_type": "REQUIREMENT_DEFECT",
            "evidence": "需求矛盾",
            "failing_symbol_or_path": "game/src/state.js",
            "fix_hint": "澄清需求",
            "requirement_quote": "原文引用",
        }
        many_defects = [
            {"task_id": f"SYS-00{i}", "finding": {**defect, "ac_id": f"AC-{i}"}}
            for i in range(1, 8)
        ]
        snapshot = {
            "project_id": PROJECT,
            "spec_version": SPEC,
            "paused": False,
            "authorization_revoked": False,
            "last_event_seq": 7,
            "groups": {},
            "plan": {"groups": [], "revision_seq": 0},
            "capacity": {
                "budget": {
                    "blocked": True,
                    "reason": "预算已耗尽",
                    "cost_used": 1.5,
                    "cost_cap": 2.0,
                    "calls_used": 3,
                    "calls_cap": 10,
                }
            },
            "integration": {
                "state": "VERIFYING",
                "counts": {"merged": 0},
                "qa_final": {
                    "passed": False,
                    "release_eligible": False,
                    "verification_mode": "real",
                    "blocking_reasons": ["missing_file", {"reason": "scenario failed"}],
                    "release_blockers": ["blocker_a"],
                    "l2_error": {"reason": "timeout", "message": "L2 QA 超时"},
                    "release_gate_error": {"reason": "real_entry_failed", "detail": "浏览器未到 won"},
                },
                "packages": [
                    {
                        "group_id": "G1",
                        "status": "SUSPENDED_REQ_DEFECT",
                        "failure": {
                            "code": "ERR_REQ",
                            "detail": "需求缺陷",
                            "evidence": {
                                "requirement_defects": [
                                    {"task_id": "SYS-001", "finding": defect},
                                ],
                                "findings": [],
                            },
                        },
                    },
                    {
                        "group_id": "G2",
                        "status": "REJECTED",
                        "failure": {
                            "code": "ERR_FAIL",
                            "detail": "多项缺陷",
                            "evidence": {"requirement_defects": many_defects, "findings": []},
                        },
                    },
                ],
            },
        }
        data = self._capture(snapshot)
        self.assertEqual(data["capacity"]["budget"], {
            "blocked": True,
            "reason": "预算已耗尽",
            "cost_used": 1.5,
            "cost_cap": 2.0,
            "calls_used": 3,
            "calls_cap": 10,
        })
        qa = data["integration"]["qa_final"]
        self.assertEqual(qa["blocking_reasons"], ["missing_file", "scenario failed"])
        self.assertEqual(qa["release_blockers"], ["blocker_a"])
        self.assertIn("timeout", qa["l2_error"])
        self.assertIn("L2 QA", qa["l2_error"])
        self.assertIn("real_entry_failed", qa["release_gate_error"])
        self.assertIn("浏览器未到 won", qa["release_gate_error"])

        rejected = {p["group_id"]: p for p in data["rejected_packages"]}
        defects = rejected["G1"]["requirement_defects"]
        self.assertEqual(len(defects), 1)
        self.assertEqual(set(defects[0]), {
            "ac_id", "defect_type", "evidence", "failing_symbol_or_path",
            "fix_hint", "requirement_quote",
        })
        self.assertEqual(defects[0]["ac_id"], "SYS-001-AC1")
        self.assertEqual(defects[0]["requirement_quote"], "原文引用")
        many = rejected["G2"]["requirement_defects"]
        self.assertEqual(len(many), 5)
        self.assertEqual([d["ac_id"] for d in many], [f"AC-{i}" for i in range(1, 6)])


class StudioFailoverAsyncTest(unittest.TestCase):
    def _make_handler(self, runtime, *, body=None):
        handler = object.__new__(StudioRequestHandler)
        handled = {"switched": True, "new_model": "new-model", "new_model_id": "m-new"}

        class _Pool:
            def failover_failed_model(self, **kwargs):
                return handled

        d_eng = SimpleNamespace(
            model_pool=_Pool(),
            apply_model_pool=lambda payload: None,
        )
        handler.server = SimpleNamespace(
            execution_runtime=runtime,
            execution_url=None,
            deliberation_engine=d_eng,
            orchestrator_engine=SimpleNamespace(orchestrator_registry=object()),
        )
        handler._sync_pool_to_l2_and_l3 = lambda **kwargs: {"ok": True, "errors": []}
        return handler

    def test_inprocess_failover_submits_async_job_and_resolves_allow_live(self):
        submitted = {}

        class _Runtime:
            def __init__(self):
                self.autorun_jobs = AutorunJobs()

            def autorun_group(self, project_id, **kwargs):
                submitted.update(kwargs)
                return {
                    "group_id": kwargs.get("group_id"),
                    "delivered": True,
                    "steps": [{"action": "stub"}],
                    "errors": [],
                    "stopped_reason": None,
                }

            def invalidate_snapshot_cache(self, project_id):
                return None

        rt = _Runtime()
        handler = self._make_handler(rt)
        res = handler._handle_failover_model_pool({
            "project_id": PROJECT,
            "retry_group_id": "TG-RETRY-1",
            "approve_pending": True,
            "max_workers": 3,
        })
        self.assertTrue(res["ok"])
        autorun = res["autorun"]
        self.assertTrue(autorun["accepted"])
        self.assertEqual(autorun["status"], "queued")
        self.assertTrue(autorun["job_id"])
        self.assertEqual(autorun["status_code"], 202)
        # Wait briefly for the background worker to invoke our stub.
        for _ in range(50):
            if submitted:
                break
            time.sleep(0.01)
        self.assertEqual(submitted.get("group_id"), "TG-RETRY-1")
        self.assertTrue(submitted.get("allow_live"))
        self.assertTrue(submitted.get("reset_retries"))
        self.assertEqual(submitted.get("max_workers"), 3)

        # Explicit allow_live=False is honored.
        submitted.clear()
        res2 = handler._handle_failover_model_pool({
            "project_id": PROJECT,
            "retry_group_id": "TG-RETRY-2",
            "allow_live": False,
        })
        self.assertTrue(res2["autorun"]["accepted"])
        for _ in range(50):
            if submitted:
                break
            time.sleep(0.01)
        self.assertIs(submitted.get("allow_live"), False)

    def test_inprocess_failover_returns_rejected_equivalent_on_409(self):
        rt = SimpleNamespace(
            autorun_jobs=AutorunJobs(),
            autorun_group=lambda *a, **k: {},
            invalidate_snapshot_cache=lambda pid: None,
        )
        rt.autorun_jobs.jobs["busy-job"] = {
            "project_id": PROJECT,
            "job_id": "busy-job",
            "status": "running",
            "job_kind": "group",
            "group_id": "TG-RETRY-1",
            "started_monotonic": time.monotonic(),
        }
        handler = self._make_handler(rt)
        res = handler._handle_failover_model_pool({
            "project_id": PROJECT,
            "retry_group_id": "TG-RETRY-1",
        })
        autorun = res["autorun"]
        self.assertFalse(autorun["accepted"])
        self.assertEqual(autorun["status"], "rejected")
        self.assertEqual(autorun["status_code"], 409)
        self.assertEqual(autorun["error_code"], "ERR_AUTORUN_BUSY")


class StreamTruncationMetaTest(unittest.TestCase):
    def test_truncated_and_completed_stream_metadata(self):
        truncated = read_openai_stream(
            _LineResp([
                b'data: {"choices":[{"delta":{"content":"{\\"a\\":"}}]}\n',
            ]),
            idle_timeout_sec=5.0,
        )
        self.assertTrue(truncated.stream_truncated)
        self.assertFalse(truncated.saw_done)
        self.assertFalse(truncated.saw_finish_reason)
        self.assertEqual(truncated.end_reason, "eof_unexpected")
        self.assertEqual(truncated.raw["choices"][0]["finish_reason"], "incomplete")
        meta = truncated.raw["_stream_meta"]
        self.assertTrue(meta["truncated"])
        self.assertEqual(meta["end_reason"], "eof_unexpected")

        done = read_openai_stream(
            _LineResp([
                b'data: {"choices":[{"delta":{"content":"{\\"ok\\":1}"},"finish_reason":"stop"}]}\n',
                b"data: [DONE]\n",
            ]),
            idle_timeout_sec=5.0,
        )
        self.assertFalse(done.stream_truncated)
        self.assertTrue(done.saw_done)
        self.assertTrue(done.saw_finish_reason)
        self.assertEqual(done.end_reason, "done")
        self.assertEqual(done.raw["choices"][0]["finish_reason"], "stop")
        self.assertFalse(done.raw["_stream_meta"]["truncated"])

        length_no_done = read_openai_stream(
            _LineResp([
                b'data: {"choices":[{"delta":{"content":"{"},"finish_reason":"length"}]}\n',
            ]),
            idle_timeout_sec=5.0,
        )
        self.assertFalse(length_no_done.stream_truncated)
        self.assertTrue(length_no_done.saw_finish_reason)
        self.assertEqual(length_no_done.end_reason, "finish_reason")
        self.assertEqual(length_no_done.raw["choices"][0]["finish_reason"], "length")


class AtomicModelSaveTest(unittest.TestCase):
    def test_atomic_write_helper_and_model_library_save_use_unique_temp(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "data.json"
            atomic_write_json(target, {"a": 1})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1})
            self.assertEqual(list(root.glob("data.json.*.tmp")), [])

            import se_contracts.model_pool as mp

            lib = ModelLibraryStore(root / "library.json")
            with patch.object(mp.os, "replace", wraps=mp.os.replace) as rep:
                lib._save()
            names = [Path(call.args[0]).name for call in rep.call_args_list]
            self.assertTrue(any(
                n.startswith("library.json.") and n.endswith(".tmp") for n in names
            ), names)
            self.assertFalse((root / "library.json.tmp").exists())
            self.assertTrue((root / "library.json").is_file())


if __name__ == "__main__":
    unittest.main()

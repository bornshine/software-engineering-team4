"""R-04 focused tests: version/runtime/context binding and auditability of L2 review reuse.

The tests exercise ``orchestrator.e8_receiver.run_l2_group_reviews`` with the
same fixture and stubbed QA call as ``tests/test_v64_joint_virtual.py``, but
drive one dimension at a time:

* prompt / rule versions and rule implementation;
* effective model / service runtime version / deployment id, including a
  config-unchanged fallback route that differs from the declared primary model;
* acceptance criteria, canon/ADR and non-prompt task context (guidance notes);
* artifacts, managed extra files, L1 evidence and prior FAIL/ERROR;
* source/audit provenance integrity and legacy reports without an audit block;
* conservative live behaviour when no runtime identity can be obtained;
* per-task L2 reuse independent of L3's trusted-subset vs legacy full-reset
  rework scope.

Only illustrative, non-production identifiers are used. No real credentials
are involved; the secret-leak test uses clearly fake values.
"""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from orchestrator import e8_receiver
from orchestrator.e8_receiver import run_l2_group_reviews
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts import level2_qa as l2_qa
from se_contracts.schemas import Level1Report, Level2Report, VerifyFinding

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
TASK_IDS = ["NAR-001", "SYS-001"]

_SYS = {"files": [{"path": "game/src/systems/sys-001/index.json", "sha256": "a" * 64}]}
_NAR = {"files": [{"path": "game/data/narrative/nar-001/index.yaml", "sha256": "b" * 64}]}

_QA_MODEL = "qa-primary"
_QA_FALLBACK = "qa-backup"
_QA_RUNTIME = "qa-runtime-2026-12-01"
_QA_DEPLOY = "qa-deploy-east-1"
_QA_PROMPT_VERSION = "l2-qa-prompt-v1"
_QA_RULE_VERSION = "l2-qa-rules-v1"

# Full, explicit runtime/version declaration. ``effective_model`` is part of
# the configuration contract: if the provider cannot be queried for the actual
# served model revision, the caller must declare it (or op out via the
# config-bound legacy switch, which disables live reuse until then).
_BASE_QA = {
    "model": _QA_MODEL,
    "fallback_model": _QA_FALLBACK,
    "effective_model": _QA_MODEL,
    "qa_runtime_version": _QA_RUNTIME,
    "qa_deployment_id": _QA_DEPLOY,
    "qa_prompt_version": _QA_PROMPT_VERSION,
    "qa_rule_version": _QA_RULE_VERSION,
}


def _l2_config(root: Path) -> dict:
    return {
        "state_root": str(root / "state"),
        "workspace_root": str(root / "workspace"),
        "policy": {"max_attempts": 3, "human_spot_check": []},
        "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000, "per_attempt_call_cap": 40},
        "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
    }


def _report(task_id: str, reviewer_model: str, decision: str) -> Level2Report:
    findings = [
        VerifyFinding(
            ac_id=f"{task_id}-AC1",
            result="PASS" if decision == "PASS" else "FAIL",
            evidence="ok" if decision == "PASS" else "missing evidence",
        )
    ]
    return Level2Report(
        task_id=task_id,
        attempt=1,
        decision=decision,
        reviewer_model=reviewer_model,
        findings=findings,
        summary="ok" if decision == "PASS" else "needs rework",
    )


def _provenance() -> dict:
    return {
        "authorization_id": "AUTH-R04-1",
        "candidate_id": "CAND-R04-1",
        "package_sha256": "f" * 64,
        "manifest_sha256": "e" * 64,
        "group_id": "GRP-R04-1",
        # Neither of these is allowlisted; they must never reach an audit block.
        "api_key": "sk-provenance-SECRET-333",
        "token": "tok-provenance-SECRET-444",
    }


class L2CacheTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="v64_r04_l2_cache_")
        root = Path(self._tmp.name)
        self.root = root
        channel = InMemoryExecutionChannel(blob_root=root / "blobs")
        self.engine = OrchestratorEngine(
            _l2_config(root), base_dir=ROOT, force_mock=True, channel=channel
        )
        self.session, _ = self.engine.load_project(FIXTURE)
        self.bundle = self.engine._get_bundle(self.session)
        self.workdir = root / "review"
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.group_entry = {"task_ids": list(TASK_IDS)}
        self.artifacts = {
            "SYS-001": copy.deepcopy(_SYS),
            "NAR-001": copy.deepcopy(_NAR),
        }
        self.l1_reports = {
            tid: Level1Report(
                passed=True, failed_checks=[], manual_required=[], details={}
            ).model_dump(mode="json")
            for tid in TASK_IDS
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(
        self,
        *,
        qa_config: dict | None = None,
        previous=None,
        is_mock_mode: bool = False,
        plan: dict | None = None,
        allow_config_bound_reuse: bool = False,
        extra_review_files: list[str] | None = None,
        artifacts: dict | None = None,
        l1_reports: dict | None = None,
        provenance="_DEFAULT",
        packer=None,
    ):
        cfg = dict(_BASE_QA if qa_config is None else qa_config)
        default_model = cfg.get("effective_model") or cfg.get("model") or _QA_MODEL
        if plan is None:
            plan = {tid: default_model for tid in TASK_IDS}
        calls: list[str] = []

        def qa_stub(task, ctx, l1, bundle_arg, workdir_arg, **kwargs):
            calls.append(task.task_id)
            mode = plan.get(task.task_id, default_model)
            if mode == "ERROR":
                raise RuntimeError("simulated L2 QA transport error")
            if mode == "FAIL":
                return _report(task.task_id, default_model, "FAIL")
            return _report(task.task_id, mode, "PASS")

        call_kwargs = dict(
            is_mock_mode=is_mock_mode,
            qa_config=cfg,
            extra_review_files=extra_review_files,
            previous_l2_reports=previous,
            review_provenance=_provenance() if provenance == "_DEFAULT" else provenance,
            allow_config_bound_reuse=allow_config_bound_reuse,
        )
        run_artifacts = self.artifacts if artifacts is None else artifacts
        run_l1 = self.l1_reports if l1_reports is None else l1_reports
        with patch("orchestrator.e8_receiver.run_level2_qa", side_effect=qa_stub):
            if packer is None:
                result = run_l2_group_reviews(
                    self.session,
                    self.bundle,
                    self.group_entry,
                    run_artifacts,
                    self.workdir,
                    run_l1,
                    **call_kwargs,
                )
            else:
                with patch("orchestrator.e8_receiver.pack_task_context", side_effect=packer):
                    result = run_l2_group_reviews(
                        self.session,
                        self.bundle,
                        self.group_entry,
                        run_artifacts,
                        self.workdir,
                        run_l1,
                        **call_kwargs,
                    )
        return result, calls

    def _pack_with_ctx_change(self, task_id: str, mutator):
        original_pack = e8_receiver.pack_task_context

        def packer(session_arg, bundle_arg, task_arg, **kwargs):
            ctx = original_pack(session_arg, bundle_arg, task_arg, **kwargs)
            if task_arg.task_id == task_id:
                ctx = copy.deepcopy(ctx)
                mutator(ctx)
            return ctx

        return packer


class TestL2CacheReuse(L2CacheTestBase):
    def test_unchanged_reuses_per_task_and_preserves_complete_audit_without_secrets(self) -> None:
        secret_cfg = dict(
            _BASE_QA,
            api_key="sk-live-SECRET-000",
            api_base="https://qa-user:qa-pass@qa.example.test/v1?api_key=sk-query-SECRET-111",
            nested={"token": "tok-SECRET-222"},
        )
        first, calls = self._run(qa_config=secret_cfg)
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(first["reused_task_ids"], [])
        for tid in TASK_IDS:
            rep = first["reports"][tid]
            audit = rep["review_audit"]
            self.assertIs(rep["reused"], False)
            self.assertEqual(rep["decision"], "PASS")
            self.assertEqual(rep["review_key"], audit["review_key"])
            self.assertEqual(audit["schema_version"], l2_qa.L2_QA_CACHE_SCHEMA_VERSION)
            self.assertEqual(audit["cache_status"], "fresh")
            self.assertEqual(audit["cache_eligible"], True)
            self.assertEqual(audit["runtime_identity_present"], True)
            self.assertTrue(audit["source_report_id"].startswith("l2-report-"))
            self.assertEqual(rep["source_report_id"], audit["source_report_id"])
            self.assertTrue(audit["source_receipt_id"].startswith("l2-src-"))
            self.assertEqual(audit["source_receipt"]["origin"], "receive_e8_package")
            self.assertEqual(audit["source_receipt"]["authorization_id"], "AUTH-R04-1")
            self.assertEqual(audit["source_receipt"]["candidate_id"], "CAND-R04-1")
            self.assertEqual(audit["source_receipt"]["package_sha256"], "f" * 64)
            self.assertEqual(audit["source_receipt"]["manifest_sha256"], "e" * 64)
            self.assertEqual(audit["source_receipt"]["group_id"], "GRP-R04-1")
            # Original review time is an ISO-8601 timestamp with timezone.
            parsed = datetime.fromisoformat(rep["reviewed_at"].replace("Z", "+00:00"))
            self.assertIsNotNone(parsed.tzinfo)
            self.assertEqual(rep["reviewed_at"], audit["reviewed_at"])
            # Effective model, configured/fallback route and revision metadata.
            self.assertEqual(audit["effective_model"], _QA_MODEL)
            self.assertEqual(rep["effective_model"], _QA_MODEL)
            self.assertEqual(audit["configured_model"], _QA_MODEL)
            self.assertEqual(audit["fallback_model"], _QA_FALLBACK)
            self.assertEqual(audit["runtime_version"], _QA_RUNTIME)
            self.assertEqual(audit["deployment_id"], _QA_DEPLOY)
            self.assertEqual(audit["prompt_version"], _QA_PROMPT_VERSION)
            self.assertEqual(audit["rule_version"], _QA_RULE_VERSION)
            self.assertEqual(len(audit["prompt_digest"]), 64)
            self.assertEqual(len(audit["task_context_digest"]), 64)
            self.assertEqual(audit["rule_impl_digest"], l2_qa.get_l2_rule_implementation_digest())
            self.assertEqual(first["cache_decisions"][tid]["cache_hit"], False)
            self.assertEqual(first["cache_decisions"][tid]["reason"], "fresh_review")
        leaked = json.dumps(first, ensure_ascii=False)
        for secret in (
            "sk-live-SECRET-000",
            "qa-pass",
            "sk-query-SECRET-111",
            "tok-SECRET-222",
            "sk-provenance-SECRET-333",
            "tok-provenance-SECRET-444",
        ):
            self.assertNotIn(secret, leaked)

        second, calls = self._run(qa_config=secret_cfg, previous=first["reports"])
        self.assertEqual(calls, [])
        self.assertEqual(second["reused_task_ids"], TASK_IDS)
        for tid in TASK_IDS:
            old = first["reports"][tid]
            rep = second["reports"][tid]
            audit = rep["review_audit"]
            self.assertIs(rep["reused"], True)
            self.assertEqual(rep["decision"], "PASS")
            self.assertEqual(rep["review_key"], old["review_key"])
            self.assertEqual(audit["cache_status"], "reused")
            self.assertEqual(audit["reuse_count"], 1)
            self.assertTrue(audit["reused_at"])
            # The original review identity/time/versions are retained; reuse
            # only appends cache_status/reused_at/reuse_count.
            self.assertEqual(rep["reviewed_at"], old["reviewed_at"])
            self.assertEqual(audit["reviewed_at"], old["reviewed_at"])
            self.assertEqual(rep["source_report_id"], old["source_report_id"])
            self.assertEqual(audit["source_report_id"], old["source_report_id"])
            self.assertEqual(audit["source_receipt_id"], old["review_audit"]["source_receipt_id"])
            self.assertEqual(audit["source_receipt"], old["review_audit"]["source_receipt"])
            self.assertEqual(audit["effective_model"], _QA_MODEL)
            self.assertEqual(audit["prompt_version"], _QA_PROMPT_VERSION)
            self.assertEqual(audit["rule_version"], _QA_RULE_VERSION)
            self.assertEqual(audit["runtime_version"], _QA_RUNTIME)
            self.assertEqual(audit["deployment_id"], _QA_DEPLOY)
            self.assertNotEqual(rep["reused_at"], rep["reviewed_at"])
            decision = second["cache_decisions"][tid]
            self.assertIs(decision["cache_hit"], True)
            self.assertEqual(decision["reason"], "unchanged")
            self.assertEqual(decision["source_report_id"], old["source_report_id"])
            self.assertEqual(decision["reviewed_at"], old["reviewed_at"])
            self.assertEqual(decision["effective_model"], _QA_MODEL)
        leaked = json.dumps(second, ensure_ascii=False)
        for secret in (
            "sk-live-SECRET-000",
            "qa-pass",
            "sk-query-SECRET-111",
            "tok-SECRET-222",
            "sk-provenance-SECRET-333",
            "tok-provenance-SECRET-444",
        ):
            self.assertNotIn(secret, leaked)

    def test_prompt_version_change_reruns_both_tasks(self) -> None:
        first, _ = self._run()
        second, calls = self._run(
            qa_config=dict(_BASE_QA, qa_prompt_version="l2-qa-prompt-v2"),
            previous=first["reports"],
        )
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertIs(second["reports"][tid]["reused"], False)
            self.assertEqual(second["reports"][tid]["review_audit"]["prompt_version"], "l2-qa-prompt-v2")
            self.assertEqual(second["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                second["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

    def test_rule_version_change_reruns_both_tasks(self) -> None:
        first, _ = self._run()
        second, calls = self._run(
            qa_config=dict(_BASE_QA, qa_rule_version="l2-qa-rules-v2"),
            previous=first["reports"],
        )
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(second["reports"][tid]["review_audit"]["rule_version"], "l2-qa-rules-v2")
            self.assertEqual(second["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                second["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

    def test_builtin_prompt_rule_constants_and_rule_implementation_change_rerun(self) -> None:
        # Without an explicit qa_prompt_version/qa_rule_version, the effective
        # revisions are the built-in constants.
        cfg = {
            k: v
            for k, v in _BASE_QA.items()
            if k not in ("qa_prompt_version", "qa_rule_version")
        }
        first, _ = self._run(qa_config=cfg)
        for tid in TASK_IDS:
            audit = first["reports"][tid]["review_audit"]
            self.assertEqual(audit["prompt_version"], "l2-qa-prompt-v1")
            self.assertEqual(audit["rule_version"], "l2-qa-rules-v1")

        with patch.object(l2_qa, "L2_QA_PROMPT_VERSION", "l2-qa-prompt-v9-builtin"):
            second, calls = self._run(qa_config=cfg, previous=first["reports"])
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(
                second["reports"][tid]["review_audit"]["prompt_version"], "l2-qa-prompt-v9-builtin"
            )
            self.assertEqual(second["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                second["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

        with patch.object(l2_qa, "L2_QA_RULE_VERSION", "l2-qa-rules-v9-builtin"):
            third, calls = self._run(qa_config=cfg, previous=first["reports"])
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(third["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(
                third["reports"][tid]["review_audit"]["rule_version"], "l2-qa-rules-v9-builtin"
            )
            self.assertEqual(third["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                third["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

        with patch.object(l2_qa, "get_l2_rule_implementation_digest", return_value="e" * 64):
            fourth, calls = self._run(qa_config=cfg, previous=first["reports"])
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(fourth["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(fourth["reports"][tid]["review_audit"]["rule_impl_digest"], "e" * 64)
            self.assertEqual(fourth["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                fourth["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

    def test_effective_model_declaration_change_reruns(self) -> None:
        first, _ = self._run()
        changed_model = "qa-primary-2027-01-01"
        second, calls = self._run(
            qa_config=dict(_BASE_QA, effective_model=changed_model),
            previous=first["reports"],
        )
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second["reused_task_ids"], [])
        for tid in TASK_IDS:
            audit = second["reports"][tid]["review_audit"]
            self.assertEqual(audit["effective_model"], changed_model)
            self.assertEqual(second["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                second["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

    def test_runtime_version_and_deployment_change_rerun(self) -> None:
        first, _ = self._run()
        for field, value in (
            ("qa_runtime_version", "qa-runtime-2027-01-01"),
            ("qa_deployment_id", "qa-deploy-west-2"),
        ):
            with self.subTest(field=field):
                second, calls = self._run(
                    qa_config=dict(_BASE_QA, **{field: value}),
                    previous=first["reports"],
                )
                self.assertEqual(calls, TASK_IDS)
                self.assertEqual(second["reused_task_ids"], [])
                for tid in TASK_IDS:
                    audit = second["reports"][tid]["review_audit"]
                    self.assertEqual(audit[field.removeprefix("qa_")], value)
                    self.assertEqual(second["cache_decisions"][tid]["reason"], "review_key_mismatch")
                    self.assertNotEqual(
                        second["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
                    )

    def test_config_unchanged_but_actual_fallback_route_blocks_reuse(self) -> None:
        # No explicit effective_model: the caller declared only primary/fallback.
        cfg = {
            "model": _QA_MODEL,
            "fallback_model": _QA_FALLBACK,
            "qa_runtime_version": _QA_RUNTIME,
            "qa_deployment_id": _QA_DEPLOY,
            "qa_prompt_version": _QA_PROMPT_VERSION,
            "qa_rule_version": _QA_RULE_VERSION,
        }
        # Round 1: config is unchanged but the real call fell back to qa-backup.
        first, calls = self._run(
            qa_config=cfg, plan={tid: _QA_FALLBACK for tid in TASK_IDS}
        )
        self.assertEqual(calls, TASK_IDS)
        for tid in TASK_IDS:
            audit = first["reports"][tid]["review_audit"]
            self.assertEqual(audit["effective_model"], _QA_FALLBACK)
            self.assertEqual(audit["configured_model"], _QA_MODEL)
            self.assertEqual(audit["fallback_model"], _QA_FALLBACK)
            self.assertEqual(audit["cache_eligible"], True)

        # Round 2: same config; now the primary answered. Even though the
        # static review_key is identical (config/evidence/context unchanged),
        # the previously observed fallback result is NOT reused as a primary
        # PASS.
        second, calls = self._run(qa_config=cfg, previous=first["reports"])
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(second["reports"][tid]["review_audit"]["effective_model"], _QA_MODEL)
            self.assertEqual(second["cache_decisions"][tid]["reason"], "effective_model_changed")
            self.assertEqual(
                second["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

        # Round 3: primary PASS on record -> unchanged primary review is reusable.
        third, calls = self._run(qa_config=cfg, previous=second["reports"])
        self.assertEqual(calls, [])
        self.assertEqual(third["reused_task_ids"], TASK_IDS)
        for tid in TASK_IDS:
            self.assertEqual(third["cache_decisions"][tid]["reason"], "unchanged")
            self.assertIs(third["reports"][tid]["reused"], True)

    def test_missing_runtime_identity_is_conservative_live_unless_both_sides_opt_in(self) -> None:
        cfg = {
            "model": _QA_MODEL,
            "fallback_model": _QA_FALLBACK,
            "qa_prompt_version": _QA_PROMPT_VERSION,
            "qa_rule_version": _QA_RULE_VERSION,
        }
        first, calls = self._run(qa_config=cfg)
        self.assertEqual(calls, TASK_IDS)
        for tid in TASK_IDS:
            audit = first["reports"][tid]["review_audit"]
            self.assertEqual(audit["cache_eligible"], False)
            self.assertEqual(audit["runtime_identity_present"], False)
            self.assertIsNone(audit["runtime_version"])
            self.assertIsNone(audit["deployment_id"])
            self.assertIsNone(audit["declared_effective_model"])

        # Same config again: no runtime revision was ever declared, so live
        # reuse is refused even though the static review_key matches.
        second, calls = self._run(qa_config=cfg, previous=first["reports"])
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(second["reports"][tid]["review_key"], first["reports"][tid]["review_key"])
            self.assertEqual(second["cache_decisions"][tid]["reason"], "missing_runtime_identity")
            self.assertEqual(second["reports"][tid]["review_audit"]["cache_eligible"], False)

        # Explicit legacy opt-in on both sides makes config-bound reuse
        # eligible, with the opt-in itself part of the key.
        first_opt, calls = self._run(qa_config=cfg, allow_config_bound_reuse=True)
        self.assertEqual(calls, TASK_IDS)
        for tid in TASK_IDS:
            audit = first_opt["reports"][tid]["review_audit"]
            self.assertEqual(audit["cache_eligible"], True)
            self.assertEqual(audit["runtime_identity_present"], False)
        second_opt, calls = self._run(
            qa_config=cfg, previous=first_opt["reports"], allow_config_bound_reuse=True
        )
        self.assertEqual(calls, [])
        self.assertEqual(second_opt["reused_task_ids"], TASK_IDS)
        for tid in TASK_IDS:
            audit = second_opt["reports"][tid]["review_audit"]
            self.assertEqual(audit["cache_status"], "reused")
            self.assertEqual(audit["reuse_count"], 1)
            self.assertEqual(audit["cache_eligible"], True)
            self.assertEqual(audit["runtime_identity_present"], False)

        # Opting in only on the reuse call changes the key; prior config-bound
        # results from a non-opted-in run are not silently promoted.
        mixed, calls = self._run(
            qa_config=cfg, previous=first["reports"], allow_config_bound_reuse=True
        )
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(mixed["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(mixed["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                mixed["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

    def test_mock_mode_without_runtime_identity_can_reuse(self) -> None:
        cfg = {"model": _QA_MODEL}
        first, calls = self._run(qa_config=cfg, is_mock_mode=True)
        self.assertEqual(calls, TASK_IDS)
        for tid in TASK_IDS:
            audit = first["reports"][tid]["review_audit"]
            self.assertEqual(audit["cache_eligible"], True)
            self.assertEqual(audit["runtime_identity_present"], False)
            self.assertEqual(audit["is_mock_mode"], True)
            self.assertIsNone(audit["runtime_version"])
            self.assertIsNone(audit["deployment_id"])
        second, calls = self._run(
            qa_config=cfg, previous=first["reports"], is_mock_mode=True
        )
        self.assertEqual(calls, [])
        self.assertEqual(second["reused_task_ids"], TASK_IDS)
        for tid in TASK_IDS:
            self.assertEqual(second["cache_decisions"][tid]["reason"], "unchanged")
            self.assertIs(second["reports"][tid]["reused"], True)

    def test_unrelated_non_secret_config_change_reruns(self) -> None:
        first, _ = self._run()
        second, calls = self._run(
            qa_config=dict(_BASE_QA, temperature=0.2), previous=first["reports"]
        )
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(second["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                second["reports"][tid]["review_key"], first["reports"][tid]["review_key"]
            )

    def test_acceptance_criteria_change_reruns_only_affected_task(self) -> None:
        first, _ = self._run()

        def mutate(ctx):
            ctx["acceptance_criteria"] = list(ctx.get("acceptance_criteria") or []) + [
                {"ac_id": "NAR-001-AC99", "text": "新增验收标准：边界证据必须完整"}
            ]

        second, calls = self._run(
            previous=first["reports"], packer=self._pack_with_ctx_change("NAR-001", mutate)
        )
        self.assertEqual(calls, ["NAR-001"])
        self.assertEqual(second["reused_task_ids"], ["SYS-001"])
        self.assertIs(second["reports"]["SYS-001"]["reused"], True)
        self.assertIs(second["reports"]["NAR-001"]["reused"], False)
        self.assertEqual(second["cache_decisions"]["NAR-001"]["reason"], "review_key_mismatch")
        self.assertNotEqual(
            second["reports"]["NAR-001"]["review_key"], first["reports"]["NAR-001"]["review_key"]
        )
        self.assertNotEqual(
            second["reports"]["NAR-001"]["review_audit"]["task_context_digest"],
            first["reports"]["NAR-001"]["review_audit"]["task_context_digest"],
        )
        self.assertNotEqual(
            second["reports"]["NAR-001"]["review_audit"]["prompt_digest"],
            first["reports"]["NAR-001"]["review_audit"]["prompt_digest"],
        )

    def test_canon_and_adr_changes_each_rerun_only_affected_task(self) -> None:
        first, _ = self._run()
        for label, field, entry in (
            ("canon", "canon_entries", {"canon_id": "R04-CANON-NEW", "statement": "新增正典设定"}),
            ("adr", "adr_entries", {"adr_id": "R04-ADR-NEW", "decision": "新增架构决策"}),
        ):
            with self.subTest(kind=label):
                def mutate(ctx, _field=field, _entry=entry):
                    ctx[_field] = list(ctx.get(_field) or []) + [_entry]

                second, calls = self._run(
                    previous=first["reports"], packer=self._pack_with_ctx_change("NAR-001", mutate)
                )
                self.assertEqual(calls, ["NAR-001"])
                self.assertEqual(second["reused_task_ids"], ["SYS-001"])
                self.assertIs(second["reports"]["NAR-001"]["reused"], False)
                self.assertEqual(
                    second["cache_decisions"]["NAR-001"]["reason"], "review_key_mismatch"
                )
                self.assertNotEqual(
                    second["reports"]["NAR-001"]["review_key"],
                    first["reports"]["NAR-001"]["review_key"],
                )
                self.assertNotEqual(
                    second["reports"]["NAR-001"]["review_audit"]["task_context_digest"],
                    first["reports"]["NAR-001"]["review_audit"]["task_context_digest"],
                )
                self.assertNotEqual(
                    second["reports"]["NAR-001"]["review_audit"]["prompt_digest"],
                    first["reports"]["NAR-001"]["review_audit"]["prompt_digest"],
                )

    def test_task_guidance_change_reruns_even_when_prompt_text_is_unchanged(self) -> None:
        first, _ = self._run()
        task = self.session.tasks["SYS-001"]
        task.guidance_notes = list(task.guidance_notes or []) + ["必须补充边界验收证据"]
        second, calls = self._run(previous=first["reports"])
        self.assertEqual(calls, ["SYS-001"])
        self.assertEqual(second["reused_task_ids"], ["NAR-001"])
        self.assertIs(second["reports"]["SYS-001"]["reused"], False)
        self.assertEqual(second["cache_decisions"]["SYS-001"]["reason"], "review_key_mismatch")
        old_audit = first["reports"]["SYS-001"]["review_audit"]
        new_audit = second["reports"]["SYS-001"]["review_audit"]
        # The prompt template itself does not render guidance_notes; the task
        # context digest is what forces re-review here.
        self.assertEqual(new_audit["prompt_digest"], old_audit["prompt_digest"])
        self.assertNotEqual(new_audit["task_context_digest"], old_audit["task_context_digest"])
        self.assertNotEqual(
            second["reports"]["SYS-001"]["review_key"],
            first["reports"]["SYS-001"]["review_key"],
        )

    def test_artifact_l1_and_extra_file_changes_each_invalidate(self) -> None:
        # Extra managed file changed -> both tasks see the changed extra and rerun.
        pkg = self.workdir / "game" / "package.json"
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_text('{"scripts": {"smoke": "node smoke.mjs"}}\n', encoding="utf-8")
        first_extra, calls = self._run(extra_review_files=["game/package.json"])
        self.assertEqual(calls, TASK_IDS)
        pkg.write_text('{"scripts": {"smoke": "node smoke.mjs", "test": "node test.mjs"}}\n', encoding="utf-8")
        second_extra, calls = self._run(
            extra_review_files=["game/package.json"], previous=first_extra["reports"]
        )
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(second_extra["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(second_extra["cache_decisions"][tid]["reason"], "review_key_mismatch")
            self.assertNotEqual(
                second_extra["reports"][tid]["review_key"],
                first_extra["reports"][tid]["review_key"],
            )

        # Declared artifact change -> only the task whose hash changed reruns.
        first, _ = self._run()
        changed_artifacts = copy.deepcopy(self.artifacts)
        changed_artifacts["NAR-001"]["files"][0]["sha256"] = "c" * 64
        art_run, calls = self._run(
            previous=first["reports"], artifacts=changed_artifacts
        )
        self.assertEqual(calls, ["NAR-001"])
        self.assertEqual(art_run["reused_task_ids"], ["SYS-001"])
        self.assertEqual(art_run["cache_decisions"]["NAR-001"]["reason"], "review_key_mismatch")

        # L1 evidence change -> only that task reruns.
        changed_l1 = copy.deepcopy(self.l1_reports)
        changed_l1["SYS-001"]["details"] = {"changed": "new L1 evidence"}
        l1_run, calls = self._run(previous=first["reports"], l1_reports=changed_l1)
        self.assertEqual(calls, ["SYS-001"])
        self.assertEqual(l1_run["reused_task_ids"], ["NAR-001"])
        self.assertEqual(l1_run["cache_decisions"]["SYS-001"]["reason"], "review_key_mismatch")

    def test_previous_fail_error_and_missing_source_each_rerun_only_untrusted_task(self) -> None:
        first_fail, _ = self._run(plan={"NAR-001": "FAIL"})
        self.assertEqual(first_fail["reused_task_ids"], [])
        self.assertEqual(first_fail["reports"]["SYS-001"]["decision"], "PASS")
        self.assertEqual(first_fail["reports"]["NAR-001"]["decision"], "FAIL")
        # Trusted PASS subset (SYS-001) is reused; the old FAIL is rerun even
        # though the current stub would pass.
        second, calls = self._run(previous=first_fail["reports"])
        self.assertEqual(calls, ["NAR-001"])
        self.assertEqual(second["reused_task_ids"], ["SYS-001"])
        self.assertEqual(second["cache_decisions"]["NAR-001"]["reason"], "previous_decision_FAIL")
        self.assertEqual(second["cache_decisions"]["SYS-001"]["reason"], "unchanged")
        self.assertIs(second["reports"]["SYS-001"]["reused"], True)
        self.assertIs(second["reports"]["NAR-001"]["reused"], False)

        first_error, _ = self._run(plan={"NAR-001": "ERROR"})
        self.assertEqual(sorted(first_error["errors"]), ["NAR-001"])
        self.assertEqual(first_error["reports"]["NAR-001"]["decision"], "ERROR")
        self.assertEqual(first_error["reports"]["SYS-001"]["decision"], "PASS")
        second_error, calls = self._run(previous=first_error["reports"])
        self.assertEqual(calls, ["NAR-001"])
        self.assertEqual(second_error["reused_task_ids"], ["SYS-001"])
        self.assertEqual(
            second_error["cache_decisions"]["NAR-001"]["reason"], "previous_decision_ERROR"
        )
        self.assertIs(second_error["reports"]["SYS-001"]["reused"], True)
        self.assertIs(second_error["reports"]["NAR-001"]["reused"], False)

        # No trustworthy previous reports at all -> every task reruns.
        empty, calls = self._run(previous={})
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(empty["reused_task_ids"], [])
        for tid in TASK_IDS:
            self.assertEqual(empty["cache_decisions"][tid]["reason"], "fresh_review")

        # A PASS report missing from previous_l2_reports is "source missing":
        # its sibling can still be reused, but the missing task reruns.
        first, _ = self._run()
        only_sys = {"SYS-001": first["reports"]["SYS-001"]}
        partial, calls = self._run(previous=only_sys)
        self.assertEqual(calls, ["NAR-001"])
        self.assertEqual(partial["reused_task_ids"], ["SYS-001"])
        self.assertEqual(
            partial["cache_decisions"]["NAR-001"]["reason"], "missing_previous_report"
        )

    def test_source_and_audit_tampering_never_reuses(self) -> None:
        first, _ = self._run()

        def drop_audit(rep):
            rep.pop("review_audit", None)

        def empty_source_report(rep):
            rep["review_audit"]["source_report_id"] = ""

        def empty_source_receipt_id(rep):
            rep["review_audit"]["source_receipt_id"] = ""

        def empty_source_receipt(rep):
            rep["review_audit"]["source_receipt"] = {}

        def drop_reviewed_at(rep):
            rep["review_audit"].pop("reviewed_at", None)

        def naive_reviewed_at(rep):
            rep["review_audit"]["reviewed_at"] = "2026-12-18T12:00:00"

        def invalid_reviewed_at(rep):
            rep["review_audit"]["reviewed_at"] = "not-a-date"

        def drop_effective_model(rep):
            rep["review_audit"].pop("effective_model", None)
            rep["reviewer_model"] = ""

        def set_audit(**fields):
            def mutate(rep):
                rep["review_audit"].update(fields)

            return mutate

        cases = [
            ("legacy_report_without_audit", drop_audit, "missing_review_audit"),
            ("review_key_tampered", lambda rep: rep.update({"review_key": "0" * 64}), "review_key_mismatch"),
            ("audit_schema_old", set_audit(schema_version="l2-qa-cache-v0"), "audit_schema_mismatch"),
            ("source_report_id_missing", empty_source_report, "missing_source_audit"),
            ("source_receipt_id_missing", empty_source_receipt_id, "missing_source_audit"),
            ("source_receipt_missing", empty_source_receipt, "missing_source_audit"),
            ("reviewed_at_missing", drop_reviewed_at, "missing_reviewed_at"),
            ("reviewed_at_naive", naive_reviewed_at, "missing_reviewed_at_timezone"),
            ("reviewed_at_invalid", invalid_reviewed_at, "invalid_reviewed_at"),
            ("effective_model_missing", drop_effective_model, "missing_effective_model"),
            ("prompt_version_mismatch", set_audit(prompt_version="tampered-prompt"), "prompt_version_mismatch"),
            ("rule_version_mismatch", set_audit(rule_version="tampered-rules"), "rule_version_mismatch"),
            ("prompt_digest_mismatch", set_audit(prompt_digest="0" * 64), "prompt_digest_mismatch"),
            ("rule_impl_digest_mismatch", set_audit(rule_impl_digest="0" * 64), "rule_impl_digest_mismatch"),
            ("task_context_digest_mismatch", set_audit(task_context_digest="0" * 64), "task_context_digest_mismatch"),
            ("runtime_version_mismatch", set_audit(runtime_version="qa-runtime-other"), "runtime_version_mismatch"),
            ("deployment_id_mismatch", set_audit(deployment_id="qa-deploy-other"), "deployment_id_mismatch"),
            ("effective_model_mismatch", set_audit(effective_model="qa-other-model"), "effective_model_changed"),
        ]
        for label, mutate, expected_reason in cases:
            with self.subTest(case=label):
                previous = copy.deepcopy(first["reports"])
                mutate(previous["NAR-001"])
                result, calls = self._run(previous=previous)
                self.assertEqual(calls, ["NAR-001"], label)
                self.assertEqual(result["reused_task_ids"], ["SYS-001"], label)
                self.assertEqual(
                    result["cache_decisions"]["NAR-001"]["reason"], expected_reason, label
                )
                self.assertIs(result["reports"]["NAR-001"]["reused"], False, label)

    def test_l2_per_task_reuse_is_independent_of_l3_rework_scope(self) -> None:
        # L3 scope only: a trusted failed subset is selective; no trustworthy
        # scope (no directive and no stored failure evidence) means legacy
        # whole-group reset. Neither case changes L2's per-task cache rules.
        from execution_plane.service import ExecutionService

        old_group = {
            "items": {tid: {"downstream_intra": []} for tid in TASK_IDS},
        }
        self.assertEqual(
            ExecutionService._rework_scope(old_group, {"failed_task_ids": ["NAR-001"]}),
            {"NAR-001"},
        )
        self.assertIsNone(ExecutionService._rework_scope(old_group))

        # Trusted failed subset: old FAIL reruns; unchanged PASS sibling reused.
        first_fail, _ = self._run(plan={"NAR-001": "FAIL"})
        trusted, calls = self._run(previous=first_fail["reports"])
        self.assertEqual(calls, ["NAR-001"])
        self.assertEqual(trusted["reused_task_ids"], ["SYS-001"])

        # No trustworthy failed subset: L2 still reuses any per-task PASS whose
        # key/audit match; it is not forced into a whole-group L2 re-review.
        first_pass, _ = self._run()
        no_directive, calls = self._run(previous=first_pass["reports"])
        self.assertEqual(calls, [])
        self.assertEqual(no_directive["reused_task_ids"], TASK_IDS)
        for tid in TASK_IDS:
            self.assertEqual(no_directive["cache_decisions"][tid]["reason"], "unchanged")

        # No trustworthy prior report at all: nothing to reuse, all rerun.
        none_prior, calls = self._run(previous=None)
        self.assertEqual(calls, TASK_IDS)
        self.assertEqual(none_prior["reused_task_ids"], [])


if __name__ == "__main__":
    unittest.main()

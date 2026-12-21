"""CCR 剩余三项边界：版本化撤回、等价测量独立复核裁决、L1 矛盾 CCR 自动回流 Delta RFC。"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import yaml

from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from orchestrator.server import OrchestratorHTTPServer
from se_contracts.acceptance_contract import (
    DEFAULT_L1_RETRY_THRESHOLD,
    L1_ESCALATION_TRIGGER_SOURCE,
    advance_acceptance_plan,
    apply_independent_review_plan,
    apply_withdrawal_plan,
    check_envelope,
    compile_contract,
    contract_context,
    normalize_independent_review,
    validate_change_request,
    validated_predecessors,
)
from se_contracts.check_registry import build_project_check_config
from se_contracts.hashing import stable_json_sha256
from se_contracts.release_plan import (
    approved_scenario_files,
    l3_task_edges,
    publish_plan,
)
from se_contracts.schemas import OrchestratorError, ProjectState, TaskKind, TaskStatus
from se_contracts.write_scope import get_scenario_dir
from tests.test_handoff_integrity import _rehash_manifest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
PROJECT = "xiyou-nverguo"
SPEC = "v1.0.0"


def _plan_with_hash(plan):
    plan["plan_sha256"] = stable_json_sha256(
        {k: v for k, v in plan.items() if k != "plan_sha256"})
    return plan


def _resign_plan(plan):
    contract = plan["acceptance"]["acceptance_basis"]["acceptance_contract"]
    basis = plan["acceptance"]["acceptance_basis"]
    basis["acceptance_contract_sha256"] = stable_json_sha256(contract)
    plan["acceptance"]["acceptance_basis_sha256"] = stable_json_sha256(basis)
    return _plan_with_hash(plan)


class TestCcrDeterministicBoundaries(unittest.TestCase):
    def setUp(self):
        self.tid = "AUD-001"
        self.gid = "TG-M1"
        self.contract = compile_contract(
            [{"task_id": self.tid, "req_id": self.tid, "kind": "AUD"}],
            {self.tid: SimpleNamespace(acceptance_criteria=[
                "[AUD-001-AC8] [TARGET range=2~4] Loop length is 3 seconds.",
                "The loop seam has no click.",
            ])},
            {"check_config_sha256": "c" * 64},
            {"files": {}},
            handoff_version="v1",
        )
        self.basis = {
            "acceptance_contract": self.contract,
            "acceptance_contract_sha256": stable_json_sha256(self.contract),
            "envelope_policy": {"policy_id": "L2_ENVELOPE_POLICY/v1", "enabled": True,
                                "task_kinds": ["AUD"], "max_auto_approvals": 2},
            "scenario_approval": {"version": 2, "approved_by": "fixture", "files": {}},
        }
        self.plan = _plan_with_hash({
            "plan_version": 2,
            "groups": {self.gid: {"group_id": self.gid, "task_ids": [self.tid]}},
            "task_edges": {self.tid: []},
            "acceptance": {
                "acceptance_basis": self.basis,
                "acceptance_basis_sha256": stable_json_sha256(self.basis),
            },
        })
        ctx = contract_context(self.plan, self.tid)
        self.item = ctx["acceptance_items"][0]
        self.target_request = {
            "request_id": str(uuid4()), "task_id": self.tid, "ac_id": self.item["ac_id"],
            "source_req_id": self.tid, "source_ac_id": "AUD-001-AC8",
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": "Loop length is 3 seconds.",
            "proposed_standard": "Loop length is 4 seconds.",
            "change_type": "IN_ENVELOPE_TARGET",
            "replacement_verification": "Measure full duration.",
            "preserved_invariants": "Keep loop seam.",
            "risk_and_impact": "One local ambience clip.",
            "reproduction": "The duration check recorded the observed length.",
            "attempt": 1, "attempt_count": 1, "attempted_solutions": ["Regenerate clip."],
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav", "sha256": "a" * 64}],
        }
        self.measure_request = {
            **self.target_request,
            "change_type": "EQUIVALENT_MEASUREMENT",
            "proposed_standard": "Loop length stays 3 seconds, measured across the full seam.",
            "replacement_verification": "Full-seam duration and zero-click replay.",
        }

    def _review(self, plan, request, **overrides):
        base = {
            "reviewer": "reviewer-1",
            "reviewer_role": "independent_qa",
            "decision": "APPROVE",
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav", "sha256": "b" * 64}],
            "scope": {"task_id": self.tid, "group_id": self.gid, "ac_id": request["ac_id"]},
            "reason": "Equivalent measurement independently verified.",
            "plan_sha256": plan["plan_sha256"],
            "acceptance_basis_sha256": plan["acceptance"]["acceptance_basis_sha256"],
        }
        base.update(overrides)
        review = {
            "reviewer": base["reviewer"], "reviewer_role": base["reviewer_role"],
            "decision": base["decision"], "evidence": deepcopy(base["evidence"]),
            "scope": deepcopy(base["scope"]), "reason": base["reason"],
            "expected_plan_sha256": base.get(
                "expected_plan_sha256", base["plan_sha256"]),
            "expected_acceptance_basis_sha256": base.get(
                "expected_acceptance_basis_sha256", base["acceptance_basis_sha256"]),
        }
        return review

    def test_independent_review_advances_and_binds_old_basis(self):
        item = validate_change_request(self.measure_request, self.plan, self.tid)
        self.assertEqual(check_envelope(self.plan, self.measure_request, item, "AUD"),
                         "requires_independent_review")
        advanced = apply_independent_review_plan(
            self.plan, self.measure_request, self._review(self.plan, self.measure_request),
            "AUD", at="2026-12-21T10:00:00Z", group_id=self.gid, authorization_id="a1")
        self.assertEqual(advanced["plan_version"], 3)
        basis = advanced["acceptance"]["acceptance_basis"]
        contract = basis["acceptance_contract"]
        self.assertEqual(contract["version"], 2)
        self.assertEqual(contract["tasks"][self.tid][0]["observable_statement"],
                         self.measure_request["proposed_standard"])
        change = contract["change_log"][-1]
        self.assertEqual(change["kind"], "independent_review")
        self.assertEqual(change["review"]["reviewer"], "reviewer-1")
        self.assertEqual(change["review"]["plan_version"], 2)
        self.assertEqual(change["review"]["evidence_sha256"],
                         stable_json_sha256(self._review(self.plan, self.measure_request)["evidence"]))
        # 批准场景字节、组范围、检查配置与组规则均保持原样。
        self.assertEqual(basis["scenario_approval"]["files"],
                         self.plan["acceptance"]["acceptance_basis"]["scenario_approval"]["files"])
        self.assertEqual(change["previous_plan_sha256"], self.plan["plan_sha256"])
        self.assertNotEqual(advanced["plan_sha256"], self.plan["plan_sha256"])
        self.assertEqual(
            validated_predecessors(advanced, self.contract, {self.tid: SimpleNamespace(kind="AUD")}),
            [self.plan["plan_sha256"]])
        # 同一裁决不能重复使用；旧 basis 请求在新计划上被拒。
        with self.assertRaises(OrchestratorError) as duplicate:
            apply_independent_review_plan(
                advanced, self.measure_request, self._review(self.plan, self.measure_request),
                "AUD", at="2026-12-21T10:01:00Z", group_id=self.gid, authorization_id="a1")
        self.assertEqual(duplicate.exception.code, "ERR_CRITERIA_REVIEW_STALE")
        stale_review = self._review(
            advanced, self.measure_request,
            plan_sha256=self.plan["plan_sha256"],
            acceptance_basis_sha256=self.plan["acceptance"]["acceptance_basis_sha256"])
        with self.assertRaises(OrchestratorError):
            validate_change_request(self.measure_request, advanced, self.tid)
        advanced_ctx = contract_context(advanced, self.tid)
        fresh_measure = {
            **self.measure_request,
            "acceptance_basis_sha256": advanced_ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": advanced_ctx["acceptance_contract_sha256"],
            "original_standard": "Loop length stays 3 seconds, measured across the full seam.",
            "proposed_standard": "Loop length is measured once per seam, 3 seconds.",
        }
        with self.assertRaises(OrchestratorError) as stale:
            normalize_independent_review(
                advanced, fresh_measure, stale_review, "AUD",
                task_id=self.tid, group_id=self.gid, at="2026-12-21T10:01:00Z")
        self.assertEqual(stale.exception.code, "ERR_CRITERIA_REVIEW_STALE")

    def test_independent_review_rejects_bad_reviewer_evidence_scope_and_type(self):
        def reject(expected, request=None, plan=None, **overrides):
            plan = plan or self.plan
            request = request or self.measure_request
            with self.assertRaises(OrchestratorError) as ctx:
                normalize_independent_review(
                    plan, request, self._review(plan, request, **overrides), "AUD",
                    task_id=self.tid, group_id=self.gid, at="2026-12-21T10:00:00Z")
            self.assertEqual(ctx.exception.code, expected)

        reject("ERR_CRITERIA_REVIEW_UNAUTHORIZED", reviewer="L2_ENVELOPE_POLICY/v1")
        reject("ERR_CRITERIA_REVIEW_UNAUTHORIZED", reviewer=self.tid)
        reject("ERR_CRITERIA_REVIEW_UNAUTHORIZED", reviewer_role="execution_worker")
        reject("ERR_CRITERIA_REVIEW_EVIDENCE", evidence=[])
        reject("ERR_CRITERIA_REVIEW_EVIDENCE",
               evidence=[{"path": "game/loop.wav", "sha256": "short"}])
        reject("ERR_CRITERIA_REVIEW_EVIDENCE",
               evidence=[{"path": "game/loop.wav"}])
        reject("ERR_CRITERIA_REVIEW_OUT_OF_SCOPE",
               scope={"task_id": self.tid, "group_id": self.gid, "ac_id": self.item["ac_id"],
                      "extra": "scope"})
        reject("ERR_CRITERIA_REVIEW_OUT_OF_SCOPE",
               scope={"task_id": self.tid, "group_id": "TG-OTHER", "ac_id": self.item["ac_id"]})
        reject("ERR_CRITERIA_REVIEW_INVALID", decision="MAYBE")
        reject("ERR_CRITERIA_REVIEW_STALE",
               expected_plan_sha256="0" * 64)
        reject("ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL",
               request={**self.measure_request, "change_type": "L1_CHANGE"})
        reject("ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL",
               request={**self.measure_request, "change_type": "IN_ENVELOPE_TARGET"})

        hard_plan = deepcopy(self.plan)
        hard_contract = hard_plan["acceptance"]["acceptance_basis"]["acceptance_contract"]
        hard_contract["tasks"][self.tid][0]["strength"] = "HARD"
        _resign_plan(hard_plan)
        hard_ctx = contract_context(hard_plan, self.tid)
        hard_request = {
            **self.measure_request,
            "acceptance_basis_sha256": hard_ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": hard_ctx["acceptance_contract_sha256"],
        }
        with self.assertRaises(OrchestratorError) as ctx:
            normalize_independent_review(
                hard_plan, hard_request, self._review(hard_plan, hard_request), "AUD",
                task_id=self.tid, group_id=self.gid, at="2026-12-21T10:00:00Z")
        self.assertEqual(ctx.exception.code, "ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL")

        scenario_plan = deepcopy(self.plan)
        scenario_item = scenario_plan["acceptance"]["acceptance_basis"][
            "acceptance_contract"]["tasks"][self.tid][0]
        scenario_item["check_type"] = "replay_scenario"
        scenario_item["check_ref"]["scenario_path"] = "game/tests/scenarios/aud-001/index.yaml"
        _resign_plan(scenario_plan)
        scenario_ctx = contract_context(scenario_plan, self.tid)
        scenario_request = {
            **self.measure_request,
            "acceptance_basis_sha256": scenario_ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": scenario_ctx["acceptance_contract_sha256"],
        }
        with self.assertRaises(OrchestratorError) as ctx:
            normalize_independent_review(
                scenario_plan, scenario_request,
                self._review(scenario_plan, scenario_request), "AUD",
                task_id=self.tid, group_id=self.gid, at="2026-12-21T10:00:00Z")
        self.assertEqual(ctx.exception.code, "ERR_CRITERIA_REVIEW_REQUIRES_APPROVAL")

    def _approved_target_plan(self):
        return advance_acceptance_plan(
            self.plan, self.target_request, "AUD", at="2026-12-21T09:00:00Z",
            group_id=self.gid, authorization_id="a1")

    def test_versioned_withdrawal_reverts_plan_and_replays(self):
        approved = self._approved_target_plan()
        withdrawal_id = str(uuid4())
        withdrawn = apply_withdrawal_plan(
            approved, withdrawal_id=withdrawal_id,
            withdraws_change_id=self.target_request["request_id"],
            task_id=self.tid, group_id=self.gid, ac_id=self.item["ac_id"],
            authorization_id="a2", at="2026-12-21T11:00:00Z",
            actor="human_director", signature="human-sig-1",
            reason="Human withdraws the earlier target adjustment.",
            expected_previous_plan_sha256=approved["plan_sha256"],
            expected_previous_basis_sha256=approved["acceptance"]["acceptance_basis_sha256"])
        basis = withdrawn["acceptance"]["acceptance_basis"]
        contract = basis["acceptance_contract"]
        self.assertEqual(withdrawn["plan_version"], 4)
        self.assertEqual(contract["version"], 3)
        self.assertEqual(contract["tasks"][self.tid][0]["observable_statement"],
                         "Loop length is 3 seconds.")
        change = contract["change_log"][-1]
        self.assertEqual(change["kind"], "withdrawal")
        self.assertEqual(change["withdraws_change_id"], self.target_request["request_id"])
        self.assertEqual(change["actor"], "human_director")
        self.assertEqual(change["signature"], "human-sig-1")
        self.assertEqual(change["restored_statement"], "Loop length is 3 seconds.")
        self.assertEqual(basis["scenario_approval"]["files"],
                         self.plan["acceptance"]["acceptance_basis"]["scenario_approval"]["files"])
        self.assertEqual(
            validated_predecessors(withdrawn, self.contract, {self.tid: SimpleNamespace(kind="AUD")}),
            [self.plan["plan_sha256"], approved["plan_sha256"]])
        # 已撤回的旧依据重放与重复撤回均拒绝。
        with self.assertRaises(OrchestratorError) as replay:
            apply_withdrawal_plan(
                withdrawn, withdrawal_id=str(uuid4()),
                withdraws_change_id=self.target_request["request_id"],
                task_id=self.tid, group_id=self.gid, ac_id=self.item["ac_id"],
                authorization_id="a2", at="2026-12-21T11:01:00Z",
                actor="human_director", signature="human-sig-2", reason="Replay",
                expected_previous_plan_sha256=approved["plan_sha256"],
                expected_previous_basis_sha256=approved["acceptance"]["acceptance_basis_sha256"])
        self.assertEqual(replay.exception.code, "ERR_CRITERIA_WITHDRAWAL_STALE")

    def test_withdrawal_rejects_signature_authorization_and_scope_violations(self):
        approved = self._approved_target_plan()
        base = dict(
            withdrawal_id=str(uuid4()), withdraws_change_id=self.target_request["request_id"],
            task_id=self.tid, group_id=self.gid, ac_id=self.item["ac_id"],
            authorization_id="a2", at="2026-12-21T11:00:00Z",
            actor="human_director", signature="human-sig-1", reason="withdraw",
            expected_previous_plan_sha256=approved["plan_sha256"],
            expected_previous_basis_sha256=approved["acceptance"]["acceptance_basis_sha256"])

        def reject(expected, plan=None, **overrides):
            args = {**base, **overrides}
            with self.assertRaises(OrchestratorError) as ctx:
                apply_withdrawal_plan(plan or approved, **args)
            self.assertEqual(ctx.exception.code, expected)

        reject("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", actor="")
        reject("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", signature="")
        reject("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", actor="L2_ENVELOPE_POLICY/v1")
        reject("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", signature="L2_ENVELOPE_POLICY/v1")
        reject("ERR_CRITERIA_WITHDRAWAL_STALE", expected_previous_plan_sha256="0" * 64)
        reject("ERR_CRITERIA_WITHDRAWAL_STALE",
               withdraws_change_id=str(uuid4()))
        reject("ERR_CRITERIA_WITHDRAWAL_INVALID", withdrawal_id="not-a-uuid")
        reject("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL", task_id="AUD-002")
        reject("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL", group_id="TG-OTHER")
        reject("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL",
               ac_id="AUD-001-AC999")

        hard = deepcopy(approved)
        hard["acceptance"]["acceptance_basis"]["acceptance_contract"][
            "tasks"][self.tid][0]["strength"] = "HARD"
        reject("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL", plan=hard)

        scenario = deepcopy(approved)
        scenario_item = scenario["acceptance"]["acceptance_basis"][
            "acceptance_contract"]["tasks"][self.tid][0]
        scenario_item["check_type"] = "replay_scenario"
        scenario_item["check_ref"]["scenario_path"] = "game/tests/scenarios/aud-001/index.yaml"
        reject("ERR_CRITERIA_WITHDRAWAL_REQUIRES_APPROVAL", plan=scenario)


class _CcrEngineHarness:
    """In-memory L2 harness with frozen v3 basis for CCR boundary tests."""

    def __init__(self, test_case, *, l1_escalation=None, independent_reviewers=None):
        self.temp = tempfile.TemporaryDirectory(prefix="ccr_boundaries_")
        test_case.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        fixture = self.base / "handoff" / PROJECT / SPEC
        shutil.copytree(FIXTURE, fixture)
        requirements = fixture / "requirements" / "audio_requirements.yaml"
        audio = yaml.safe_load(requirements.read_text(encoding="utf-8"))
        audio["stage_deliverables"][0]["acceptance_criteria"].append(
            "[TARGET range=2~4] 环境提示间隔目标为 3 秒。")
        requirements.write_text(
            yaml.safe_dump(audio, allow_unicode=True, sort_keys=False), encoding="utf-8")
        _rehash_manifest(fixture)
        cfg = {
            "state_root": str(self.base / "orch"),
            "workspace_root": str(self.base / "ws"),
            "policy": {"max_attempts": 3, "human_spot_check": []},
            "budget": {"project_cost_cap": 50.0, "project_call_cap": 2000,
                       "per_attempt_call_cap": 40},
            "test_mode": {"all_workers_mock": True, "allow_mock_verification_for_tests": True},
            "envelope_policy": {PROJECT: {"enabled": True, "task_kinds": ["AUD"]}},
        }
        if l1_escalation is not None:
            cfg["l1_escalation"] = l1_escalation
        if independent_reviewers is not None:
            cfg["independent_reviewers"] = independent_reviewers
        self.engine = OrchestratorEngine(
            cfg, base_dir=ROOT, force_mock=True,
            channel=InMemoryExecutionChannel(blob_root=self.base / "blobs"),
            integration_owner="execution")
        session, _mode = self.engine.load_project(fixture, engine_plugin_id="html5-web")
        self.engine.apply_gate_decision(PROJECT, "G1", {
            "action": "confirm", "tech_profile": session.tech_profile.model_dump(mode="json")})
        session = self.engine.get_session(PROJECT)
        bundle = self.engine._get_bundle(session)
        state = self.engine._load_e1_e8_state(session, bundle)
        plan = state["plan"]
        plan["revision_seq"] = 2
        files = {}
        for entry in plan["groups"].values():
            for tid in entry["task_ids"]:
                task = session.tasks[tid]
                if task.kind == TaskKind.SYS and task.req_id:
                    rel = f"{get_scenario_dir(task.req_id)}index.yaml"
                    content = "scenarios: []\n"
                    files[rel] = {
                        "content": content,
                        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                    }
        approval = {
            "version": 2, "approved_by": "harness", "files": files,
            "manifest_sha256": stable_json_sha256(files),
        }
        check_config = build_project_check_config(
            session, bundle, self.engine.config, self.engine.base_dir)
        published = publish_plan(
            session, {**plan, "task_edges": l3_task_edges(plan["task_edges"])},
            bundle=bundle, check_config=check_config, scenario_approval=approval,
            envelope_policy={"enabled": True, "task_kinds": ["AUD"]})
        plan["published_plan"] = published
        self.gid = "TG-GDD-M01"
        group = plan["groups"][self.gid]
        self.auth = str(uuid4())
        state["dispatched"][self.gid] = {
            "group_id": self.gid, "group_kind": group.get("group_kind", "production"),
            "authorization_id": self.auth, "revision_seq": plan["revision_seq"],
            "status": "DISPATCHED", "task_ids": list(group["task_ids"]),
            "acceptance_binding": {
                "plan_sha256": published["plan_sha256"],
                "acceptance_basis_sha256":
                    published["acceptance"]["acceptance_basis_sha256"],
            },
        }
        self.engine._save_e1_e8_state(PROJECT, state)
        self.state = state
        self.published = published
        self.session = session
        self.bundle = bundle

    def target_item(self):
        task_items = self.published["acceptance"]["acceptance_basis"][
            "acceptance_contract"]["tasks"]["AUD-001"]
        return next(item for item in task_items if item["strength"] == "TARGET")

    def request(self, *, request_id=None, change_type="IN_ENVELOPE_TARGET",
                proposed="环境提示间隔目标为 4 秒。", attempt_count=1):
        ctx = contract_context(self.published, "AUD-001")
        item = self.target_item()
        return {
            "request_id": request_id or str(uuid4()), "task_id": "AUD-001",
            "ac_id": item["ac_id"], "source_req_id": item["source_req_id"],
            "source_ac_id": item["source_ac_id"],
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": item["observable_statement"],
            "proposed_standard": proposed, "change_type": change_type,
            "attempt": 1, "attempt_count": attempt_count,
            "replacement_verification": "复核环境提示间隔与可观察反馈。",
            "preserved_invariants": "保留全部音效事件与限制。",
            "risk_and_impact": "单个环境提示参数。",
            "reproduction": "本地失败记录显示阻塞验收项未收敛。",
            "attempted_solutions": ["按固定夹具重新生成音效。"],
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav",
                          "sha256": "a" * 64}],
        }

    def push_ccr(self, request):
        binding = self.state["dispatched"][self.gid]["acceptance_binding"]
        payload = {
            "group_id": self.gid, "authorization_id": self.auth,
            "revision_seq": self.state["dispatched"][self.gid]["revision_seq"],
            "request": request, "request_sha256": stable_json_sha256(request),
            **binding,
        }
        self.engine.channel.push_from_execution(
            PROJECT, SPEC, "criteria_change_request", payload, actor="execution")
        return self.engine.sync_execution(PROJECT)


class TestCcrEngineBoundaries(unittest.TestCase):
    def test_auto_approved_change_can_be_withdrawn_only_by_bound_human_signature(self):
        h = _CcrEngineHarness(self)
        request = h.request()
        h.push_ccr(request)
        published = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))[
            "plan"]["published_plan"]
        entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(entry["status"], "APPROVED")
        self.assertEqual(published["plan_version"], 3)

        base = {
            "actor": "human_director", "signature": "human-sig-1",
            "reason": "人工撤回已生效的包络内调标",
            "expected_plan_sha256": published["plan_sha256"],
            "expected_acceptance_basis_sha256":
                published["acceptance"]["acceptance_basis_sha256"],
            "authorization_id": h.auth, "group_id": h.gid,
        }
        rejections = [
            ("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", {"signature": ""}),
            ("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", {"actor": "L2_ENVELOPE_POLICY/v1"}),
            ("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", {"approval_mode": "auto"}),
            ("ERR_CRITERIA_WITHDRAWAL_SIGNATURE", {"auto_approver": "L2_ENVELOPE_POLICY/v1"}),
            ("ERR_CRITERIA_WITHDRAWAL_STALE", {"expected_plan_sha256": "0" * 64}),
            ("ERR_CRITERIA_WITHDRAWAL_STALE",
             {"expected_acceptance_basis_sha256": "0" * 64}),
            ("ERR_CRITERIA_WITHDRAWAL_UNAUTHORIZED", {"authorization_id": str(uuid4())}),
            ("ERR_CRITERIA_WITHDRAWAL_UNAUTHORIZED", {"group_id": "TG-OTHER"}),
        ]
        for code, override in rejections:
            with self.assertRaises(OrchestratorError) as ctx:
                h.engine.withdraw_criteria_change(
                    PROJECT, request["request_id"], **{**base, **override})
            self.assertEqual(ctx.exception.code, code)
        result = h.engine.withdraw_criteria_change(
            PROJECT, request["request_id"], **base)
        self.assertEqual(result["status"], "WITHDRAWN")
        self.assertEqual(result["withdrawal"]["kind"], "withdrawal")
        self.assertEqual(result["withdrawal"]["actor"], "human_director")
        self.assertEqual(result["withdrawal"]["signature"], "human-sig-1")
        self.assertEqual(result["plan_version"], 4)
        current = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))
        state = current
        published_after = state["plan"]["published_plan"]
        contract = published_after["acceptance"]["acceptance_basis"]["acceptance_contract"]
        restored_item = next(item for item in contract["tasks"]["AUD-001"]
                             if item["ac_id"] == request["ac_id"])
        self.assertEqual(restored_item["observable_statement"],
                         "环境提示间隔目标为 3 秒。")
        self.assertEqual(contract["change_log"][-1]["kind"], "withdrawal")
        scenario_rel = f"{get_scenario_dir('SYS-001')}index.yaml"
        self.assertEqual(
            approved_scenario_files(published_after)[scenario_rel],
            approved_scenario_files(h.published)[scenario_rel])
        grant = state["dispatched"][h.gid]
        self.assertEqual(grant["criteria_change_id"],
                         result["withdrawal"]["change_id"])
        self.assertEqual(grant["status"], "REWORK_REQUESTED")
        self.assertEqual(h.engine.get_session(PROJECT).tasks["AUD-001"].state,
                         TaskStatus.FAILED)
        self.assertEqual(h.engine.criteria_change_requests(PROJECT)[
            request["request_id"]]["status"], "WITHDRAWN")
        # 旧依据重放与重复撤回拒绝。
        with self.assertRaises(OrchestratorError) as ctx:
            h.engine.withdraw_criteria_change(PROJECT, request["request_id"], **base)
        self.assertEqual(ctx.exception.code, "ERR_CRITERIA_WITHDRAWAL_STALE")

    def test_equivalent_measurement_requires_authorized_independent_review(self):
        h = _CcrEngineHarness(self, independent_reviewers=["reviewer-1"])
        request = h.request(
            change_type="EQUIVALENT_MEASUREMENT",
            proposed="环境提示间隔保持 3 秒，按完整提示周期等价测量。")
        h.push_ccr(request)
        entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(entry["status"], "AWAITING_DECISION")
        self.assertEqual(entry["envelope_check"], "requires_independent_review")
        item = h.target_item()
        base_review = {
            "reviewer": "reviewer-1", "reviewer_role": "independent_qa",
            "decision": "APPROVE",
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav",
                          "sha256": "b" * 64}],
            "scope": {"task_id": "AUD-001", "group_id": h.gid, "ac_id": item["ac_id"]},
            "reason": "独立复核确认等价测量不降强度不删覆盖。",
            "expected_plan_sha256": h.published["plan_sha256"],
            "expected_acceptance_basis_sha256":
                h.published["acceptance"]["acceptance_basis_sha256"],
        }
        rejections = [
            ("ERR_CRITERIA_REVIEW_UNAUTHORIZED", {"reviewer": "outsider"}),
            ("ERR_CRITERIA_REVIEW_UNAUTHORIZED", {"reviewer": "AUD-001"}),
            ("ERR_CRITERIA_REVIEW_EVIDENCE", {"evidence": []}),
            ("ERR_CRITERIA_REVIEW_OUT_OF_SCOPE",
             {"scope": {"task_id": "AUD-002", "group_id": h.gid, "ac_id": item["ac_id"]}}),
            ("ERR_CRITERIA_REVIEW_STALE", {"expected_plan_sha256": "0" * 64}),
        ]
        for code, override in rejections:
            with self.assertRaises(OrchestratorError) as ctx:
                h.engine.review_criteria_change(
                    PROJECT, request["request_id"], {**base_review, **override})
            self.assertEqual(ctx.exception.code, code)
        before_files = deepcopy(
            h.published["acceptance"]["acceptance_basis"]["scenario_approval"]["files"])
        result = h.engine.review_criteria_change(
            PROJECT, request["request_id"], base_review)
        self.assertEqual(result["status"], "APPROVED")
        self.assertEqual(result["plan_version"], 3)
        after_state = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))
        published_after = after_state["plan"]["published_plan"]
        basis_after = published_after["acceptance"]["acceptance_basis"]
        self.assertEqual(basis_after["scenario_approval"]["files"], before_files)
        reviewed_item = next(
            entry for entry in basis_after["acceptance_contract"]["tasks"]["AUD-001"]
            if entry["ac_id"] == item["ac_id"])
        self.assertEqual(
            reviewed_item["observable_statement"],
            "环境提示间隔保持 3 秒，按完整提示周期等价测量。")
        self.assertEqual(
            h.engine.criteria_change_requests(PROJECT)[request["request_id"]]["status"],
            "APPROVED")
        self.assertEqual(after_state["dispatched"][h.gid]["criteria_change_id"],
                         request["request_id"])
        # 旧裁决不得复用。
        with self.assertRaises(OrchestratorError) as ctx:
            h.engine.review_criteria_change(PROJECT, request["request_id"], base_review)
        self.assertEqual(ctx.exception.code, "ERR_CRITERIA_REVIEW_STALE")

    def test_l1_contradiction_ccr_escalates_once_at_threshold_and_stays_human(self):
        default_harness = _CcrEngineHarness(self, l1_escalation={})
        self.assertEqual(default_harness.engine._l1_retry_threshold(PROJECT),
                         DEFAULT_L1_RETRY_THRESHOLD)
        self.assertEqual(DEFAULT_L1_RETRY_THRESHOLD, 2)

        h = _CcrEngineHarness(self, l1_escalation={"retry_threshold": 3})
        below = h.request(change_type="L1_CHANGE", attempt_count=2,
                          proposed="环境提示不得出现，与 L1 可观察性矛盾。")
        h.push_ccr(below)
        session = h.engine.get_session(PROJECT)
        self.assertEqual(len(session.change_requests), 0)
        self.assertEqual(
            h.engine.criteria_change_requests(PROJECT)[below["request_id"]]["status"],
            "AWAITING_DECISION")

        ready = h.request(change_type="L1_CHANGE", attempt_count=3,
                          proposed="环境提示与 L1 意图矛盾，需回流 L1 修订。")
        h.push_ccr(ready)
        session = h.engine.get_session(PROJECT)
        self.assertEqual(len(session.change_requests), 1)
        cr = session.change_requests[0]
        self.assertEqual(cr.trigger_source, L1_ESCALATION_TRIGGER_SOURCE)
        entry = h.engine.criteria_change_requests(PROJECT)[ready["request_id"]]
        self.assertEqual(entry["status"], "AWAITING_DECISION")
        self.assertNotIn("decision", entry)
        escalation = entry["delta_rfc_change_request"]
        self.assertEqual(escalation["change_request_id"], cr.request_id)
        self.assertEqual(escalation["threshold"], 3)
        self.assertEqual(escalation["observed_retries"], 3)
        self.assertTrue(escalation["human_l1_approval_required"])
        self.assertEqual(escalation["trigger_source"], L1_ESCALATION_TRIGGER_SOURCE)
        self.assertEqual(escalation["evidence"], ready["evidence"])
        self.assertEqual(escalation["evidence_sha256"],
                         stable_json_sha256(ready["evidence"]))
        cr_path = h.engine.store.project_dir(PROJECT) / "change_requests" / f"{cr.request_id}.yaml"
        self.assertTrue(cr_path.is_file())
        exported = [ev for ev in h.engine.store.read_events(PROJECT)
                    if ev["event_type"] == "CHANGE_REQUEST_EXPORTED"]
        self.assertEqual(exported[-1]["payload"]["audit"]["threshold"], 3)
        self.assertEqual(exported[-1]["payload"]["audit"]["evidence_sha256"],
                         stable_json_sha256(ready["evidence"]))
        self.assertEqual(exported[-1]["payload"]["audit"]["trigger_reason"],
                         escalation["trigger_reason"])
        # L1 未自动批准/未自动升版。
        self.assertEqual(h.engine.get_session(PROJECT).spec_version, SPEC)
        self.assertIsNone(entry.get("decision"))
        # 达到阈值后重复同步幂等；不同请求 ID 的同一矛盾证据去重复用同一 CR。
        h.push_ccr({**ready, "request_id": str(uuid4())})
        h.push_ccr({**ready, "request_id": str(uuid4())})
        session = h.engine.get_session(PROJECT)
        self.assertEqual(len(session.change_requests), 1)
        deduped = [ev for ev in h.engine.store.read_events(PROJECT)
                   if ev["event_type"] == "CRITERIA_CHANGE_ESCALATION_DEDUPED"]
        self.assertTrue(deduped)
        # 手动 POST /change-requests 与 G3 导出路径保留可用。
        manual = h.engine.create_change_request(
            PROJECT, trigger_source="playtest_feedback",
            impacted_req_ids=["SYS-001"], problem_statement="人工反馈",
            requested_delta="微调")
        g3 = h.engine.apply_gate_decision(PROJECT, "G3", {
            "task_id": "SYS-001", "summary": "G3 导出", "affected_req_ids": ["SYS-001"]})
        self.assertEqual(len(h.engine.get_session(PROJECT).change_requests), 3)
        self.assertEqual(manual.trigger_source, "playtest_feedback")
        self.assertIn(L1_ESCALATION_TRIGGER_SOURCE, {
            cr.trigger_source for cr in h.engine.get_session(PROJECT).change_requests})
        self.assertTrue(g3.change_requests)

    def test_independent_review_reject_records_without_plan_change(self):
        h = _CcrEngineHarness(self, independent_reviewers=["reviewer-1"])
        item = h.target_item()
        request = h.request(
            change_type="EQUIVALENT_MEASUREMENT",
            proposed="环境提示间隔保持 3 秒，按完整提示周期等价测量。")
        h.push_ccr(request)
        review = {
            "reviewer": "reviewer-1", "reviewer_role": "independent_qa",
            "decision": "REJECT",
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav",
                          "sha256": "b" * 64}],
            "scope": {"task_id": "AUD-001", "group_id": h.gid, "ac_id": item["ac_id"]},
            "reason": "独立复核认为替代验证不覆盖全部场景。",
            "expected_plan_sha256": h.published["plan_sha256"],
            "expected_acceptance_basis_sha256":
                h.published["acceptance"]["acceptance_basis_sha256"],
        }
        result = h.engine.review_criteria_change(PROJECT, request["request_id"], review)
        self.assertEqual(result["status"], "REJECTED")
        state = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))
        self.assertEqual(state["plan"]["published_plan"]["plan_sha256"],
                         h.published["plan_sha256"])
        entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(entry["status"], "REJECTED")
        self.assertEqual(entry["review"]["decision"], "REJECT")
        controls = [event for event in h.engine.channel.sent_events
                    if event["event"]["event_type"] == "execution_control"]
        self.assertTrue(controls)
        self.assertEqual(controls[-1]["event"]["payload"]["action"],
                         "REJECT_CRITERIA_CHANGE")
        with self.assertRaises(OrchestratorError) as ctx:
            h.engine.review_criteria_change(PROJECT, request["request_id"], review)
        self.assertEqual(ctx.exception.code, "ERR_CRITERIA_REVIEW_STALE")

    def test_http_review_and_withdraw_routes_are_wired(self):
        h = _CcrEngineHarness(self, independent_reviewers=["reviewer-1"])
        item = h.target_item()
        request = h.request(
            change_type="EQUIVALENT_MEASUREMENT",
            proposed="环境提示间隔保持 3 秒，按完整提示周期等价测量。")
        h.push_ccr(request)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        server = OrchestratorHTTPServer(("127.0.0.1", port), h.engine, ROOT / "frontend")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(path, payload):
            req = Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        review = {
            "reviewer": "outsider", "reviewer_role": "independent_qa",
            "decision": "APPROVE",
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav",
                          "sha256": "b" * 64}],
            "scope": {"task_id": "AUD-001", "group_id": h.gid, "ac_id": item["ac_id"]},
            "reason": "越权复核",
            "expected_plan_sha256": h.published["plan_sha256"],
            "expected_acceptance_basis_sha256":
                h.published["acceptance"]["acceptance_basis_sha256"],
        }
        status, unauthorized = post(
            f"/api/projects/{PROJECT}/execution/criteria-change-requests/"
            f"{request['request_id']}/review", review)
        self.assertEqual(status, 400)
        self.assertEqual(unauthorized["error_code"], "ERR_CRITERIA_REVIEW_UNAUTHORIZED")
        status, approved = post(
            f"/api/projects/{PROJECT}/execution/criteria-change-requests/"
            f"{request['request_id']}/review", {**review, "reviewer": "reviewer-1"})
        self.assertEqual(status, 200, approved)
        self.assertEqual(approved["status"], "APPROVED")
        status, rejected = post(
            f"/api/projects/{PROJECT}/execution/criteria-change-requests/"
            f"{request['request_id']}/withdraw",
            {"actor": "human_director", "signature": "", "reason": "撤回",
             "expected_plan_sha256": approved["plan_sha256"],
             "expected_acceptance_basis_sha256": approved["acceptance_basis_sha256"],
             "authorization_id": h.auth, "group_id": h.gid})
        self.assertEqual(status, 400)
        self.assertEqual(rejected["error_code"], "ERR_CRITERIA_WITHDRAWAL_SIGNATURE")
        status, withdrawn = post(
            f"/api/projects/{PROJECT}/execution/criteria-change-requests/"
            f"{request['request_id']}/withdraw",
            {"actor": "human_director", "signature": "human-sig-1", "reason": "撤回",
             "expected_plan_sha256": approved["plan_sha256"],
             "expected_acceptance_basis_sha256": approved["acceptance_basis_sha256"],
             "authorization_id": h.auth, "group_id": h.gid})
        self.assertEqual(status, 200, withdrawn)
        self.assertEqual(withdrawn["status"], "WITHDRAWN")

    def test_l3_adopts_review_and_withdrawal_change_log(self):
        from execution_plane.service import ExecutionService

        h = _CcrEngineHarness(self, independent_reviewers=["reviewer-1"])
        item = h.target_item()
        measure = h.request(
            change_type="EQUIVALENT_MEASUREMENT",
            proposed="环境提示间隔保持 3 秒，按完整提示周期等价测量。")
        h.push_ccr(measure)
        review = {
            "reviewer": "reviewer-1", "reviewer_role": "independent_qa",
            "decision": "APPROVE",
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav",
                          "sha256": "b" * 64}],
            "scope": {"task_id": "AUD-001", "group_id": h.gid, "ac_id": item["ac_id"]},
            "reason": "独立复核确认等价测量。",
            "expected_plan_sha256": h.published["plan_sha256"],
            "expected_acceptance_basis_sha256":
                h.published["acceptance"]["acceptance_basis_sha256"],
        }
        h.engine.review_criteria_change(PROJECT, measure["request_id"], review)
        state = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))
        published_reviewed = state["plan"]["published_plan"]
        l3_plan = {
            "published_plan": h.published, "graph_sha256": h.published["plan_sha256"],
            "revision_seq": 2,
            "dispatched": {h.gid: {
                "manifest": {"authorization_id": h.auth},
                "criteria_change_requests": {measure["request_id"]: {
                    "request": measure, "request_sha256": stable_json_sha256(measure),
                    "status": "AWAITING_DECISION",
                }},
            }},
        }
        adopted = ExecutionService._adopt_plan_migration(
            None, l3_plan, published_reviewed, h.session, h.bundle,
            grant_group_id=h.gid)
        self.assertEqual(adopted["published_plan"], published_reviewed)
        self.assertEqual(adopted["dispatched"][h.gid]["acceptance_redispatch"]["change_id"],
                         measure["request_id"])
        self.assertEqual(adopted["dispatched"][h.gid]["criteria_change_requests"][
            measure["request_id"]]["status"], "APPROVED")
        self.assertEqual(adopted["acceptance_revisions"][-1]["from_plan_sha256"],
                         h.published["plan_sha256"])

        base = {
            "actor": "human_director", "signature": "human-sig-1",
            "reason": "人工撤回等价测量复核调标",
            "expected_plan_sha256": published_reviewed["plan_sha256"],
            "expected_acceptance_basis_sha256":
                published_reviewed["acceptance"]["acceptance_basis_sha256"],
            "authorization_id": h.auth, "group_id": h.gid,
        }
        withdrawn = h.engine.withdraw_criteria_change(
            PROJECT, measure["request_id"], **base)
        state = h.engine._load_e1_e8_state(h.engine.get_session(PROJECT))
        published_withdrawn = state["plan"]["published_plan"]
        l3_plan["published_plan"] = published_reviewed
        l3_plan["graph_sha256"] = published_reviewed["plan_sha256"]
        l3_plan["dispatched"][h.gid].pop("acceptance_redispatch", None)
        l3_plan["dispatched"][h.gid]["manifest"]["authorization_id"] = h.auth
        adopted_withdraw = ExecutionService._adopt_plan_migration(
            None, l3_plan, published_withdrawn, h.session, h.bundle,
            grant_group_id=h.gid)
        self.assertEqual(adopted_withdraw["published_plan"], published_withdrawn)
        self.assertEqual(
            adopted_withdraw["dispatched"][h.gid]["acceptance_redispatch"]["change_id"],
            withdrawn["withdrawal"]["change_id"])
        self.assertEqual(adopted_withdraw["acceptance_revisions"][-1]["change_id"],
                         withdrawn["withdrawal"]["change_id"])

    def test_l1_escalation_task_retries_trigger_and_configurable_default(self):
        h = _CcrEngineHarness(self, l1_escalation={"retry_threshold": 3})
        session = h.engine.get_session(PROJECT)
        session.tasks["AUD-001"].attempts_failed = 2
        h.engine.store.save_session(session)
        request = h.request(change_type="L1_CHANGE", attempt_count=1,
                            proposed="按任务返工计数触发 L1 回流。")
        h.push_ccr(request)
        self.assertEqual(len(h.engine.get_session(PROJECT).change_requests), 0)
        session = h.engine.get_session(PROJECT)
        session.tasks["AUD-001"].attempts_failed = 3
        h.engine.store.save_session(session)
        h.engine.sync_execution(PROJECT)
        h.engine.sync_execution(PROJECT)
        self.assertEqual(len(h.engine.get_session(PROJECT).change_requests), 1)
        entry = h.engine.criteria_change_requests(PROJECT)[request["request_id"]]
        self.assertEqual(entry["delta_rfc_change_request"]["observed_retries"], 3)
        self.assertEqual(entry["status"], "AWAITING_DECISION")


if __name__ == "__main__":
    unittest.main()

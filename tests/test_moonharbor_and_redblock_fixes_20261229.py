"""Moonharbor & RedBlock 回归测试（2026-12-29）。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from uuid import uuid4

from execution_plane import _service_prompts, repair, rework
from execution_plane.server import _is_transient_lock_conflict
from se_contracts.acceptance_contract import (
    compile_contract,
    contract_context,
    normalize_independent_review,
)
from se_contracts.context import scenario_prompt_section
from se_contracts.hashing import stable_json_sha256
from se_contracts.level2_qa import SYS_QA_GUIDANCE, SYS_QA_GUIDANCE_GENERIC
from se_contracts.scenario_runner import (
    AUTHORITATIVE_REPLAY_TEMPLATE,
    MANAGED_REPLAY_HARNESS_MARKER,
    MANAGED_REPLAY_HARNESS_REL,
    stage_authoritative_replay_harness,
)
from se_contracts.schemas import OrchestratorError

ROOT = Path(__file__).resolve().parents[1]


def _load_html5_plugin_module():
    plugin_path = ROOT / "plugins" / "engines" / "html5-web" / "plugin.py"
    spec = importlib.util.spec_from_file_location("html5_web_plugin_test", plugin_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _plan_with_hash(plan: dict) -> dict:
    plan["plan_sha256"] = stable_json_sha256(
        {k: v for k, v in plan.items() if k != "plan_sha256"}
    )
    return plan


class TestTransientLockConflictClassification(unittest.TestCase):
    def test_rework_classify_machine_failure_busy_conflict(self) -> None:
        for msg in ("工种执行器正忙，请稍后重试", "worker lock is busy", "BUSY right now"):
            result = rework.classify_machine_failure("ERR_EXEC_CONFLICT", message=msg)
            self.assertIsNotNone(result, msg)
            self.assertEqual(result["verdict"], "NO_VERDICT")
            self.assertEqual(result["kind"], "transient_lock_conflict")
            self.assertEqual(result["error_code"], "ERR_EXEC_CONFLICT")

    def test_rework_classify_machine_failure_excludes_business_conflicts(self) -> None:
        for msg in (
            "revision 冲突，工种正忙",
            "修订号不匹配，busy",
            "授权已过期，正忙",
            "摘要不一致，busy",
            "digest mismatch, busy",
            "hash mismatch, 正忙",
            "领取凭证失效，正忙",
            "普通冲突",
        ):
            self.assertIsNone(
                rework.classify_machine_failure("ERR_EXEC_CONFLICT", message=msg),
                msg,
            )

    def test_server_is_transient_lock_conflict_matching_and_exclusions(self) -> None:
        self.assertTrue(
            _is_transient_lock_conflict(
                OrchestratorError("ERR_EXEC_CONFLICT", "工种资源正忙，请稍候")
            )
        )
        self.assertTrue(
            _is_transient_lock_conflict(
                OrchestratorError("ERR_EXEC_CONFLICT", "Resource BUSY")
            )
        )
        for msg in (
            "revision mismatch, busy",
            "修订冲突，正忙",
            "授权变更，busy",
            "摘要校验失败，正忙",
            "digest mismatch, busy",
            "hash conflict, 正忙",
            "领取凭证错误，正忙",
            "状态非法",
        ):
            self.assertFalse(
                _is_transient_lock_conflict(OrchestratorError("ERR_EXEC_CONFLICT", msg)),
                msg,
            )
        self.assertFalse(
            _is_transient_lock_conflict(OrchestratorError("ERR_EXEC_BAD_REQUEST", "正忙"))
        )
        self.assertFalse(_is_transient_lock_conflict(RuntimeError("ERR_EXEC_CONFLICT 正忙")))


class TestRepairAndPromptContracts(unittest.TestCase):
    def test_repair_instructions_forbid_empty_patches(self) -> None:
        instructions = repair.REPAIR_INSTRUCTIONS
        self.assertNotIn("例如空 patches", instructions)
        self.assertIn("严禁返回空 patches 数组", instructions)
        self.assertIn("expected_base_sha256_by_path", instructions)

    def test_inject_event_boundary_in_prompts(self) -> None:
        for name, text in (
            ("SYS_DECLARATIVE_REVIEW_BOUNDARY", _service_prompts.SYS_DECLARATIVE_REVIEW_BOUNDARY),
            ("REVIEW_INSTRUCTIONS", _service_prompts.REVIEW_INSTRUCTIONS),
            (
                "scenario_prompt_section(review)",
                scenario_prompt_section(
                    [{"scenario_id": "SC-1", "initial_state": {}, "steps": [], "expect": {}}],
                    audience="review",
                ),
            ),
            ("SYS_QA_GUIDANCE", SYS_QA_GUIDANCE),
            ("SYS_QA_GUIDANCE_GENERIC", SYS_QA_GUIDANCE_GENERIC),
        ):
            with self.subTest(prompt=name):
                self.assertIn("inject_event", text)
                self.assertIn("外部刺激", text)
                self.assertIn("不是本系统发射的输出事件", text)

    def test_nar_production_prompt_injected_only_for_nar_kind(self) -> None:
        base_ctx = {
            "acceptance_items": [
                {
                    "ac_id": "AC-1",
                    "strength": "HARD",
                    "observable_statement": "输出合法条目",
                }
            ]
        }
        nar_prompt = _service_prompts.contract_acceptance_prompt({**base_ctx, "kind": "NAR"})
        self.assertIn(_service_prompts.NAR_PRODUCTION_PROMPT, nar_prompt)
        for kind in ("SYS", "ART", "AUD", ""):
            other_prompt = _service_prompts.contract_acceptance_prompt({**base_ctx, "kind": kind})
            self.assertNotIn(_service_prompts.NAR_PRODUCTION_PROMPT, other_prompt, kind)


class TestFallbackReplayTemplateInjectEvent(unittest.TestCase):
    def test_fallback_replay_template_does_not_emit_injected_event(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "Node.js is required to execute FALLBACK_REPLAY_TEMPLATE")
        plugin = _load_html5_plugin_module()
        with tempfile.TemporaryDirectory(prefix="fallback_replay_") as tmp:
            tmp_dir = Path(tmp)
            harness = tmp_dir / "scenario_replay.mjs"
            harness.write_text(plugin.FALLBACK_REPLAY_TEMPLATE, encoding="utf-8", newline="\n")
            # Authoritative replay template imports the shared rule runtime placed next to it.
            (tmp_dir / "rule_runtime.mjs").write_text(
                AUTHORITATIVE_REPLAY_TEMPLATE.with_name("rule_runtime.mjs").read_text(encoding="utf-8"),
                encoding="utf-8",
                newline="\n",
            )
            driver = tmp_dir / "run_check.mjs"
            driver.write_text(
                "\n".join(
                    [
                        'import { evaluateScenario } from "./scenario_replay.mjs";',
                        "const impl = {",
                        "  transitions: [",
                        '    { on_event: "EVT_EXT_TRIGGER", set_state: { reacted: true }, emit_events: ["EVT_INTERNAL_REACT"] },',
                        "  ],",
                        "};",
                        "const scenario = {",
                        '  scenario_id: "SC-INJECT",',
                        '  req_id: "SYS-001",',
                        "  initial_state: { reacted: false },",
                        '  steps: [{ frame: 1, actions: [{ inject_event: "EVT_EXT_TRIGGER" }] }],',
                        '  expect: { events_include: ["EVT_INTERNAL_REACT"], events_exclude: ["EVT_EXT_TRIGGER"] },',
                        "};",
                        "const res = evaluateScenario(scenario, impl);",
                        "console.log(JSON.stringify(res));",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [node, str(driver)],
                cwd=str(tmp_dir),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            result = json.loads(proc.stdout.strip())
            self.assertTrue(result["passed"], result)
            self.assertEqual(result["final_state"], {"reacted": True})
            self.assertIn("EVT_INTERNAL_REACT", result["emitted_events"])
            self.assertNotIn("EVT_EXT_TRIGGER", result["emitted_events"])


class TestStageAuthoritativeReplayHarness(unittest.TestCase):
    def test_refreshes_outdated_managed_harness_and_runtime(self) -> None:
        expected_harness = AUTHORITATIVE_REPLAY_TEMPLATE.read_text(encoding="utf-8")
        expected_runtime = AUTHORITATIVE_REPLAY_TEMPLATE.with_name("rule_runtime.mjs").read_text(
            encoding="utf-8"
        )
        with tempfile.TemporaryDirectory(prefix="stage_harness_managed_") as tmp:
            workdir = Path(tmp)
            harness = workdir / MANAGED_REPLAY_HARNESS_REL
            runtime = harness.with_name("rule_runtime.mjs")
            harness.parent.mkdir(parents=True, exist_ok=True)
            harness.write_text(
                f"// {MANAGED_REPLAY_HARNESS_MARKER}\n// outdated version\n",
                encoding="utf-8",
                newline="\n",
            )
            runtime.write_text("// outdated runtime\n", encoding="utf-8", newline="\n")

            staged = stage_authoritative_replay_harness(
                workdir, "node game/tools/scenario_replay.mjs"
            )
            self.assertEqual(staged, MANAGED_REPLAY_HARNESS_REL)
            self.assertEqual(harness.read_text(encoding="utf-8"), expected_harness)
            self.assertEqual(runtime.read_text(encoding="utf-8"), expected_runtime)

    def test_does_not_overwrite_user_custom_unmanaged_harness(self) -> None:
        custom_code = "// user custom replay harness\nexport function evaluateScenario() { return { passed: true }; }\n"
        with tempfile.TemporaryDirectory(prefix="stage_harness_custom_") as tmp:
            workdir = Path(tmp)
            harness = workdir / MANAGED_REPLAY_HARNESS_REL
            harness.parent.mkdir(parents=True, exist_ok=True)
            harness.write_text(custom_code, encoding="utf-8", newline="\n")

            staged = stage_authoritative_replay_harness(
                workdir, "node game/tools/scenario_replay.mjs"
            )
            self.assertIsNone(staged)
            self.assertEqual(harness.read_text(encoding="utf-8"), custom_code)


class TestIndependentReviewRejectEvidence(unittest.TestCase):
    def setUp(self) -> None:
        self.tid = "AUD-001"
        self.gid = "TG-M1"
        contract = compile_contract(
            [{"task_id": self.tid, "req_id": self.tid, "kind": "AUD"}],
            {
                self.tid: SimpleNamespace(
                    acceptance_criteria=[
                        "[AUD-001-AC8] [TARGET range=2~4] Loop length is 3 seconds.",
                    ]
                )
            },
            {"check_config_sha256": "c" * 64},
            {"files": {}},
            handoff_version="v1",
        )
        basis = {
            "acceptance_contract": contract,
            "acceptance_contract_sha256": stable_json_sha256(contract),
            "envelope_policy": {
                "policy_id": "L2_ENVELOPE_POLICY/v1",
                "enabled": True,
                "task_kinds": ["AUD"],
                "max_auto_approvals": 2,
            },
            "scenario_approval": {"version": 2, "approved_by": "fixture", "files": {}},
        }
        self.plan = _plan_with_hash(
            {
                "plan_version": 2,
                "groups": {self.gid: {"group_id": self.gid, "task_ids": [self.tid]}},
                "task_edges": {self.tid: []},
                "acceptance": {
                    "acceptance_basis": basis,
                    "acceptance_basis_sha256": stable_json_sha256(basis),
                },
            }
        )
        ctx = contract_context(self.plan, self.tid)
        self.item = ctx["acceptance_items"][0]
        self.request = {
            "request_id": str(uuid4()),
            "task_id": self.tid,
            "ac_id": self.item["ac_id"],
            "source_req_id": self.tid,
            "source_ac_id": "AUD-001-AC8",
            "acceptance_basis_sha256": ctx["acceptance_basis_sha256"],
            "acceptance_contract_sha256": ctx["acceptance_contract_sha256"],
            "original_standard": "Loop length is 3 seconds.",
            "proposed_standard": "Loop length stays 3 seconds, measured across the full seam.",
            "change_type": "EQUIVALENT_MEASUREMENT",
            "replacement_verification": "Full-seam duration and zero-click replay.",
            "preserved_invariants": "Keep loop seam.",
            "risk_and_impact": "One local ambience clip.",
            "reproduction": "The duration check recorded the observed length.",
            "attempt": 1,
            "attempt_count": 1,
            "attempted_solutions": ["Regenerate clip."],
            "evidence": [{"check_id": "AUD.DURATION", "path": "game/loop.wav", "sha256": "a" * 64}],
        }

    def _review(self, decision: str, evidence):
        return {
            "reviewer": "reviewer-1",
            "reviewer_role": "independent_qa",
            "decision": decision,
            "evidence": evidence,
            "scope": {"task_id": self.tid, "group_id": self.gid, "ac_id": self.item["ac_id"]},
            "reason": "Independent check completed.",
            "plan_sha256": self.plan["plan_sha256"],
            "acceptance_basis_sha256": self.plan["acceptance"]["acceptance_basis_sha256"],
        }

    def test_reject_allows_empty_or_none_evidence(self) -> None:
        for raw_evidence in ([], None):
            with self.subTest(evidence=raw_evidence):
                _, normalized = normalize_independent_review(
                    self.plan,
                    self.request,
                    self._review("REJECT", raw_evidence),
                    "AUD",
                    task_id=self.tid,
                    group_id=self.gid,
                    at="2026-12-29T08:00:00Z",
                )
                self.assertEqual(normalized["decision"], "REJECT")
                self.assertEqual(normalized["evidence"], [])
                self.assertEqual(normalized["evidence_sha256"], stable_json_sha256([]))

    def test_approve_still_rejects_empty_and_reject_still_rejects_invalid_evidence(self) -> None:
        for decision, bad_evidence in (
            ("APPROVE", []),
            ("APPROVE", None),
            ("REJECT", [{"path": "game/loop.wav", "sha256": "short"}]),
            ("REJECT", [{"path": "game/loop.wav"}]),
        ):
            with self.subTest(decision=decision, evidence=bad_evidence):
                with self.assertRaises(OrchestratorError) as exc:
                    normalize_independent_review(
                        self.plan,
                        self.request,
                        self._review(decision, bad_evidence),
                        "AUD",
                        task_id=self.tid,
                        group_id=self.gid,
                        at="2026-12-29T08:00:00Z",
                    )
                self.assertEqual(exc.exception.code, "ERR_CRITERIA_REVIEW_EVIDENCE")


class TestFrontendPolicyDisabledLabel(unittest.TestCase):
    def test_app_js_maps_policy_disabled_label(self) -> None:
        app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
        self.assertIn('envCheckRaw === "policy_disabled"', app_js)
        self.assertIn("未开启自动调标（需人工审批）", app_js)


if __name__ == "__main__":
    unittest.main()

"""new-SE v6 编排接口适配（执行层侧）测试。

覆盖：E1 四字段解析/保存、plan v3 manifest 容忍、target_branch 硬边界
（未显式配置 bornshinenew 拒绝 delegated 回退 legacy、绝不直合 main）、
substeps/acceptance_focus/quality tier 进提示（TECH 骨架优先）、契约
符号护栏、xintegr checks 确定性执行（自由文本转审阅）、
合流后 merge_audit_receipt + verification_evidence 生成与上报时序、
非法回执拒绝、旧 E1 无 directive 不受影响。

回执合法性用 new-SE ``orchestrator/delegation_contract.py`` 原文校验
（/tmp/delegation_contract_ref.py，协调员提供；不存在时跳过该断言，
本地镜像校验仍跑）。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sqlite3
import subprocess
import unittest
from pathlib import Path
from uuid import uuid4

from execution_plane.total_adapter import (
    build_merge_audit_receipt,
    build_v6_context,
    check_symbol_guard,
    evaluate_xintegr_check,
    parse_e1_directives,
    resolve_delegation,
    strip_manifest_v3_keys,
    task_prompt_notes,
    validate_merge_audit_receipt,
)
from tests.test_total_merger import (
    BOOT,
    DirectMergerFixture,
    ServiceChainFixture,
    _as_dict,
    _get,
    _status,
)

ROOT = Path(__file__).resolve().parents[1]
REF_PATH = Path("/tmp/delegation_contract_ref.py")


def make_directives(*, target_branch="main", mode="delegated",
                    symbol="EVT_BREAK_CURSE", xintegr_checks=None):
    return {
        "architecture_directive": {
            "schema_version": "arch-directive/v1",
            "module_ids": ["M01"],
            "modules": [{"module_id": "M01", "gdd_ref": "BOOTSTRAP",
                         "title": "骨架", "task_ids": ["TECH-001"]}],
            "tasks": [{
                "task_id": "TECH-001", "module_id": "M01", "kind": "TECH",
                "substeps": ["搭工程入口", "声明契约面"],
                "acceptance_focus": ["入口可启动", "契约 ID 齐全"],
                "rationale": "骨架先行",
            }],
            "cross_module_links": [{
                "link_id": "L01", "from_task": "TECH-001", "to_task": "SYS-001",
                "kind": "contract", "symbols": [symbol], "hard": False,
            }],
            "xintegr_targets": [{
                "node_id": "XINTEG-01", "module_ids": ["M01"],
                "task_ids_in_group": ["TECH-001"],
                "trigger_task_ids": ["TECH-001", "SYS-001"],
                "symbols": [symbol],
                "checks": xintegr_checks if xintegr_checks is not None
                          else [f"{symbol} 跨模块联调符号存在"],
            }],
            "arbitration": [{"participants": ["TECH-001", "SYS-001"],
                             "constraint": "同帧破咒优先"}],
            "lead_guardrails": ["接口保持稳定直至联调节点通过"],
        },
        "quality_directives": {
            "schema_version": "quality-directives/v1",
            "tiers": {"TECH-001": {
                "tier": "Q2", "from": "Q3", "factor": 0.8,
                "quality_contract": "Q2_LIGHT",
                "instructions": ["减少非关键打磨"],
            }},
            "summary": {}, "notes": [],
        },
        "delivery_directive": {
            "schema_version": "delivery-directive/v1",
            "group_id": BOOT, "group_kind": "bootstrap",
            "spec_version": "v1.0.0", "mode": mode,
            "module_ids": ["M01"], "task_ids": ["TECH-001"],
            "responsibilities": {
                "merge": {"target_branch": target_branch},
                "commit": {"author": "execution@local",
                           "message_template": "[{spec_version}] {group_id}: {summary}"},
            },
        },
        "capabilities": ["arch-directive/v1", "quality-directives/v1",
                         "delivery-directive/v1"],
        "plan_version": "v3",
    }


def load_ref_validator(test):
    if not REF_PATH.is_file():
        test.skipTest("/tmp/delegation_contract_ref.py 不存在，跳过原文校验")
    spec = importlib.util.spec_from_file_location("delegation_contract_ref", REF_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestAdapterUnits(unittest.TestCase):
    def test_parse_and_policy_hard_boundary(self):
        payload = {"group_id": BOOT, **make_directives(),
                   "manifest": {"groups": [{"group_id": BOOT,
                                            "architecture_module_id": "M01",
                                            "xintegr_targets": [{"node_id": "XINTEG-01"}]}]}}
        v6 = parse_e1_directives(payload)
        self.assertEqual(v6["plan_version"], "v3")
        self.assertEqual(v6["manifest_entry"]["architecture_module_id"], "M01")
        self.assertEqual(v6["capabilities"][0], "arch-directive/v1")

        # directive 默认 main + 未配置 -> 拒绝 delegated，回退 legacy
        refused = resolve_delegation(v6, None)
        self.assertTrue(refused["refused"])
        self.assertEqual(refused["effective_mode"], "legacy")
        self.assertEqual(refused["refusal_code"],
                         "DELEGATED_TARGET_BRANCH_NOT_CONFIGURED")
        # 显式配置 main 同样拒绝（绝不直合 main）
        refused_main = resolve_delegation(v6, "main")
        self.assertTrue(refused_main["refused"])
        self.assertEqual(refused_main["refusal_code"],
                         "DELEGATED_TARGET_BRANCH_FORBIDDEN")
        # 显式配置 bornshinenew -> delegated，target 如实 bornshinenew
        allowed = resolve_delegation(v6, "bornshinenew")
        self.assertEqual(allowed["effective_mode"], "delegated")
        self.assertEqual(allowed["target_branch"], "bornshinenew")
        self.assertTrue(allowed["directive_target_mismatch"])
        # legacy directive 不受配置影响
        legacy = resolve_delegation(
            parse_e1_directives(make_directives(mode="legacy")), "bornshinenew")
        self.assertEqual(legacy["effective_mode"], "legacy")
        self.assertFalse(legacy["refused"])

    def test_old_e1_without_directives_unaffected(self):
        self.assertIsNone(parse_e1_directives({"group_id": BOOT, "manifest": {}}))
        self.assertIsNone(parse_e1_directives(None, None))
        manifest = {"groups": [{"group_id": BOOT, "architecture_module_id": "M01",
                                "xintegr_targets": [], "gdd_ref": "BOOTSTRAP"}],
                    "plan_version": "v3"}
        stripped = strip_manifest_v3_keys(manifest)
        self.assertEqual(stripped, {"groups": [{"group_id": BOOT,
                                                "gdd_ref": "BOOTSTRAP"}]})
        self.assertIn("architecture_module_id", manifest["groups"][0])

    def test_prompt_notes_tech_skeleton_first_sys_full(self):
        v6 = parse_e1_directives(make_directives())
        notes = task_prompt_notes(v6, "TECH-001", is_tech=True)
        joined = "\n".join(notes)
        self.assertIn("substeps", joined)
        self.assertIn("acceptance_focus", joined)
        self.assertIn("Q2", joined)
        self.assertIn("保留契约接口", joined)
        self.assertIn("EVT_BREAK_CURSE", joined)
        self.assertIn("骨架口径优先", joined)
        sys_notes = "\n".join(task_prompt_notes(v6, "TECH-001", is_tech=False))
        self.assertNotIn("骨架口径优先", sys_notes)

    def test_symbol_guard_and_xintegr_evaluation(self):
        v6 = parse_e1_directives(make_directives())
        # base 有、候选删掉 -> 拦
        guard = check_symbol_guard(
            v6, candidate_paths={"EVT_BREAK_CURSE": []},
            base_symbols={"EVT_BREAK_CURSE"}, group_task_ids=["TECH-001"])
        self.assertFalse(guard["passed"])
        self.assertEqual(guard["failures"][0]["symbol"], "EVT_BREAK_CURSE")
        # 候选存在 -> 过
        guard_ok = check_symbol_guard(
            v6, candidate_paths={"EVT_BREAK_CURSE": ["contracts/state_events.json"]},
            base_symbols={"EVT_BREAK_CURSE"}, group_task_ids=["TECH-001"])
        self.assertTrue(guard_ok["passed"])
        # 不可执行的自由文本 xintegr -> REVIEW_REQUIRED 且 executable=False
        bad = evaluate_xintegr_check("联调时看看感觉对不对", root=ROOT,
                                     candidate_paths={})
        self.assertEqual(bad["status"], "REVIEW_REQUIRED")
        self.assertFalse(bad["executable"])
        good = evaluate_xintegr_check(
            "EVT_BREAK_CURSE 联调", root=ROOT,
            candidate_paths={"EVT_BREAK_CURSE": ["contracts/state_events.json"]})
        self.assertEqual(good["status"], "PASS")

    def _mint(self):
        v6 = parse_e1_directives(make_directives())
        group = {"group_id": BOOT, "manifest": {
            "authorization_id": str(uuid4()), "revision_seq": 1,
            "groups": [{"group_id": BOOT}]}}
        ctx = build_v6_context(v6, group=group, task_ids=["TECH-001"],
                               configured_target_branch="bornshinenew")
        evidence = {
            "schema_version": "verification-evidence/v1", "group_id": BOOT,
            "checks": [{"name": "L1", "status": "PASS", "evidence_ref": "x:1"}],
        }
        receipt = build_merge_audit_receipt(
            v6=ctx, group_id=BOOT, candidate_id=str(uuid4()),
            task_ids=["TECH-001"], integration_base="a" * 40,
            git_commit_sha="b" * 40, git_tree_sha="c" * 40,
            merged_at="2026-12-17T00:00:00+00:00",
            verification_evidence=evidence)
        return ctx, receipt, evidence

    def test_receipt_mint_and_illegal_variants_rejected(self):
        ctx, receipt, evidence = self._mint()
        ok = validate_merge_audit_receipt(
            receipt, evidence, group_id=BOOT,
            authorization_id=ctx["authorization_id"], revision_seq=1,
            task_ids=["TECH-001"], candidate_id=receipt["candidate_id"],
            manifest_sha256=ctx["artifact_manifest_sha256"])
        self.assertTrue(ok["valid"], ok["errors"])
        self.assertEqual(receipt["target_branch"], "bornshinenew")
        self.assertEqual(receipt["verification_summary"]["skipped"], 0)

        # 改 evidence -> sha 不符
        tampered = copy.deepcopy(evidence)
        tampered["checks"][0]["evidence_ref"] = "x:2"
        self.assertFalse(validate_merge_audit_receipt(
            receipt, tampered, group_id=BOOT)["valid"])
        # checks 非 PASS
        red = copy.deepcopy(receipt)
        red["verification_summary"]["checks"][0]["status"] = "FAIL"
        red_evidence = copy.deepcopy(evidence)
        red_evidence["checks"][0]["status"] = "FAIL"
        self.assertFalse(validate_merge_audit_receipt(
            red, red_evidence, group_id=BOOT)["valid"])
        # skipped > 0
        skipped = copy.deepcopy(receipt)
        skipped["verification_summary"].update(total=2, passed=1, skipped=1)
        self.assertFalse(validate_merge_audit_receipt(
            skipped, evidence, group_id=BOOT)["valid"])
        # target_branch=main 未配置口径 -> 本地校验拒绝
        main_receipt = copy.deepcopy(receipt)
        main_receipt["target_branch"] = "main"
        self.assertFalse(validate_merge_audit_receipt(
            main_receipt, evidence, group_id=BOOT)["valid"])
        # 未配置 bornshinenew 时根本不铸回执
        v6 = parse_e1_directives(make_directives())
        group = {"group_id": BOOT, "manifest": {
            "authorization_id": str(uuid4()), "revision_seq": 1,
            "groups": [{"group_id": BOOT}]}}
        unconfigured = build_v6_context(v6, group=group, task_ids=["TECH-001"],
                                        configured_target_branch=None)
        with self.assertRaises(ValueError):
            build_merge_audit_receipt(
                v6=unconfigured, group_id=BOOT, candidate_id=str(uuid4()),
                task_ids=["TECH-001"], integration_base="a" * 40,
                git_commit_sha="b" * 40, git_tree_sha="c" * 40,
                merged_at="2026-12-17T00:00:00+00:00",
                verification_evidence=evidence)


class DelegatedChainFixture(ServiceChainFixture):
    def _new_runtime(self, extra_config=None):
        config = {"delegation_target_branch": "bornshinenew"}
        config.update(extra_config or {})
        return super()._new_runtime(config)

    def delivered_events(self):
        db = sqlite3.connect(self.state_root / "execution.sqlite3")
        try:
            rows = db.execute(
                "SELECT event FROM execution_events ORDER BY seq").fetchall()
        finally:
            db.close()
        return [json.loads(r[0]) for r in rows
                if json.loads(r[0]).get("event_type") == "task_package_delivered"]


class TestDelegatedFullChain(DelegatedChainFixture):
    def test_delegated_merge_mints_receipt_and_delivers_after_merge(self):
        self.cmd("dispatch", BOOT, **make_directives())
        group = self.group(BOOT)
        self.assertIn("v6", group)
        self.assertEqual(group["v6"]["delegation"]["effective_mode"], "delegated")
        self.assertEqual(group["v6"]["delegation"]["target_branch"], "bornshinenew")
        guidance = "\n".join(group["items"]["TECH-001"].get("guidance_notes") or [])
        self.assertIn("acceptance_focus", guidance)
        self.assertIn("骨架口径优先", guidance)

        self.produce_all(BOOT)
        self.cmd("candidate", BOOT)
        self.cmd("deliver", BOOT)
        # 合流前不发 delivered（回执需要合流后 commit）
        self.assertEqual(self.delivered_events(), [])
        self.assertNotIn("merge_audit_receipt", self.group(BOOT)["delivery"])

        self.cmd("receive", BOOT)
        delivery = self.group(BOOT)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE", delivery)
        receipt = delivery["merge_audit_receipt"]
        evidence = delivery["verification_evidence"]
        self.assertEqual(receipt["target_branch"], "bornshinenew")
        self.assertEqual(receipt["git_commit_sha"], delivery["candidate_commit"])
        self.assertEqual(receipt["git_tree_sha"], delivery["candidate_tree"])
        self.assertEqual(receipt["integration_base"], delivery["integration_base"])
        self.assertEqual(receipt["artifact_manifest_sha256"],
                         delivery["manifest_sha256"])
        summary = receipt["verification_summary"]
        self.assertEqual(summary["skipped"], 0)
        self.assertEqual(summary["failed"], 0)
        self.assertTrue(all(c["status"] == "PASS" for c in summary["checks"]))
        names = [c["name"] for c in summary["checks"]]
        for expected in ("L1", "INTEG.BUILD.SMOKE", "L2.QA",
                         "V6.SYMBOL_GUARD", "V6.XINTEG.XINTEG-01.1"):
            self.assertIn(expected, names)
        # build/smoke 在委托模式被强制实跑（非 NOT_RUN 冒充）
        bs = [v for v in delivery["verification"]
              if v.get("check_id") == "INTEG.BUILD.SMOKE"]
        self.assertTrue(bs and bs[0]["result"] == "PASS", bs)

        # 本地镜像校验 + new-SE 原文校验（配置 target=bornshinenew）
        local = validate_merge_audit_receipt(
            receipt, evidence, group_id=BOOT,
            authorization_id=group["manifest"]["authorization_id"],
            revision_seq=group["manifest"]["revision_seq"],
            task_ids=["TECH-001"], candidate_id=delivery["candidate_id"],
            manifest_sha256=delivery["manifest_sha256"])
        self.assertTrue(local["valid"], local["errors"])
        ref = load_ref_validator(self)
        audited = ref.validate_merge_audit_receipt(
            receipt, group_id=BOOT,
            authorization_id=group["manifest"]["authorization_id"],
            revision_seq=group["manifest"]["revision_seq"],
            task_ids=["TECH-001"], candidate_id=delivery["candidate_id"],
            baseline=delivery["integration_base"],
            manifest_sha256=delivery["manifest_sha256"],
            verification_evidence=evidence,
            config={"delegation": {"mode": "delegated",
                                   "target_branch": "bornshinenew"}})
        self.assertTrue(audited["valid"], audited["errors"])

        # delivered 在合流后补发，负载带回执+证据，只发一次
        events = self.delivered_events()
        self.assertEqual(len(events), 1)
        payload = events[0]["payload"]
        self.assertEqual(payload["merge_audit_receipt"], receipt)
        self.assertEqual(payload["verification_evidence"], evidence)

        # commit 对齐：author execution@local、message 含证据 sha 与 tree；
        # bornshinenew ref 指向合流 commit（总工程自有基线仓内）
        repo = self.total_repo()
        author = subprocess.run(
            ["git", "-C", str(repo), "log", "-1", "--format=%ae%n%B",
             receipt["git_commit_sha"]],
            capture_output=True, text=True, timeout=60).stdout
        self.assertIn("execution@local", author)
        self.assertIn(f"verification_evidence_sha256={receipt['evidence_sha256']}",
                      author)
        self.assertIn(f"candidate_tree_sha={receipt['git_tree_sha']}", author)
        self.assertIn("task_ids=TECH-001", author)
        branch_head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "refs/heads/bornshinenew"],
            capture_output=True, text=True, timeout=60).stdout.strip()
        self.assertEqual(branch_head, receipt["git_commit_sha"])

    def test_no_directive_group_has_no_v6(self):
        self.cmd("dispatch", BOOT)
        self.assertNotIn("v6", self.group(BOOT))


class TestRefusedDelegationFallsBackLegacy(ServiceChainFixture):
    """未配置 bornshinenew：directive 要 main -> 拒绝 delegated，
    deliver 时发无回执 delivered 走旧 E8，总合流照常、无回执。"""

    def delivered_events(self):
        db = sqlite3.connect(self.state_root / "execution.sqlite3")
        try:
            rows = db.execute(
                "SELECT event FROM execution_events ORDER BY seq").fetchall()
        finally:
            db.close()
        return [json.loads(r[0]) for r in rows
                if json.loads(r[0]).get("event_type") == "task_package_delivered"]

    def test_refused_then_legacy_delivery_without_receipt(self):
        self.cmd("dispatch", BOOT, **make_directives(target_branch="main"))
        group = self.group(BOOT)
        policy = group["v6"]["delegation"]
        self.assertTrue(policy["refused"])
        self.assertEqual(policy["effective_mode"], "legacy")
        self.produce_all(BOOT)
        self.cmd("candidate", BOOT)
        self.cmd("deliver", BOOT)
        events = self.delivered_events()
        self.assertEqual(len(events), 1)
        self.assertNotIn("merge_audit_receipt", events[0]["payload"])
        self.assertEqual(events[0]["payload"]["delegation"]["receipt_status"],
                         "none_legacy_e8")
        self.assertTrue(events[0]["payload"]["delegation"]["refused"])
        self.cmd("receive", BOOT)
        delivery = self.group(BOOT)["delivery"]
        self.assertEqual(delivery["status"], "MILESTONE_ACTIVE", delivery)
        self.assertNotIn("merge_audit_receipt", delivery)
        self.assertEqual(len(self.delivered_events()), 1)


class TestV6SelfCheckBlocksMerge(DirectMergerFixture):
    def _boot_pkg_with_v6(self, directives):
        pkg = self.factory.build(BOOT)
        v6 = parse_e1_directives(directives)
        group = {"group_id": BOOT, "manifest": {
            "authorization_id": str(uuid4()), "revision_seq": 1,
            "groups": [{"group_id": BOOT}]}}
        pkg["group_entry"] = {
            **pkg["group_entry"],
            "v6": build_v6_context(
                v6, group=group, task_ids=["TECH-001"],
                configured_target_branch="bornshinenew"),
        }
        pkg["candidate_id"] = str(uuid4())
        return pkg

    def test_missing_contract_symbol_rejected_rework(self):
        pkg = self._boot_pkg_with_v6(
            make_directives(symbol="EVT_SYMBOL_THAT_DOES_NOT_EXIST"))
        receipt = self.driver.merge(pkg)
        self.assertEqual(_status(receipt), "REJECTED", _as_dict(receipt))
        failure = _get(receipt, "failure") or {}
        evidence = failure.get("evidence") or {}
        self.assertEqual(evidence.get("delegation_error"), "REWORK_NEEDED")
        self.assertNotIn("merge_audit_receipt", _as_dict(receipt))

    def test_free_text_is_review_only(self):
        note = "联调时人工看看跨模块感觉是否顺畅"
        pkg = self._boot_pkg_with_v6(make_directives(
            xintegr_checks=[note, "EVT_BREAK_CURSE"]))
        receipt = self.driver.merge(pkg)
        self.assertEqual(_status(receipt), "MERGED", _as_dict(receipt))
        evidence = _get(receipt, "verification_evidence")
        review, executed = evidence["xintegr"]
        self.assertEqual(review["name"], note)
        self.assertEqual(review["review_target"], "QA-FINAL")
        self.assertEqual(review["status"], "REVIEW_REQUIRED")
        self.assertEqual(executed["status"], "PASS")
        self.assertNotIn(review["check_id"], [c["name"] for c in evidence["checks"]])

    def test_executable_xintegr_failure_still_reworks(self):
        pkg = self._boot_pkg_with_v6(make_directives(
            xintegr_checks=["联调时人工看看跨模块感觉是否顺畅", "EVT_MISSING_TEST"]))
        receipt = self.driver.merge(pkg)
        self.assertEqual(_status(receipt), "REJECTED", _as_dict(receipt))
        failure = _get(receipt, "failure") or {}
        evidence = failure.get("evidence") or {}
        self.assertEqual(evidence.get("delegation_error"), "REWORK_NEEDED")
        failed = evidence.get("failed_checks") or []
        self.assertTrue(any("XINTEG" in str(f.get("name")) for f in failed),
                        failed)


if __name__ == "__main__":
    unittest.main()

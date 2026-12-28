"""Regression tests for hardcoded theme/path/branch/model residue cleanup.

Covers:
- L1 Step2 tech HARD_CONSTRAINT ADR must be derived from the accepted
  proposal and skeleton refs, never from xiyou demo text or magic IDs.
- L1 default canon must not inject the xiyou demo canon into ordinary
  projects; legacy demo canon survives only for explicit fixture/mock mode.
- export_godot_web executable resolution is cross-platform (explicit/env/
  PATH/common dirs) and no longer embeds a personal Linux path.
- Delegated target branches accept ordinary non-protected branches and env
  additions while keeping the historical branch only as compatibility.
- run_fullchain_godot default model pool is centralized and overridable via
  claims/env/default files; missing role config fails loudly.
"""
from __future__ import annotations

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from deliberation.engine import DeliberationEngine, _default_canon_for_project
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    ChangeProposalItem,
    GameTreeSkeleton,
    PileADecision,
    ReviewerSubmission,
    RootLocks,
    Step0FormInput,
    Step2State,
    SystemSkeletonNode,
)
from deliberation.step2_skeleton import REVIEWER_ROLES, merge_and_verify_skeleton
from execution_plane.total_adapter import (
    build_merge_audit_receipt,
    build_v6_context,
    is_delegated,
    resolve_delegated_target_branches,
    resolve_delegation,
    validate_merge_audit_receipt,
)
from tools import export_godot_web as exporter
from tools import run_fullchain_godot as runner

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeAdapter:
    def __init__(self, key: str) -> None:
        self.key = key
        self.role = key
        self.model = "mock"

    def invoke(self, task_kind: str, system_prompt: str = "", user_payload=None, **kwargs):
        if task_kind == "step2_verify_diff":
            return SimpleNamespace(ok=True, payload={"verdict": "OK", "note": "通过"})
        return SimpleNamespace(ok=True, payload={})


class _FakeRegistry:
    def get(self, key: str):
        return _FakeAdapter(key)


def _fake_revise(old_skeleton: GameTreeSkeleton, **kwargs) -> GameTreeSkeleton:
    updated = old_skeleton.model_copy(deep=True)
    updated.version = str(kwargs.get("to_version") or updated.version)
    return updated


def _skeleton(*, systems=True) -> GameTreeSkeleton:
    root = RootLocks(
        commercial_positioning="cozy shop management",
        ten_sec_store_pitch="brew coffee before the morning rush",
        core_experience_promise="serve the right cup under time pressure",
    )
    system_nodes = []
    if systems:
        system_nodes.append(
            SystemSkeletonNode(
                sys_id="SYS-900",
                tree_path="SYSTEMS/SYS-900",
                gdd_id="GDD-900",
                title="咖啡萃取与订单结算系统",
                pillar_origin="gameplay",
            )
        )
    return GameTreeSkeleton(
        version="v0",
        root=root,
        core_loop_overview="接单、萃取、出品、结算的经营循环。",
        systems=system_nodes,
    )


def _step2_with_tech_proposal(
    skeleton: GameTreeSkeleton,
    *,
    target_paths=("SYSTEMS/SYS-900",),
    failure_reason="咖啡机蒸汽与收银结算同时触发时缺少先后规则，会导致订单状态互相覆盖。",
    proposed_alternative="约定同一帧同时触发时先结算蒸汽完成再结算收银，并写入实现约束。",
) -> tuple[Step2State, list]:
    proposal = ChangeProposalItem(
        proposal_id="CP-TECH-900",
        reviewer_role="tech",
        severity="HARD_CONSTRAINT",
        target_tree_paths=list(target_paths),
        failure_reason=failure_reason,
        proposed_alternative=proposed_alternative,
    )
    submissions = []
    for role in REVIEWER_ROLES:
        proposals = [proposal] if role == "tech" else []
        submissions.append(
            ReviewerSubmission(
                skeleton_version="v0",
                reviewer_role=role,
                verdict="PROPOSE_CHANGES" if proposals else "PASS",
                proposals=proposals,
            )
        )
    step2 = Step2State(
        current_skeleton=skeleton,
        revision_count=0,
        submissions=submissions,
        pile_a_proposals=[proposal],
        pile_a_decisions=[PileADecision(proposal_id=proposal.proposal_id, action="ACCEPT")],
        pile_b_conflicts=[],
    )
    return step2, [proposal]


class TestStep2TechHardConstraintAdr(unittest.TestCase):
    def test_adr_uses_proposal_and_real_refs_without_xiyou_text(self) -> None:
        skeleton = _skeleton()
        step2, _ = _step2_with_tech_proposal(skeleton)
        adr_entries = []
        with patch("deliberation.step2_skeleton._revise_skeleton_with_lead", _fake_revise):
            _diff, frozen = merge_and_verify_skeleton(
                step2, adr_entries, _FakeRegistry(), boundary=None
            )
        self.assertTrue(frozen)
        self.assertEqual(len(adr_entries), 1)
        adr = adr_entries[0]
        self.assertEqual(adr.trigger, "step2_tech_hard_constraint:CP-TECH-900")
        self.assertIn("咖啡机蒸汽与收银结算同时触发", adr.context)
        self.assertIn("先结算蒸汽完成再结算收银", adr.decision)
        self.assertEqual(adr.impacted_refs, ["GDD-900", "SYS-900"])
        dumped = adr.model_dump_json()
        for forbidden in ("西游", "女儿国", "破咒", "子母河", "同帧并发破咒", "GDD-M01", "SYS-001"):
            self.assertNotIn(forbidden, dumped)

    def test_adr_refs_empty_when_skeleton_has_no_systems_and_idempotent(self) -> None:
        skeleton = _skeleton(systems=False)
        step2, _ = _step2_with_tech_proposal(
            skeleton,
            target_paths=("Root",),
            failure_reason="订单队列与动画回调可能在同一帧重入。",
            proposed_alternative="为订单状态迁移增加幂等保护并按队列顺序结算。",
        )
        adr_entries = []
        with patch("deliberation.step2_skeleton._revise_skeleton_with_lead", _fake_revise):
            _diff, frozen = merge_and_verify_skeleton(
                step2, adr_entries, _FakeRegistry(), boundary=None
            )
            self.assertTrue(frozen)
            self.assertEqual(len(adr_entries), 1)
            self.assertEqual(adr_entries[0].impacted_refs, [])
            self.assertNotIn("GDD-M01", adr_entries[0].model_dump_json())
            self.assertNotIn("SYS-001", adr_entries[0].model_dump_json())
            # Re-merging the same accepted proposal must not duplicate the ADR.
            _diff2, frozen2 = merge_and_verify_skeleton(
                step2, adr_entries, _FakeRegistry(), boundary=None
            )
            self.assertTrue(frozen2)
            self.assertEqual(len(adr_entries), 1)


class TestDefaultCanonBoundary(unittest.TestCase):
    def test_fixture_demo_flag_controls_xiyou_canon(self) -> None:
        generic = _default_canon_for_project(
            "xiyou-nverguo", "任意种子", fixture_demo=False
        )
        self.assertEqual(len(generic), 1)
        self.assertEqual(generic[0].canon_id, "CANON-CORE-01")
        self.assertNotIn("女儿国", generic[0].model_dump_json())
        legacy = _default_canon_for_project("xiyou-nverguo", "任意种子")
        self.assertGreaterEqual(len(legacy), 4)
        self.assertEqual(legacy[0].canon_id, "CANON-CHAR-01")

    def test_create_project_production_mode_never_injects_xiyou_canon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
            cfg["state_root"] = str(tmp_dir / ".deliberation")
            cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
            cfg["handoff_root"] = str(tmp_dir / "handoff")
            eng = DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)
            sess = eng.create_project(
                Step0FormInput(
                    project_id="coffee-shop-test",
                    seed_idea="午夜咖啡店：在早高峰前按订单顺序萃取咖啡并结算。",
                    lead_pillars=["gameplay"],
                    ideation_mode="refine",
                )
            )
            self.assertEqual([c.canon_id for c in sess.canon_entries], ["CANON-CORE-01"])
            self.assertNotIn("女儿国", sess.canon_entries[0].model_dump_json())

            # Flip the mode flag (adapters remain mock) to exercise the
            # production path with the historical fixture project id.
            eng.registry.force_mock = False
            sess2 = eng.create_project(
                Step0FormInput(
                    project_id="xiyou-nverguo",
                    seed_idea="任意种子",
                    lead_pillars=["gameplay"],
                    ideation_mode="refine",
                )
            )
            self.assertEqual([c.canon_id for c in sess2.canon_entries], ["CANON-CORE-01"])
            self.assertNotIn("女儿国", sess2.canon_entries[0].model_dump_json())


class TestExportGodotExecutableResolution(unittest.TestCase):
    def test_explicit_env_path_and_common_dir_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            explicit = root / "explicit-godot"
            env_bin = root / "env-godot"
            path_bin = root / "path-godot"
            for f in (explicit, env_bin, path_bin):
                f.write_text("", encoding="utf-8")

            self.assertEqual(
                exporter.resolve_godot_executable(
                    str(explicit),
                    env={"GODOT_BIN": str(env_bin)},
                    platform_name="linux",
                    which=lambda _name: str(path_bin),
                    root=root,
                ),
                str(explicit),
            )
            self.assertEqual(
                exporter.resolve_godot_executable(
                    None,
                    env={"GODOT_BIN": str(env_bin)},
                    platform_name="linux",
                    which=lambda _name: str(path_bin),
                    root=root,
                ),
                str(env_bin),
            )
            self.assertEqual(
                exporter.resolve_godot_executable(
                    None,
                    env={"SE_GODOT_EXECUTABLE": str(env_bin)},
                    platform_name="linux",
                    which=lambda _name: str(path_bin),
                    root=root,
                ),
                str(env_bin),
            )
            self.assertEqual(
                exporter.resolve_godot_executable(
                    None,
                    env={"HOME": str(root)},
                    platform_name="linux",
                    which=lambda _name: str(path_bin),
                    root=root,
                ),
                str(path_bin),
            )

            # Common install locations (repo-local tools/godot) are probed.
            common_dir = root / "tools" / "godot"
            common_dir.mkdir(parents=True)
            common_bin = common_dir / "Godot_v4.7.2-stable_linux.x86_64"
            common_bin.write_text("", encoding="utf-8")
            self.assertEqual(
                exporter.resolve_godot_executable(
                    None,
                    env={"HOME": str(root)},
                    platform_name="linux",
                    which=lambda _name: None,
                    root=root,
                ),
                str(common_bin),
            )
            self.assertIsNone(
                exporter.resolve_godot_executable(
                    None,
                    env={},
                    platform_name="win32",
                    which=lambda _name: None,
                    root=root / "empty-repo",
                )
            )

    def test_invalid_explicit_env_raises_and_no_personal_path_literal(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            exporter.resolve_godot_executable(
                "definitely-missing-godot",
                env={},
                platform_name="linux",
                which=lambda _name: None,
                root=Path("."),
            )
        self.assertIn("不存在", str(ctx.exception))
        src = (REPO_ROOT / "tools" / "export_godot_web.py").read_text(encoding="utf-8")
        for bad in ("workspace/tools/godot", "Godot_v4.7.2-stable_linux.x86_64", "/home/", "C:\\Users"):
            self.assertNotIn(bad, src)


class TestDelegatedBranchGeneralization(unittest.TestCase):
    def _v6(self, directive_target: str = "feature/coffee-delivery") -> dict:
        return {
            "delivery_directive": {
                "mode": "delegated",
                "responsibilities": {"merge": {"target_branch": directive_target}},
            }
        }

    def test_defaults_and_ordinary_new_branch_are_allowed(self) -> None:
        branches = resolve_delegated_target_branches()
        self.assertIn("new-SE", branches)
        self.assertIn("bornshinenew", branches)  # legacy compatibility only
        self.assertNotIn("main", branches)
        self.assertNotIn("master", branches)

        with patch.dict(os.environ, {}, clear=False):
            v6 = self._v6("feature/coffee-delivery")
            policy = resolve_delegation(v6, "feature/coffee-delivery")
            self.assertFalse(policy["refused"])
            self.assertEqual(policy["effective_mode"], "delegated")
            self.assertEqual(policy["target_branch"], "feature/coffee-delivery")

            with patch.dict(
                os.environ,
                {"SE_DELEGATED_TARGET_BRANCHES": "team-dev, main, release-2"},
                clear=False,
            ):
                branches2 = resolve_delegated_target_branches()
                self.assertIn("team-dev", branches2)
                self.assertIn("release-2", branches2)
                self.assertNotIn("main", branches2)
                policy_env = resolve_delegation(self._v6("team-dev"), "team-dev")
                self.assertEqual(policy_env["effective_mode"], "delegated")

            # Historical/default main directive still tolerates an explicitly
            # configured safe integration branch, but main itself is refused.
            self.assertFalse(resolve_delegation(self._v6("main"), "feature/coffee-delivery")["refused"])
            refused_main = resolve_delegation(self._v6("main"), "main")
            self.assertTrue(refused_main["refused"])
            self.assertEqual(refused_main["refusal_code"], "DELEGATED_TARGET_BRANCH_FORBIDDEN")
            refused_none = resolve_delegation(self._v6("main"), None)
            self.assertTrue(refused_none["refused"])
            self.assertEqual(refused_none["refusal_code"], "DELEGATED_TARGET_BRANCH_NOT_CONFIGURED")
            self.assertTrue(resolve_delegation(self._v6("feature/x"), "refs/heads/main")["refused"])

    def test_receipt_accepts_new_branch_and_rejects_main(self) -> None:
        branch = "feature/coffee-delivery"
        v6 = {"delivery_directive": {
            "mode": "delegated",
            "responsibilities": {"merge": {"target_branch": branch}},
        }}
        manifest_sha = "a" * 64
        group = {
            "group_id": "TG-900",
            "manifest": {
                "authorization_id": "auth-900",
                "revision_seq": 1,
                "groups": [{"group_id": "TG-900"}],
            },
            "candidate": {"manifest_sha256": manifest_sha},
            "delivery": {"manifest_sha256": manifest_sha},
        }
        ctx = build_v6_context(
            v6, group=group, task_ids=["SYS-900"], configured_target_branch=branch
        )
        self.assertTrue(is_delegated(ctx))
        evidence = {
            "schema_version": "verification-evidence/v1",
            "group_id": "TG-900",
            "checks": [{"name": "L1", "status": "PASS", "evidence_ref": "x:1"}],
        }
        receipt = build_merge_audit_receipt(
            v6=ctx,
            group_id="TG-900",
            candidate_id="cand-900",
            task_ids=["SYS-900"],
            integration_base="a" * 40,
            git_commit_sha="b" * 40,
            git_tree_sha="c" * 40,
            merged_at="2026-12-28T00:00:00+00:00",
            verification_evidence=evidence,
        )
        self.assertEqual(receipt["target_branch"], branch)
        audit = validate_merge_audit_receipt(
            receipt,
            evidence,
            group_id="TG-900",
            authorization_id="auth-900",
            revision_seq=1,
            task_ids=["SYS-900"],
            candidate_id="cand-900",
            manifest_sha256=manifest_sha,
        )
        self.assertTrue(audit["valid"], audit["errors"])
        main_receipt = copy.deepcopy(receipt)
        main_receipt["target_branch"] = "main"
        self.assertFalse(validate_merge_audit_receipt(main_receipt, evidence, group_id="TG-900")["valid"])


class TestFullchainModelDefaults(unittest.TestCase):
    def setUp(self) -> None:
        self._old_catalog = runner.MODEL_CATALOG
        self.addCleanup(setattr, runner, "MODEL_CATALOG", self._old_catalog)
        runner.MODEL_CATALOG = None
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("SE_MODEL_")}
        self._env_patch = patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_env_and_defaults_overrides_apply_without_hardcoded_call_sites(self) -> None:
        base = "https://example.invalid/v1"
        with patch.dict(
            os.environ,
            {
                "SE_MODEL_L1_LEAD_DESIGNER": "custom-lead",
                "SE_MODEL_L3_TOTAL_QA": "custom-qa",
            },
            clear=False,
        ):
            l1 = runner.build_l1_config(base)
            self.assertEqual(l1["runtime_adapters"]["lead_designer"]["model"], "custom-lead")
            roster = runner.build_roster(base)
            self.assertEqual(roster["total_qa"]["model"], "custom-qa")

        with patch.dict(
            os.environ,
            {
                "SE_MODEL_DEFAULTS_JSON": json.dumps(
                    {"l2.dag_architect": "json-arch", "l3.dispatch": "json-dispatch"}
                )
            },
            clear=False,
        ):
            l2 = runner.build_l2_config(base, Path("."), Path("."), Path("."), Path("."), 1234)
            self.assertEqual(l2["dag_architect"]["model"], "json-arch")
            roster2 = runner.build_roster(base)
            self.assertEqual(roster2["dispatch"]["model"], "json-dispatch")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "defaults.json"
            path.write_text(
                json.dumps({"l1.lead_designer": "file-lead", "l3.merge": "file-merge"}),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"SE_MODEL_DEFAULTS_FILE": str(path)}, clear=False):
                l1_file = runner.build_l1_config(base)
                self.assertEqual(l1_file["runtime_adapters"]["lead_designer"]["model"], "file-lead")
                roster3 = runner.build_roster(base)
                self.assertEqual(roster3["merge"]["model"], "file-merge")

    def test_missing_role_config_raises_clear_error_and_cli_model_defaults(self) -> None:
        base = "https://example.invalid/v1"
        with patch.object(runner, "MODEL_ROLE_DEFAULTS", {}):
            with self.assertRaises(SystemExit) as ctx:
                runner.build_l1_config(base)
        message = str(ctx.exception)
        self.assertIn("缺少默认配置", message)
        self.assertIn("SE_MODEL_L1_LEAD_DESIGNER", message)
        self.assertIn("--model-claims", message)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "defaults.json"
            path.write_text(json.dumps({"l1.lead_designer": "cli-lead"}), encoding="utf-8")
            buf = io.StringIO()
            with patch.dict(os.environ, {}, clear=False):
                with redirect_stdout(buf):
                    rc = runner.main(["dry-config", "--model-defaults", str(path)])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue().split("DRY-CONFIG OK", 1)[0])
            self.assertEqual(
                payload["l1"]["runtime_adapters"]["lead_designer"]["model"], "cli-lead"
            )

    def test_claims_override_default_lookup_lazily(self) -> None:
        # Claims should win without requiring the role default to exist in the
        # gateway catalog (the old eager default evaluation broke this).
        runner.MODEL_CATALOG = {"claimed-model"}
        claim = {"adapter": "api", "provider": "compatible", "model": "claimed-model"}
        spec = runner._l3_spec_from_claim(
            "https://example.invalid/v1", claim, default_role="l3.merge", strong=True
        )
        self.assertEqual(spec["model"], "claimed-model")
        exec_claims = {
            key: dict(claim)
            for key in (
                "reviewer:system",
                "reviewer:narrative",
                "reviewer:art",
                "reviewer:audio",
                "total_qa",
                "producer:system",
                "producer:narrative",
                "producer:art",
                "producer:audio",
                "dispatch",
                "merge",
            )
        }
        roster = runner.build_roster(
            "https://example.invalid/v1",
            model_claims={"claims": {"execution": exec_claims}},
        )
        self.assertEqual(roster["total_qa"]["model"], "claimed-model")


if __name__ == "__main__":
    unittest.main()

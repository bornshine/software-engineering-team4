"""Regression tests for Wave 4 Track W4-2:
- Task 1: V6.SYMBOL_GUARD mixed-case symbol extraction, authoritative _allowed_symbols,
  pre-publish validation/compile guard, backfill regex, and delta-upgrade architecture sanitization.
- Task 2: TECH-001 post-merge authoritative tree_files hash priority & managed_outputs passthrough.
- Task 4: e1_planner semantic metadata (no hardcoded NAR-COPY-GUIDE prefix guessing).
- Task 5: L1 mixed-case symbol closure + Step 4 auto-fix F3 anti-fake-green & real content patching.
"""

from __future__ import annotations

import copy
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

from deliberation.adapters.base import AdapterResponse
from deliberation.design_boards import _RAW_CODE_SCRUB_RE
from deliberation.engine import DeliberationEngine
from deliberation.plain_language import humanize_text
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    AuditIssue,
    DeliberationStage,
    Step0FormInput,
    Step4AuditReport,
)
from orchestrator import architecture_planner as ap
from orchestrator.architecture_backfill import _SYMBOL_RE as BACKFILL_SYMBOL_RE
from orchestrator.architecture_compiler import compile_architecture
from orchestrator.architecture_planner import ArchitecturePlanResult, save_architecture
from orchestrator.dag_builder import build_task_graph
from orchestrator.e1_planner import build_e1_plan
from orchestrator.engine import OrchestratorEngine
from orchestrator.execution_channel import InMemoryExecutionChannel
from se_contracts.handoff import load_handoff_bundle
from se_contracts.integration import INTEGRATION_OWNER_EXECUTION
from se_contracts.schemas import (
    ApprovalSignature,
    ArtDeliverable,
    ArtRequirements,
    ArtifactFile,
    AudioRequirements,
    CanonRegistry,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InterceptorsPassed,
    Manifest,
    NarrativeDeliverable,
    NarrativeRequirements,
    OrchestratorError,
    StateDef,
    SystemDeliverable,
    SystemInteractionRule,
    SystemRequirements,
    TaskStatus,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_V1 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.0.0"
FIXTURE_V2 = ROOT / "fixtures" / "handoff" / "xiyou-nverguo" / "v1.1.0"


def _make_mixed_case_bundle() -> HandoffBundle:
    return HandoffBundle(
        source_dir="handoff/lighthouse-mixed/v1.0.0",
        manifest=Manifest(
            contract_version="layer1-handoff/v1.2",
            project_id="lighthouse-mixed",
            project_name="灯塔守夜人",
            spec_version="v1.0.0",
            scope_tier="indie_stylized_2d",
            lead_pillars=["gameplay"],
            derived_pillars=["narrative", "art", "audio"],
            canonical_sha256="a" * 64,
            approval_signature=ApprovalSignature(
                status="APPROVED",
                approved_by="tester",
                approved_at="2026-12-30T00:00:00Z",
            ),
            interceptors_passed=InterceptorsPassed(
                linked_gdd_ref_integrity=True,
                system_no_how_blacklist_clean=True,
                cross_table_state_event_closed=True,
                feasibility_cold_reader_audit=True,
            ),
            files=[],
        ),
        master_gdd_markdown="# 灯塔守夜人\n",
        gdd_index=GddIndex(
            schema_version="gdd_index/v1.2",
            source_document="MASTER_GDD.md",
            modules=[
                GddModule(
                    gdd_id="GDD-M01",
                    title="主炮射击与波次推进",
                    pillar_origin="gameplay",
                    anchor_heading="# 主炮射击",
                ),
                GddModule(
                    gdd_id="GDD-M02",
                    title="防御模式切换",
                    pillar_origin="gameplay",
                    anchor_heading="# 防御模式",
                ),
            ],
        ),
        system_requirements=SystemRequirements(
            schema_version="system_requirements/v1.1",
            discipline="system",
            milestone_scope="MVP",
            global_constraints={},
            system_interaction_matrix=[
                SystemInteractionRule(
                    pair=["SYS-001", "SYS-002"],
                    concurrent_trigger="IN_PrimaryFire 与模式切换同帧触发",
                    resolution_rule=(
                        "当ST_Mode处于PLAYING或RESOLVING时，IN_PrimaryFire先发EVT_ShotFired，"
                        "命中发EVT_BoltHit，波次开局发EVT_WaveStarted，不得与ENDED或LOSS_TIMEOUT混淆。"
                    ),
                )
            ],
            stage_deliverables=[
                SystemDeliverable(
                    req_id="SYS-001",
                    title="主炮与波次",
                    linked_gdd_ref="GDD-M01",
                    priority="P0",
                    inputs=["IN_PrimaryFire：主炮开火"],
                    business_rules=["触发 IN_PrimaryFire 后发射 EVT_ShotFired 与 EVT_BoltHit"],
                    exposed_state_ids=[StateDef(id="ST_WaveIndex", value_type="int", meaning="当前波次")],
                    emitted_event_ids=[
                        EventDef(id="EVT_ShotFired", meaning="主炮开火"),
                        EventDef(id="EVT_BoltHit", meaning="光束命中"),
                        EventDef(id="EVT_WaveStarted", meaning="波次开始"),
                        EventDef(id="EVT_WaveCleared", meaning="波次清空"),
                    ],
                    acceptance_criteria=["[HARD] 开火发射 EVT_ShotFired"],
                ),
                SystemDeliverable(
                    req_id="SYS-002",
                    title="灯塔模式",
                    linked_gdd_ref="GDD-M02",
                    priority="P0",
                    inputs=["IN_SwitchMode"],
                    business_rules=["根据 ST_Mode 在 PLAYING/RESOLVING/ENDED 间切换"],
                    exposed_state_ids=[StateDef(id="ST_Mode", value_type="enum", meaning="灯塔模式")],
                    emitted_event_ids=[],
                    acceptance_criteria=["[HARD] 切换 ST_Mode 生效"],
                ),
            ],
        ),
        narrative_requirements=NarrativeRequirements(
            schema_version="narrative_requirements/v1.1",
            discipline="narrative",
            milestone_scope="MVP",
            global_constraints={"non_runtime_style_guide_req_ids": ["NAR-STYLE-META"]},
            stage_deliverables=[
                NarrativeDeliverable(
                    req_id="NAR-COPY-GUIDE-TUTORIAL",
                    tree_path="WORLD/RGN-01/SCN-01",
                    title="新手引导运行时教程文本",
                    linked_gdd_ref="GDD-M01",
                    priority="P0",
                    linked_state_ids=["ST_Mode"],
                    trigger_event_ids=["EVT_WaveStarted"],
                    deliverable_spec="运行时根据 ST_Mode 与 EVT_WaveStarted 显示教程提示。",
                    acceptance_criteria=["[HARD] 运行时读取教程文案。"],
                ),
                NarrativeDeliverable(
                    req_id="NAR-STYLE-META",
                    tree_path="SHARED/UI/COPY-GUIDE",
                    title="文案风格总则（非运行时元数据）",
                    linked_gdd_ref="GDD-M02",
                    priority="P1",
                    linked_state_ids=[],
                    trigger_event_ids=[],
                    deliverable_spec="全局口吻与术语表。",
                    acceptance_criteria=["[HARD] 文案风格统一。"],
                ),
            ],
        ),
        art_requirements=ArtRequirements(
            schema_version="art_requirements/v1.1",
            discipline="art",
            milestone_scope="MVP",
            global_constraints={},
            stage_deliverables=[
                ArtDeliverable(
                    req_id="ART-SCN001-MAIN",
                    tree_path="WORLD/RGN-01/SCN-01",
                    title="主场景灯塔视觉",
                    linked_gdd_ref="GDD-M01",
                    priority="P0",
                    linked_state_ids=["ST_Mode", "ST_WaveIndex"],
                    trigger_event_ids=["EVT_ShotFired", "EVT_BoltHit", "EVT_WaveStarted"],
                    deliverable_spec="根据 ST_Mode 与 EVT_BoltHit 切换光效。",
                    acceptance_criteria=["[HARD] 光效与状态绑定。"],
                )
            ],
        ),
        audio_requirements=AudioRequirements(
            schema_version="audio_requirements/v1.1",
            discipline="audio",
            milestone_scope="MVP",
            global_constraints={},
            stage_deliverables=[],
        ),
        canon_registry=CanonRegistry(schema_version="canon_registry/v1.0", project_id="lighthouse-mixed", entries=[]),
    )


class _StubAdapter:
    mode = "mock"
    provider = "stub"
    model = "stub-model"

    def __init__(self, response: AdapterResponse) -> None:
        self.response = response
        self.calls: list[Dict[str, Any]] = []

    def invoke(
        self,
        task_kind: str,
        system_prompt: str,
        user_payload: Dict[str, Any],
        *,
        timeout_sec: int = 120,
        max_attempts: Optional[int] = None,
    ) -> AdapterResponse:
        self.calls.append({"task_kind": task_kind, "system_prompt": system_prompt, "payload": user_payload})
        return self.response


class TestV6MixedCaseSymbolGuardAndWave4(unittest.TestCase):
    def test_task1_mixed_case_allowed_symbols_deterministic_plan_and_guards(self) -> None:
        bundle = _make_mixed_case_bundle()
        graph = build_task_graph(bundle)
        baseline = {t.task_id: t for t in graph.tasks}

        allowed = ap._allowed_symbols(bundle)
        for full_id in ("ST_Mode", "ST_WaveIndex", "IN_PrimaryFire", "IN_SwitchMode", "EVT_ShotFired", "EVT_BoltHit", "EVT_WaveStarted", "EVT_WaveCleared"):
            self.assertIn(full_id, allowed)
        for bad in ("ST_M", "IN_P", "EVT_S", "EVT_B", "EVT_W", "PLAYING", "RESOLVING", "ENDED", "LOSS_TIMEOUT"):
            self.assertNotIn(bad, allowed)

        plan = ap.deterministic_plan(bundle, baseline)
        all_link_syms = {s for l in plan["cross_links"] for s in l.get("symbols", [])}
        all_x_syms = {s for x in plan["xintegr"] for s in x.get("symbols", [])}
        self.assertTrue({"ST_Mode", "IN_PrimaryFire", "EVT_ShotFired", "EVT_BoltHit", "EVT_WaveStarted"} <= all_link_syms, all_link_syms)
        self.assertFalse(all_link_syms & {"ST_M", "IN_P", "EVT_S", "EVT_B", "EVT_W", "PLAYING", "RESOLVING", "ENDED", "LOSS_TIMEOUT"})
        self.assertFalse(all_x_syms & {"ST_M", "IN_P", "EVT_S", "EVT_B", "EVT_W", "PLAYING", "RESOLVING", "ENDED", "LOSS_TIMEOUT"})

        # validate_and_normalize hard-rejects truncated/undeclared ST_/EVT_/IN_* with link_id & candidates,
        # while warning & dropping non-contract enum words like PLAYING.
        bad_plan = copy.deepcopy(plan)
        bad_plan["cross_links"][0]["link_id"] = "L-099"
        bad_plan["cross_links"][0]["symbols"] = ["EVT_W", "ST_FakeGhost", "PLAYING", "ST_Mode"]
        bad_plan["xintegr"][0]["symbols"] = ["ST_M", "EVT_ShotFired"]
        norm, errors, warnings = ap.validate_and_normalize(bad_plan, bundle, baseline, source="llm")
        err_blob = "\n".join(errors)
        warn_blob = "\n".join(warnings)
        self.assertIn("E_LINK_SYMBOL_INVALID", err_blob)
        self.assertIn("L-099", err_blob)
        self.assertIn("EVT_W", err_blob)
        self.assertIn("EVT_WaveStarted", err_blob)
        self.assertIn("EVT_WaveCleared", err_blob)
        self.assertIn("ST_FakeGhost", err_blob)
        self.assertIn("E_XINTEG_SYMBOL_INVALID", err_blob)
        self.assertIn("ST_M", err_blob)
        self.assertIn("W_LINK_SYMBOL", warn_blob)
        self.assertIn("PLAYING", warn_blob)
        self.assertIn("ST_Mode", norm["cross_links"][0]["symbols"])

        # Pre-publish guard in compile_architecture hard-blocks truncated symbols with ERR_ARCH_COMPILE
        with self.assertRaises(OrchestratorError) as ctx:
            compile_architecture(bundle, baseline, bad_plan)
        self.assertEqual(ctx.exception.code, "ERR_ARCH_COMPILE")
        self.assertIn("L-099", ctx.exception.message)
        self.assertIn("EVT_W", ctx.exception.message)

        # architecture_backfill regex supports mixed-case symbols adjacent to Chinese
        self.assertEqual(
            BACKFILL_SYMBOL_RE.findall("当ST_Mode切至开火时IN_PrimaryFire触发EVT_WaveStarted后"),
            ["ST_Mode", "IN_PrimaryFire", "EVT_WaveStarted"],
        )

    def test_task1_and_task2_upgrade_sanitizes_carried_arch_and_prefers_post_merge_tree_hashes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="w4_upgrade_san_") as td:
            tmp = Path(td)
            ch = InMemoryExecutionChannel(blob_root=tmp / "blobs")
            eng = OrchestratorEngine(
                {"state_root": str(tmp / "st"), "workspace_root": str(tmp / "ws")},
                base_dir=ROOT,
                force_mock=True,
                channel=ch,
                integration_owner=INTEGRATION_OWNER_EXECUTION,
            )
            eng.load_project(FIXTURE_V1)
            eng.apply_gate_decision("xiyou-nverguo", "G1", {})
            sess = eng.get_session("xiyou-nverguo")
            bundle_v1 = eng._get_bundle(sess)
            st_v1 = eng._load_e1_e8_state(sess, bundle_v1)

            # Seed an old architecture plan containing dirty truncated + non-contract symbols
            dirty_arch = ap.deterministic_plan(bundle_v1, sess.tasks)
            dirty_arch["cross_links"][0]["symbols"] = ["ST_WATER", "PLAYING", "ST_WATER_CURSE_STAGE"]
            dirty_arch["xintegr"][0]["symbols"] = ["EVT_B", "ENDED", "EVT_BREAK_CURSE"]
            save_architecture(
                eng._architecture_path("xiyou-nverguo"),
                ArchitecturePlanResult(
                    plan=dirty_arch,
                    meta={"spec_version": "v1.0.0", "project_id": "xiyou-nverguo", "source": "llm"},
                ),
            )

            # Seed TECH-001 with DIFFERENT pre-merge artifact sha vs post-merge merge_audit_receipt tree_files sha
            pre_merge_sha = "1" * 64
            post_merge_sha = "8" * 64
            other_sha = "2" * 64
            sess.tasks["TECH-001"].state = TaskStatus.SUCCEEDED
            sess.tasks["TECH-001"].last_commit = "a" * 40
            sess.tasks["TECH-001"].artifacts = [
                ArtifactFile(path="game/package.json", sha256=pre_merge_sha),
                ArtifactFile(path="game/index.html", sha256=other_sha),
            ]
            st_v1["dispatched"]["TG-BOOTSTRAP-TECH"] = {
                "group_id": "TG-BOOTSTRAP-TECH",
                "status": "MILESTONE_ACTIVE",
                "task_ids": ["TECH-001"],
                "receipt": {
                    "candidate_commit": "b" * 40,
                    "candidate_tree": "c" * 40,
                    "managed_outputs": ["game/package.json"],
                    "tree_files": {
                        "game/package.json": post_merge_sha,
                        "game/index.html": other_sha,
                    },
                    "merge_audit_receipt": {
                        "git_commit_sha": "b" * 40,
                        "git_tree_sha": "c" * 40,
                        "tree_files": {
                            "game/package.json": post_merge_sha,
                            "game/index.html": other_sha,
                        },
                        "managed_outputs": ["game/package.json"],
                    },
                },
            }
            eng._save_e1_e8_state("xiyou-nverguo", st_v1)
            eng.store.save_session(sess)

            # Upgrade v1.0.0 -> v1.1.0
            sess_v2, mode = eng.load_project(FIXTURE_V2)
            self.assertEqual(mode, "UPGRADE")

            # Task 1: carried v1.1.0 architecture plan must be scrubbed clean
            carried_arch = eng._get_architecture("xiyou-nverguo", "v1.1.0")
            self.assertIsNotNone(carried_arch)
            link_syms = {s for l in carried_arch["cross_links"] for s in l.get("symbols", [])}
            x_syms = {s for x in carried_arch["xintegr"] for s in x.get("symbols", [])}
            self.assertFalse(link_syms & {"ST_WATER", "PLAYING"})
            self.assertFalse(x_syms & {"EVT_B", "ENDED"})
            self.assertIn("ST_WATER_CURSE_STAGE", link_syms)

            # Task 2: carried_reused_tasks["TECH-001"] prefers authoritative post-merge tree hash & carries managed_outputs
            st_v2 = eng._load_e1_e8_state(sess_v2, eng._get_bundle(sess_v2))
            tech_cred = (st_v2.get("carried_reused_tasks") or {}).get("TECH-001") or {}
            self.assertEqual(tech_cred["file_hashes"]["game/package.json"], post_merge_sha)
            self.assertEqual(tech_cred["file_hashes"]["game/index.html"], other_sha)
            self.assertEqual(tech_cred["candidate_commit"], "b" * 40)
            self.assertEqual(tech_cred["managed_outputs"], ["game/package.json"])

    def test_task4_e1_planner_uses_semantic_metadata_not_hardcoded_prefix(self) -> None:
        bundle = _make_mixed_case_bundle()
        graph = build_task_graph(bundle)
        with tempfile.TemporaryDirectory(prefix="w4_e1_meta_") as td:
            tmp = Path(td)
            eng = OrchestratorEngine(
                {"state_root": str(tmp / "st"), "workspace_root": str(tmp / "ws")},
                base_dir=ROOT,
                force_mock=True,
                channel=InMemoryExecutionChannel(blob_root=tmp / "blobs"),
            )
            sess = eng.load_project(FIXTURE_V1)[0]
            # Swap tasks/bundle for plan building
            sess_custom = sess.model_copy(update={"tasks": {t.task_id: t for t in graph.tasks}})
            plan = build_e1_plan(sess_custom, bundle)
            # Runtime tutorial whose task_id starts with NAR-COPY-GUIDE MUST keep landing="required"!
            m01_pol = plan["groups"]["TG-GDD-M01"]["item_policies"]["NAR-COPY-GUIDE-TUTORIAL"]
            self.assertEqual(m01_pol["landing"], "required")
            # Explicit non-runtime style guide metadata gets landing="none"
            m02_pol = plan["groups"]["TG-GDD-M02"]["item_policies"]["NAR-STYLE-META"]
            self.assertEqual(m02_pol["landing"], "none")

    def test_task5_l1_mixed_case_and_f3_step4_autofix_blocks_fake_green_and_applies_real_patch(self) -> None:
        # 1) Mixed-case plain-language & design board scrub (without touching ST_lowercase)
        scrubbed = humanize_text("当ST_Mode切至开火时触发EVT_WaveStarted，保留ST_lowercase内部键")
        self.assertNotIn("ST_Mode", scrubbed)
        self.assertNotIn("EVT_WaveStarted", scrubbed)
        self.assertIn("ST_lowercase", scrubbed)
        self.assertEqual(_RAW_CODE_SCRUB_RE.findall("ST_Mode EVT_WaveStarted ST_lowercase"), ["ST_Mode", "EVT_WaveStarted"])

        # 2) F3 anti-fake-green + real content patch + 4B auditor payload visibility
        tmp = Path(tempfile.mkdtemp(prefix="w4_f3_autofix_"))
        try:
            cfg = load_runtime_config(ROOT / "deliberation_runtime.yaml", ROOT)
            cfg["state_root"] = str(tmp / ".deliberation")
            cfg["memory_root"] = str(tmp / ".deliberation" / "memory")
            cfg["handoff_root"] = str(tmp / "handoff")
            eng = DeliberationEngine(cfg, base_dir=ROOT, force_mock=True)

            pid = "f3-autofix-guard"
            sess = eng.create_project(
                Step0FormInput(
                    project_id=pid,
                    seed_idea="极简单屏灯塔开关：点击切灯，绝不加入商店或装备升级系统",
                    negatives=["严禁商店系统", "严禁装备升级"],
                    lead_pillars=["gameplay"],
                    ideation_mode="diverge",
                )
            )
            ps = sess.pillar_states[0]
            green = next(c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard)
            eng.step1_check_fusion(pid, main_card_id=green.card_id, sub_card_ids=[])
            sess = eng.step1_confirm_pillar(pid)
            for p in list(sess.step2.pile_a_proposals):
                sess = eng.step2_decide_pile_a(
                    pid, proposal_id=p.proposal_id,
                    action="ACCEPT" if p.severity == "HARD_CONSTRAINT" else "REJECT_TO_BACKLOG",
                )
            for c in list(sess.step2.pile_b_conflicts):
                sess = eng.step2_resolve_pile_b(pid, conflict_id=c.conflict_id, preferred_exit="COMPROMISE_THIRD_WAY")
            eng.step2_merge_and_verify(pid)
            sess = eng.step3_run_tree_fill(pid)

            # Inject an out-of-scope setting into actual system_fills + re-reduce
            sf = next(iter(sess.step3.system_fills.values()))
            sf.core_rules += "（含越界商店装备升级）"
            sf.system_deliverable.business_rules.append("开启越界商店升级面板")
            from deliberation.step3_tree_fill import tree_reduce
            tree_reduce(sess.boundary, sess.step2.frozen_skeleton, sess.step3)

            # First audit report has 2 substantive BLOCKING issues targeting real system/art deliverables
            sess.step4_reports.append(
                Step4AuditReport(
                    round_index=1,
                    passed=False,
                    issues=[
                        AuditIssue(
                            issue_id="AUD-R1-01",
                            layer="4B_EXPERIENCE",
                            code="SCOPE_DRIFT_OUT_OF_SEED",
                            severity="BLOCKING",
                            target_tree_path=f"SYSTEMS/{sf.sys_id}",
                            message="系统核心规则引入了种子禁做的商店装备升级。",
                            suggested_fix="删除商店装备升级规则，仅保留点击切灯。",
                        ),
                        AuditIssue(
                            issue_id="AUD-R1-02",
                            layer="4B_EXPERIENCE",
                            code="ART_SCOPE_DRIFT",
                            severity="BLOCKING",
                            target_tree_path="SHARED/UI/SHOP",
                            message="美术需求包含禁做的商店面板。",
                            suggested_fix="移除商店面板相关美术规格。",
                        ),
                    ],
                )
            )
            eng.store.save_session(sess)

            # Case A: lead_designer only polishes echo_summaries (does NOT change MASTER_GDD / deliverables),
            # and post_write_auditor falsely returns issues=[]. Anti-fake-green MUST keep passed=False!
            stub_lead_cosmetic = _StubAdapter(
                AdapterResponse(
                    ok=True,
                    payload={"echo_summaries": {"system": "仅保留点击切灯，不含商店。"}},
                    provider="stub",
                    model="stub-lead",
                    calls_used=1,
                )
            )
            stub_aud_lenient = _StubAdapter(
                AdapterResponse(
                    ok=True,
                    payload={"issues": [], "auditor_notes": "表面复述看起来没问题。", "golden_sparks": []},
                    provider="stub",
                    model="stub-aud",
                    calls_used=1,
                )
            )
            eng.registry._adapters["lead_designer"] = stub_lead_cosmetic
            eng.registry._adapters["post_write_auditor"] = stub_aud_lenient

            sess_a, rep_a = eng.step4_auto_fix(pid)
            self.assertFalse(rep_a.passed, "Cosmetic echo-only fix must NEVER flip substantive BLOCKING issues to passed=True")
            self.assertEqual(sess_a.stage, DeliberationStage.STEP4_AUDITED)
            blocking_codes = {i.code for i in rep_a.issues if i.severity == "BLOCKING"}
            self.assertTrue({"SCOPE_DRIFT_OUT_OF_SEED", "ART_SCOPE_DRIFT"} <= blocking_codes, blocking_codes)
            self.assertFalse(rep_a.mechanical_checks["feasibility_cold_reader_audit"])
            # Verify 4B auditor actually received gdd_modules, stage_deliverables_digest, and boundary_negatives
            self.assertEqual(len(stub_aud_lenient.calls), 1)
            aud_payload = stub_aud_lenient.calls[0]["payload"]
            self.assertIn("gdd_modules", aud_payload)
            self.assertIn("stage_deliverables_digest", aud_payload)
            self.assertEqual(aud_payload["boundary_negatives"], ["严禁商店系统", "严禁装备升级"])
            self.assertTrue(any("越界商店" in m["core_rules"] for m in aud_payload["gdd_modules"]))

            # Case B: lead_designer returns REAL system_slot_patches + deliverable_patches -> MASTER_GDD updates -> passes!
            stub_lead_real = _StubAdapter(
                AdapterResponse(
                    ok=True,
                    payload={
                        "system_slot_patches": {
                            sf.sys_id: {"core_rules": "点击切灯核心循环，无任何商店或装备升级。"}
                        },
                        "deliverable_patches": {
                            sf.system_deliverable.req_id: {
                                "business_rules": ["点击切换灯态，无商店或装备升级。"]
                            }
                        },
                    },
                    provider="stub",
                    model="stub-lead",
                    calls_used=1,
                )
            )
            eng.registry._adapters["lead_designer"] = stub_lead_real
            sess_b, rep_b = eng.step4_auto_fix(pid)
            self.assertTrue(rep_b.passed, rep_b.issues)
            self.assertNotIn("越界商店", sess_b.step3.reduced_master_gdd_md)
            self.assertEqual(
                sess_b.step3.system_fills[sf.sys_id].system_deliverable.business_rules,
                ["点击切换灯态，无商店或装备升级。"],
            )

            # 3) _declare_missing_symbols supports mixed-case ST_Mode & EVT_WaveStarted
            added = eng._declare_missing_symbols(
                sess_b,
                [
                    AuditIssue(
                        issue_id="U1",
                        layer="4A_MECHANICAL",
                        code="UNDECLARED_STATE_REF",
                        severity="BLOCKING",
                        target_tree_path="WORLD/RGN-01/SCN-01",
                        message="missing",
                        symbol="ST_Mode",
                    ),
                    AuditIssue(
                        issue_id="U2",
                        layer="4A_MECHANICAL",
                        code="UNDECLARED_EVENT_REF",
                        severity="BLOCKING",
                        target_tree_path="WORLD/RGN-01/SCN-01",
                        message="missing",
                        symbol="EVT_WaveStarted",
                    ),
                ],
            )
            self.assertEqual(added, 2)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

"""Batch C 回归测试（2026-12-30）：
- #03: level2_qa max_tokens <= 0 回落 24576（None / 0 / -5 / 4096）
- C-1 (#07 + #04 + 静音/无美术举一反三): R-08 / R-09 / R-10
- C-2 (#05 两态美术形状一致性与五道防线): R-11 / R-12
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

import yaml

from deliberation.adapters.base import AdapterRegistry, AdapterResponse
from deliberation.adapters.mock_adapter import MockRuntimeAdapter
from deliberation.engine import DeliberationEngine
from deliberation.plain_language import MICRO_2D_COPYWRITING_RULE
from deliberation.runtime_config import load_runtime_config
from deliberation.schemas import (
    DeliverableDraft,
    DeliberationStage,
    GameTreeSkeleton,
    RootLocks,
    Step0Boundary,
    Step0FormInput,
    Step3State,
    SymbolEventSkeleton,
    SymbolInputSkeleton,
    SymbolRegistry,
    SymbolStateSkeleton,
    SystemNodeFill,
    SystemSkeletonNode,
    UnderstandingEchoDraft,
    WorldRegionNode,
    WorldSceneFill,
    WorldSceneLeaf,
)
from deliberation.step0_boundary import (
    detect_sandbox_no_win_loss,
    detect_zero_player_text,
    run_step0_boundary,
)
from deliberation.step2_skeleton import _sanitize_skeleton_dict
from deliberation.step3_tree_fill import generate_copywriting_pack, run_step3_tree_fill, tree_reduce
from deliberation.step4_auditor import run_step4_audit
from execution_plane._service_prompts import ART_PRODUCTION_PROMPT, NAR_PRODUCTION_PROMPT
from execution_plane.asset_synth import (
    ART_STATES,
    materialize_assets,
    synthesize_svg_bytes,
)
from execution_plane.plan import build_execution_plan
from orchestrator.e1_planner import build_e1_plan
from se_contracts.check_registry import (
    evaluate_art_state_pairs,
    load_check_registry,
    svg_structural_diff,
)
from se_contracts.context import is_non_runtime_nar_style_guide
from se_contracts.contracts_builder import build_asset_schemas_contract, build_state_events_contract
from se_contracts.hashing import compute_file_sha256
from se_contracts.level1 import run_level1_checks
from se_contracts.level2_qa import (
    _defer_art_aesthetics,
    build_l2_review_messages,
    resolve_l2_qa_call_settings,
    should_require_spot_check,
)
from se_contracts.schemas import (
    ApprovalSignature,
    ArtRequirements,
    ArtifactFile,
    ArtifactManifest,
    AudioRequirements,
    CanonRegistry,
    EventDef,
    GddIndex,
    GddModule,
    HandoffBundle,
    InterceptorsPassed,
    Level1Report,
    Manifest,
    NarrativeDeliverable,
    NarrativeRequirements,
    SessionState,
    StateDef,
    SystemDeliverable,
    SystemRequirements,
    TaskKind,
    TaskRecord,
    VerifyFinding,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PALETTE = ["#2B1B3D", "#E8C547", "#D94E4E", "#F4EFE6", "#5E8C61"]


def _svg(w: int, h: int, body: str, title: str = "x") -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'viewBox="0 0 {w} {h}"><title>{title}</title>{body}</svg>'
    )


class _ScriptedAdapter:
    mode = "mock"
    provider = "stub"
    model = "stub-model"

    def __init__(self, role: str, responses: Dict[str, Dict[str, Any]]) -> None:
        self.role = role
        self.responses = responses
        self.calls: List[str] = []

    def invoke(self, task_kind: str, system_prompt: str, user_payload: Dict[str, Any], **kwargs: Any) -> AdapterResponse:
        self.calls.append(task_kind)
        payload = self.responses.get(task_kind)
        if payload is None:
            return MockRuntimeAdapter(self.role).invoke(task_kind, system_prompt, user_payload, **kwargs)
        return AdapterResponse(ok=True, payload=payload, provider=self.provider, model=self.model)


def _make_minimal_bundle(
    *,
    zero_player_text: bool = False,
    nar_req_id: str = "NAR-COPY-SCN-001",
    include_nar: bool = True,
    nar_tree_path: str | None = None,
    nar_title: str = "主场景文案",
    nar_deliverable_spec: str = "场景文案交付",
    nar_linked_state_ids: List[str] | None = None,
    nar_trigger_event_ids: List[str] | None = None,
    nar_extra_gc: Dict[str, Any] | None = None,
) -> tuple[SessionState, HandoffBundle]:
    nar_deliverables = (
        [
            NarrativeDeliverable(
                req_id=nar_req_id,
                tree_path=nar_tree_path,
                title=nar_title,
                linked_gdd_ref="GDD-M01",
                priority="P0",
                linked_state_ids=list(nar_linked_state_ids or []),
                trigger_event_ids=list(nar_trigger_event_ids or []),
                canon_refs=[],
                deliverable_spec=nar_deliverable_spec,
                acceptance_criteria=["[HARD] 合规交付。"],
            )
        ]
        if include_nar
        else []
    )
    nar_gc: Dict[str, Any] = {"zero_player_text": True} if zero_player_text else {}
    if nar_extra_gc:
        nar_gc.update(nar_extra_gc)
    bundle = HandoffBundle(
        source_dir="handoff/test-zero/v1.0.0",
        manifest=Manifest(
            contract_version="layer1-handoff/v1.2",
            project_id="test-zero",
            project_name="开关灯",
            spec_version="v1.0.0",
            scope_tier="micro_2d",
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
        master_gdd_markdown="# 开关灯\n",
        gdd_index=GddIndex(
            schema_version="gdd_index/v1.2",
            source_document="MASTER_GDD.md",
            modules=[GddModule(gdd_id="GDD-M01", title="开关灯核心", pillar_origin="gameplay", anchor_heading="# 开关灯")],
        ),
        system_requirements=SystemRequirements(
            schema_version="system_requirements/v1.1",
            discipline="system",
            milestone_scope="MVP",
            global_constraints={},
            stage_deliverables=[
                SystemDeliverable(
                    req_id="SYS-001",
                    title="开关切换",
                    linked_gdd_ref="GDD-M01",
                    priority="P0",
                    inputs=["IN_TOGGLE"],
                    business_rules=["点击切换 ST_LAMP_ON"],
                    exposed_state_ids=[StateDef(id="ST_LAMP_ON", value_type="bool", meaning="灯状态")],
                    emitted_event_ids=[EventDef(id="EVT_LAMP_TOGGLED", meaning="切换事件")],
                    acceptance_criteria=["[HARD] 点击切换灯状态。"],
                )
            ],
        ),
        narrative_requirements=NarrativeRequirements(
            schema_version="narrative_requirements/v1.1",
            discipline="narrative",
            milestone_scope="MVP",
            global_constraints=nar_gc,
            stage_deliverables=nar_deliverables,
        ),
        art_requirements=ArtRequirements(
            schema_version="art_requirements/v1.1",
            discipline="art",
            milestone_scope="MVP",
            global_constraints={},
            stage_deliverables=[],
        ),
        audio_requirements=AudioRequirements(
            schema_version="audio_requirements/v1.1",
            discipline="audio",
            milestone_scope="MVP",
            global_constraints={},
            stage_deliverables=[],
        ),
        canon_registry=CanonRegistry(schema_version="canon_registry/v1.0", project_id="test-zero", entries=[]),
    )
    se_contract, _ = build_state_events_contract(bundle)
    tasks: Dict[str, TaskRecord] = {
        "TECH-001": TaskRecord(
            task_id="TECH-001",
            title="骨架",
            kind=TaskKind.TECH,
            dev_stage="DEV_STAGE_0",
            role="ROLE_TECH_LEAD",
            writable_paths=["game/"],
        ),
        "SYS-001": TaskRecord(
            task_id="SYS-001",
            title="开关切换",
            kind=TaskKind.SYS,
            dev_stage="DEV_STAGE_1",
            role="ROLE_SYS_DEV",
            req_id="SYS-001",
            gdd_ref="GDD-M01",
            depends_on=["TECH-001"],
            writable_paths=["game/src/systems/sys-001/", "game/tests/systems/sys-001/"],
        ),
    }
    if include_nar:
        tasks[nar_req_id] = TaskRecord(
            task_id=nar_req_id,
            title="文案",
            kind=TaskKind.NAR,
            dev_stage="DEV_STAGE_2",
            role="ROLE_NARRATIVE",
            req_id=nar_req_id,
            gdd_ref="GDD-M01",
            depends_on=["TECH-001"],
            writable_paths=[f"game/data/narrative/{nar_req_id.lower()}/"],
        )
    tasks["INTEG-GDD-M01"] = TaskRecord(
        task_id="INTEG-GDD-M01",
        title="联调",
        kind=TaskKind.INTEG,
        dev_stage="DEV_STAGE_3",
        role="ROLE_TECH_LEAD",
        gdd_ref="GDD-M01",
        depends_on=[tid for tid in tasks if tid != "TECH-001"],
        writable_paths=["game/src/modules/gdd-m01/"],
    )
    session = SessionState(
        project_id="test-zero",
        spec_version="v1.0.0",
        handoff_dir=bundle.source_dir,
        canonical_sha256="a" * 64,
        scope_tier="micro_2d",
        lead_pillars=["gameplay"],
        state_events=se_contract,
        asset_schemas=build_asset_schemas_contract(),
        tasks=tasks,
    )
    return session, bundle


class TestL2QaMaxTokensFix(unittest.TestCase):
    """#03: level2_qa max_tokens <= 0 回落 24576。"""

    def test_max_tokens_none_zero_negative_and_positive(self) -> None:
        self.assertEqual(resolve_l2_qa_call_settings({"max_tokens": None})["max_tokens"], 24576)
        self.assertEqual(resolve_l2_qa_call_settings({})["max_tokens"], 24576)
        self.assertEqual(resolve_l2_qa_call_settings({"max_tokens": 0})["max_tokens"], 24576)
        self.assertEqual(resolve_l2_qa_call_settings({"max_tokens": -5})["max_tokens"], 24576)
        self.assertEqual(resolve_l2_qa_call_settings({"max_tokens": 4096})["max_tokens"], 4096)
        self.assertEqual(resolve_l2_qa_call_settings({"max_tokens": 99999})["max_tokens"], 32768)


class TestZeroTextAndMinimalProjectR08R09R10(unittest.TestCase):
    """C-1 (#07 + #04 + 静音/无美术举一反三): R-08 / R-09 / R-10。"""

    def test_r08_zero_player_text_detection_distinguishes_lore_light(self) -> None:
        self.assertTrue(
            detect_zero_player_text("极简单屏《开关灯》：玩家可见文字严格为零：无标题、无按钮标签、无提示、无HUD、无弹层")
        )
        self.assertTrue(detect_zero_player_text("纯无字开关原型，无标题、无HUD"))
        # 常规轻叙事（仅无对白/无剧情，但仍有开始按钮与标题）严禁误判为零文字
        self.assertFalse(detect_zero_player_text("点击变色极简小游戏，不要剧情，不要对白，不要额外扩展"))
        self.assertFalse(detect_zero_player_text("轻叙事像素风 Roguelike，无长对白，有明确结算标题与重开按钮"))
        # 显式开关覆盖
        self.assertTrue(detect_zero_player_text("普通游戏", explicit=True))
        self.assertFalse(detect_zero_player_text("玩家可见文字严格为零", explicit=False))
        # 无胜负玩具检测
        self.assertTrue(detect_sandbox_no_win_loss("纯开关单键玩具，无胜负", scope_tier="micro_2d"))
        self.assertFalse(detect_sandbox_no_win_loss("纯开关单键玩具，无胜负", scope_tier="indie_stylized_2d"))

    def test_r08_step0_to_step4_skips_copywriting_and_blocks_contradiction(self) -> None:
        reg = AdapterRegistry({}, force_mock=True)
        boundary = run_step0_boundary(
            Step0FormInput(
                project_id="light-switch",
                input_mode="form",
                seed_idea="极简单屏《开关灯》：玩家可见文字严格为零：无标题、无按钮标签、无提示、无HUD、无弹层，纯开关无胜负",
            ),
            reg,
        )
        self.assertEqual(boundary.scope_tier, "micro_2d")
        self.assertTrue(boundary.zero_player_text)
        self.assertTrue(boundary.sandbox_no_win_loss)
        self.assertIn("zero_player_text=true", MICRO_2D_COPYWRITING_RULE)

        cleaned = _sanitize_skeleton_dict(
            {
                "systems": [{"title": "开关灯"}],
                "world_regions": [{"title": "主屏", "leaves": [{"title": "单屏", "needs": {"narrative": True}}]}],
                "symbol_registry": {
                    "states": [{"id": "ST_LAMP_ON", "meaning": "灯开关"}],
                    "events": [{"id": "EVT_LAMP_TOGGLED", "meaning": "切换"}],
                    "inputs": [{"id": "IN_TOGGLE", "meaning": "点击"}],
                },
            },
            boundary,
        )
        self.assertTrue(cleaned["root"]["narrative_global_constraints"]["zero_player_text"])
        self.assertTrue(cleaned["root"]["system_global_constraints"]["sandbox_no_win_loss"])
        self.assertFalse(cleaned["world_regions"][0]["leaves"][0]["needs"]["narrative"])

        skeleton = GameTreeSkeleton.model_validate(cleaned)
        step3 = run_step3_tree_fill(boundary, skeleton, [], reg)
        nar_table = step3.reduced_requirements["narrative"]
        self.assertEqual(nar_table["stage_deliverables"], [])
        self.assertTrue(nar_table["explicit_na_refs"])
        self.assertEqual(nar_table["explicit_na_refs"][0]["gdd_id"], "GDD-M01")

        # 即使直接调用 generate_copywriting_pack，zero_player_text=True 也直接跳过不生成任何 NAR-COPY-*
        generate_copywriting_pack(boundary, skeleton, [], step3, reg)
        self.assertFalse(
            any(
                d.req_id.startswith("NAR-COPY-")
                for wf in step3.world_fills.values()
                for d in wf.deliverables
            )
        )
        self.assertFalse(
            any(
                d.req_id.startswith("NAR-COPY-")
                for sf in step3.system_fills.values()
                for d in sf.common_deliverables
            )
        )

        # Step 4A：无叙事可见文案且 sandbox_no_win_loss 免除空 fail_exit → 通过
        step3.reduced_gdd_index["modules"][0]["fail_exit"] = ""
        audit_ok = run_step4_audit(boundary, skeleton, step3, [], [], reg)
        self.assertTrue(audit_ok.mechanical_checks["zero_text_consistent"])
        self.assertTrue(audit_ok.mechanical_checks["five_slots_complete"])
        self.assertFalse(any(i.code == "ZERO_TEXT_CONTRADICTION" for i in audit_ok.issues))

        # Step 4A 反例：强行往 zero_player_text 项目塞入要求玩家可见文案的 NAR-COPY-SCN-001 → BLOCKING 拦死
        step3.reduced_requirements["narrative"]["stage_deliverables"].append(
            {
                "req_id": "NAR-COPY-SCN-001",
                "tree_path": "WORLD/RGN-01/SCN-01",
                "title": "极简 HUD 文案",
                "linked_gdd_ref": "GDD-M01",
                "deliverable_spec": "【界面与提示文案】场景标题：开关灯",
                "acceptance_criteria": ["[HARD] 玩家可见文案是可直接实现的具体中文。"],
            }
        )
        audit_bad = run_step4_audit(boundary, skeleton, step3, [], [], reg)
        self.assertFalse(audit_bad.passed)
        self.assertFalse(audit_bad.mechanical_checks["zero_text_consistent"])
        self.assertTrue(
            any(i.code == "ZERO_TEXT_CONTRADICTION" and i.severity == "BLOCKING" for i in audit_bad.issues)
        )

    def test_r09_level1_zero_text_empty_vs_normal_project_strict_rejection(self) -> None:
        # 1) zero_player_text=True 且显式 zero_text_confirmed=True + items: [] -> 放行
        session_z, bundle_z = _make_minimal_bundle(zero_player_text=True)
        task_z = session_z.tasks["NAR-COPY-SCN-001"]
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            idx_rel = "game/data/narrative/nar-copy-scn-001/index.yaml"
            idx_path = ws / idx_rel
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            idx_path.write_text(
                yaml.safe_dump({"zero_text_confirmed": True, "items": []}, allow_unicode=True),
                encoding="utf-8",
            )
            manifest = ArtifactManifest(
                task_id=task_z.task_id,
                attempt=1,
                files=[ArtifactFile(path=idx_rel, sha256=compute_file_sha256(idx_path))],
            )
            rep_ok = run_level1_checks(session_z, bundle_z, task_z, manifest, ws, [idx_rel])
            self.assertTrue(rep_ok.passed, rep_ok.failed_checks)

            # 未声明 zero_text_confirmed=True 时即使 zero_player_text=True 也不放过随手交空数组
            idx_path.write_text(yaml.safe_dump({"items": []}, allow_unicode=True), encoding="utf-8")
            manifest2 = ArtifactManifest(
                task_id=task_z.task_id,
                attempt=1,
                files=[ArtifactFile(path=idx_rel, sha256=compute_file_sha256(idx_path))],
            )
            rep_missing_flag = run_level1_checks(session_z, bundle_z, task_z, manifest2, ws, [idx_rel])
            self.assertFalse(rep_missing_flag.passed)

        # 2) 普通项目（zero_player_text=False）：空 items 与缺失 speaker/text 100% 严格拒绝，且报错定位文件名
        session_n, bundle_n = _make_minimal_bundle(zero_player_text=False)
        task_n = session_n.tasks["NAR-COPY-SCN-001"]
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            idx_rel = "game/data/narrative/nar-copy-scn-001/index.yaml"
            idx_path = ws / idx_rel
            idx_path.parent.mkdir(parents=True, exist_ok=True)
            idx_path.write_text(
                yaml.safe_dump({"zero_text_confirmed": True, "items": []}, allow_unicode=True),
                encoding="utf-8",
            )
            manifest = ArtifactManifest(
                task_id=task_n.task_id,
                attempt=1,
                files=[ArtifactFile(path=idx_rel, sha256=compute_file_sha256(idx_path))],
            )
            rep_empty = run_level1_checks(session_n, bundle_n, task_n, manifest, ws, [idx_rel])
            self.assertFalse(rep_empty.passed)
            self.assertTrue(any(idx_rel in err for err in rep_empty.failed_checks))

            # 缺少 speaker / text 字段报错精准定位到文件名与缺失键
            idx_path.write_text(
                yaml.safe_dump({"items": [{"line_id": "L1", "req_id": "NAR-COPY-SCN-001", "when": {}}]}),
                encoding="utf-8",
            )
            manifest_bad = ArtifactManifest(
                task_id=task_n.task_id,
                attempt=1,
                files=[ArtifactFile(path=idx_rel, sha256=compute_file_sha256(idx_path))],
            )
            rep_bad = run_level1_checks(session_n, bundle_n, task_n, manifest_bad, ws, [idx_rel])
            self.assertFalse(rep_bad.passed)
            joined = "\n".join(rep_bad.failed_checks)
            self.assertIn(idx_rel, joined)
            self.assertIn("'speaker'", joined)
            self.assertIn("'text'", joined)

        # 3) execution_plane/plan.py：零文字 NAR 与带风格指南语义元数据的 NAR 跳过 landing="required"，普通 NAR 保持 required
        plan_z = build_execution_plan(session_z, bundle_z)
        self.assertEqual(
            plan_z["groups"]["TG-GDD-M01"]["item_policies"]["NAR-COPY-SCN-001"]["landing"],
            "none",
        )
        session_g, bundle_g = _make_minimal_bundle(
            zero_player_text=False,
            nar_req_id="NAR-COPY-GUIDE",
            nar_tree_path="SHARED/UI/COPY-GUIDE",
            nar_title="全局角色名册与文案风格（文案总则）",
            nar_deliverable_spec="【整体文案基调】短促克制、口吻统一。\n【角色名册】\n- 主角：克制、短句。",
        )
        plan_g = build_execution_plan(session_g, bundle_g)
        self.assertEqual(
            plan_g["groups"]["TG-GDD-M01"]["item_policies"]["NAR-COPY-GUIDE"]["landing"],
            "none",
        )
        # 正向防耦合：不带风格指南语义元数据、仅任务/需求 ID 叫 NAR-COPY-GUIDE 的普通场景文案
        # 必须保持 landing="required"（严禁按任务 ID 前缀硬猜跳过）。
        session_nc, bundle_nc = _make_minimal_bundle(
            zero_player_text=False,
            nar_req_id="NAR-COPY-GUIDE",
        )
        plan_nc = build_execution_plan(session_nc, bundle_nc)
        self.assertEqual(
            plan_nc["groups"]["TG-GDD-M01"]["item_policies"]["NAR-COPY-GUIDE"]["landing"],
            "required",
        )
        plan_n = build_execution_plan(session_n, bundle_n)
        self.assertEqual(
            plan_n["groups"]["TG-GDD-M01"]["item_policies"]["NAR-COPY-SCN-001"]["landing"],
            "required",
        )
        self.assertIn("line_id:", NAR_PRODUCTION_PROMPT)
        self.assertIn("speaker:", NAR_PRODUCTION_PROMPT)

    def test_r10_fill_one_sys_filters_audio_and_art_when_disabled(self) -> None:
        boundary = Step0Boundary(
            project_id="silent-noart",
            input_mode="form",
            seed_idea="静音无美术极简原型",
            scope_tier="micro_2d",
            lead_pillars=["gameplay"],
            derived_pillars=["narrative", "art", "audio"],
            narrative_weight_tier="LORE_LIGHT_ATMOSPHERE",
            zero_player_text=True,
        )
        skeleton = GameTreeSkeleton(
            root=RootLocks(
                commercial_positioning="极简原型",
                ten_sec_store_pitch="静音无美术原型",
                core_experience_promise="极简逻辑",
                narrative_global_constraints={"zero_player_text": True},
            ),
            core_loop_overview="单步切换",
            symbol_registry=SymbolRegistry(
                states=[SymbolStateSkeleton(id="ST_A", value_type="bool", owner_sys="SYS-001", meaning="状态")],
                events=[SymbolEventSkeleton(id="EVT_A", owner_sys="SYS-001", meaning="事件")],
                inputs=[SymbolInputSkeleton(id="IN_A", owner_sys="SYS-001", description="点击")],
            ),
            systems=[
                SystemSkeletonNode(
                    sys_id="SYS-001",
                    tree_path="SYSTEMS/SYS-001",
                    gdd_id="GDD-M01",
                    title="核心切换",
                    pillar_origin="gameplay",
                    needs_common_ui_art=False,
                    needs_common_sfx=False,
                )
            ],
            world_regions=[
                WorldRegionNode(
                    region_id="R1",
                    tree_path="WORLD/R1",
                    title="主屏",
                    leaves=[
                        WorldSceneLeaf(
                            scene_id="S01",
                            tree_path="WORLD/R1/S01",
                            title="单屏",
                            linked_gdd_refs=["GDD-M01"],
                            needs={"system": True, "narrative": False, "art": False, "audio": False},
                        )
                    ],
                )
            ],
        )
        sys_stub = _ScriptedAdapter(
            "specialist:system",
            {
                "step3_fill_system": {
                    "anchor_heading": "## 核心切换",
                    "entry_trigger": "点击",
                    "core_rules": "切换状态",
                    "win_exit": "切换成功",
                    "fail_exit": "无",
                    "experience_intent": "即时反馈",
                    "acceptance_oracle": "状态翻转",
                    "system_deliverable": {
                        "req_id": "SYS-001",
                        "discipline": "system",
                        "tree_path": "SYSTEMS/SYS-001",
                        "title": "核心切换",
                        "linked_gdd_ref": "GDD-M01",
                        "inputs": ["IN_A"],
                        "business_rules": ["切换 ST_A"],
                        "exposed_state_ids": [{"id": "ST_A", "value_type": "bool", "meaning": "状态"}],
                        "emitted_event_ids": [{"id": "EVT_A", "meaning": "事件"}],
                        "acceptance_criteria": ["[HARD] 切换 ST_A。"],
                    },
                    # 模拟模型惯性塞入多余 audio/art common_deliverables
                    "common_deliverables": [
                        {
                            "req_id": "AUD-COM-001",
                            "discipline": "audio",
                            "tree_path": "SHARED/AUDIO/SFX",
                            "title": "多余点击音效",
                            "linked_gdd_ref": "GDD-M01",
                            "deliverable_spec": "多余音效",
                            "acceptance_criteria": ["[HARD] 播放音效"],
                        },
                        {
                            "req_id": "ART-COM-001",
                            "discipline": "art",
                            "tree_path": "SHARED/UI/ICON",
                            "title": "多余通用 UI",
                            "linked_gdd_ref": "GDD-M01",
                            "deliverable_spec": "多余 UI",
                            "acceptance_criteria": ["[HARD] 显示图标"],
                        },
                    ],
                }
            },
        )
        reg = AdapterRegistry({}, force_mock=True)
        reg._adapters["specialist:system"] = sys_stub  # type: ignore[assignment]
        step3 = run_step3_tree_fill(boundary, skeleton, [], reg)
        self.assertEqual(step3.system_fills["SYS-001"].common_deliverables, [])
        self.assertEqual(step3.reduced_requirements["audio"]["stage_deliverables"], [])
        self.assertEqual(step3.reduced_requirements["art"]["stage_deliverables"], [])
        self.assertEqual(step3.reduced_requirements["narrative"]["stage_deliverables"], [])
        self.assertTrue(step3.reduced_requirements["audio"]["explicit_na_refs"])
        self.assertTrue(step3.reduced_requirements["art"]["explicit_na_refs"])


class TestArtStateConsistencyR11R12(unittest.TestCase):
    """C-2 (#05 两态美术形状一致性与五道防线): R-11 / R-12。"""

    def test_r11_materialize_preserves_model_circles_and_shared_on_off_template(self) -> None:
        # 1) 两件模型手绘同构圆形（灰圆 vs 亮圆）：materialize_assets 严禁单方面把 on 态覆写为红绿光束 <polygon>
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scope = "game/assets/art/art-lamp-001/"
            art_dir = root / scope
            art_dir.mkdir(parents=True)
            off_circle = _svg(128, 128, '<circle cx="64" cy="64" r="36" fill="#2B1B3D" stroke="#F4EFE6" stroke-width="3"/>', "off")
            on_circle = _svg(128, 128, '<circle cx="64" cy="64" r="36" fill="#E8C547" stroke="#F4EFE6" stroke-width="3"/>', "on")
            (art_dir / "lamp_off.svg").write_text(off_circle, encoding="utf-8")
            (art_dir / "lamp_on.svg").write_text(on_circle, encoding="utf-8")
            (art_dir / "index.yaml").write_text(
                yaml.safe_dump(
                    {
                        "items": [
                            {"asset_id": "LAMP_OFF", "file": "lamp_off.svg", "kind": "sprite", "size_px": [128, 128], "state": "off"},
                            {"asset_id": "LAMP_ON", "file": "lamp_on.svg", "kind": "sprite", "size_px": [128, 128], "state": "on"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            ctx = {
                "kind": "ART",
                "task_id": "ART-LAMP-001",
                "writable_paths": [scope],
                "requirement": {"req_id": "ART-LAMP-001", "reuse_group": "lamp"},
                "discipline_global_constraints": {"color_palette": {f"c{i}": c for i, c in enumerate(PALETTE)}},
            }
            manifest_in = ArtifactManifest(
                task_id="ART-LAMP-001",
                attempt=1,
                files=[
                    ArtifactFile(path=f"{scope}lamp_off.svg", sha256=compute_file_sha256(art_dir / "lamp_off.svg")),
                    ArtifactFile(path=f"{scope}lamp_on.svg", sha256=compute_file_sha256(art_dir / "lamp_on.svg")),
                ],
            )
            materialize_assets(kind="ART", ctx=ctx, workdir=root, manifest=manifest_in)
            on_after = (art_dir / "lamp_on.svg").read_text(encoding="utf-8")
            off_after = (art_dir / "lamp_off.svg").read_text(encoding="utf-8")
            self.assertEqual(off_after, off_circle)
            self.assertEqual(on_after, on_circle)
            self.assertNotIn("<polygon", on_after)

        # 2) 通用 state="on"/"off" 合成模板：共享中心圆主体轮廓（无横向光束 <polygon>），且两态可辨且轮廓连续
        synth_on = synthesize_svg_bytes(asset_id="LAMP_ON", width=128, height=128, palette=PALETTE, state="on").decode()
        synth_off = synthesize_svg_bytes(asset_id="LAMP_OFF", width=128, height=128, palette=PALETTE, state="off").decode()
        self.assertNotIn("<polygon", synth_on)
        self.assertNotIn("<polygon", synth_off)
        self.assertIn("<circle", synth_on)
        self.assertIn("<circle", synth_off)
        pair_res = evaluate_art_state_pairs(
            [
                {"asset_id": "LAMP_OFF", "state": "off", "file": "off.svg", "group": "lamp", "svg_text": synth_off},
                {"asset_id": "LAMP_ON", "state": "on", "file": "on.svg", "group": "lamp", "svg_text": synth_on},
            ]
        )
        self.assertTrue(pair_res["passed"], pair_res["failures"])
        self.assertTrue(pair_res["pairs"][0]["silhouette_consistent"])

        # 3) 显式 beam / searchlight 资产保留光锥模板
        beam_svg = synthesize_svg_bytes(asset_id="SEARCHLIGHT_BEAM", width=128, height=128, palette=PALETTE, state="beam").decode()
        self.assertIn("<polygon", beam_svg)

        # 4) 全部 22 个规范 ART_STATES 保持两两结构可辨（零回归）
        svgs = {
            s: synthesize_svg_bytes(asset_id=f"A-{s}", width=256, height=256, palette=PALETTE, state=s).decode()
            for s in ART_STATES
        }
        for i, a in enumerate(ART_STATES):
            for b in ART_STATES[i + 1 :]:
                diff = svg_structural_diff(svgs[a], svgs[b])
                self.assertTrue(diff["passed"], f"{a} vs {b}: {diff}")

    def test_r12_silhouette_rupture_gate_qa_defer_guard_and_spot_check(self) -> None:
        # 1) 冻结 27 项检查注册表计数不变
        reg_data = load_check_registry(REPO_ROOT)
        self.assertEqual(len(reg_data["checks"]), 27)

        # 2) 灰圆 (off) vs 红绿光束 (on) 被基底轮廓连续性检查拦住
        gray_circle = _svg(128, 128, '<circle cx="64" cy="64" r="38" fill="#2B1B3D" stroke="#F4EFE6" stroke-width="3"/>', "off")
        beam_on = synthesize_svg_bytes(asset_id="SEARCHLIGHT_ON", width=128, height=128, palette=PALETTE, state="beam").decode()
        gate = evaluate_art_state_pairs(
            [
                {"asset_id": "LAMP_OFF", "state": "off", "file": "lamp_off.svg", "group": "lamp", "svg_text": gray_circle},
                {"asset_id": "LAMP_ON", "state": "on", "file": "lamp_on.svg", "group": "lamp", "svg_text": beam_on},
            ]
        )
        self.assertTrue(gate["applicable"])
        self.assertFalse(gate["passed"])
        self.assertFalse(gate["failures"][0]["silhouette_consistent"])
        self.assertIn("主体轮廓断裂", gate["failures"][0]["feedback"])

        # 3) 同构反馈不再诱导“改变形状类型”
        iso_diff = svg_structural_diff(gray_circle, gray_circle)
        self.assertFalse(iso_diff["passed"])
        self.assertNotIn("改变形状类型", iso_diff["feedback"])
        self.assertIn("保留主体轮廓", iso_diff["feedback"])

        # 4) ART_PRODUCTION_PROMPT 保留既有关键词并增加主体轮廓守恒要求
        self.assertIn("极简几何 SVG", ART_PRODUCTION_PROMPT)
        self.assertIn("主体几何形状", ART_PRODUCTION_PROMPT)

        # 5) _defer_art_aesthetics 不得把“两态形状割裂”的 FAIL 翻盘为 PASS，但纯主观审美仍转人工审阅
        rupture_finding = VerifyFinding(
            ac_id="ART-001-AC2",
            result="FAIL",
            defect_type="IMPLEMENTATION",
            evidence="视觉一致性存在问题：开关灯两态主体形状割裂，关灯是圆形而开灯变成红绿光束",
            fix_hint="保留圆形灯体轮廓并在开灯态增加外发光与短射线。",
        )
        findings_rupture = [rupture_finding]
        deferred = _defer_art_aesthetics(findings_rupture)
        self.assertEqual(deferred, [])
        self.assertEqual(findings_rupture[0].result, "FAIL")

        aesthetic_finding = VerifyFinding(
            ac_id="ART-001-AC3",
            result="FAIL",
            defect_type="IMPLEMENTATION",
            evidence="尺寸正确，极简风格统一性不足，缺少负空间，视觉节奏混乱",
            fix_hint="优化留白。",
        )
        findings_aes = [aesthetic_finding]
        deferred_aes = _defer_art_aesthetics(findings_aes)
        self.assertTrue(deferred_aes)
        self.assertEqual(findings_aes[0].result, "PASS")

        # 6) L2 QA ART 提示词保留客观项术语、不含禁用词“风格违背”、显式要求拦截两态轮廓割裂
        art_task = TaskRecord(
            task_id="ART-001",
            title="开关灯美术",
            kind=TaskKind.ART,
            dev_stage="DEV_STAGE_2",
            role="ROLE_ART_2D",
            req_id="ART-001",
            gdd_ref="GDD-M01",
            writable_paths=["game/assets/art/art-001/"],
        )
        l1 = Level1Report(passed=True, failed_checks=[], manual_required=[], details={}, check_records=[])
        msgs = build_l2_review_messages(
            art_task,
            {"acceptance_criteria": [{"ac_id": "ART-001-AC1", "text": "两态一致"}]},
            l1,
            REPO_ROOT,
            [],
            vision_enabled=False,
        )
        sys_prompt = msgs[0]["content"]
        self.assertIn("主体形状/轮廓连续性", sys_prompt)
        self.assertNotIn("风格违背", sys_prompt)

        # 7) should_require_spot_check：vision=true 但仅含 SVG 且未附光栅预览图 -> 返回 True；附光栅图 -> False
        cfg_vision = {"qa_verifier": {"vision": True}, "policy": {"human_spot_check": ["AUD"]}}
        self.assertFalse(should_require_spot_check(TaskKind.ART, cfg_vision))  # 向后兼容 2 参数调用
        self.assertTrue(
            should_require_spot_check(
                TaskKind.ART,
                cfg_vision,
                artifact_paths=["game/assets/art/art-001/lamp_off.svg", "game/assets/art/art-001/lamp_on.svg"],
                image_blocks=[],
            )
        )
        self.assertFalse(
            should_require_spot_check(
                TaskKind.ART,
                cfg_vision,
                artifact_paths=["game/assets/art/art-001/lamp_off.svg"],
                image_blocks=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}],
            )
        )


class TestZeroTextLeadPillarsAndStyleGuideParity(unittest.TestCase):
    """通用 2D 精修：零文字不强塞 narrative 主导支柱 + L2/L3 风格指南判定单一事实源对齐。"""

    def test_zero_text_strips_narrative_from_lead_pillars_and_passes_step1_to_step2(self) -> None:
        all_pillars = {"narrative", "gameplay", "art", "audio"}
        reg = AdapterRegistry({}, force_mock=True)

        # 1) form 模式未传 lead_pillars + zero_player_text=True -> 移除 narrative，derived 互补全覆盖
        b_none = run_step0_boundary(
            Step0FormInput(
                project_id="zero-none",
                input_mode="form",
                seed_idea="极简单屏开关玩具：玩家可见文字严格为零，无标题、无按钮标签、无HUD",
            ),
            reg,
        )
        self.assertTrue(b_none.zero_player_text)
        self.assertTrue(b_none.lead_pillars)
        self.assertNotIn("narrative", b_none.lead_pillars)
        self.assertEqual(b_none.narrative_weight_tier, "LORE_LIGHT_ATMOSPHERE")
        self.assertEqual(set(b_none.lead_pillars) & set(b_none.derived_pillars), set())
        self.assertEqual(set(b_none.lead_pillars) | set(b_none.derived_pillars), all_pillars)

        # 2) 传入默认 ["gameplay", "narrative"] + zero_player_text=True -> 自动剥离 narrative
        b_default = run_step0_boundary(
            Step0FormInput(
                project_id="zero-default-pillars",
                input_mode="form",
                seed_idea="极简单屏开关玩具：玩家可见文字严格为零，无标题、无HUD",
                lead_pillars=["gameplay", "narrative"],
            ),
            reg,
        )
        self.assertTrue(b_default.zero_player_text)
        self.assertEqual(b_default.lead_pillars, ["gameplay"])
        self.assertEqual(set(b_default.derived_pillars), {"narrative", "art", "audio"})
        self.assertEqual(b_default.narrative_weight_tier, "LORE_LIGHT_ATMOSPHERE")

        # 3) natural_language 模式即使 LLM 错误推荐 ["gameplay", "narrative"] 或 ["narrative"]，也自动过滤 narrative
        for bad_rec in (["gameplay", "narrative"], ["narrative"]):
            nl_stub = _ScriptedAdapter(
                "lead_designer",
                {
                    "step0_parse_nl": {
                        "seed_idea": "纯无字单屏视觉互动原型",
                        "suggested_project_name": "无字开关",
                        "negatives": ["无标题", "无HUD"],
                        "reference_games": [],
                        "explicit_anchors": [],
                        "open_slots_for_step1": ["核心单点交互闭环"],
                        "recommended_ideation_mode": "refine",
                        "recommended_lead_pillars": bad_rec,
                    }
                },
            )
            reg_nl = AdapterRegistry({}, force_mock=True)
            reg_nl._adapters["lead_designer"] = nl_stub  # type: ignore[assignment]
            b_nl = run_step0_boundary(
                Step0FormInput(
                    input_mode="natural_language",
                    raw_paragraph="极简单屏视觉互动，玩家可见文字严格为零：无标题、无按钮标签、无HUD。",
                ),
                reg_nl,
            )
            self.assertTrue(b_nl.zero_player_text)
            self.assertTrue(b_nl.lead_pillars)
            self.assertNotIn("narrative", b_nl.lead_pillars)
            self.assertEqual(set(b_nl.lead_pillars) & set(b_nl.derived_pillars), set())
            self.assertEqual(set(b_nl.lead_pillars) | set(b_nl.derived_pillars), all_pillars)

        # 4) 端到端 Step 0 -> Step 1 -> Step 2：零文字项目不抽叙事卡并直达 Step 2
        with tempfile.TemporaryDirectory(prefix="zero_text_step12_") as tmp:
            tmp_dir = Path(tmp)
            cfg = load_runtime_config(REPO_ROOT / "deliberation_runtime.yaml", REPO_ROOT)
            cfg["state_root"] = str(tmp_dir / ".deliberation")
            cfg["memory_root"] = str(tmp_dir / ".deliberation" / "memory")
            cfg["handoff_root"] = str(tmp_dir / "handoff")
            eng = DeliberationEngine(cfg, base_dir=REPO_ROOT, force_mock=True)
            sess = eng.create_project(
                Step0FormInput(
                    project_id="zero-e2e-step12",
                    input_mode="form",
                    seed_idea="极简单屏开关互动：玩家可见文字严格为零，无标题、无按钮标签、无HUD",
                    lead_pillars=["gameplay", "narrative"],
                )
            )
            assert sess.boundary is not None
            self.assertNotIn("narrative", sess.boundary.lead_pillars)
            for _ in range(len(sess.boundary.lead_pillars)):
                ps = sess.pillar_states[sess.active_pillar_index]
                self.assertNotEqual(ps.pillar, "narrative")
                greens = [c for c in ps.cards if c.feasibility == "GREEN" and not c.destroyed_by_guard]
                self.assertTrue(greens)
                sess, res = eng.step1_check_fusion(
                    sess.project_id,
                    main_card_id=greens[0].card_id,
                    sub_card_ids=[],
                )
                self.assertEqual(res.overall, "COMPATIBLE")
                sess = eng.step1_confirm_pillar(sess.project_id)
            self.assertEqual(sess.stage, DeliberationStage.STEP2_SKELETON_REVIEW)
            self.assertIsNotNone(sess.step2.current_skeleton)

        # 5) 普通非零文字项目保持既有默认行为不变
        b_normal_default = run_step0_boundary(
            Step0FormInput(
                project_id="normal-default",
                input_mode="form",
                seed_idea="雨夜旧书店记忆解谜，靠拼接旧票据还原往事",
                lead_pillars=["gameplay", "narrative"],
            ),
            reg,
        )
        self.assertFalse(b_normal_default.zero_player_text)
        self.assertEqual(b_normal_default.lead_pillars, ["gameplay", "narrative"])
        self.assertEqual(b_normal_default.narrative_weight_tier, "NARRATIVE_HEAVY")

        b_normal_infer = run_step0_boundary(
            Step0FormInput(
                project_id="normal-infer",
                input_mode="form",
                seed_idea="一个轻松的日常小游戏",
            ),
            reg,
        )
        self.assertFalse(b_normal_infer.zero_player_text)
        self.assertEqual(b_normal_infer.lead_pillars, ["gameplay", "narrative"])

    def test_e1_planner_and_plan_style_guide_landing_parity(self) -> None:
        # 直接测试单一事实源纯函数的显式元数据分支
        self.assertTrue(is_non_runtime_nar_style_guide({"req_id": "NAR-X", "copy_role": "style_guide"}))
        self.assertTrue(is_non_runtime_nar_style_guide({"req_id": "NAR-X", "is_style_guide": True}))
        self.assertFalse(is_non_runtime_nar_style_guide({"req_id": "NAR-COPY-GUIDE", "title": "主场景文案"}))

        cases = [
            # 1) global_constraints 显式列出非运行时 req_id -> 双方均 "none"
            (
                "explicit_global_constraints",
                dict(
                    nar_req_id="NAR-META-001",
                    nar_tree_path="WORLD/R1/S01",
                    nar_title="项目口吻备忘",
                    nar_deliverable_spec="供内部参考的语气说明。",
                    nar_extra_gc={"non_runtime_style_guide_req_ids": ["NAR-META-001"]},
                ),
                "none",
            ),
            # 2) /COPY-GUIDE 路径 + 空绑定 -> 双方均 "none"
            (
                "copy_guide_path_unbound",
                dict(
                    nar_req_id="NAR-STYLE-001",
                    nar_tree_path="SHARED/UI/COPY-GUIDE",
                    nar_title="说明文档",
                    nar_deliverable_spec="通用说明。",
                ),
                "none",
            ),
            # 3) 通用风格指南标题/规格语义标记 + 空绑定 -> 双方均 "none"
            (
                "semantic_markers_unbound",
                dict(
                    nar_req_id="NAR-STYLE-002",
                    nar_tree_path="SHARED/DOCS/TONE",
                    nar_title="全局文案总则与风格指南",
                    nar_deliverable_spec="【整体文案基调】简短克制。",
                ),
                "none",
            ),
            # 4) 反向红线：仅 ID 叫 NAR-COPY-GUIDE 但无语义标记，或带状态/事件绑定 -> 双方均 "required"
            (
                "id_only_negative_redline",
                dict(
                    nar_req_id="NAR-COPY-GUIDE",
                    nar_tree_path="WORLD/R1/S01",
                    nar_title="主场景引导提示文案",
                    nar_deliverable_spec="玩家首次点击后展示引导提示。",
                ),
                "required",
            ),
            (
                "bound_state_overrides_path_and_title",
                dict(
                    nar_req_id="NAR-COPY-GUIDE",
                    nar_tree_path="SHARED/UI/COPY-GUIDE",
                    nar_title="全局文案总则",
                    nar_deliverable_spec="【整体文案基调】按状态动态切换。",
                    nar_linked_state_ids=["ST_LAMP_ON"],
                ),
                "required",
            ),
            (
                "bound_event_overrides_markers",
                dict(
                    nar_req_id="NAR-TUT-001",
                    nar_tree_path="SHARED/DOCS/TONE",
                    nar_title="文案总则弹窗",
                    nar_deliverable_spec="【整体文案基调】事件触发展示。",
                    nar_trigger_event_ids=["EVT_LAMP_TOGGLED"],
                ),
                "required",
            ),
        ]

        for label, kwargs, expected_landing in cases:
            with self.subTest(case=label):
                sess, bundle = _make_minimal_bundle(zero_player_text=False, **kwargs)
                tid = kwargs["nar_req_id"]
                l2_plan = build_e1_plan(sess, bundle)
                l3_plan = build_execution_plan(sess, bundle)
                l2_landing = l2_plan["groups"]["TG-GDD-M01"]["item_policies"][tid]["landing"]
                l3_landing = l3_plan["groups"]["TG-GDD-M01"]["item_policies"][tid]["landing"]
                self.assertEqual(l2_landing, expected_landing, f"L2 mismatch for {label}")
                self.assertEqual(l3_landing, expected_landing, f"L3 mismatch for {label}")
                self.assertEqual(l2_landing, l3_landing, f"L2/L3 drift for {label}")


if __name__ == "__main__":
    unittest.main()

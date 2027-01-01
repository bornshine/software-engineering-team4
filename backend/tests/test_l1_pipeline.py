from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, TypeVar

import pytest
from pydantic import BaseModel

from app.config import Settings
from app.db import Database
from app.errors import WorkbenchError
from app.events import EventBus
from app.models.common import ProjectCreateRequest
from app.models.l1 import (
    AuditIssue,
    HighlightAnchor,
    L1ApplyRevisionRequest,
    L1AuditRepairRequest,
    L1BoundaryRequest,
    L1DealRequest,
    L1FreezeRequest,
    L1FuseRequest,
    L1LockPillarRequest,
    L1NoteCreateRequest,
    L1ResolveReviewRequest,
    L1TrayUpdateRequest,
    L1UnlockPillarRequest,
    RequirementItem,
    SkeletonModule,
)
from app.services.l1_engine import (
    ENGINE_BLACKLIST_TERMS,
    L1Engine,
    compute_canonical_sha256,
)
from app.services.locks import LockManager
from app.services.projects import ProjectService

T = TypeVar("T", bound=BaseModel)


class FakeLLMClient:
    """Lightweight deterministic stub matching LLMClient.invoke_structured signature."""

    def __init__(self, handlers: dict[str, Any] | None = None, fail_slots: dict[str, WorkbenchError] | None = None) -> None:
        self.handlers = handlers or {}
        self.fail_slots = fail_slots or {}
        self.calls: list[dict[str, Any]] = []

    async def invoke_structured(
        self,
        slot: str,
        schema: type[T],
        system_prompt: str,
        user_prompt: str,
        *,
        project_id: str | None = None,
        avoid_families: list[str] | None = None,
        avoid_model_ids: list[str] | None = None,
        temperature: float = 0.4,
    ) -> tuple[T, dict[str, Any]]:
        self.calls.append(
            {
                "slot": slot,
                "schema": schema.__name__,
                "project_id": project_id,
                "avoid_families": avoid_families,
                "avoid_model_ids": avoid_model_ids,
                "temperature": temperature,
                "user_prompt": user_prompt,
            }
        )
        if slot in self.fail_slots:
            raise self.fail_slots[slot]
        handler = self.handlers.get(slot)
        if handler is None:
            raise AssertionError(f"Unexpected LLM call for slot '{slot}' with schema '{schema.__name__}'")
        payload, meta = handler(schema, system_prompt, user_prompt)
        validated = payload if isinstance(payload, schema) else schema.model_validate(payload)
        return validated, meta


def _make_env(tmp_path: Path, llm_client: Any = None) -> tuple[Settings, Database, EventBus, ProjectService, L1Engine]:
    data_dir = tmp_path / "data"
    settings = Settings(
        repo_root=tmp_path,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        specs_dir=data_dir / "specs",
        sandboxes_dir=data_dir / "sandboxes",
        workspaces_dir=data_dir / "workspaces",
        history_dir=data_dir / "history",
        model_pool_path=tmp_path / "model_pool.json",
        external_engine_plugins_dir=tmp_path / "plugins" / "engines",
        extra_engine_plugin_dirs=(),
        frontend_dist_dir=tmp_path / "dist",
        contract_path=tmp_path / "contract.json",
        llm_max_concurrency=2,
        reasoning_char_cap=36000,
    )
    settings.ensure_dirs()
    db = Database(settings.db_path)
    bus = EventBus(db)
    locks = LockManager()
    projects = ProjectService(settings, db, bus, locks)
    engine = L1Engine(settings, db, bus, locks, projects, llm_client or FakeLLMClient())
    return settings, db, bus, projects, engine


async def _run_mock_to_step4(engine: L1Engine, projects: ProjectService) -> str:
    ov = projects.create_project(
        ProjectCreateRequest(
            project_name="星灯守望",
            idea_text="单手点击点亮漂浮航标，在涨潮倒计时内连成航线避开暗礁。",
            execution_mode="mock",
            time_budget_minutes=25.0,
        )
    )
    pid = ov.project_id
    await engine.confirm_boundary(
        pid,
        L1BoundaryRequest(
            mode="refine",
            reference_works=["纪念碑谷"],
            session_duration="2-3 分钟",
            art_style_lock="暖金深炭剪影矢量",
            taboos=["不要复杂背包系统"],
            time_budget_minutes=25.0,
        ),
    )
    for pillar in ("gameplay", "narrative", "art", "audio"):
        state = await engine.deal_cards(pid, L1DealRequest(pillar=pillar))
        chosen = [state.pillars[pillar].dealt_cards[0].card_id]
        engine.lock_pillar(pid, L1LockPillarRequest(pillar=pillar, card_ids=chosen))
    await engine.draft_skeleton(pid)
    state = await engine.run_roundtable_review(pid)
    engine.resolve_review(
        pid,
        L1ResolveReviewRequest(
            ticket_actions={t.ticket_id: "accepted" for t in state.review_tickets},
            conflict_decisions={c.conflict_id: {"mode": "ai_compromise"} for c in state.conflicts},
        ),
    )
    await engine.merge_skeleton(pid)
    await engine.fill_details(pid)
    return pid


def test_canonical_sha256_normalizes_bom_and_crlf_and_ignores_manifest(tmp_path: Path) -> None:
    snap_a = tmp_path / "snap_a"
    snap_b = tmp_path / "snap_b"
    snap_a.mkdir()
    snap_b.mkdir()

    (snap_a / "master_plan.md").write_bytes("标题\n第一行\n第二行\n".encode("utf-8"))
    (snap_a / "requirements.json").write_bytes('{"a": 1}\n'.encode("utf-8"))
    (snap_a / "manifest.json").write_text('{"canonical_sha256": "aaa"}', encoding="utf-8")

    # Add UTF-8 BOM + CRLF + CR + different manifest.json
    (snap_b / "master_plan.md").write_bytes("\ufeff标题\r\n第一行\r第二行\r\n".encode("utf-8"))
    (snap_b / "requirements.json").write_bytes('\ufeff{"a": 1}\r\n'.encode("utf-8"))
    (snap_b / "manifest.json").write_text('{"canonical_sha256": "bbb"}', encoding="utf-8")

    hash_a = compute_canonical_sha256(snap_a)
    hash_b = compute_canonical_sha256(snap_b)
    assert hash_a == hash_b
    assert len(hash_a) == 64

    # Mutating a managed file MUST change the digest
    (snap_b / "requirements.json").write_bytes('{"a": 2}\n'.encode("utf-8"))
    assert compute_canonical_sha256(snap_b) != hash_a


async def test_full_mock_step0_to_step5_freeze_and_controlled_revision(tmp_path: Path) -> None:
    settings, _db, bus, projects, engine = _make_env(tmp_path)
    ov = projects.create_project(
        ProjectCreateRequest(
            project_name="回声纸鸢",
            idea_text="控制一只折纸风筝乘风穿梭峡谷，用短促拉线触发节拍升空。",
            execution_mode="mock",
            time_budget_minutes=20.0,
        )
    )
    pid = ov.project_id
    sse_q = bus.subscribe(pid)

    # Step 0: confirm boundary & verify 3 valid SVG whiteboards
    s0 = await engine.confirm_boundary(
        pid,
        L1BoundaryRequest(
            mode="diverge",
            reference_works=["阿尔托的奥德赛"],
            session_duration="3 分钟",
            art_style_lock="手工纸艺暖金",
            taboos=["不要广告弹窗"],
            time_budget_minutes=20.0,
        ),
    )
    assert s0.stage == "STEP1_IDEATION"
    assert len(s0.whiteboards) == 3
    assert {wb.kind for wb in s0.whiteboards} == {"concept_board", "hud_wireframe", "level_flow"}
    for wb in s0.whiteboards:
        root = ET.fromstring(wb.svg_markup)
        assert "viewBox" in root.attrib
        assert "回声纸鸢" in wb.svg_markup

    # Add scoped UserNotes ("我想说")
    engine.add_note(pid, L1NoteCreateRequest(scope="fusion", content="希望操作简单且有节奏反差"))
    engine.add_note(pid, L1NoteCreateRequest(scope="review", content="开局必须一眼看懂目标"))
    engine.add_note(pid, L1NoteCreateRequest(scope="detail", content="结算文案带轻幽默余韵"))

    # Step 1: Deal cards -> 0-token red filter -> tray persists across redraw -> fuse
    s1 = await engine.deal_cards(pid, L1DealRequest(pillar="gameplay"))
    gp = s1.pillars["gameplay"]
    assert len(gp.eliminated_cards) >= 1
    assert all(c.tier == "red" for c in gp.eliminated_cards)
    assert all(c.tier in ("green", "yellow") for c in gp.dealt_cards)
    for c in gp.dealt_cards:
        if c.tier == "yellow":
            assert c.downscale_fix

    keep_card_id = gp.dealt_cards[0].card_id
    second_card_id = gp.dealt_cards[1].card_id
    engine.update_tray(pid, L1TrayUpdateRequest(pillar="gameplay", card_ids=[keep_card_id]))
    s1_redraw = await engine.deal_cards(pid, L1DealRequest(pillar="gameplay", redraw=True))
    gp_after = s1_redraw.pillars["gameplay"]
    assert keep_card_id in gp_after.tray_card_ids
    assert any(c.card_id == keep_card_id for c in gp_after.dealt_cards)

    # Fuse tray with 2 cards & verify fusion note consumed
    new_other_id = next(c.card_id for c in gp_after.dealt_cards if c.card_id != keep_card_id)
    assert new_other_id != second_card_id  # fresh ids on redraw
    engine.update_tray(pid, L1TrayUpdateRequest(pillar="gameplay", card_ids=[keep_card_id, new_other_id]))
    s1_fused = await engine.fuse_tray(pid, L1FuseRequest(pillar="gameplay"))
    assert len(s1_fused.pillars["gameplay"].fusion_results) == 1
    assert s1_fused.pillars["gameplay"].fusion_summary
    fusion_note = next(n for n in s1_fused.notes if n.scope == "fusion")
    assert fusion_note.status == "applied"
    assert next(n for n in s1_fused.notes if n.scope == "review").status == "open"

    # Lock pillars & verify unlock backtracking unlocks downstream pillars
    engine.lock_pillar(pid, L1LockPillarRequest(pillar="gameplay", card_ids=[keep_card_id]))
    s_nar = await engine.deal_cards(pid, L1DealRequest(pillar="narrative"))
    engine.lock_pillar(
        pid,
        L1LockPillarRequest(pillar="narrative", card_ids=[s_nar.pillars["narrative"].dealt_cards[0].card_id]),
    )
    s_art = await engine.deal_cards(pid, L1DealRequest(pillar="art"))
    engine.lock_pillar(
        pid,
        L1LockPillarRequest(pillar="art", card_ids=[s_art.pillars["art"].dealt_cards[0].card_id]),
    )
    s_back = engine.unlock_pillar(pid, L1UnlockPillarRequest(pillar="narrative"))
    assert s_back.stage == "STEP1_IDEATION"
    assert s_back.pillars["gameplay"].locked is True
    assert s_back.pillars["narrative"].locked is False
    assert s_back.pillars["art"].locked is False
    assert s_back.current_pillar_index == 1

    # Re-lock remaining pillars to reach STEP2_SKELETON
    for pillar in ("narrative", "art", "audio"):
        st = await engine.deal_cards(pid, L1DealRequest(pillar=pillar))
        st = engine.lock_pillar(
            pid,
            L1LockPillarRequest(pillar=pillar, card_ids=[st.pillars[pillar].dealt_cards[0].card_id]),
        )
    assert st.stage == "STEP2_SKELETON"

    # Step 2: Draft skeleton -> 4-seat review -> merge blocked until Pile B resolved
    s2 = await engine.draft_skeleton(pid)
    assert s2.skeleton.version == "v0"
    assert len(s2.skeleton.experience_beats) == 4
    assert 2 <= len(s2.skeleton.highlight_anchors) <= 4
    assert len({m.module_id for m in s2.skeleton.modules}) == len(s2.skeleton.modules)

    s2_rev = await engine.run_roundtable_review(pid)
    assert any(t.pile == "A" for t in s2_rev.review_tickets)
    assert len(s2_rev.conflicts) >= 1

    with pytest.raises(WorkbenchError) as exc_info:
        await engine.merge_skeleton(pid)
    assert exc_info.value.envelope.code == "INVALID_STATE"

    engine.resolve_review(
        pid,
        L1ResolveReviewRequest(
            ticket_actions={t.ticket_id: "accepted" for t in s2_rev.review_tickets},
            conflict_decisions={c.conflict_id: {"mode": "pillar_rule"} for c in s2_rev.conflicts},
        ),
    )
    s2_merged = await engine.merge_skeleton(pid)
    assert s2_merged.stage == "STEP3_FILL"
    assert s2_merged.skeleton.version == "v1"
    assert s2_merged.skeleton.frozen is True
    assert next(n for n in s2_merged.notes if n.scope == "review").status == "applied"
    assert next(n for n in s2_merged.notes if n.scope == "detail").status == "open"

    # Step 3: Fill details -> verify 4 stream_delta tracks emitted & detail note consumed
    s3 = await engine.fill_details(pid)
    assert s3.stage == "STEP4_AUDIT"
    assert s3.detail_pack.system_requirements
    assert s3.detail_pack.scene_requirements
    assert s3.detail_pack.art_requirements
    assert s3.detail_pack.audio_requirements
    assert len(s3.detail_pack.restatements) == 4
    assert next(n for n in s3.notes if n.scope == "detail").status == "applied"

    tracks_seen: set[str] = set()
    while not sse_q.empty():
        frame_type, payload = sse_q.get_nowait()
        if frame_type == "stream_delta":
            tracks_seen.add(payload["track"])
    assert tracks_seen == {"systems", "scenes", "copywriting", "restatements"}
    bus.unsubscribe(pid, sse_q)

    # Step 4: Audit passes cleanly
    s4 = await engine.run_audit(pid)
    assert s4.audit_report.passed is True
    assert s4.stage == "STEP5_REVIEW"

    # Step 5: Freeze bundle & verify immutable snapshot + canonical SHA-256
    s5 = engine.freeze_bundle(
        pid,
        L1FreezeRequest(director_name="测试导演", enabled_golden_sparks=["spark_daily_seed"]),
    )
    assert s5.stage == "FROZEN"
    assert s5.frozen_bundle is not None
    assert s5.frozen_bundle.spec_version == "1.0.0"

    snap_v1 = Path(s5.frozen_bundle.snapshot_dir)
    assert snap_v1.exists()
    manifest_v1 = json.loads((snap_v1 / "manifest.json").read_text(encoding="utf-8"))
    recomputed_v1 = compute_canonical_sha256(snap_v1)
    assert manifest_v1["canonical_sha256"] == recomputed_v1 == s5.frozen_bundle.canonical_sha256
    for fname in ("master_plan.md", "requirements.json", "highlight_anchors.json", "copywriting.json", "skeleton.json"):
        assert (snap_v1 / fname).exists()

    # Controlled revision: v1.0.0 -> v1.1.0, old v1.0.0 stays intact!
    s_rev = await engine.apply_controlled_revision(
        pid,
        L1ApplyRevisionRequest(
            adjudication_case_id="case_adj_001",
            base_spec_version="1.0.0",
            revision_summary="将高潮期押注节点调整为最多 2 次并强化预警反馈",
            affected_req_ids=["SYS-002"],
            director_name="测试导演",
        ),
    )
    assert s_rev.stage == "FROZEN"
    assert s_rev.frozen_bundle is not None
    assert s_rev.frozen_bundle.spec_version == "1.1.0"
    assert s_rev.frozen_bundle.canonical_sha256 != s5.frozen_bundle.canonical_sha256
    assert len(s_rev.revision_history) == 2

    snap_v11 = Path(s_rev.frozen_bundle.snapshot_dir)
    assert snap_v11 != snap_v1
    assert snap_v1.exists()
    assert compute_canonical_sha256(snap_v1) == manifest_v1["canonical_sha256"]
    manifest_v11 = json.loads((snap_v11 / "manifest.json").read_text(encoding="utf-8"))
    assert manifest_v11["canonical_sha256"] == compute_canonical_sha256(snap_v11) == s_rev.frozen_bundle.canonical_sha256
    sys002 = next(r for r in s_rev.frozen_bundle.system_requirements if r.req_id == "SYS-002")
    assert "v1.1.0 受控改案" in sys002.description


async def test_4a_blocks_duplicate_ids_and_bidirectional_engine_term_cleaning(tmp_path: Path) -> None:
    _settings, _db, _bus, projects, engine = _make_env(tmp_path)
    pid = await _run_mock_to_step4(engine, projects)

    # Inject duplicate module_id, duplicate req_id, engine blacklist terms in BOTH skeleton & reqs,
    # placeholder token, broken module_id ref, and empty acceptance_criteria
    l1 = engine.get_state(pid)
    l1.skeleton.pitch_10s += " 使用 GDScript 和 Node2D 以及 index.html 实现"
    l1.skeleton.modules.append(
        SkeletonModule(
            module_id=l1.skeleton.modules[0].module_id,  # duplicate!
            name="重复模块",
            summary="用 CharacterBody2D 移动",
            interaction_contract="调用 requestAnimationFrame",
        )
    )
    l1.detail_pack.system_requirements.append(
        RequirementItem(
            req_id="SYS-001",  # duplicate!
            category="system",
            module_id="non_existent_mod",  # broken ref!
            title="脏需求 TBD",
            description="在 player.gd 和 CanvasRenderingContext2D 里 addEventListener",
            acceptance_criteria="",  # empty!
        )
    )
    l1.skeleton.highlight_anchors = [l1.skeleton.highlight_anchors[0]]  # only 1 anchor (<2)!
    projects.save_l1(pid, l1)

    audited = await engine.run_audit(pid)
    assert audited.audit_report.passed is False
    assert audited.stage == "STEP4_AUDIT"
    msgs = "\n".join(i.message for i in audited.audit_report.issues if i.track == "4A_rules")
    assert "重复模块编号" in msgs
    assert "重复需求编号" in msgs
    assert "模块引用未闭合" in msgs
    assert "验收标准" in msgs
    assert "亮点锚点数量" in msgs
    assert "引擎实现黑名单词" in msgs
    assert ".gd" in msgs
    assert "占位词" in msgs

    # Auto repair performs bidirectional cleaning & fixes IDs/refs/criteria/anchors
    repaired = await engine.repair_audit(pid, L1AuditRepairRequest(mode="auto_repair"))
    assert repaired.audit_report.repair_round == 1
    assert repaired.audit_report.passed is True
    assert repaired.stage == "STEP5_REVIEW"
    assert len({m.module_id for m in repaired.skeleton.modules}) == len(repaired.skeleton.modules)
    all_reqs = (
        repaired.detail_pack.system_requirements
        + repaired.detail_pack.scene_requirements
        + repaired.detail_pack.art_requirements
        + repaired.detail_pack.audio_requirements
    )
    assert len({r.req_id for r in all_reqs}) == len(all_reqs)
    assert all(r.acceptance_criteria.strip() for r in all_reqs)
    assert 2 <= len(repaired.skeleton.highlight_anchors) <= 4
    combined_text = repaired.skeleton.pitch_10s + " " + " ".join(
        m.summary + " " + m.interaction_contract for m in repaired.skeleton.modules
    ) + " " + " ".join(r.title + " " + r.description for r in all_reqs)
    for bad in ENGINE_BLACKLIST_TERMS:
        assert bad.lower() not in combined_text.lower()


async def test_4a_blocks_cross_discipline_asset_id_conflict(tmp_path: Path) -> None:
    _settings, _db, _bus, projects, engine = _make_env(tmp_path)
    pid = await _run_mock_to_step4(engine, projects)
    l1 = engine.get_state(pid)
    art_asset = next(
        aid
        for req in l1.detail_pack.art_requirements
        for aid in req.asset_ids
        if aid.strip()
    )
    audio_req = l1.detail_pack.audio_requirements[0]
    audio_req.asset_ids = list(dict.fromkeys([*audio_req.asset_ids, art_asset]))
    projects.save_l1(pid, l1)
    issues = engine._run_4a_rules(l1)
    conflict = [i for i in issues if "资产 ID 跨工种冲突" in i.message]
    assert conflict and conflict[0].severity == "blocker"
    assert art_asset in conflict[0].message
    assert "音频需求" in conflict[0].message and "美术需求" in conflict[0].message


async def test_repair_circuit_breaker_and_manual_waive_and_edit(tmp_path: Path) -> None:
    _settings, _db, _bus, projects, engine = _make_env(tmp_path)
    pid = await _run_mock_to_step4(engine, projects)

    l1 = engine.get_state(pid)
    l1.audit_report.repair_round = 2
    l1.audit_report.max_repair_rounds = 2
    l1.audit_report.passed = False
    l1.audit_report.issues = [
        AuditIssue(
            issue_id="4a_manual",
            track="4A_rules",
            severity="blocker",
            node_ref="req:SYS-001",
            message="人工模拟未收敛阻断项",
            suggestion="请人工修订或豁免",
        )
    ]
    projects.save_l1(pid, l1)

    with pytest.raises(WorkbenchError) as exc_info:
        await engine.repair_audit(pid, L1AuditRepairRequest(mode="auto_repair"))
    assert exc_info.value.envelope.code == "L1_AUDIT_BLOCKED"
    after_break = engine.get_state(pid)
    assert after_break.audit_report.circuit_broken is True

    # Manual waive resolves circuit breaker cleanly
    waived = await engine.repair_audit(
        pid,
        L1AuditRepairRequest(mode="manual_waive", waive_issue_ids=["4a_manual"]),
    )
    assert waived.audit_report.passed is True
    assert waived.audit_report.circuit_broken is False
    assert waived.stage == "STEP5_REVIEW"

    # Manual edit re-runs rules and updates field
    edited = await engine.repair_audit(
        pid,
        L1AuditRepairRequest(
            mode="manual_edit",
            manual_edits={"req:SYS-001.acceptance_criteria": "玩家点击后 0.2 秒内可见明确数值反馈。"},
        ),
    )
    assert edited.audit_report.passed is True
    sys001 = next(r for r in edited.detail_pack.system_requirements if r.req_id == "SYS-001")
    assert "0.2 秒" in sys001.acceptance_criteria


async def test_fix_issue_mode_reaudits_and_clears_waivers(tmp_path: Path) -> None:
    _settings, db, _bus, projects, engine = _make_env(tmp_path)
    pid = await _run_mock_to_step4(engine, projects)
    l1 = engine.get_state(pid)
    l1.stage = "STEP4_AUDIT"
    l1.audit_report.passed = False
    l1.audit_report.circuit_broken = False
    l1.audit_report.issues = [
        AuditIssue(
            issue_id="4b_1",
            track="4B_experience",
            severity="blocker",
            node_ref="experience",
            message="旧问题",
            suggestion="请按建议修复",
            waived=False,
        ),
        AuditIssue(
            issue_id="4b_2",
            track="4B_experience",
            severity="warning",
            node_ref="experience",
            message="建议项",
            suggestion="可选优化",
            waived=True,
        ),
    ]
    projects.save_l1(pid, l1)

    with pytest.raises(WorkbenchError) as exc_info:
        await engine.repair_audit(pid, L1AuditRepairRequest(mode="fix_issue", issue_ids=[]))
    assert exc_info.value.envelope.code == "VALIDATION_ERROR"

    with pytest.raises(WorkbenchError) as missing_info:
        await engine.repair_audit(
            pid, L1AuditRepairRequest(mode="fix_issue", issue_ids=["4b_missing"])
        )
    assert missing_info.value.envelope.code == "VALIDATION_ERROR"

    fixed = await engine.repair_audit(
        pid, L1AuditRepairRequest(mode="fix_issue", issue_ids=["4b_1"])
    )
    assert fixed.audit_report.passed is True
    assert fixed.stage == "STEP5_REVIEW"
    # Only the targeted issue is removed; other issue cards stay untouched.
    assert [issue.issue_id for issue in fixed.audit_report.issues] == ["4b_2"]
    assert fixed.audit_report.issues[0].waived is True
    kinds = [event["kind"] for event in db.list_events(pid, limit=20)]
    assert "l1_audit_issue_fixed" in kinds


async def test_fix_issue_real_mode_applies_llm_patch(tmp_path: Path) -> None:
    fake_llm = FakeLLMClient()
    _settings, db, _bus, projects, engine = _make_env(tmp_path, llm_client=fake_llm)
    pid = await _run_mock_to_step4(engine, projects)
    with db.write() as conn:
        conn.execute(
            "UPDATE projects SET execution_mode = 'real' WHERE project_id = ?",
            (pid,),
        )
    l1 = engine.get_state(pid)
    req_id = l1.detail_pack.system_requirements[0].req_id
    fixed_skeleton = l1.skeleton.model_dump(mode="json")
    fixed_skeleton["pitch_10s"] = "修复后的十秒卖点：一键修复。"
    fixed_skeleton["design_decisions"] = list(fixed_skeleton["design_decisions"]) + [
        "按体检建议补充新裁决。"
    ]

    def arch_handler(
        schema: type[BaseModel], _sys: str, _usr: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        assert schema.__name__ == "_IssueFixLLMOutput"
        return (
            {
                "summary": "按建议补充了卖点、文案与需求描述。",
                "skeleton": fixed_skeleton,
                "narration_briefing": "修复后的旁白简报。",
                "ui_hints": [{"location": "选择台", "text": "修复文案", "note": "中性提示"}],
                "restatements": [
                    {
                        "discipline": "narrative",
                        "label": "叙事",
                        "understanding": "修复后的叙事复述。",
                        "key_risks": ["保持连续选择"],
                    }
                ],
                "requirement_updates": [
                    {"req_id": req_id, "description": "修复后的需求描述。"}
                ],
                "requirement_additions": [],
            },
            {"model_id": "fake-arch", "family": "fam_arch"},
        )

    fake_llm.handlers = {
        "architect": arch_handler,
    }
    l1.stage = "STEP4_AUDIT"
    l1.audit_report.passed = False
    l1.audit_report.issues = [
        AuditIssue(
            issue_id="4b_1",
            track="4B_experience",
            severity="blocker",
            node_ref="experience",
            message="存在体验问题",
            suggestion="请按建议补齐卖点与描述",
        )
    ]
    projects.save_l1(pid, l1)

    fixed = await engine.repair_audit(
        pid, L1AuditRepairRequest(mode="fix_issue", issue_ids=["4b_1"])
    )
    assert fixed.skeleton.pitch_10s == "修复后的十秒卖点：一键修复。"
    assert fixed.skeleton.version == l1.skeleton.version
    assert fixed.skeleton.frozen is True
    assert fixed.detail_pack.copywriting.narration_briefing == "修复后的旁白简报。"
    assert fixed.detail_pack.copywriting.ui_hints[0]["text"] == "修复文案"
    narrative = next(
        r for r in fixed.detail_pack.restatements if r.discipline == "narrative"
    )
    assert narrative.understanding == "修复后的叙事复述。"
    updated_req = next(
        r for r in fixed.detail_pack.system_requirements if r.req_id == req_id
    )
    assert updated_req.description == "修复后的需求描述。"
    assert "按体检建议补充新裁决" in fixed.detail_pack.master_plan_markdown
    assert fixed.audit_report.passed is True
    assert fixed.stage == "STEP5_REVIEW"
    called = {(c["slot"], c["schema"]) for c in fake_llm.calls}
    assert ("architect", "_IssueFixLLMOutput") in called
    assert not any(call["schema"] == "_ExperienceAuditLLMOutput" for call in fake_llm.calls)


async def test_real_mode_invokes_exact_slots_and_never_falls_back_on_error(tmp_path: Path) -> None:
    def fast_handler(schema: type[BaseModel], _sys: str, _usr: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            {
                "mode": "refine",
                "session_duration": "3 分钟",
                "art_style_lock": "极简暖金线条",
                "reference_works": ["空洞骑士"],
                "taboos": [],
                "summary": "真实模型完成定界分析",
            },
            {"model_id": "fake-fast", "family": "fam_fast"},
        )

    def creative_handler(schema: type[BaseModel], _sys: str, _usr: str) -> tuple[dict[str, Any], dict[str, Any]]:
        if schema.__name__ == "_DealCardsLLMOutput":
            return (
                {
                    "cards": [
                        {
                            "title": "精准弹反连击",
                            "concrete_action": "在预警闪光瞬间按下格挡触发反击波。",
                            "tradeoff_cost": "失误会损失一格护盾。",
                            "contrast_hook": "极简一键操作带来刀尖起舞爽感。",
                            "tier": "green",
                            "downscale_fix": "",
                        },
                        {
                            "title": "百人实时公会战",
                            "concrete_action": "跨服百人同屏竞技。",
                            "tradeoff_cost": "超预算。",
                            "contrast_hook": "体量严重失配。",
                            "tier": "red",
                            "downscale_fix": "",
                        },
                    ]
                },
                {"model_id": "fake-creative", "family": "fam_creative"},
            )
        if schema.__name__ == "_SeatReviewLLMOutput":
            return (
                {
                    "tickets": [
                        {
                            "severity": "minor",
                            "target_module_id": "mod_core",
                            "issue": "需要清晰的起手提示。",
                            "suggestion": "增加首次引导闪光。",
                            "is_cross_conflict": False,
                        }
                    ]
                },
                {"model_id": "fake-creative", "family": "fam_creative"},
            )
        return ({"pairs": [], "fusion_summary": "融合良好"}, {"model_id": "fake-creative", "family": "fam_creative"})

    def arch_handler(schema: type[BaseModel], _sys: str, _usr: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            {
                "pitch_10s": "十秒上手的一键节奏弹反决斗。",
                "experience_beats": [
                    {"beat_index": 1, "stage_label": "开局", "player_action": "进场", "system_feedback": "闪光提示", "emotion_goal": "专注"},
                    {"beat_index": 2, "stage_label": "循环", "player_action": "弹反", "system_feedback": "音阶上扬", "emotion_goal": "顺畅"},
                    {"beat_index": 3, "stage_label": "高潮", "player_action": "连反", "system_feedback": "暖金爆发", "emotion_goal": "亢奋"},
                    {"beat_index": 4, "stage_label": "结算", "player_action": "重开", "system_feedback": "战绩评语", "emotion_goal": "期待"},
                ],
                "modules": [
                    {"module_id": "mod_core", "name": "核心弹反", "summary": "判定时机", "interaction_contract": "广播命中", "depends_on": []},
                    {"module_id": "mod_stage", "name": "视觉舞台", "summary": "渲染反馈", "interaction_contract": "消费命中", "depends_on": ["mod_core"]},
                ],
                "highlight_anchors": [
                    {"anchor_id": "a1", "title": "弹反手感", "kind": "core_loop", "description": "核心爽点", "related_module_ids": ["mod_core"], "player_check_hint": "反馈是否脆爽？"},
                    {"anchor_id": "a2", "title": "视觉辨识", "kind": "visual_tone", "description": "暖金对比", "related_module_ids": ["mod_stage"], "player_check_hint": "闪光是否好认？"},
                ],
                "design_decisions": ["保持短局节奏。"],
            },
            {"model_id": "fake-arch", "family": "fam_arch"},
        )

    def sys_handler(_schema: type[BaseModel], _sys: str, _usr: str) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            {
                "system_requirements": [
                    {
                        "req_id": "SYS-R1",
                        "category": "system",
                        "module_id": "mod_core",
                        "title": "弹反时机判定",
                        "description": "按输入窗口判成功或失败。",
                        "acceptance_strength": "hard_constraint",
                        "acceptance_criteria": "窗口内触发必定判定成功。",
                        "asset_ids": [],
                    }
                ],
                "system_restatement": {
                    "discipline": "system",
                    "label": "程序理解",
                    "understanding": "单一输入窗口驱动状态。",
                    "key_risks": ["边界误差"],
                },
                "numeric_constants": [
                    {
                        "name": "PARRY_WINDOW_SEC",
                        "value": "0.5",
                        "unit": "s",
                    }
                ],
            },
            {"model_id": "fake-sys", "family": "fam_alpha"},
        )

    seen_content_prompts: list[str] = []
    seen_qa_prompts: list[str] = []

    def content_handler(_schema: type[BaseModel], _sys: str, _usr: str) -> tuple[dict[str, Any], dict[str, Any]]:
        seen_content_prompts.append(_usr)
        return (
            {
                "scene_requirements": [
                    {
                        "req_id": "SCN-R1",
                        "category": "scene",
                        "module_id": "mod_stage",
                        "title": "对决场景",
                        "description": "中央对称对决舞台。",
                        "acceptance_strength": "hard_constraint",
                        "acceptance_criteria": "主体清晰无遮挡。",
                        "asset_ids": ["svg_arena"],
                    }
                ],
                "art_requirements": [
                    {
                        "req_id": "ART-R1",
                        "category": "art",
                        "module_id": "mod_stage",
                        "title": "角色剪影",
                        "description": "高对比暖金剪影。",
                        "acceptance_strength": "hard_constraint",
                        "acceptance_criteria": "背景分离度高。",
                        "asset_ids": ["svg_hero"],
                    }
                ],
                "audio_requirements": [
                    {
                        "req_id": "AUD-R1",
                        "category": "audio",
                        "module_id": "mod_core",
                        "title": "清脆弹反音",
                        "description": "金属质感短促回响。",
                        "acceptance_strength": "hard_constraint",
                        "acceptance_criteria": "可清晰播放无破音。",
                        "asset_ids": ["wav_parry"],
                    }
                ],
                "copywriting": {
                    "character_roster": [{"role": "主角", "name": "守灯人", "tone": "沉稳"}],
                    "scene_dialogues": [{"scene": "开局", "speaker": "守灯人", "line": "稳住呼吸。"}],
                    "narration_briefing": "在闪光瞬间完成反击。",
                    "ui_hints": [{"key": "start_cta", "text": "开始"}],
                    "interaction_copy": [
                        {"key": "start_cta", "text": "开始", "context": "开局提示"}
                    ],
                },
                "art_restatement": {"discipline": "art", "label": "美术理解", "understanding": "暖金高对比。", "key_risks": []},
                "audio_restatement": {"discipline": "audio", "label": "音频理解", "understanding": "脆爽短音。", "key_risks": []},
                "narrative_restatement": {"discipline": "narrative", "label": "叙事理解", "understanding": "极简短句。", "key_risks": []},
                "golden_sparks": [],
            },
            {"model_id": "fake-content", "family": "fam_beta"},
        )

    def qa_handler(_schema: type[BaseModel], _sys: str, _usr: str) -> tuple[dict[str, Any], dict[str, Any]]:
        seen_qa_prompts.append(_usr)
        return (
            {"experience_summary": "独立审校通过，节奏清晰。", "issues": []},
            {"model_id": "fake-qa", "family": "fam_gamma"},
        )

    fake_llm = FakeLLMClient(
        handlers={
            "fast_utility": fast_handler,
            "creative_review": creative_handler,
            "architect": arch_handler,
            "system_code": sys_handler,
            "content_design": content_handler,
            "independent_qa": qa_handler,
        }
    )
    _settings, _db, _bus, projects, engine = _make_env(tmp_path, llm_client=fake_llm)
    ov = projects.create_project(
        ProjectCreateRequest(
            project_name="瞬光弹反",
            idea_text="一键节奏弹反决斗。",
            execution_mode="real",
            time_budget_minutes=20.0,
        )
    )
    pid = ov.project_id

    await engine.confirm_boundary(pid, L1BoundaryRequest(mode="refine"))
    for p in ("gameplay", "narrative", "art", "audio"):
        st = await engine.deal_cards(pid, L1DealRequest(pillar=p))
        assert len(st.pillars[p].eliminated_cards) == 1  # red filtered by 0-token filter
        engine.lock_pillar(pid, L1LockPillarRequest(pillar=p, card_ids=[st.pillars[p].dealt_cards[0].card_id]))
    await engine.draft_skeleton(pid)
    await engine.run_roundtable_review(pid)
    await engine.merge_skeleton(pid)
    await engine.fill_details(pid)
    audited = await engine.run_audit(pid)
    assert audited.audit_report.passed is True

    slots_called = [c["slot"] for c in fake_llm.calls]
    assert "fast_utility" in slots_called
    assert "creative_review" in slots_called
    assert "architect" in slots_called
    assert "system_code" in slots_called
    assert "content_design" in slots_called
    qa_calls = [c for c in fake_llm.calls if c["slot"] == "independent_qa"]
    assert len(qa_calls) == 1
    assert set(qa_calls[0]["avoid_model_ids"]) == {
        "fake-arch", "fake-creative", "fake-sys", "fake-content"
    }
    # Step 3 must run system -> scene -> copywriter as sequential dependent stages.
    schema_positions = {
        c["schema"]: idx for idx, c in enumerate(fake_llm.calls)
        if c["schema"] in {"_SystemDetailLLMOutput", "_SceneDetailLLMOutput", "_CopywritingLLMOutput"}
    }
    assert (
        schema_positions["_SystemDetailLLMOutput"]
        < schema_positions["_SceneDetailLLMOutput"]
        < schema_positions["_CopywritingLLMOutput"]
    )
    assert len(seen_content_prompts) == 2
    # Scene detail prompt consumes the system requirements output.
    assert "弹反时机判定" in seen_content_prompts[0]
    assert "系统规则详设" in seen_content_prompts[0]
    # Copywriter prompt reads the whole plan (system + scene/art/audio requirements).
    assert "弹反时机判定" in seen_content_prompts[1]
    assert "对决场景" in seen_content_prompts[1]
    assert "清脆弹反音" in seen_content_prompts[1]
    # Step 4B audit receives full requirement tables, not just counts.
    assert seen_qa_prompts
    assert "SYS-R1" in seen_qa_prompts[0] and "弹反时机判定" in seen_qa_prompts[0]
    assert "SCN-R1" in seen_qa_prompts[0] and "对决场景" in seen_qa_prompts[0]
    assert "ART-R1" in seen_qa_prompts[0] and "AUD-R1" in seen_qa_prompts[0]
    # Frozen L1 tables: interaction copy + numeric constants reach the audit state.
    assert any(
        item.get("key") == "start_cta" and item.get("text") == "开始"
        for item in audited.detail_pack.copywriting.interaction_copy
    )
    assert any(
        item.get("name") == "PARRY_WINDOW_SEC"
        for item in audited.detail_pack.numeric_constants
    )

    # Now test NO silent fallback on WorkbenchError in real mode!
    failing_llm = FakeLLMClient(
        fail_slots={
            "fast_utility": WorkbenchError("MODEL_UNAVAILABLE", layer="llm", meaning="模拟上游模型不可用"),
        }
    )
    _s2, _db2, _bus2, projects2, engine2 = _make_env(tmp_path / "fail_case", llm_client=failing_llm)
    ov2 = projects2.create_project(
        ProjectCreateRequest(
            project_name="真实报错测试",
            idea_text="验证真实模式下失败绝不静默回退模板。",
            execution_mode="real",
        )
    )
    with pytest.raises(WorkbenchError) as exc_info:
        await engine2.confirm_boundary(ov2.project_id, L1BoundaryRequest(mode="diverge"))
    assert exc_info.value.envelope.code == "MODEL_UNAVAILABLE"

    # Stage must NOT have advanced, and attention_items must record the model_failure
    state_after = engine2.get_state(ov2.project_id)
    assert state_after.stage == "STEP0_BOUNDARY"
    overview_after = projects2.get_overview(ov2.project_id)
    assert any(a.kind == "model_failure" and a.payload.get("slot") == "fast_utility" for a in overview_after.attention_items)


async def test_two_focus_pillars_prefetch_skip_extend_and_upstream_inheritance(tmp_path: Path) -> None:
    import asyncio

    _settings, _db, _bus, projects, engine = _make_env(tmp_path)
    ov = projects.create_project(
        ProjectCreateRequest(
            project_name="霓虹拆弹局",
            idea_text="雨夜复古拆弹模拟，每剪断一根线都会改写街区回忆。",
            execution_mode="mock",
            time_budget_minutes=30.0,
        )
    )
    pid = ov.project_id

    # Step 0 with ONLY 2 focus pillars (not padded to 4)
    s0 = await engine.confirm_boundary(
        pid,
        L1BoundaryRequest(
            mode="diverge",
            session_duration="3-5 分钟",
            pillar_order=["gameplay", "narrative"],
            time_budget_minutes=30.0,
        ),
    )
    assert s0.hard_constraints.pillar_order == ["gameplay", "narrative"]

    # Roll 1: 6 diverge cards (5 regular + 1 wildcard), 1 red filtered out, background prefetch scheduled
    s1 = await engine.deal_cards(pid, L1DealRequest(pillar="gameplay"))
    gp = s1.pillars["gameplay"]
    assert len(gp.dealt_cards) == 6
    assert sum(1 for c in gp.dealt_cards if c.is_wildcard) == 1
    assert len(gp.seen_angles) == 6
    assert gp.reroll_count == 0

    # Let silent background prefetch complete
    for _ in range(20):
        st_check = engine.get_state(pid)
        if st_check.pillars["gameplay"].prefetch_ready:
            break
        await asyncio.sleep(0.02)
    assert engine.get_state(pid).pillars["gameplay"].prefetch_ready is True

    # Roll 2 hits prefetch cache with fresh unseen angles
    first_angles = set(gp.seen_angles)
    s1_r2 = await engine.deal_cards(pid, L1DealRequest(pillar="gameplay", redraw=True))
    gp2 = s1_r2.pillars["gameplay"]
    assert gp2.reroll_count == 1
    assert len(gp2.seen_angles) == 12
    assert len(set(gp2.seen_angles) - first_angles) == 6

    # Fuse 2 gameplay cards with explicit primary_card_id and lock
    c_main = gp2.dealt_cards[0]
    c_sub = gp2.dealt_cards[1]
    engine.update_tray(pid, L1TrayUpdateRequest(pillar="gameplay", card_ids=[c_main.card_id, c_sub.card_id]))
    fused = await engine.fuse_tray(
        pid, L1FuseRequest(pillar="gameplay", primary_card_id=c_sub.card_id)
    )
    assert fused.pillars["gameplay"].primary_card_id == c_sub.card_id
    assert c_sub.title in fused.pillars["gameplay"].fusion_summary

    locked_gp = engine.lock_pillar(
        pid,
        L1LockPillarRequest(
            pillar="gameplay",
            card_ids=[c_main.card_id, c_sub.card_id],
            primary_card_id=c_sub.card_id,
        ),
    )
    assert locked_gp.stage == "STEP1_IDEATION"
    assert locked_gp.current_pillar_index == 1

    # Pillar 2 (narrative) MUST inherit Pillar 1's locked gameplay cards
    s_nar = await engine.deal_cards(pid, L1DealRequest(pillar="narrative"))
    nar_cards = s_nar.pillars["narrative"].dealt_cards
    assert len(nar_cards) == 6
    assert any(c_main.title in c.concrete_action or c_sub.title in c.concrete_action for c in nar_cards)

    # Lock narrative with "+ 顺延加选" -> next_pillar="art"
    locked_nar = engine.lock_pillar(
        pid,
        L1LockPillarRequest(
            pillar="narrative",
            card_ids=[nar_cards[0].card_id],
            next_pillar="art",
        ),
    )
    assert locked_nar.hard_constraints.pillar_order == ["gameplay", "narrative", "art"]
    assert locked_nar.stage == "STEP1_IDEATION"
    assert locked_nar.current_pillar_index == 2

    # Skip "art" -> advances cleanly to STEP2_SKELETON; unselected "audio" & skipped "art" noted
    skipped_art = engine.lock_pillar(
        pid, L1LockPillarRequest(pillar="art", skip=True)
    )
    assert skipped_art.pillars["art"].skipped is True
    assert skipped_art.stage == "STEP2_SKELETON"

    drafted = await engine.draft_skeleton(pid)
    assert drafted.skeleton.version == "v0"
    assert any("自动直出" in d for d in drafted.skeleton.design_decisions)


async def test_real_mode_multi_flash_parallel_dealing_and_upstream_prompt(tmp_path: Path) -> None:
    from types import SimpleNamespace

    flash_entries = [
        SimpleNamespace(model_id="flash_a", display_name="Gemini Flash", family="gemini", speed_tier=5),
        SimpleNamespace(model_id="flash_b", display_name="GPT-4o Mini", family="openai", speed_tier=5),
        SimpleNamespace(model_id="flash_c", display_name="Claude Haiku", family="anthropic", speed_tier=4),
    ]

    class ParallelFlashFakeLLM:
        def __init__(self) -> None:
            self.entry_calls: list[dict[str, Any]] = []

        def list_fast_flash_models(self, slot: str = "creative_review", max_models: int = 6) -> list[Any]:
            return flash_entries[:max_models]

        async def invoke_structured(
            self, slot: str, schema: type[T], system_prompt: str, user_prompt: str, **kwargs: Any
        ) -> tuple[T, dict[str, Any]]:
            if schema.__name__ == "_BoundaryLLMOutput":
                return schema.model_validate({"mode": "diverge", "session_duration": "3 分钟", "summary": "定界ok"}), {"model": "flash_a"}
            raise AssertionError(f"Unexpected invoke_structured: {schema.__name__}")

        async def invoke_structured_with_entry(
            self, entry: Any, slot: str, schema: type[T], system_prompt: str, user_prompt: str, **kwargs: Any
        ) -> tuple[T, dict[str, Any]]:
            self.entry_calls.append({"model_id": entry.model_id, "user_prompt": user_prompt})
            idx = len(self.entry_calls)
            payload = {
                "title": f"快闪方案-{entry.model_id}-{idx}",
                "concrete_action": f"由 {entry.display_name} 生成的特色动作 #{idx}",
                "tradeoff_cost": "节奏紧张需取舍",
                "contrast_hook": "极简规则高反差体验",
                "tier": "green",
                "downscale_fix": "",
            }
            return schema.model_validate(payload), {"model": entry.display_name, "model_id": entry.model_id}

    fake = ParallelFlashFakeLLM()
    _settings, _db, _bus, projects, engine = _make_env(tmp_path, llm_client=fake)
    ov = projects.create_project(
        ProjectCreateRequest(
            project_name="极速并发桌",
            idea_text="测试多 Flash 模型并发发牌与上游承接。",
            execution_mode="real",
        )
    )
    pid = ov.project_id
    await engine.confirm_boundary(
        pid, L1BoundaryRequest(mode="diverge", pillar_order=["gameplay", "narrative"])
    )

    # Clear background prefetch task before asserting call counts cleanly
    s1 = await engine.deal_cards(pid, L1DealRequest(pillar="gameplay"))
    engine._clear_prefetch(pid)
    gp_cards = s1.pillars["gameplay"].dealt_cards
    assert len(gp_cards) == 6
    assert {c.source_model for c in gp_cards} == {"Gemini Flash", "GPT-4o Mini", "Claude Haiku"}

    # Lock gameplay card 0, then deal narrative and verify upstream gameplay card is injected into EVERY narrative prompt
    picked_gp = gp_cards[0]
    engine.lock_pillar(pid, L1LockPillarRequest(pillar="gameplay", card_ids=[picked_gp.card_id]))
    before_nar = len(fake.entry_calls)
    s2 = await engine.deal_cards(pid, L1DealRequest(pillar="narrative"))
    engine._clear_prefetch(pid)
    nar_calls = fake.entry_calls[before_nar : before_nar + 6]
    assert len(nar_calls) == 6
    assert len(s2.pillars["narrative"].dealt_cards) == 6
    for call in nar_calls:
        assert picked_gp.title in call["user_prompt"]
        assert picked_gp.concrete_action in call["user_prompt"]

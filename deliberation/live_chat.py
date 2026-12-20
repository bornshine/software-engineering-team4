from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from .plain_language import build_reader_payload, humanize_text, short_text

LiveEmitter = Callable[[Dict[str, Any]], None]

SPEAKER_META: Dict[str, Dict[str, str]] = {
    "lead_designer": {"name": "主策划", "suit": "★"},
    "card_pool:0": {"name": "发牌手 A", "suit": "✦"},
    "card_pool:1": {"name": "发牌手 B", "suit": "◆"},
    "card_pool:2": {"name": "发牌手 C", "suit": "◈"},
    "feasibility_and_fusion_judge": {"name": "融合判官", "suit": "⚖"},
    "reviewer:commercial_player": {"name": "玩家视角", "suit": "◎"},
    "reviewer:narrative": {"name": "叙事策划", "suit": "✦"},
    "reviewer:tech": {"name": "程序评估", "suit": "⬡"},
    "reviewer:art": {"name": "美术评估", "suit": "◈"},
    "conflict_triage": {"name": "分歧归类", "suit": "❖"},
    "specialist:system": {"name": "系统专家", "suit": "⬡"},
    "specialist:narrative": {"name": "叙事专家", "suit": "✦"},
    "specialist:art": {"name": "美术专家", "suit": "◈"},
    "specialist:audio": {"name": "音频专家", "suit": "♪"},
    "post_write_auditor": {"name": "体检员", "suit": "⚑"},
}

PILLAR_ZH: Dict[str, str] = {
    "gameplay": "玩法",
    "narrative": "叙事",
    "art": "美术",
    "audio": "音频",
}


def short_model_name(raw: Any) -> str:
    if hasattr(raw, "model"):
        model = str(getattr(raw, "model") or "")
    else:
        model = str(raw or "")
    if not model or model.startswith("mock"):
        return "演示引擎"
    return model.split("/")[-1]


def safe_emit(
    emit: Optional[LiveEmitter],
    role_key: str,
    adapter_or_model: Any = "",
    *,
    kind: str = "message",
    step: str = "",
    text: str = "",
    tag: str = "",
    speaker_name: Optional[str] = None,
) -> None:
    if emit is None:
        return
    meta = SPEAKER_META.get(role_key, {"name": role_key, "suit": "✦"})
    try:
        emit(
            {
                "kind": kind,
                "step": step,
                "speaker_key": role_key,
                "speaker_name": speaker_name or meta["name"],
                "suit": meta["suit"],
                "model": short_model_name(adapter_or_model),
                "text": text,
                "tag": tag,
            }
        )
    except Exception:
        pass


def synthesize_discussion_from_session(session: Any) -> List[Dict[str, Any]]:
    """当历史项目缺少实时聊天记录时，从会话真实产物还原「AI 圆桌群聊」脚本以供复现播放。"""
    msgs: List[Dict[str, Any]] = []
    reader = build_reader_payload(session)

    def _add(
        role_key: str,
        step: str,
        text: str,
        *,
        kind: str = "message",
        tag: str = "",
        model: str = "",
        limit: int = 1200,
    ) -> None:
        meta = SPEAKER_META.get(role_key, {"name": role_key, "suit": "✦"})
        msgs.append(
            {
                "id": f"replay-{len(msgs) + 1}",
                "kind": kind,
                "step": step,
                "speaker_key": role_key,
                "speaker_name": meta["name"],
                "suit": meta["suit"],
                "model": model,
                "text": short_text(humanize_text(text, reader=reader), limit),
                "tag": tag,
            }
        )

    if session.boundary is not None:
        b = session.boundary
        pillars = " > ".join(PILLAR_ZH.get(p, p) for p in b.lead_pillars)
        _add(
            "lead_designer",
            "step0",
            f"各位就位，项目「{session.project_name or b.project_id}」核心想法：{b.seed_idea}。我们先按「{pillars}」顺序推进。",
            tag="开题立项",
        )

    for ps in session.pillar_states or []:
        p_zh = PILLAR_ZH.get(ps.pillar, ps.pillar)
        alive = [c for c in ps.cards if not c.destroyed_by_guard]
        if alive:
            titles = "、".join(f"《{c.title}》" for c in alive[:4])
            _add("card_pool:0", "step1", f"针对「{p_zh}」维度头脑风暴了一批方向：{titles} 等 {len(alive)} 张灵感卡。", tag=f"{p_zh}发牌")
        if ps.locked and ps.locked_summary:
            _add("feasibility_and_fusion_judge", "step1", f"「{p_zh}」方向已拍板定调：{ps.locked_summary}", tag=f"{p_zh}定调")

    s2 = session.step2
    sk_for_brief = s2.current_skeleton or s2.frozen_skeleton
    brief = sk_for_brief.pillar_brief if sk_for_brief else None
    if brief and brief.statements:
        lead_p = PILLAR_ZH.get(brief.pillar, brief.pillar)
        _add(
            f"specialist:{brief.pillar}" if f"specialist:{brief.pillar}" in SPEAKER_META else "lead_designer",
            "step2",
            f"开局定调备忘（{lead_p}）：" + "；".join(brief.statements[:3]),
            tag="定调声明",
        )
    if s2.current_skeleton is not None:
        sk = s2.current_skeleton
        n_scenes = sum(len(r.leaves) for r in sk.world_regions)
        _add(
            "lead_designer",
            "step2",
            f"我已起草整体大纲 {sk.version}：规划 {len(sk.systems)} 个核心系统、{n_scenes} 个关键场景。{sk.core_loop_overview}",
            tag="方案草案",
        )
    for sub in s2.submissions or []:
        r_key = f"reviewer:{sub.reviewer_role}"
        if sub.verdict == "PASS" or not sub.proposals:
            _add(r_key, "step2", "我看完草案了，这部分设计合理，边界清晰，没问题 PASS！", tag="PASS")
        else:
            p0 = sub.proposals[0]
            _add(
                r_key,
                "step2",
                f"我提了 {len(sub.proposals)} 条意见。第一条：{p0.failure_reason} 建议改成：{p0.proposed_alternative}",
                tag="必须解决" if p0.severity == "HARD_CONSTRAINT" else "优化建议",
            )
    for conf in s2.pile_b_conflicts or []:
        if conf.final_decision:
            _add("lead_designer", "step2", f"关于跨组观点分歧已收敛裁决：{conf.final_decision}", tag="分歧收敛")
    if s2.diff_reviews:
        last_diff = s2.diff_reviews[-1]
        ok_cnt = sum(1 for v in last_diff.reviewer_verdicts.values() if v == "OK")
        _add("lead_designer", "step2", f"方案已合稿更新至 {last_diff.to_version}，复核 {ok_cnt}/{len(last_diff.reviewer_verdicts)} 位评委全部确认通过。", tag="大纲锁定")

    s3 = session.step3
    for disc in ("system", "narrative", "art", "audio"):
        echo = (s3.understanding_echoes or {}).get(disc)
        if echo and echo.summary:
            _add(f"specialist:{disc}", "step3", f"详设对齐复述：{echo.summary}", tag="方案理解")

    if session.step4_reports:
        rep = session.step4_reports[-1]
        _add(
            "post_write_auditor",
            "step4",
            f"全案体检完成：{'全部通过，体验与体量受控。' if rep.passed else f'发现 {len(rep.issues)} 项待修问题。'} {rep.auditor_notes}",
            tag="体检通过" if rep.passed else "待修复",
        )

    return msgs

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .adapters.base import AdapterRegistry, build_adapter_registry
from .delta_rfc import apply_tier_a_local_delta, bump_spec_version, compute_deterministic_diff_summary
from .runtime_config import load_angle_deck
from .schemas import (
    CanonFactEntry,
    DeliberationError,
    DeliberationSession,
    DeliberationStage,
    DeltaRfcInput,
    FusionCheckResult,
    PillarIdeationState,
    PillarName,
    Step0FormInput,
    Step4AuditReport,
)
from .state_store import DeliberationStateStore, utc_now_iso
from .step0_boundary import ALL_PILLARS, run_step0_boundary
from .step1_ideation import draw_and_screen_pillar_cards, run_step1_fusion_check, run_step1_tray_fusion_check
from .step2_skeleton import (
    decide_pile_a_item,
    draft_skeleton_and_run_roundtable,
    merge_and_verify_skeleton,
    resolve_pile_b_conflict,
)
from .step3_tree_fill import generate_whole_table_echoes, run_step3_tree_fill, tree_reduce
from .step4_auditor import run_step4_audit
from .step5_handoff import build_director_review_summary, freeze_handoff_bundle


def _default_canon_for_project(project_id: str, seed_idea: str) -> List[CanonFactEntry]:
    blob = f"{project_id} {seed_idea}".lower()
    if any(k in blob for k in ("女儿国", "子母河", "西游", "nverguo", "xiyou")):
        return [
            CanonFactEntry(
                canon_id="CANON-CHAR-01",
                category="character",
                name="女儿国主",
                immutable_facts=["深知外来取经人身份异常，但选择以朝堂礼法博弈试探而非直接羁押。"],
            ),
            CanonFactEntry(
                canon_id="CANON-CHAR-02",
                category="character",
                name="太师",
                immutable_facts=["旧礼法秩序维护者，对一切外来变量持高度审慎与排斥态度。"],
            ),
            CanonFactEntry(
                canon_id="CANON-LOC-01",
                category="location",
                name="子母河",
                immutable_facts=["河水在本作中兼具生理异变与心证显相双重象征，唯有真品落胎泉可逆转。"],
            ),
            CanonFactEntry(
                canon_id="CANON-RULE-01",
                category="world_rule",
                name="因果印记不可隐藏原则",
                immutable_facts=["因果印记阶段升至 3 阶满溢时必然触发朝堂显相，不存在永久白嫖隐瞒解法。"],
            ),
        ]
    return [
        CanonFactEntry(
            canon_id="CANON-CORE-01",
            category="world_rule",
            name="核心代价守恒",
            immutable_facts=[f"围绕「{seed_idea[:32]}」，任何高收益捷径必伴随不可逆的可观测代价。"],
        )
    ]


class DeliberationEngine:
    """
    第一层（讨论层 v2.1）总控引擎：
    - 统一编排 Step 0 ~ Step 5 与 Delta RFC 状态迁移；
    - 严守人类导演审美与路线主权（Step 1 挑牌、Step 2 A/B 拍板、Step 5 终审签字绝不自动跳过）；
    - 所有写操作线程安全并原子落盘至 .deliberation/。
    """

    def __init__(
        self,
        config: Dict[str, Any],
        *,
        base_dir: Path,
        force_mock: bool = False,
    ) -> None:
        self.config = config
        self.base_dir = base_dir.resolve()
        state_root = self._resolve_path(config.get("state_root", ".deliberation/"))
        memory_root = self._resolve_path(config.get("memory_root", ".deliberation/memory/"))
        self.handoff_root = self._resolve_path(config.get("handoff_root", "handoff/"))
        deck_path = self._resolve_path(config.get("angle_deck_path", "data/angle_cards.yaml"))

        self.registry: AdapterRegistry = build_adapter_registry(
            config,
            force_mock=force_mock,
            settings_path=state_root / "_runtime_settings.json",
        )
        self.store = DeliberationStateStore(state_root, memory_root)
        self.regular_angles, self.wildcard_angles = load_angle_deck(deck_path)
        self._lock = threading.RLock()
        self._pending_delta_reasons: Dict[str, Dict[str, str]] = {}
        self._orch_registry = self._init_orchestrator_worker_registry(force_mock=force_mock)

    def _init_orchestrator_worker_registry(self, *, force_mock: bool = False) -> Any:
        """可选挂载第二层编排器 Worker 热插拔注册表，实现独立「模型配置」专页双层统一管理。"""
        try:
            import yaml as _yaml
            from orchestrator.workers.registry import WorkerRegistry

            orch_cfg_path = self.base_dir / "orchestrator_runtime.yaml"
            orch_cfg = (
                _yaml.safe_load(orch_cfg_path.read_text(encoding="utf-8")) or {}
                if orch_cfg_path.exists()
                else {}
            )
            if "orchestrator_state_root" in self.config:
                orch_state_root = self._resolve_path(str(self.config["orchestrator_state_root"]))
            else:
                delib_root = self._resolve_path(self.config.get("state_root", ".deliberation/")).resolve()
                if delib_root.is_relative_to(self.base_dir):
                    orch_state_root = self._resolve_path(orch_cfg.get("state_root", ".orchestrator/"))
                else:
                    orch_state_root = delib_root.parent / ".orchestrator"
            return WorkerRegistry(
                orch_cfg,
                force_mock=force_mock,
                settings_path=orch_state_root / "_runtime_settings.json",
            )
        except Exception:
            return None

    def _resolve_path(self, raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (self.base_dir / p)

    def is_mock_mode(self) -> bool:
        return self.registry.force_mock

    def get_agent_settings(self) -> Dict[str, Any]:
        return self.registry.get_settings_snapshot()

    def update_agent_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            return self.registry.apply_settings(payload)

    def test_agent_connection(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.registry.test_connection(payload)

    def get_orchestrator_worker_settings(self) -> Dict[str, Any]:
        if self._orch_registry is None:
            raise DeliberationError("ERR_ORCHESTRATOR_UNAVAILABLE", "未检测到第二层编排器模块。")
        return self._orch_registry.get_settings_snapshot()

    def update_orchestrator_worker_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self._orch_registry is None:
            raise DeliberationError("ERR_ORCHESTRATOR_UNAVAILABLE", "未检测到第二层编排器模块。")
        with self._lock:
            return self._orch_registry.apply_settings(payload)

    def test_orchestrator_worker_connection(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self._orch_registry is None:
            raise DeliberationError("ERR_ORCHESTRATOR_UNAVAILABLE", "未检测到第二层编排器模块。")
        return self._orch_registry.test_connection(payload)

    def get_meta(self) -> Dict[str, Any]:
        return {
            "mode": "mock" if self.is_mock_mode() else "live",
            "adapters": self.registry.describe(),
            "angle_deck": {
                "regular_count": len(self.regular_angles),
                "wildcard_count": len(self.wildcard_angles),
                "regular_names": [a.name for a in self.regular_angles],
                "wildcard_names": [a.name for a in self.wildcard_angles],
            },
            "policy": self.config.get("policy", {}),
        }

    def list_projects(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for pid in self.store.list_project_ids():
            sess = self.store.load_session(pid)
            if sess:
                out.append(
                    {
                        "project_id": sess.project_id,
                        "project_name": sess.project_name or (sess.boundary.project_name if sess.boundary else "") or sess.project_id,
                        "spec_version": sess.spec_version,
                        "stage": sess.stage.value,
                        "seed_idea": sess.boundary.seed_idea if sess.boundary else "",
                        "lead_pillars": sess.boundary.lead_pillars if sess.boundary else [],
                        "updated_at": sess.updated_at,
                    }
                )
        return out

    def get_session(self, project_id: str) -> DeliberationSession:
        sess = self.store.load_session(project_id)
        if sess is None:
            raise DeliberationError("ERR_PROJECT_NOT_FOUND", f"未找到讨论层项目 '{project_id}'。")
        return sess

    # ------------------------------------------------------------------
    # Step 0 + 自动进入 Step 1A/1B（发第一柱手牌）
    # ------------------------------------------------------------------
    def create_project(self, form: Step0FormInput) -> DeliberationSession:
        with self._lock:
            boundary = run_step0_boundary(form, self.registry)
            now = utc_now_iso()
            session = DeliberationSession(
                project_id=boundary.project_id,
                project_name=boundary.project_name or boundary.project_id,
                spec_version="v1.0.0",
                stage=DeliberationStage.STEP0_BOUNDARY,
                created_at=now,
                updated_at=now,
                boundary=boundary,
                canon_entries=_default_canon_for_project(boundary.project_id, boundary.seed_idea),
            )
            self.store.append_event(
                session,
                "STEP0_BOUNDARY_LOCKED",
                payload={
                    "input_mode": boundary.input_mode,
                    "scope_tier": boundary.scope_tier,
                    "lead_pillars": boundary.lead_pillars,
                    "ideation_mode": boundary.ideation_mode,
                },
            )
            # 立即抽第一主导支柱的手牌（1A + 1B），记录已见视角避免后续轮次重复
            first_pillar = boundary.lead_pillars[0]
            p_state = draw_and_screen_pillar_cards(
                boundary,
                first_pillar,
                regular_angles=self.regular_angles,
                wildcard_angles=self.wildcard_angles,
                registry=self.registry,
                reroll_count=0,
                seen_angle_ids=[],
            )
            session.pillar_states = [p_state]
            session.active_pillar_index = 0
            session.active_draw_pillar = first_pillar
            session.draft_round = 1
            session.seen_angle_ids = [c.angle_id for c in p_state.cards if c.angle_id != "REF-00"]
            session.stage = DeliberationStage.STEP1_CARD_PICK
            self.store.append_event(
                session,
                "STEP1_CARDS_DRAWN",
                payload={
                    "pillar": first_pillar,
                    "total_drawn": len(p_state.cards),
                    "destroyed_red": p_state.destroyed_red_ids,
                },
            )
            self.store.save_session(session)
            return session

    # ------------------------------------------------------------------
    # Step 1 · 逐维顺序推进 + 同维度随机 Roll + 跨 Roll 融合区 + 上游天然承接
    # ------------------------------------------------------------------
    def _active_pillar_state(self, session: DeliberationSession) -> PillarIdeationState:
        if not session.pillar_states or session.active_pillar_index >= len(session.pillar_states):
            raise DeliberationError("ERR_STEP1_NO_ACTIVE_PILLAR", "当前没有活跃的抽卡支柱。")
        return session.pillar_states[session.active_pillar_index]

    def _ensure_active_tray(self, session: DeliberationSession, cur: PillarIdeationState) -> List[Any]:
        """兼容旧会话数据：若 cur.tray_cards 为空而 session.drafted_cards 有当前维度的牌，则自动迁入。"""
        if not cur.tray_cards and session.drafted_cards:
            migrated = [c.model_copy(deep=True) for c in session.drafted_cards if c.pillar == cur.pillar]
            if migrated:
                cur.tray_cards = migrated
        if not cur.seen_angle_ids and cur.cards:
            cur.seen_angle_ids = [c.angle_id for c in cur.cards if c.angle_id != "REF-00"]
        return cur.tray_cards

    def _build_upstream_locked_pillars(
        self,
        session: DeliberationSession,
        *,
        up_to_index: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """提取所有已锁定的前置维度（含卡片完整 pitch/core_verb/代价与约束），供下游维度天然承接。"""
        limit = session.active_pillar_index if up_to_index is None else up_to_index
        upstream: List[Dict[str, Any]] = []
        summaries: List[str] = []
        for ps in session.pillar_states[:limit]:
            if not ps.locked:
                continue
            cards = list(ps.locked_cards)
            if not cards:
                cmap = {c.card_id: c for c in ps.cards}
                ids = [x for x in [ps.selected_main_id, *ps.selected_sub_ids] if x]
                cards = [cmap[cid] for cid in ids if cid in cmap]
            constraints = list(ps.fusion_check.confirmed_constraints) if ps.fusion_check else []
            upstream.append(
                {
                    "pillar": ps.pillar,
                    "locked_summary": ps.locked_summary,
                    "locked_cards": [
                        {
                            "card_id": c.card_id,
                            "title": c.title,
                            "dimension": c.dimension,
                            "angle_name": c.angle_name,
                            "pitch": c.pitch,
                            "core_verb": c.core_verb,
                            "tension_tradeoff": c.tension_tradeoff,
                        }
                        for c in cards
                    ],
                    "constraints": constraints,
                }
            )
            if ps.locked_summary:
                summaries.append(f"{ps.pillar}:{ps.locked_summary}")
        return upstream, " | ".join(summaries)

    def _sync_session_mirror(self, session: DeliberationSession, cur: PillarIdeationState) -> None:
        """同步顶层兼容镜像字段（drafted_cards / seen_angle_ids / active_draw_pillar / tray_fusion_check）。"""
        session.active_draw_pillar = cur.pillar
        session.drafted_cards = [c.model_copy(deep=True) for c in cur.tray_cards]
        session.seen_angle_ids = list(cur.seen_angle_ids)
        session.tray_fusion_check = cur.fusion_check

    def step1_reroll(self, project_id: str) -> DeliberationSession:
        """在当前维度内随机 Roll 下一批未见视角卡片：保留本维度融合区已挑卡牌，并持续承接前置维度定调。"""
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None:
                raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
            cur = self._active_pillar_state(session)
            self._ensure_active_tray(session, cur)
            upstream_list, upstream_sum = self._build_upstream_locked_pillars(session)

            new_state = draw_and_screen_pillar_cards(
                session.boundary,
                cur.pillar,
                regular_angles=self.regular_angles,
                wildcard_angles=self.wildcard_angles,
                registry=self.registry,
                reroll_count=cur.reroll_count + 1,
                pillar_offset=session.active_pillar_index,
                upstream_pillar_summary=upstream_sum,
                upstream_locked_pillars=upstream_list,
                seen_angle_ids=cur.seen_angle_ids,
                tray_cards=cur.tray_cards,
            )
            # 保留已检验的融合结果与勾选（除非用户改动融合区内容）
            new_state.fusion_check = cur.fusion_check
            new_state.selected_main_id = cur.selected_main_id
            new_state.selected_sub_ids = list(cur.selected_sub_ids)

            session.pillar_states[session.active_pillar_index] = new_state
            session.draft_round += 1
            self._sync_session_mirror(session, new_state)
            session.stage = DeliberationStage.STEP1_CARD_PICK
            self.store.append_event(
                session,
                "STEP1_REROLLED",
                payload={"pillar": cur.pillar, "reroll_count": new_state.reroll_count, "destroyed_red": new_state.destroyed_red_ids},
            )
            self.store.save_session(session)
            return session

    def step1_switch_pillar(self, project_id: str, *, pillar: PillarName) -> DeliberationSession:
        """逐维顺序推进护栏：必须先完成当前维度定调，再按顺序进入下一维度（若传入当前维度则保持不变）。"""
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None:
                raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
            if pillar not in ALL_PILLARS:
                raise DeliberationError("ERR_STEP1_INVALID_PILLAR", f"不支持的维度: {pillar}")
            cur = self._active_pillar_state(session)
            if cur.pillar == pillar:
                return session
            raise DeliberationError(
                "ERR_STEP1_PILLAR_LOCKED_ORDER",
                f"请先在「{cur.pillar}」维度完成挑牌与融合定调，再按顺序进入下一维度（会自动承接当前选项）。",
            )

    def step1_tray_add(
        self,
        project_id: str,
        *,
        card_id: str,
        deal_next: bool = False,
    ) -> DeliberationSession:
        """将当前维度手牌中的一张卡挑入「本维度融合区」（跨 Roll 持久留存）；可选立即随机 Roll 下一批。"""
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None:
                raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
            cur = self._active_pillar_state(session)
            self._ensure_active_tray(session, cur)
            target = next((c for c in cur.cards if c.card_id == card_id), None)
            if target is None:
                raise DeliberationError("ERR_STEP1_CARD_NOT_FOUND", f"当前牌桌未找到卡片 {card_id}。")
            if target.destroyed_by_guard or target.feasibility == "RED":
                raise DeliberationError("ERR_STEP1_RED_CARD_FORBIDDEN", "该卡片已被筛除，不可收入融合区。")

            if any(c.card_id == card_id for c in cur.tray_cards):
                self._sync_session_mirror(session, cur)
                return session
            if len(cur.tray_cards) >= 6:
                raise DeliberationError("ERR_STEP1_TRAY_FULL", "本维度融合区最多暂存 6 张候选牌，请先移出不需要的卡。")

            cur.tray_cards.append(target.model_copy(deep=True))
            cur.fusion_check = None
            self.store.append_event(
                session,
                "STEP1_TRAY_ADDED",
                payload={"card_id": target.card_id, "pillar": target.pillar, "title": target.title},
            )

            if deal_next:
                upstream_list, upstream_sum = self._build_upstream_locked_pillars(session)
                new_state = draw_and_screen_pillar_cards(
                    session.boundary,
                    cur.pillar,
                    regular_angles=self.regular_angles,
                    wildcard_angles=self.wildcard_angles,
                    registry=self.registry,
                    reroll_count=cur.reroll_count + 1,
                    pillar_offset=session.active_pillar_index,
                    upstream_pillar_summary=upstream_sum,
                    upstream_locked_pillars=upstream_list,
                    seen_angle_ids=cur.seen_angle_ids,
                    tray_cards=cur.tray_cards,
                )
                session.pillar_states[session.active_pillar_index] = new_state
                cur = new_state
                session.draft_round += 1

            self._sync_session_mirror(session, cur)
            session.stage = DeliberationStage.STEP1_CARD_PICK
            self.store.save_session(session)
            return session

    def step1_tray_remove(self, project_id: str, *, card_id: str) -> DeliberationSession:
        """从本维度融合区移除一张暂存卡片。"""
        with self._lock:
            session = self.get_session(project_id)
            cur = self._active_pillar_state(session)
            self._ensure_active_tray(session, cur)
            before = len(cur.tray_cards)
            cur.tray_cards = [c for c in cur.tray_cards if c.card_id != card_id]
            if len(cur.tray_cards) != before:
                cur.fusion_check = None
                self._sync_session_mirror(session, cur)
                self.store.append_event(session, "STEP1_TRAY_REMOVED", payload={"pillar": cur.pillar, "card_id": card_id})
                self.store.save_session(session)
            return session

    def step1_tray_fuse(
        self,
        project_id: str,
        *,
        card_ids: List[str],
    ) -> Tuple[DeliberationSession, FusionCheckResult]:
        """对本维度融合区中勾选的 1~4 张卡（可来自本维度不同 Roll 轮次）执行 C(N,2) 融合检验。"""
        with self._lock:
            session = self.get_session(project_id)
            cur = self._active_pillar_state(session)
            self._ensure_active_tray(session, cur)
            upstream_list, _ = self._build_upstream_locked_pillars(session)

            res = run_step1_tray_fusion_check(
                cur.tray_cards,
                selected_card_ids=card_ids,
                registry=self.registry,
                pillar_label=cur.pillar,
                upstream_locked_pillars=upstream_list,
            )
            cur.fusion_check = res
            cur.selected_main_id = res.selected_card_ids[0] if res.selected_card_ids else None
            cur.selected_sub_ids = res.selected_card_ids[1:] if len(res.selected_card_ids) > 1 else []
            self._sync_session_mirror(session, cur)
            self.store.append_event(
                session,
                "STEP1_TRAY_FUSION_CHECKED",
                payload={"pillar": cur.pillar, "selected": res.selected_card_ids, "overall": res.overall},
            )
            self.store.save_session(session)
            return session, res

    def step1_tray_commit(
        self,
        project_id: str,
        *,
        card_ids: List[str],
        next_pillar: Optional[PillarName] = None,
    ) -> DeliberationSession:
        """
        锁定当前维度融合区选定的 1~4 张卡：
        - 若还有下一优先维度（或用户显式指定了加选的 next_pillar），则自动将当前已锁定的所有维度作为上游上下文天然录入下一维度，发下一维度的首轮随机牌；
        - 若全部维度均已锁定，则自动进入 Step 2 方案评审。
        """
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None:
                raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
            cur = self._active_pillar_state(session)
            self._ensure_active_tray(session, cur)

            clean_ids = list(dict.fromkeys(card_ids))
            if not clean_ids:
                raise DeliberationError("ERR_STEP1_EMPTY_SELECTION", "请先在本维度融合区勾选至少 1 张卡片。")

            upstream_list, _ = self._build_upstream_locked_pillars(session)

            # 允许来自本维度融合区（跨 Roll）或当前手牌
            pool_map: Dict[str, Any] = {c.card_id: c for c in cur.cards}
            for c in cur.tray_cards:
                pool_map[c.card_id] = c
            chosen_cards = [pool_map[cid] for cid in clean_ids if cid in pool_map]
            if len(chosen_cards) != len(clean_ids):
                raise DeliberationError("ERR_STEP1_CARD_NOT_FOUND", "融合区中存在未找到的卡片 ID。")

            # 若尚未对当前组合跑融合检验，则先自动跑一次检验，INCOMPATIBLE 硬拦截
            f_res = cur.fusion_check
            if f_res is None or f_res.selected_card_ids != clean_ids:
                f_res = run_step1_tray_fusion_check(
                    chosen_cards,
                    selected_card_ids=clean_ids,
                    registry=self.registry,
                    pillar_label=cur.pillar,
                    upstream_locked_pillars=upstream_list,
                )
                cur.fusion_check = f_res
            if f_res.overall == "INCOMPATIBLE":
                raise DeliberationError("ERR_STEP1_INCOMPATIBLE_BLOCKED", "当前组合存在冲突（INCOMPATIBLE），请调整融合区勾选后再锁定。")

            auto_cons = [p.adaptation_constraint for p in f_res.pair_results if p.adaptation_constraint]
            f_res.confirmed_constraints = list(auto_cons)
            for con in auto_cons:
                if con not in session.draft_constraints:
                    session.draft_constraints.append(con)

            existing_card_ids = {c.card_id for c in cur.cards}
            for c in chosen_cards:
                if c.card_id not in existing_card_ids:
                    cur.cards.append(c.model_copy(deep=True))
                    existing_card_ids.add(c.card_id)

            cur.selected_main_id = chosen_cards[0].card_id
            cur.selected_sub_ids = [c.card_id for c in chosen_cards[1:]]
            cur.locked_cards = [c.model_copy(deep=True) for c in chosen_cards]
            cur.locked = True
            cur.locked_summary = " + ".join(f"「{c.title}({c.angle_name})」" for c in chosen_cards)

            self.store.append_event(
                session,
                "STEP1_PILLAR_LOCKED",
                payload={
                    "pillar": cur.pillar,
                    "locked_summary": cur.locked_summary,
                    "selected_cards": [{"card_id": c.card_id, "title": c.title} for c in chosen_cards],
                    "constraints": auto_cons,
                },
            )

            # 决定下一步：优先按 boundary.lead_pillars 顺序推进；若是最后一维且用户显式指定了加选 next_pillar，则顺延追加
            next_idx = session.active_pillar_index + 1
            resolved_next: Optional[PillarName] = None
            if next_idx < len(session.boundary.lead_pillars):
                resolved_next = session.boundary.lead_pillars[next_idx]
            elif next_pillar is not None:
                if next_pillar not in ALL_PILLARS:
                    raise DeliberationError("ERR_STEP1_INVALID_PILLAR", f"不支持的维度: {next_pillar}")
                already_locked = {ps.pillar for ps in session.pillar_states if ps.locked}
                if next_pillar in already_locked:
                    raise DeliberationError("ERR_STEP1_PILLAR_ALREADY_LOCKED", f"维度 {next_pillar} 已经完成锁定。")
                session.boundary.lead_pillars.append(next_pillar)
                resolved_next = next_pillar

            if resolved_next is not None:
                # 将包括刚锁定维度在内的全部前置维度天然录入下一维度！
                all_upstream, all_upstream_sum = self._build_upstream_locked_pillars(
                    session, up_to_index=next_idx
                )
                prev_recent_angles = [c.angle_id for c in cur.cards if c.angle_id != "REF-00"]
                next_state = draw_and_screen_pillar_cards(
                    session.boundary,
                    resolved_next,
                    regular_angles=self.regular_angles,
                    wildcard_angles=self.wildcard_angles,
                    registry=self.registry,
                    reroll_count=0,
                    pillar_offset=next_idx,
                    upstream_pillar_summary=all_upstream_sum,
                    upstream_locked_pillars=all_upstream,
                    seen_angle_ids=[],
                    avoid_angle_ids=prev_recent_angles,
                    tray_cards=[],
                )
                if next_idx < len(session.pillar_states):
                    session.pillar_states[next_idx] = next_state
                    session.pillar_states = session.pillar_states[: next_idx + 1]
                else:
                    session.pillar_states.append(next_state)
                session.active_pillar_index = next_idx
                self._sync_session_mirror(session, next_state)
                session.stage = DeliberationStage.STEP1_CARD_PICK
                self.store.append_event(
                    session,
                    "STEP1_CARDS_DRAWN",
                    payload={
                        "pillar": resolved_next,
                        "total_drawn": len(next_state.cards),
                        "inherited_pillars": [u["pillar"] for u in all_upstream],
                    },
                )
            else:
                # 所有既定维度全部锁定 → 自动进入 Step 2 方案评审
                session.pillar_states = [ps for ps in session.pillar_states if ps.locked]
                session.active_pillar_index = max(0, len(session.pillar_states) - 1)
                self._sync_session_mirror(session, cur)
                session.step2 = draft_skeleton_and_run_roundtable(
                    session.boundary,
                    session.pillar_states,
                    self.registry,
                )
                session.stage = DeliberationStage.STEP2_SKELETON_REVIEW
                self.store.append_event(
                    session,
                    "STEP1_TRAY_COMMITTED",
                    payload={
                        "locked_pillars": [
                            {"pillar": ps.pillar, "summary": ps.locked_summary} for ps in session.pillar_states
                        ],
                        "constraints": session.draft_constraints,
                    },
                )

            self.store.save_session(session)
            return session

    def step1_unlock_pillar(self, project_id: str, *, target_index: int = 0) -> DeliberationSession:
        """顺序回溯阀：当后续维度觉得前置定调不合适时，回退解锁指定前置维度重选（下游维度随之上游失效清空）。"""
        with self._lock:
            session = self.get_session(project_id)
            if session.active_pillar_index == 0 and target_index == 0:
                raise DeliberationError("ERR_STEP1_ALREADY_PILLAR1", "当前已在第一主导维度。")
            if target_index < 0 or target_index >= len(session.pillar_states):
                raise DeliberationError("ERR_STEP1_INVALID_UNLOCK", f"无效的维度索引: {target_index}")
            target = session.pillar_states[target_index]
            target.locked = False
            target.fusion_check = None
            if not target.tray_cards and target.locked_cards:
                target.tray_cards = [c.model_copy(deep=True) for c in target.locked_cards]
            session.pillar_states = session.pillar_states[: target_index + 1]
            # 若用户曾动态追加超过 2 个可选维度，回溯时清掉尚未到达的可选尾项
            if session.boundary and len(session.boundary.lead_pillars) > max(2, target_index + 1):
                session.boundary.lead_pillars = session.boundary.lead_pillars[: max(2, target_index + 1)]
            session.active_pillar_index = target_index
            self._sync_session_mirror(session, target)
            session.stage = DeliberationStage.STEP1_CARD_PICK
            self.store.append_event(
                session,
                "STEP1_PILLAR1_UNLOCKED" if target_index == 0 else "STEP1_PILLAR_UNLOCKED",
                payload={"pillar": target.pillar, "target_index": target_index},
            )
            self.store.save_session(session)
            return session

    def step1_unlock_pillar1(self, project_id: str) -> DeliberationSession:
        """兼容接口：解锁回退至第一主导维度。"""
        return self.step1_unlock_pillar(project_id, target_index=0)

    def step1_check_fusion(
        self,
        project_id: str,
        *,
        main_card_id: str,
        sub_card_ids: List[str],
    ) -> Tuple[DeliberationSession, FusionCheckResult]:
        with self._lock:
            session = self.get_session(project_id)
            cur = self._active_pillar_state(session)
            result = run_step1_fusion_check(
                cur,
                main_card_id=main_card_id,
                sub_card_ids=sub_card_ids,
                registry=self.registry,
            )
            cur.selected_main_id = main_card_id
            cur.selected_sub_ids = [cid for cid in sub_card_ids if cid != main_card_id]
            cur.fusion_check = result
            if result.overall == "INCOMPATIBLE":
                session.stage = DeliberationStage.STEP1_CARD_PICK
            else:
                session.stage = DeliberationStage.STEP1_FUSION_CONFIRM
            self.store.append_event(
                session,
                "STEP1_FUSION_CHECKED",
                payload={"pillar": cur.pillar, "selected": result.selected_card_ids, "overall": result.overall},
            )
            self.store.save_session(session)
            return session, result

    def step1_confirm_pillar(
        self,
        project_id: str,
        *,
        confirmed_constraints: Optional[List[str]] = None,
    ) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None:
                raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
            cur = self._active_pillar_state(session)
            if cur.fusion_check is None or cur.selected_main_id is None:
                raise DeliberationError("ERR_STEP1_NOT_FUSED", "请先选择主卡并通过融合检验。")
            if cur.fusion_check.overall == "INCOMPATIBLE":
                raise DeliberationError("ERR_STEP1_INCOMPATIBLE_BLOCKED", "当前组合判定为 INCOMPATIBLE，物理拒绝锁定，请重选。")

            if cur.fusion_check.overall == "ADAPTABLE":
                auto_cons = [p.adaptation_constraint for p in cur.fusion_check.pair_results if p.adaptation_constraint]
                cur.fusion_check.confirmed_constraints = list(confirmed_constraints or auto_cons)

            card_map = {c.card_id: c for c in cur.cards}
            for c in cur.tray_cards:
                card_map[c.card_id] = c
            picked = [card_map[cid] for cid in cur.fusion_check.selected_card_ids if cid in card_map]
            cur.locked = True
            cur.locked_cards = [c.model_copy(deep=True) for c in picked]
            cur.locked_summary = " + ".join(f"「{c.title}({c.angle_name})」" for c in picked)
            self.store.append_event(
                session,
                "STEP1_PILLAR_LOCKED",
                payload={"pillar": cur.pillar, "locked_summary": cur.locked_summary},
            )

            next_idx = session.active_pillar_index + 1
            if next_idx < len(session.boundary.lead_pillars):
                next_pillar = session.boundary.lead_pillars[next_idx]
                all_upstream, all_upstream_sum = self._build_upstream_locked_pillars(
                    session, up_to_index=next_idx
                )
                prev_recent_angles = [c.angle_id for c in cur.cards if c.angle_id != "REF-00"]
                next_state = draw_and_screen_pillar_cards(
                    session.boundary,
                    next_pillar,
                    regular_angles=self.regular_angles,
                    wildcard_angles=self.wildcard_angles,
                    registry=self.registry,
                    reroll_count=0,
                    pillar_offset=next_idx,
                    upstream_pillar_summary=all_upstream_sum,
                    upstream_locked_pillars=all_upstream,
                    seen_angle_ids=[],
                    avoid_angle_ids=prev_recent_angles,
                    tray_cards=[],
                )
                session.pillar_states.append(next_state)
                session.active_pillar_index = next_idx
                self._sync_session_mirror(session, next_state)
                session.stage = DeliberationStage.STEP1_CARD_PICK
                self.store.append_event(
                    session,
                    "STEP1_CARDS_DRAWN",
                    payload={"pillar": next_pillar, "total_drawn": len(next_state.cards)},
                )
            else:
                # 全部主导支柱锁定 → 自动进入 Step 2A-0/2A/2B/2C 起草骨架与五方圆桌盲审分拣
                session.step2 = draft_skeleton_and_run_roundtable(
                    session.boundary,
                    session.pillar_states,
                    self.registry,
                )
                session.stage = DeliberationStage.STEP2_SKELETON_REVIEW
                self.store.append_event(
                    session,
                    "STEP2_SKELETON_AND_TRIAGE_READY",
                    payload={
                        "pile_a_count": len(session.step2.pile_a_proposals),
                        "pile_b_count": len(session.step2.pile_b_conflicts),
                    },
                )
            self.store.save_session(session)
            return session

    # ------------------------------------------------------------------
    # Step 2 · 堆 A 单步批复 / 堆 B 专场与人类 A/B 裁决 / 2E 合稿验 Diff
    # ------------------------------------------------------------------
    def step2_decide_pile_a(
        self,
        project_id: str,
        *,
        proposal_id: str,
        action: str,
        lead_note: str = "",
    ) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            dec = decide_pile_a_item(
                session.step2,
                session.backlog_ideas,
                proposal_id=proposal_id,
                action=action,
                lead_note=lead_note,
            )
            self.store.append_event(
                session,
                "STEP2_PILE_A_DECIDED",
                payload=dec.model_dump(mode="json"),
            )
            self.store.save_session(session)
            return session

    def step2_resolve_pile_b(
        self,
        project_id: str,
        *,
        conflict_id: str,
        preferred_exit: str = "COMPROMISE_THIRD_WAY",
        human_choice: Optional[str] = None,
    ) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None:
                raise DeliberationError("ERR_STEP0_MISSING", "缺少 Step 0 边界。")
            conf = resolve_pile_b_conflict(
                session.step2,
                session.adr_entries,
                session.boundary,
                self.registry,
                conflict_id=conflict_id,
                preferred_exit=preferred_exit,
                human_choice=human_choice,
            )
            if conf.status == "AWAITING_HUMAN_AB":
                session.stage = DeliberationStage.STEP2_HUMAN_CHOICE
            else:
                any_wait = any(c.status == "AWAITING_HUMAN_AB" for c in session.step2.pile_b_conflicts)
                session.stage = (
                    DeliberationStage.STEP2_HUMAN_CHOICE if any_wait else DeliberationStage.STEP2_SKELETON_REVIEW
                )
            self.store.append_event(
                session,
                "STEP2_PILE_B_UPDATED",
                payload={"conflict_id": conf.conflict_id, "status": conf.status, "exit_type": conf.exit_type, "adr_ref": conf.adr_ref},
            )
            self.store.save_session(session)
            return session

    def step2_merge_and_verify(self, project_id: str) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            max_rev = int(self.config.get("policy", {}).get("max_skeleton_revisions", 2))
            diff_rev, frozen = merge_and_verify_skeleton(
                session.step2,
                session.adr_entries,
                self.registry,
                max_revisions=max_rev,
            )
            if frozen:
                session.stage = DeliberationStage.STEP2_FROZEN
            else:
                any_ab = any(c.status == "AWAITING_HUMAN_AB" for c in session.step2.pile_b_conflicts)
                session.stage = (
                    DeliberationStage.STEP2_HUMAN_CHOICE if any_ab else DeliberationStage.STEP2_SKELETON_REVIEW
                )
            self.store.append_event(
                session,
                "STEP2_DIFF_VERIFIED",
                payload={"to_version": diff_rev.to_version, "frozen": frozen, "verdicts": diff_rev.reviewer_verdicts},
            )
            self.store.save_session(session)
            return session

    # ------------------------------------------------------------------
    # Step 3 · 沿同一棵树单遍填充（3A + 3B 两拍 + 3C Reduce + 3D 整表复述）
    # ------------------------------------------------------------------
    def step3_run_tree_fill(self, project_id: str) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None or session.step2.frozen_skeleton is None:
                raise DeliberationError("ERR_STEP3_SKELETON_NOT_FROZEN", "骨架尚未在 Step 2E 冻结，无法执行 Step 3 填肉。")
            session.step3 = run_step3_tree_fill(
                session.boundary,
                session.step2.frozen_skeleton,
                session.canon_entries,
                self.registry,
            )
            session.stage = DeliberationStage.STEP3_FILLED
            self.store.append_event(
                session,
                "STEP3_TREE_FILLED",
                payload={
                    "systems": len(session.step3.system_fills),
                    "world_scenes": len(session.step3.world_fills),
                    "echoes": sorted(session.step3.understanding_echoes.keys()),
                },
            )
            self.store.save_session(session)
            return session

    # ------------------------------------------------------------------
    # Step 4 · 写后硬规则审计 + 单节点定向补丁（2 轮熔断上限）
    # ------------------------------------------------------------------
    def step4_run_audit(self, project_id: str) -> Tuple[DeliberationSession, Step4AuditReport]:
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None or session.step2.frozen_skeleton is None:
                raise DeliberationError("ERR_STEP4_NOT_READY", "尚未完成 Step 3 填肉归并。")
            policy = self.config.get("policy", {})
            round_idx = len(session.step4_reports) + 1
            report = run_step4_audit(
                session.boundary,
                session.step2.frozen_skeleton,
                session.step3,
                session.canon_entries,
                session.backlog_ideas,
                self.registry,
                round_index=round_idx,
                max_first_5min_concepts=int(policy.get("max_first_5min_concepts", 3)),
                max_anchor_systems=int(policy.get("max_anchor_systems", 2)),
                max_patch_rounds=int(policy.get("max_step4_patch_rounds", 2)),
            )
            session.step4_reports.append(report)
            if report.passed or report.fuse_tripped_for_human:
                session.stage = DeliberationStage.STEP5_AWAITING_SIGNOFF
            else:
                session.stage = DeliberationStage.STEP4_AUDITED
            self.store.append_event(
                session,
                "STEP4_AUDITED",
                payload={"round": round_idx, "passed": report.passed, "fuse_tripped": report.fuse_tripped_for_human, "issues": len(report.issues)},
            )
            self.store.save_session(session)
            return session, report

    def step4_patch_node(
        self,
        project_id: str,
        *,
        tree_path: str,
        field_updates: Dict[str, Any],
    ) -> Tuple[DeliberationSession, Step4AuditReport]:
        """仅对真缺口单个树节点打定向补丁 → 重跑 $0 Tree Reduce + 复述 + Step 4 审计（受 2 轮熔断保护）。"""
        with self._lock:
            session = self.get_session(project_id)
            if session.boundary is None or session.step2.frozen_skeleton is None:
                raise DeliberationError("ERR_STEP4_NOT_READY", "缺少冻结骨架。")
            max_rounds = int(self.config.get("policy", {}).get("max_step4_patch_rounds", 2))
            if session.step4_patch_rounds >= max_rounds:
                raise DeliberationError(
                    "ERR_STEP4_FUSE_TRIPPED",
                    f"已达 Step 4 自动定向补丁上限（{max_rounds} 轮），请移步 Step 5A 由人类导演直接裁决。",
                )

            patched = False
            for sf in session.step3.system_fills.values():
                if sf.tree_path == tree_path or sf.sys_id == tree_path:
                    for k, v in field_updates.items():
                        if hasattr(sf, k):
                            setattr(sf, k, v)
                        elif hasattr(sf.system_deliverable, k):
                            setattr(sf.system_deliverable, k, v)
                    patched = True
            for wf in session.step3.world_fills.values():
                if wf.tree_path == tree_path or wf.scene_id == tree_path:
                    for k, v in field_updates.items():
                        if hasattr(wf, k):
                            setattr(wf, k, v)
                    patched = True
            if not patched:
                raise DeliberationError("ERR_STEP4_NODE_NOT_FOUND", f"未定位到树节点 '{tree_path}'。")

            session.step4_patch_rounds += 1
            tree_reduce(session.boundary, session.step2.frozen_skeleton, session.step3)
            generate_whole_table_echoes(session.boundary, session.step3, self.registry)
            for d, echo in session.step3.understanding_echoes.items():
                if d in session.step3.reduced_requirements:
                    session.step3.reduced_requirements[d]["understanding_echo"] = echo.model_dump(mode="json")

            self.store.append_event(
                session,
                "STEP4_NODE_PATCHED",
                payload={"tree_path": tree_path, "patch_round": session.step4_patch_rounds},
            )
            self.store.save_session(session)
            return self.step4_run_audit(project_id)

    # ------------------------------------------------------------------
    # Step 5 · 导演终审首屏 / 采纳 GOLDEN_SPARK / 冻结签发交接包
    # ------------------------------------------------------------------
    def step5_get_review(self, project_id: str) -> Dict[str, Any]:
        session = self.get_session(project_id)
        return build_director_review_summary(session)

    def step5_toggle_spark(self, project_id: str, *, idea_id: str, adopted: bool) -> DeliberationSession:
        with self._lock:
            session = self.get_session(project_id)
            item = next((b for b in session.backlog_ideas if b.idea_id == idea_id), None)
            if item is None:
                raise DeliberationError("ERR_SPARK_NOT_FOUND", f"未找到灵感提案 {idea_id}。")
            item.adopted_by_human = bool(adopted)
            self.store.save_session(session)
            return session

    def step5_freeze_handoff(
        self,
        project_id: str,
        *,
        approved_by: str = "human_director",
        note: str = "",
    ) -> Tuple[DeliberationSession, Path, str]:
        with self._lock:
            session = self.get_session(project_id)
            diff_summary: Optional[Dict[str, Any]] = None
            if session.parent_version:
                old_snap = self.store.load_tree_snapshot_session(project_id, session.parent_version)
                if old_snap is None:
                    raise DeliberationError(
                        "ERR_DELTA_SNAPSHOT_MISSING",
                        f"缺少父版本 {session.parent_version} 的树源码快照，无法确定性计算 diff_summary.yaml。",
                    )
                diff_summary = compute_deterministic_diff_summary(
                    old_snap,
                    session,
                    change_request_id=session.active_change_request_id or "CR-MANUAL",
                    delta_tier=session.active_delta_tier or "TIER_A_LOCAL_TUNING",
                    reason_overrides=self._pending_delta_reasons.get(project_id),
                )

            out_dir, canonical_sha = freeze_handoff_bundle(
                session,
                handoff_root=self.handoff_root,
                store=self.store,
                approved_by=approved_by,
                note=note,
                diff_summary=diff_summary,
            )
            session.stage = DeliberationStage.FROZEN
            self._pending_delta_reasons.pop(project_id, None)
            self.store.append_event(
                session,
                "STEP5_HANDOFF_FROZEN",
                payload={"spec_version": session.spec_version, "handoff_dir": out_dir.as_posix(), "canonical_sha256": canonical_sha},
            )
            self.store.save_session(session)
            return session, out_dir, canonical_sha

    # ------------------------------------------------------------------
    # Delta RFC · 基于 .deliberation/ 树源码快照轻量重入升版
    # ------------------------------------------------------------------
    def submit_delta_rfc(self, rfc: DeltaRfcInput) -> DeliberationSession:
        with self._lock:
            base_snap = self.store.load_tree_snapshot_session(rfc.project_id, rfc.base_spec_version)
            if base_snap is None:
                raise DeliberationError(
                    "ERR_DELTA_BASE_NOT_FOUND",
                    f"未找到项目 {rfc.project_id} 版本 {rfc.base_spec_version} 的树源码快照，请先完成该版本冻结。",
                )
            new_ver = bump_spec_version(rfc.base_spec_version, rfc.delta_tier)
            session = base_snap.model_copy(deep=True)
            session.parent_version = rfc.base_spec_version
            session.spec_version = new_ver
            session.active_change_request_id = rfc.request_id
            session.active_delta_tier = rfc.delta_tier
            session.signoff.status = "PENDING"
            session.signoff.approved_at = ""
            session.step4_reports = []
            session.step4_patch_rounds = 0

            if rfc.delta_tier == "TIER_A_LOCAL_TUNING":
                reasons = apply_tier_a_local_delta(session, rfc)
                self._pending_delta_reasons[rfc.project_id] = reasons
                if session.boundary and session.step2.frozen_skeleton:
                    tree_reduce(session.boundary, session.step2.frozen_skeleton, session.step3)
                    generate_whole_table_echoes(session.boundary, session.step3, self.registry)
                    for d, echo in session.step3.understanding_echoes.items():
                        if d in session.step3.reduced_requirements:
                            session.step3.reduced_requirements[d]["understanding_echo"] = echo.model_dump(mode="json")
                session.stage = DeliberationStage.STEP3_FILLED
                self.store.append_event(
                    session,
                    "DELTA_RFC_TIER_A_APPLIED",
                    payload={"request_id": rfc.request_id, "from": rfc.base_spec_version, "to": new_ver, "impacted": sorted(reasons.keys())},
                )
                self.store.save_session(session)
                # 自动跑一次 Step 4 硬规则审计，通过即直达 Step 5A 等待导演终审签发新版
                session, _ = self.step4_run_audit(rfc.project_id)
                return session

            if rfc.delta_tier == "TIER_B_CHAPTER_EXTEND":
                if session.boundary is None:
                    raise DeliberationError("ERR_STEP0_MISSING", "缺少边界定义。")
                p0 = session.boundary.lead_pillars[0]
                p_state = draw_and_screen_pillar_cards(
                    session.boundary,
                    p0,
                    regular_angles=self.regular_angles,
                    wildcard_angles=self.wildcard_angles,
                    registry=self.registry,
                    reroll_count=1,
                    upstream_pillar_summary=f"基于 {rfc.base_spec_version} 增量扩展：{rfc.requested_delta}",
                )
                session.pillar_states = [p_state]
                session.active_pillar_index = 0
                session.stage = DeliberationStage.STEP1_CARD_PICK
            else:
                # TIER_C_CORE_PIVOT：回到 Step 0/1 重新定调，保留历史 ADR 供冲突核查
                session.stage = DeliberationStage.STEP0_BOUNDARY

            self.store.append_event(
                session,
                "DELTA_RFC_STARTED",
                payload={"request_id": rfc.request_id, "tier": rfc.delta_tier, "from": rfc.base_spec_version, "to": new_ver},
            )
            self.store.save_session(session)
            return session

    def list_handoff_files(self, project_id: str) -> List[Dict[str, Any]]:
        session = self.get_session(project_id)
        if not session.frozen_handoff_dir:
            return []
        root = Path(session.frozen_handoff_dir)
        if not root.exists():
            return []
        files: List[Dict[str, Any]] = []
        for f in sorted(root.rglob("*")):
            if f.is_file():
                rel = f.relative_to(root).as_posix()
                content = ""
                if f.suffix.lower() in (".json", ".yaml", ".yml", ".md", ".txt"):
                    content = f.read_text(encoding="utf-8")
                files.append({"path": rel, "size": f.stat().st_size, "content": content})
        return files
